"""The weekly plan the user chose to keep (CH-241; PRD: week, planned actions, completion)."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from careerhub.core.models.base import Base, TimestampMixin, UTCDateTime

PLAN_KINDS = ("apply", "outreach")


class PlanBlock(TimestampMixin, Base):
    """One block of a kept plan. Only kept plans are saved; a suggestion alone is not."""

    __tablename__ = "plan_block"
    __table_args__ = (CheckConstraint("kind IN ('apply', 'outreach')", name="kind_valid"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    job_id: Mapped[int | None] = mapped_column(ForeignKey("job.id"))
    title: Mapped[str] = mapped_column(String(1200))
    starts_at: Mapped[datetime] = mapped_column(UTCDateTime())
    ends_at: Mapped[datetime] = mapped_column(UTCDateTime())
    due: Mapped[datetime | None] = mapped_column(UTCDateTime())
    #: When the user kept the plan.
    kept_at: Mapped[datetime] = mapped_column(UTCDateTime())
    #: When the kept plan's seven days end; after that the page suggests a new plan.
    plan_until: Mapped[datetime] = mapped_column(UTCDateTime())
    #: When the user marked it done.
    done_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    #: Set when the user asked for a new plan before finishing this block (kept, not deleted).
    replaced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
