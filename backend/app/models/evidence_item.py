import uuid
from datetime import datetime, timezone
from sqlalchemy import DateTime, String, ForeignKey, func, Text, Float, Boolean, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates
from app.core.clock import now_utc
from app.core.database import Base


class EvidenceItem(Base):
    __tablename__ = "evidence_items"
    __table_args__ = (UniqueConstraint("workspace_id", "stable_id", name="uq_evidence_stable_id"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("workspaces.id"), nullable=False)
    source_config_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("source_configs.id"), nullable=False)
    stable_id: Mapped[str] = mapped_column(String(255), nullable=False)  # "telegram:{chan}:{msg_id}"
    source_type: Mapped[str] = mapped_column(String(50), nullable=False)
    type: Mapped[str] = mapped_column(String(20), nullable=False)  # text|image|video_transcript|url|document
    content: Mapped[str] = mapped_column(Text, nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    original_language: Mapped[str | None] = mapped_column(String(10), nullable=True)
    is_on_topic: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # null = not yet checked
    relevance_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # True when an extraction failed (e.g. a truncated vision reply) and the item
    # should be re-ingested — distinct from a genuine is_on_topic=False rejection.
    needs_reprocessing: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    source_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    message_timestamp: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now_utc, server_default=func.now())

    source: Mapped["SourceConfig"] = relationship("SourceConfig", back_populates="evidence_items")
    trade_ideas: Mapped[list["TradeIdea"]] = relationship("TradeIdea", back_populates="evidence_item")

    @validates("content", "source_metadata")
    def _without_nul(self, key: str, value):
        # Postgres text and JSONB cannot hold NUL: one byte of it failed the whole
        # insert, and the fetch position moved past the message regardless (#94).
        return _strip_nul(value)


def _strip_nul(value):
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_nul(v) for v in value]
    return value
