"""Stop paying every night for a job no model can answer usefully about (CH-319).

A posting can be such that every model's answer is unusable. Nothing is saved then, so each night
would ask, and pay, again. After `MAX_TRIES` nights the same question waits `WAIT` between tries.
It is never given up for good: a model that had a bad week may do better later. A changed posting,
profile, rubric or list of models is a new question and is asked at once.

Only unusable answers from every model on the route count. A model that is down, out of quota or
over budget says nothing about the job, so it is simply tried again the next night.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from careerhub.core.files import write_private
from careerhub.core.models import Job, utcnow
from careerhub.core.paths import data_dir
from careerhub.llm.providers import UnusableReply
from careerhub.llm.validated import ValidationFailed

#: Nights that a question is asked before it has to wait.
MAX_TRIES = 3
#: How long it waits then. A little under a week, so the run seven nights later asks it.
WAIT = timedelta(days=6, hours=12)
#: Failures closer together than this are one try, so running by hand a few times costs nothing.
SAME_NIGHT = timedelta(hours=12)
#: Where the tries are kept in `Job.structured_fields`. Reading the posting anew clears them.
_KEY = "tries"


#: Where the tries to read a document are kept, in the data folder. It holds hashes only.
DOCUMENT_TRIES = "document-tries.json"


class Postponed(Exception):
    """The question failed too often lately. It is asked again within a week."""


@contextmanager
def limited_tries(session: Session, job: Job, step: str, *question: object) -> Iterator[None]:
    """Run a model call for `job`, counting the times its answer is unusable.

    `question` is everything the answer depends on. Raises `Postponed`, without running the call,
    while the same question has to wait.
    """

    def save(tries: dict[str, Any]) -> None:
        # as a new dict, or the change to the JSON would not be noticed
        kept = {k: v for k, v in (job.structured_fields or {}).items() if k != _KEY}
        job.structured_fields = {**kept, _KEY: tries} if tries else kept
        session.commit()

    with _limited((job.structured_fields or {}).get(_KEY, {}), save, step, question):
        yield


@contextmanager
def limited_document_tries(kind: str, *question: object) -> Iterator[None]:
    """Do the same for reading the resume or transcript, kept in a file in the data folder.

    One that no model could read was paid for every night (CH-353).
    """
    path = data_dir() / DOCUMENT_TRIES
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
        tries = found if isinstance(found, dict) else {}
    except (OSError, ValueError):
        tries = {}
    with _limited(tries, lambda new: write_private(path, json.dumps(new) + "\n"), kind, question):
        yield


@contextmanager
def _limited(
    all_tries: dict[str, Any], save: Callable[[dict[str, Any]], None], step: str, question: object
) -> Iterator[None]:
    """Count the unusable answers to `question` in `all_tries`, and `save` them."""
    digest = hashlib.sha256(json.dumps(question, default=str).encode()).hexdigest()
    before = all_tries.get(step, {})
    if before.get("question") != digest:
        before = {}
    now = utcnow()
    count = int(before.get("count", 0))
    since = now - datetime.fromisoformat(before["last"]) if before else WAIT
    if count >= MAX_TRIES and since < WAIT:
        raise Postponed(step)
    try:
        yield
    except (ValidationFailed, UnusableReply) as error:
        if error.all_answered and (not before or since >= SAME_NIGHT):
            tried = {"question": digest, "count": count + 1, "last": now.isoformat()}
            save({**all_tries, step: tried})
        raise
    if step in all_tries:
        save({k: v for k, v in all_tries.items() if k != step})
