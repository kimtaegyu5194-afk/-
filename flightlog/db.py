"""비행기록 메타데이터 테이블. SQLite와 PostgreSQL 양쪽에서 도는 타입만 쓴다."""

from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class FlightLog(Base):
    __tablename__ = "flight_logs"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True)
    storage_key: Mapped[str] = mapped_column(Text)
    original_filename: Mapped[str | None] = mapped_column(Text)
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    # 시각은 UTC를 시간대 정보 없이 넣는다 (SQLite는 시간대를 보관하지 못한다).
    uploaded_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # 그룹웨어가 알려 준 올린 사람(이메일, 없으면 이름). 로그인 확인 없이 받은 기록은 NULL.
    uploaded_by: Mapped[str | None] = mapped_column(Text)
    vehicle_uuid: Mapped[str | None] = mapped_column(Text)
    pilot: Mapped[str | None] = mapped_column(Text)
    project: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    truncated: Mapped[bool] = mapped_column(Boolean)
    # 요약 추출이 어떻게 끝났는지: ok, timeout, failed (`summary.Extraction`).
    summary_status: Mapped[str] = mapped_column(String(8))
    summary: Mapped[dict] = mapped_column(JSON)
