"""`hub eval`: every eval in one command, compared with the last run (CH-232)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, func, select

from careerhub import evalrun
from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, RunLog
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.evalrun import SavedPart, compare, load_last_results, results_path, run_evals

SETTINGS: dict[str, Any] = {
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
        self.blank = ""  # a posting whose scoring answer is empty
        self.prompts: list[str] = []

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self._reply))

    def _reply(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        prompt = json.loads(request.content)["messages"][-1]["content"]
        self.prompts.append(prompt)
        if self.broken and self.broken in prompt:
            return httpx.Response(401)
        if "extract structured facts" in prompt:
            answer: dict[str, Any] = {"level": "new_grad", "locations": ["Boston, MA"]}
        elif "Document type:" in prompt:
            answer = {"skills": ["Python"]}
        else:
            score = self.bad if "Seller" in prompt else self.good
            answer = {"criteria": [{"name": "field", "score": score}], "explanation": "ok"}
            if self.blank and self.blank in prompt:
                return httpx.Response(200, json={"choices": [{"message": {"content": " "}}]})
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


def test_compare_says_what_changed_vanished_or_cannot_be_compared() -> None:
    last = SavedPart("a", {"level": 0.8, "mean score great": 90.0})
    assert compare(SavedPart("a", {"level": 0.9, "deadline": 1.0}), last) == [
        "  level: 80% last time, 90% now",
        "  mean score great: 90.0 last time, could not be measured now",
    ]
    assert "the eval file changed" in compare(SavedPart("b", {"level": 0.9}), last)[0]


def test_the_users_name_never_reaches_the_model(folder: Path, engine: Engine) -> None:
    expected = "{gpa: null, skills: [], schools: [], organizations: [], course_codes: []}"
    case = "{id: mine, kind: resume, text: Jane Sample built robots., expected: " + expected + "}"
    (folder / "evals" / "profile.yaml").write_text(f"cases:\n  - {case}\n")
    models = Models()
    run(engine, models)
    assert any("built robots" in prompt for prompt in models.prompts)
    assert not any("Jane" in prompt or "Sample" in prompt for prompt in models.prompts)


def test_own_documents_are_not_sent_without_a_profile_to_take_the_name_from(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "evals" / "profile.yaml").write_text("cases: []\n")
    (folder / "profile" / "profile.md").unlink()
    run(engine, Models(), answer="n")
    assert "Skipped profile: profile.md is missing" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["extraction", "ranking", "pairs", "profile"])
@pytest.mark.parametrize("raw", ["# caf\u00e9".encode("cp1252"), b"cases: [", b"cases: 2026-02-30"])
def test_a_broken_eval_file_only_skips_that_eval(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str], name: str, raw: bytes
) -> None:
    (folder / "evals" / f"{name}.yaml").write_bytes(raw)
    run(engine, Models(), answer="n")
    out = capsys.readouterr().out
    assert f"Skipped {name}:" in out and "This makes about" in out


def test_an_id_used_twice_is_refused(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "evals" / "ranking.yaml").write_text(LABELS.replace("id: bad", "id: good"))
    run(engine, Models(), answer="n")
    assert "uses an id more than once: good" in capsys.readouterr().out


def test_a_blank_answer_costs_one_posting_not_the_eval(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    models = Models()
    models.blank = "Seller"
    assert run(engine, models) == 1
    out = capsys.readouterr().out
    assert "could not be scored: ['bad']" in out and "ranking stopped" not in out
    assert load_last_results()["ranking"].numbers["not scored"] == 1


def test_ctrl_c_keeps_what_finished_and_closes_the_run(
    folder: Path, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupt(*_: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(evalrun, "run_ranking_eval", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run(engine, Models())
    assert set(load_last_results()) == {"extraction"}
    with session_factory(engine)() as session:
        assert session.scalars(select(RunLog)).one().status == "failed"


def test_no_terminal_means_no(folder: Path, engine: Engine) -> None:
    def closed(_: str) -> str:
        raise EOFError

    store = InMemoryKeyStore()
    store.set("api-key-m", "k")
    models = Models()
    assert run_evals(engine, store, closed, models.client(), lambda: False) == 0
    assert models.requests == 0


def test_only_the_repository_samples_are_called_made_up(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    (folder / "evals" / "pairs.yaml").write_text(
        (evalrun.REPO_EVALS / "ranking/pairs.yaml").read_text()
    )
    run(engine, Models())
    pairs = capsys.readouterr().out.split("Pair eval")[1].split("Profile eval")[0]
    assert "made-up" not in pairs


def test_a_missing_price_is_mentioned(
    folder: Path, engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    provider = {k: v for k, v in SETTINGS["providers"][0].items() if "mtok" not in k}
    (folder / "settings.json").write_text(json.dumps({**SETTINGS, "providers": [provider]}))
    run(engine, Models(), answer="n")
    assert "Note: 'm' has no prices" in capsys.readouterr().out
