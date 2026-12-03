"""비행기록 서비스의 HTTP API (1단계: 업로드, 목록, 상세, 원본 내려받기).

설정은 환경 변수로 준다 (`config.py` 참고). 저장소 루트에서 실행한다:

    uvicorn flightlog.app:create_app --factory

로그인·권한 확인은 여기에 없다 (2단계 범위).
"""

import asyncio
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from .config import Settings
from .db import Base, FlightLog
from .storage import build_storage
from .summary import NotULogError, stop_workers, summarize
from .upload import ReceivedUpload, receive_upload

DOWNLOAD_CHUNK_BYTES = 1024 * 1024
UNKNOWN_VEHICLE = "unknown"
# 동시 업로드 한도에 걸린 요청에게 알려 주는 다시 시도할 때까지의 시간(초).
# 업로드 하나는 대개 몇 초 안에 끝난다 (300 MB 로그가 4초 남짓).
RETRY_AFTER_SECONDS = 5


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def storage_key(log_id: str, vehicle_uuid: str | None, uploaded_at: datetime) -> str:
    """`ulog/{YYYY}/{MM}/{vehicle_uuid}/{log_id}.ulg`. 연·월은 업로드 시각(UTC) 기준.

    기체 UUID를 모르면 그 자리에 `unknown` 을 쓴다. 요약의 기체 UUID는 경로에 써도 되는 꼴일 때만
    채워진다 (`summary.SAFE_VEHICLE_UUID`). 업로드 파일명은 쓰지 않는다.
    """
    vehicle = vehicle_uuid or UNKNOWN_VEHICLE
    return f"ulog/{uploaded_at:%Y}/{uploaded_at:%m}/{vehicle}/{log_id}.ulg"


def find_by_sha256(session: Session, sha256: str) -> FlightLog | None:
    return session.scalar(select(FlightLog).where(FlightLog.sha256 == sha256))


def to_json(log: FlightLog, with_messages: bool = True) -> dict:
    """응답에 싣는 비행기록. 목록에서는 길어질 수 있는 `summary.messages` 를 뺀다 (건수는 남는다)."""
    summary = log.summary
    if not with_messages:
        summary = {key: value for key, value in summary.items() if key != "messages"}
    return {
        "log_id": log.id,
        "sha256": log.sha256,
        "original_filename": log.original_filename,
        "size_bytes": log.size_bytes,
        "uploaded_at": log.uploaded_at.replace(tzinfo=timezone.utc).isoformat(),
        "vehicle_uuid": log.vehicle_uuid,
        "pilot": log.pilot,
        "project": log.project,
        "purpose": log.purpose,
        "note": log.note,
        "truncated": log.truncated,
        "summary_status": log.summary_status,
        "summary": summary,
    }


