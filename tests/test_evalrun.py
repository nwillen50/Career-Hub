"""`hub eval`: every eval in one command, compared with the last run (CH-232)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, func, select

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, RunLog
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.evalrun import compare, load_last_results, results_path, run_evals

SETTINGS = {
    "providers": [
        {
            "name": "m", "kind": "openai", "model": "m", "trains_on_data": False,
            "input_per_mtok": 1.0, "output_per_mtok": 1.0,
        }
    ],
    "model_routes": {task: ["m"] for task in ("extract", "score", "profile_extract")},
}  # fmt: skip
LABELS = """cases:
  - {id: good, company: Acme, title: Engineer, text: Build robots., label: great, reason: fits}
  - {id: bad, company: Globex, title: Seller, text: Sell robots., label: no, reason: sales}
"""


RUBRIC = "version: 1\ncriteria:\n  - {name: field, weight: 1, description: d}\n"


class Models:
    """Answers like a model: scores `good` for the engineer posting and `bad` for the other."""

    def __init__(self) -> None:
        self.good, self.bad, self.requests, self.broken = 9, 2, 0, ""

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._reply))

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        prompt = json.loads(request.content)["messages"][-1]["content"]
        if self.broken and self.broken in prompt:
            return httpx.Response(401)
        if "extract structured facts" in prompt:
            answer: dict[str, Any] = {"level": "new_grad", "locations": ["Boston, MA"]}
        elif "Document type:" in prompt:
            answer = {"skills": ["Python"]}
        else:
            score = self.bad if "Seller" in prompt else self.good
            answer = {"criteria": [{"name": "field", "score": score}], "explanation": "ok"}
        usage = {"prompt_tokens": 100_000, "completion_tokens": 0}
        body = {"choices": [{"message": {"content": json.dumps(answer)}}], "usage": usage}
        return httpx.Response(200, json=body)


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    for name, text in {
        "settings.json": json.dumps(SETTINGS),
        "profile/profile.md": "---\nname: Jane Sample\nskills: [Python]\n---\n",
        "profile/rubric.yaml": RUBRIC,
        "evals/ranking.yaml": LABELS,
    }.items():
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text(text)
    return tmp_path


@pytest.fixture
def engine(tmp_path: Path) -> Engine:
    engine = open_engine(tmp_path / "t.db", new_database_key(), one_connection_per_use=True)
    migrate(engine)
    return engine


def run(engine: Engine, models: Models, answer: str = "y") -> int:
    store = InMemoryKeyStore()
    store.set("api-key-m", "k")
    return run_evals(engine, store, lambda _: answer, models.client(), lambda: False)


def test_every_eval_runs_and_the_numbers_are_kept(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(engine, Models()) == 1  # the pairs: the fake gives both sides the same score
    out = capsys.readouterr().out
    assert "This makes about 17 model calls" in out
    for title in ("Extraction eval: 3 cases", "Ranking eval: 2 postings, PASS", "Pair eval: 2"):
        assert title in out
    assert "Profile eval: 2 documents" in out and "made-up sample" in out
    assert "no earlier run to compare with" in out
    assert "Cost: $0.00" not in out and "Cost: $" in out
    saved = json.loads(results_path().read_text())
    assert set(saved["evals"]) == {"extraction", "ranking", "pairs", "profile"}
    assert saved["cost_usd"] > 0
    assert "robots" not in results_path().read_text()  # numbers only, no posting text


def test_the_next_run_says_what_changed(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    models = Models()
    run(engine, models)
    asked = models.requests
    capsys.readouterr()
    run(engine, models)
    assert "same as the last run" in capsys.readouterr().out
    assert models.requests == asked  # every answer was saved, so the rerun was free
    (folder / "profile" / "rubric.yaml").write_text(
        "version: 2\ncriteria:\n  - {name: field, weight: 1, description: changed}\n"
    )
    models.good = 7
    run(engine, models)
    assert "mean score great: 90.0 last time, 70.0 now" in capsys.readouterr().out


def test_nothing_runs_without_a_yes(folder: Path, engine: Engine) -> None:
    models = Models()
    assert run(engine, models, answer="") == 0
    assert models.requests == 0 and not results_path().exists()


def test_one_failing_eval_does_not_stop_the_others(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    run(engine, Models())
    before = load_last_results()
    capsys.readouterr()
    models = Models()
    models.broken = "Document type:"
    with session_factory(engine)() as session:  # forget saved answers, so the model is asked
        from careerhub.core.models import LLMCacheEntry

        session.query(LLMCacheEntry).delete()
        session.commit()
    assert run(engine, models) == 1
    out = capsys.readouterr().out
    assert "profile stopped: HTTP 401 (key rejected)" in out and "Ranking eval" in out
    assert load_last_results()["profile"] == before["profile"]  # kept for the next comparison
    with session_factory(engine)() as session:
        last = session.scalars(select(RunLog).order_by(RunLog.id.desc())).first()
        assert last is not None and (last.step, last.status) == ("eval", "failed")


def test_a_great_posting_filtered_out_fails(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "profile" / "preferences.yaml").write_text(
        "hard_constraints:\n  excluded_title_words: [engineer]\n"
    )
    assert run(engine, Models()) == 1
    assert "Ranking eval: 2 postings, FAIL" in capsys.readouterr().out


def test_what_cannot_run_says_why(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "evals" / "ranking.yaml").unlink()
    (folder / "evals" / "extraction.yaml").write_text("cases: 3\n")
    (folder / "profile" / "rubric.yaml").unlink()
    run(engine, Models(), answer="n")
    out = capsys.readouterr().out
    assert "Skipped extraction: extraction.yaml is not a valid eval file" in out
    assert "Skipped ranking: label some postings first" in out
    assert "Skipped pairs: profile.md or rubric.yaml is missing" in out
    (folder / "settings.json").write_text("{}")
    assert run(engine, Models()) == 1
    assert "Skipped profile: no usable model" in capsys.readouterr().out


def test_an_eval_never_touches_the_users_jobs(folder: Path, engine: Engine) -> None:
    run(engine, Models())
    with session_factory(engine)() as session:
        assert session.scalar(select(func.count()).select_from(Job)) == 0
        assert session.scalar(select(func.count()).select_from(Assessment)) == 0


@pytest.mark.parametrize("text", ["", "[]", '{"evals": 3}', '{"evals": {"x": {"y": "z"}}}'])
def test_a_damaged_results_file_only_loses_the_comparison(folder: Path, text: str) -> None:
    results_path().write_text(text)
    assert load_last_results() == {}


def test_compare_ignores_measures_that_were_not_there_before() -> None:
    assert compare({"level": 0.9, "deadline": 1.0}, {"level": 0.8}) == [
        "  level: 80% last time, 90% now"
    ]
