"""The daily exploration pick (CH-242), and answers about inferred interests (CH-249)."""

from __future__ import annotations

from datetime import date

from sqlalchemy import Boolean, Date, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from careerhub.core.models.base import Base, TimestampMixin


class ExplorationPick(TimestampMixin, Base):
    """A job the nightly run picked for a day. A job is picked at most once, ever."""

    __tablename__ = "exploration_pick"
    __table_args__ = (UniqueConstraint("job_id", name="uq_exploration_pick_job"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("job.id"))
    #: The user's day it was picked for.
    picked_on: Mapped[date] = mapped_column(Date)
    #: Why it is outside the usual, in plain words.
    reason: Mapped[str] = mapped_column(String(300))


class InterestAnswer(TimestampMixin, Base):
    """The user's answer to "your reactions suggest you like ...". Asked once per topic."""

    __tablename__ = "interest_answer"
    __table_args__ = (UniqueConstraint("topic", name="uq_interest_answer_topic"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    topic: Mapped[str] = mapped_column(String(120))
    confirmed: Mapped[bool] = mapped_column(Boolean)