def _naive_utc(value: datetime) -> datetime:
    """DB에 넣거나 DB 값과 비교할 수 있게 UTC로 바꾸고 시간대 정보를 뗀다. 시간대가 없으면 UTC로 본다."""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    engine = create_engine(settings.database_url)
    Base.metadata.create_all(engine)
    open_session = sessionmaker(engine, expire_on_commit=False)
    storage = build_storage(settings)

    # 업로드는 요약 추출이 끝나기를 (길면 시간 제한까지) 기다린다. 그동안 목록·상세·내려받기가
    # 쓰는 스레드를 차지하지 않게 업로드 전용 스레드를 둔다. 업로드 하나가 스레드 하나를 쓴다.
    upload_slots = threading.BoundedSemaphore(settings.max_concurrent_uploads)
    upload_threads = ThreadPoolExecutor(settings.max_concurrent_uploads, thread_name_prefix="flightlog-upload")
    summary_slots = threading.BoundedSemaphore(settings.max_summary_workers)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        stop_workers()

    # API 문서 화면과 OpenAPI 스키마는 내지 않는다. 로그인 없이 열려 있는 서비스다.
    app = FastAPI(title="flightlog", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def run_in_upload_thread(function, *args):
        return asyncio.get_running_loop().run_in_executor(upload_threads, function, *args)

    def extract(upload: ReceivedUpload):
        try:
            with summary_slots:
                return summarize(upload.path)
        except NotULogError as error:
            raise HTTPException(400, f"ULog 파일이 아니다: {error}") from error

    def register(upload: ReceivedUpload) -> tuple[dict, bool]:
        """받은 파일을 등록한다. `(비행기록, 새로 저장했는지)` 를 돌려준다."""
        if upload.size == 0:
            raise HTTPException(400, "빈 파일이다")
        with open_session() as session:
            existing = find_by_sha256(session, upload.sha256)
        if existing is not None:
            return to_json(repair(existing, upload)), False

        extraction = extract(upload)
        summary, truncated = extraction
        log_id = uuid.uuid4().hex
        now = utcnow()
        log = FlightLog(
            id=log_id,
            sha256=upload.sha256,
            storage_key=storage_key(log_id, summary["vehicle_uuid"], now),
            original_filename=upload.filename,
            size_bytes=upload.size,
            uploaded_at=_naive_utc(now),
            vehicle_uuid=summary["vehicle_uuid"],
            truncated=truncated,
            summary_status=extraction.status,
            summary=summary,
            **upload.fields,
        )
        storage.save(log.storage_key, upload.path)
        try:
            with open_session() as session:
                session.add(log)
                session.commit()
        except IntegrityError:
            # 같은 파일이 동시에 올라와 다른 요청이 먼저 등록했다. 이 요청의 행은 들어가지 않았다.
            storage.delete(log.storage_key)
            with open_session() as session:
                existing = find_by_sha256(session, upload.sha256)
            if existing is None:
                raise
            return to_json(existing), False
        except Exception:
            # 오류가 났어도 행은 들어갔을 수 있다 (커밋 응답을 받다가 연결이 끊긴 경우 등).
            # 행이 없는 것을 확인했을 때만 원본을 지운다. 확인하지 못하면 원본을 남긴다.
            with open_session() as session:
                registered = session.get(FlightLog, log_id) is not None
            if not registered:
                storage.delete(log.storage_key)
            raise
        return to_json(log), True

    def repair(log: FlightLog, upload: ReceivedUpload) -> FlightLog:
        """이미 등록된 파일이 다시 올라왔을 때, 기존 기록에 빠진 것을 올라온 파일로 채운다.

        저장소에 원본이 없으면 다시 저장하고, 요약 추출이 끝까지 가지 못했던 기록이면 다시 뽑는다.
        원본의 저장 경로는 옮기지 않는다 (기체 UUID를 이제 알게 되어도 `unknown` 아래에 남는다).
        """
        if not storage.exists(log.storage_key):
            storage.save(log.storage_key, upload.path)
        if log.summary_status == "ok":
            return log
        extraction = extract(upload)
        summary, truncated = extraction
        with open_session() as session:
            log = session.get(FlightLog, log.id)
            if log.summary_status == "ok":
                # 추출하는 사이에 다른 요청이 먼저 채웠다. 끝까지 간 요약을 덮어쓰지 않는다.
                return log
            if extraction.status != "ok":
                # 이번에도 끝까지 가지 못했다. 서버가 밀려 지난번보다 덜 읽었을 수 있으므로,
                # 이미 채워져 있던 항목(기체 UUID, 하드웨어, 펌웨어)은 지우지 않는다.
                summary = {key: log.summary.get(key) if value is None else value for key, value in summary.items()}
            log.summary = summary
            log.truncated = truncated
            log.summary_status = extraction.status
            log.vehicle_uuid = summary["vehicle_uuid"]
            session.commit()
        return log

    def register_and_clean_up(upload: ReceivedUpload) -> tuple[dict, bool]:
        # 정리를 이 스레드에서 한다. 기다리던 요청이 취소되어도 이 함수는 끝까지 돌기 때문이다.
        try:
            return register(upload)
        finally:
            upload.path.unlink(missing_ok=True)
            upload_slots.release()

    def get_or_404(log_id: str) -> FlightLog:
        with open_session() as session:
            log = session.get(FlightLog, log_id)
        if log is None:
            raise HTTPException(404, "그런 비행기록이 없다")
        return log

    @app.post("/api/logs")
    async def upload_log(request: Request, response: Response) -> dict:
        """multipart 업로드. 새로 저장하면 201, 이미 있는 파일(SHA-256 동일)이면 200과 기존 기록.

        동시에 받는 업로드 수를 넘으면 본문을 받지 않고 503.
        """
        if not upload_slots.acquire(blocking=False):
            raise HTTPException(
                503, "업로드가 몰려 있다. 잠시 뒤에 다시 올려라", headers={"Retry-After": str(RETRY_AFTER_SECONDS)}
            )
        try:
            upload = await receive_upload(request, settings.max_upload_bytes, run_in_upload_thread)
        except BaseException:
            upload_slots.release()
            raise
        log, created = await run_in_upload_thread(register_and_clean_up, upload)
        response.status_code = 201 if created else 200
        return log

    @app.get("/api/logs")
    def list_logs(
        vehicle_uuid: str | None = None,
        pilot: str | None = None,
        project: str | None = None,
        uploaded_from: datetime | None = Query(None, description="업로드 시각이 이 시각 이후 (포함)"),
        uploaded_to: datetime | None = Query(None, description="업로드 시각이 이 시각 이전 (제외)"),
        page: int = Query(1, ge=1, le=1_000_000),
        page_size: int = Query(20, ge=1, le=100),
    ) -> dict:
        """최근에 올린 것부터. 조건은 모두 일치(AND)."""
        conditions = []
        if vehicle_uuid is not None:
            conditions.append(FlightLog.vehicle_uuid == vehicle_uuid)
        if pilot is not None:
            conditions.append(FlightLog.pilot == pilot)
        if project is not None:
            conditions.append(FlightLog.project == project)
        if uploaded_from is not None:
            conditions.append(FlightLog.uploaded_at >= _naive_utc(uploaded_from))
        if uploaded_to is not None:
            conditions.append(FlightLog.uploaded_at < _naive_utc(uploaded_to))

        with open_session() as session:
            total = session.scalar(select(func.count()).select_from(FlightLog).where(*conditions))
            logs = session.scalars(
                select(FlightLog)
                .where(*conditions)
                .order_by(FlightLog.uploaded_at.desc(), FlightLog.id.desc())
                .limit(page_size)
                .offset((page - 1) * page_size)
            ).all()
        return {
            "items": [to_json(log, with_messages=False) for log in logs],
            "total": total,
            "page": page,
            "page_size": page_size,
        }

    log_id_param = Path(pattern="^[0-9a-f]{32}$")

    @app.get("/api/logs/{log_id}")
    def get_log(log_id: str = log_id_param) -> dict:
        return to_json(get_or_404(log_id))

    @app.get("/api/logs/{log_id}/file")
    def download_log(log_id: str = log_id_param) -> StreamingResponse:
        log = get_or_404(log_id)
        try:
            stream = storage.open(log.storage_key)
        except FileNotFoundError:
            raise HTTPException(404, "원본 파일이 저장소에 없다") from None

        def chunks():
            try:
                while chunk := stream.read(DOWNLOAD_CHUNK_BYTES):
                    yield chunk
            finally:
                stream.close()

        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={
                "Content-Length": str(log.size_bytes),
                "Content-Disposition": f'attachment; filename="{log.id}.ulg"',
            },
        )

    return app
