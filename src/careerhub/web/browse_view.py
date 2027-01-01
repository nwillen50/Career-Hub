"""What the Browse tab shows (CH-187, part 1): every open job, searchable, sortable, and paged.

A job that isn't scored yet is listed too, after the scored ones, and says so (CH-236).

Reads only. The cards are the same ones Today shows, so a reaction here counts the same. Search is
a plain `LIKE` over the title, company, location, and the job summary: no model is called. The
page, sort, search text, and grouping live in the URL, so a view can be bookmarked.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, String, case, func, or_, select
from sqlalchemy import cast as cast_type
from sqlalchemy.orm import Session, aliased

from careerhub.core.models import Application, Assessment, Company, Feedback, Job, Source, utcnow
from careerhub.core.search import contains
from careerhub.core.settings import load_settings
from careerhub.modules.jobs.reactions import handled_job_ids
from careerhub.modules.jobs.same_job import with_other_postings
from careerhub.modules.jobs.store import only_visible_copies
from careerhub.web.shortlist import build_entries
from careerhub.web.today import JobCard, job_cards

PAGE_SIZE = 25
MAX_SEARCH = 100
SORTS = {"score": "Best score", "newest": "Newest", "deadline": "Deadline", "company": "Company"}
DEFAULT_SORT = "score"


MODES = {"remote": "Remote", "hybrid": "Hybrid", "onsite": "On-site", "unknown": "Not stated"}
AGES = {"1": "Today", "7": "Past week", "30": "Past month"}
REACTED = {
    "hide": "Hide jobs I reacted to or track",
    "only": "Only jobs I reacted to or track",
}


def whole_number(value: str | None, below: int) -> int | None:
    """Read a number from 0 up to `below` from the URL; anything else is None.

    The length is checked first: Python refuses to read a number of thousands of digits (CH-365).
    """
    if not value or len(value) > 19 or not (value.isascii() and value.isdigit()):
        return None
    return number if (number := int(value)) < below else None


def _score(value: str | None) -> int | None:
    """Read a score bound (0 to 100) from the URL; anything else means no bound."""
    return whole_number(value, 101)


#: A page link is good for one sitting. In a bookmark or a tab from yesterday, "hide" hides all.
AS_OF_HOURS = 12


def _moment(value: str | None) -> int | None:
    """Read a time in microseconds from the URL; anything unexpected means none."""
    return whole_number(value, 10**16)


@dataclass(frozen=True)
class BrowseQuery:
    """The checked request: search text, filters, sort, page (1-based), and grouping."""

    text: str = ""
    sort: str = DEFAULT_SORT
    page: int = 1
    group: bool = False
    min_score: int | None = None
    max_score: int | None = None
    company: str = ""
    place: str = ""
    mode: str = ""
    age: str = ""
    source: int | None = None
    reacted: str = ""
    #: True to list the jobs the hard filters removed, each with its reason.
    filtered: bool = False
    #: When page 1 was built (microseconds), for the page links of "hide": a job reacted to since
    #: then still takes its place, or the next page would start too far down and skip jobs.
    as_of: int | None = None

    @classmethod
    def clean(cls, raw: Mapping[str, str | None]) -> BrowseQuery:
        """Build a query from raw URL values; anything unexpected becomes the default."""

        def text(key: str) -> str:
            return " ".join((raw.get(key) or "").split())[:MAX_SEARCH]

        return cls(
            text("q"),
            raw.get("sort") if raw.get("sort") in SORTS else DEFAULT_SORT,  # type: ignore[arg-type]
            whole_number(raw.get("page"), 10_000) or 1,
            raw.get("group") == "place",
            _score(raw.get("min_score")),
            _score(raw.get("max_score")),
            text("company"),
            text("place"),
            raw.get("mode") if raw.get("mode") in MODES else "",  # type: ignore[arg-type]
            raw.get("age") if raw.get("age") in AGES else "",  # type: ignore[arg-type]
            whole_number(raw.get("source"), 2**62),
            raw.get("reacted") if raw.get("reacted") in REACTED else "",  # type: ignore[arg-type]
            raw.get("filtered") == "1",
            _moment(raw.get("as_of")),
        )

    def params(self, **change: str | int | bool | None) -> str:
        """Return this query as a URL query string, with `change` applied (defaults left out)."""
        values: dict[str, Any] = {
            "q": self.text,
            "sort": "" if self.sort == DEFAULT_SORT else self.sort,
            "page": "" if self.page == 1 else self.page,
            "group": "place" if self.group else "",
            "min_score": self.min_score,
            "max_score": self.max_score,
            "company": self.company,
            "place": self.place,
            "mode": self.mode,
            "age": self.age,
            "source": self.source,
            "reacted": self.reacted,
            "filtered": "1" if self.filtered else "",
            "as_of": self.as_of,
            **change,
        }
        if values["page"] == 1:
            values["page"] = ""
        return urlencode({k: v for k, v in values.items() if v not in ("", False, None)})

    @property
    def has_filters(self) -> bool:
        """True when any filter (not the search, sort, or paging) is set."""
        return any(
            (self.min_score is not None, self.max_score is not None, self.company, self.place,
             self.mode, self.age, self.source, self.reacted, self.filtered)
        )  # fmt: skip


@dataclass(frozen=True)
class FilteredRow:
    """A job the hard filters removed, with the reasons."""

    job_id: int
    title: str
    company: str
    location: str
    reasons: list[str]


@dataclass(frozen=True)
class BrowseView:
    """One page of results."""

    query: BrowseQuery
    cards: list[JobCard] = field(default_factory=list)
    total: int = 0
    pages: int = 1
    #: The rank number of the first card on this page.
    first_rank: int = 1
    filtered_rows: list[FilteredRow] = field(default_factory=list)
    sources: list[tuple[int, str]] = field(default_factory=list)

    @property
    def has_previous(self) -> bool:
        """True when there is an earlier page."""
        return self.query.page > 1

    @property
    def has_next(self) -> bool:
        """True when there is a later page."""
        return self.query.page < self.pages


def _posted(now: datetime) -> Any:
    """Return SQL for the day a job was posted: the source's date, else the user's day we saw it.

    Times are stored in UTC, so the user's offset (as of `now`) is added before taking the day.
    """
    offset = now.astimezone(ZoneInfo(load_settings().timezone)).utcoffset() or timedelta()
    minutes = f"{int(offset.total_seconds() // 60):+d} minutes"
    return func.coalesce(cast_type(Job.posted_on, String), func.date(Job.first_seen_at, minutes))


# A card shows the score rounded, and Python rounds 79.5 and 80.5 both to the even 80. SQLite rounds
# 80.5 to 81, so the filters look for the scores that are shown as at least, or at most, `shown`.
def _at_least(shown: int) -> ColumnElement[bool]:
    edge, score = shown - 0.5, Assessment.fit_score
    return score >= edge if shown % 2 == 0 else score > edge


def _at_most(shown: int) -> ColumnElement[bool]:
    edge, score = shown + 0.5, Assessment.fit_score
    return score <= edge if shown % 2 == 0 else score < edge


def _filtered(
    q: BrowseQuery, now: datetime, handled: Collection[int] = ()
) -> Select[tuple[Any, ...]]:
    """Return the query for open, original jobs matching the search text and the filters."""
    summary = func.json_extract(Job.structured_fields, "$.fields.summary")
    mode = func.json_extract(Job.structured_fields, "$.fields.remote")
    query = (
        select(Job, Assessment)
        .join(Assessment, Assessment.job_id == Job.id, isouter=not q.filtered)
        .join(Company, Company.id == Job.company_id)
        .where(Job.status != "closed")
    )
    if q.filtered:  # the jobs the hard filters removed
        query = query.where(Assessment.filter_passed.is_(False))
    else:
        # Every other open job, also one not read or scored yet: no model ran, or a limit was hit.
        query = query.where(or_(Assessment.id.is_(None), Assessment.filter_passed.is_(True)))
    query = only_visible_copies(query)
    for word in q.text.split():  # every word must appear somewhere
        query = query.where(
            or_(
                contains(Job.title, word),
                contains(Company.name, word),
                contains(Job.location, word),
                contains(summary, word),
            )
        )
    if q.min_score is not None:
        query = query.where(_at_least(q.min_score))
    if q.max_score is not None:
        query = query.where(_at_most(q.max_score))
    if q.company:
        query = query.where(contains(Company.name, q.company))
    if q.place:
        query = query.where(contains(Job.location, q.place))
    if q.mode == "unknown":
        query = query.where(or_(mode.is_(None), mode == "unknown"))
    elif q.mode:
        query = query.where(mode == q.mode)
    if q.age:
        days = 0 if q.age == "1" else int(q.age)
        today = now.astimezone(ZoneInfo(load_settings().timezone)).date()
        query = query.where(_posted(now) >= (today - timedelta(days=days)).isoformat())
    if q.source is not None:
        copy = aliased(Job)  # The Muse may have had it first; its own board lists it too
        also_there = select(copy.id).where(
            copy.duplicate_of_id == Job.id, copy.source_id == q.source, copy.status != "closed"
        )
        query = query.where(or_(Job.source_id == q.source, also_there.exists()))
    if q.reacted:
        query = query.where(Job.id.not_in(handled) if q.reacted == "hide" else Job.id.in_(handled))
    return cast("Select[tuple[Any, ...]]", query)


def _handled_since(session: Session, moment: datetime) -> set[int]:
    """Return the jobs first reacted to or tracked at `moment` or later."""
    recent: set[int] = set()
    before: set[int] = set()
    for model in (Feedback, Application):
        for job_id, first in session.execute(
            select(model.job_id, func.min(model.created_at)).group_by(model.job_id)
        ):
            (before if first < moment else recent).add(job_id)
    return with_other_postings(session, recent - before)


def gather_browse(session: Session, query: BrowseQuery, now: datetime | None = None) -> BrowseView:
    """Return the cards for one page of `query`, best first unless another sort is chosen."""
    now = now or utcnow()
    # As on Today: also the other postings of a job the user has dealt with.
    handled = handled_job_ids(session) if query.reacted else set()
    if query.reacted == "hide":
        this_moment = int(now.timestamp() * 1_000_000)
        recent = query.as_of and this_moment - query.as_of < AS_OF_HOURS * 3_600_000_000
        query = replace(query, as_of=query.as_of if recent else this_moment)
        handled = handled - _handled_since(
            session, datetime.fromtimestamp((query.as_of or 0) / 1_000_000, UTC)
        )
    base = _filtered(query, now, handled)
    total = session.scalar(select(func.count()).select_from(base.subquery())) or 0
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(query.page, pages)
    deadline = func.json_extract(Job.structured_fields, "$.fields.deadline")
    posted = _posted(now)
    today = now.astimezone(ZoneInfo(load_settings().timezone)).date().isoformat()
    # Deadlines still ahead, soonest first; then jobs without one; then those whose has passed.
    over = case((deadline.is_(None), 1), (deadline < today, 2), else_=0)
    order: tuple[Any, ...] = {
        "score": (Assessment.fit_score.desc().nulls_last(), posted.desc(), Job.id),
        "newest": (posted.desc(), Job.first_seen_at.desc(), Job.id),
        "deadline": (over, deadline, Assessment.fit_score.desc(), Job.id),
        "company": (func.fold(Company.name), Assessment.fit_score.desc(), Job.id),
    }[query.sort]
    page_query = base.order_by(*order).limit(PAGE_SIZE).offset((page - 1) * PAGE_SIZE)
    rows = [(row[0], row[1]) for row in session.execute(page_query)]
    sources = [(row[0], row[1]) for row in session.execute(select(Source.id, Source.name))]
    shown = replace(query, page=page)
    first = (page - 1) * PAGE_SIZE + 1
    if query.filtered:  # no score, no buttons: these jobs were removed by your own rules
        removed = [
            FilteredRow(
                job.id, job.title, job.company.name, job.location or "",
                [str(r) for r in (assessment.filter_results or {}).get("reasons", [])],
            )
            for job, assessment in rows
            if assessment is not None
        ]  # fmt: skip
        return BrowseView(shown, [], total, pages, first, removed, sources)
    cards = job_cards(build_entries(session, rows, now))
    return BrowseView(shown, cards, total, pages, first, [], sources)
