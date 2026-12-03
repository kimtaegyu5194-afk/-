"""비행기록 서비스의 HTTP API (1단계: 업로드, 목록, 상세, 원본 내려받기).

설정은 환경 변수로 준다 (`config.py` 참고). 저장소 루트에서 실행한다:

    uvicorn flightlog.app:create_app --factory

로그인·권한 확인은 여기에 없다 (2단계 범위).
"""

import re
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Path, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from .config import Settings
from .db import Base, FlightLog
from .storage import build_storage
from .summary import NotULogError, summarize
from .upload import ReceivedUpload, receive_upload

DOWNLOAD_CHUNK_BYTES = 1024 * 1024
UNKNOWN_VEHICLE = "unknown"

# 경로에 그대로 써도 되는 기체 UUID. 로그 안의 값이라 믿을 수 없으므로 이 꼴이 아니면 쓰지 않는다.
_SAFE_VEHICLE_UUID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def storage_key(log_id: str, vehicle_uuid: str | None, uploaded_at: datetime) -> str:
    """`ulog/{YYYY}/{MM}/{vehicle_uuid}/{log_id}.ulg`. 연·월은 업로드 시각(UTC) 기준.

    기체 UUID가 없거나 경로에 쓰기에 안전하지 않으면 그 자리에 `unknown` 을 쓴다.
    업로드 파일명은 쓰지 않는다.
    """
    vehicle = vehicle_uuid if vehicle_uuid and _SAFE_VEHICLE_UUID.fullmatch(vehicle_uuid) else UNKNOWN_VEHICLE
    return f"ulog/{uploaded_at:%Y}/{uploaded_at:%m}/{vehicle}/{log_id}.ulg"


def find_by_sha256(session: Session, sha256: str) -> FlightLog | None:
    return session.scalar(select(FlightLog).where(FlightLog.sha256 == sha256))


def to_json(log: FlightLog) -> dict:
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
        "summary": log.summary,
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
    app = FastAPI(title="flightlog")

    def register(upload: ReceivedUpload) -> tuple[dict, bool]:
        """받은 파일을 등록한다. `(비행기록, 새로 저장했는지)` 를 돌려준다."""
        if upload.size == 0:
            raise HTTPException(400, "빈 파일이다")
        with open_session() as session:
            existing = find_by_sha256(session, upload.sha256)
        if existing is not None:
            return to_json(existing), False

        try:
            summary, truncated = summarize(upload.path)
        except NotULogError as error:
            raise HTTPException(400, f"ULog 파일이 아니다: {error}") from error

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
            summary=summary,
            **upload.fields,
        )
        storage.save(log.storage_key, upload.path)
        try:
            with open_session() as session:
                session.add(log)
                session.commit()
        except BaseException as error:
            storage.delete(log.storage_key)
            if isinstance(error, IntegrityError):
                # 같은 파일이 동시에 올라와 다른 요청이 먼저 등록했다.
                with open_session() as session:
                    existing = find_by_sha256(session, upload.sha256)
                if existing is not None:
                    return to_json(existing), False
            raise
        return to_json(log), True

    def get_or_404(log_id: str) -> FlightLog:
        with open_session() as session:
            log = session.get(FlightLog, log_id)
        if log is None:
            raise HTTPException(404, "그런 비행기록이 없다")
        return log

    @app.post("/api/logs")
    async def upload_log(request: Request, response: Response) -> dict:
        """multipart 업로드. 새로 저장하면 201, 이미 있는 파일(SHA-256 동일)이면 200과 기존 기록."""
        upload = await receive_upload(request, settings.max_upload_bytes)
        try:
            log, created = await run_in_threadpool(register, upload)
        finally:
            upload.path.unlink(missing_ok=True)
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
            "items": [to_json(log) for log in logs],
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
        stream = storage.open(log.storage_key)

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
