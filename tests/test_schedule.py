from __future__ import annotations

import plistlib
import stat
from pathlib import Path

import pytest

from careerhub.cli import main
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.schedule import (
    LABEL,
    install_plist,
    launchctl_commands,
    parse_clock,
    render_plist,
)


def test_the_plist_runs_hub_nightly_at_the_chosen_time(tmp_path: Path) -> None:
    data = plistlib.loads(render_plist("03:30", python="/venv/bin/python", logs=tmp_path))
    assert data["Label"] == LABEL
    assert data["ProgramArguments"] == ["/venv/bin/python", "-m", "careerhub.cli", "nightly"]
    assert data["StartCalendarInterval"] == {"Hour": 3, "Minute": 30}
    assert data["RunAtLoad"] is False
    assert data["StandardOutPath"] == str(tmp_path / "nightly.out.log")


def test_paths_with_special_characters_stay_valid_xml(tmp_path: Path) -> None:
    weird = tmp_path / "a <b> & c"
    data = plistlib.loads(render_plist("02:00", python="/p&q/python", logs=weird))
    assert data["ProgramArguments"][0] == "/p&q/python" and "a <b> & c" in data["StandardErrorPath"]


@pytest.mark.parametrize("bad", ["2:00", "24:00", "02:60", "noon", "", "02:00 "])
def test_bad_times_are_rejected(bad: str) -> None:
    with pytest.raises(ValueError):
        parse_clock(bad)


def test_install_writes_the_file_but_does_not_load_it(tmp_path: Path) -> None:
    path = install_plist("02:00", folder=tmp_path / "LaunchAgents")
    assert path.name == f"{LABEL}.plist" and plistlib.loads(path.read_bytes())["Label"] == LABEL
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    path2 = install_plist("04:15", folder=tmp_path / "LaunchAgents")
    assert path2 == path
    assert plistlib.loads(path.read_bytes())["StartCalendarInterval"]["Hour"] == 4


def test_the_commands_are_text_for_the_user_to_run(tmp_path: Path) -> None:
    start, stop = launchctl_commands(tmp_path / "x.plist")
    assert start.startswith("launchctl bootstrap gui/") and "x.plist" in start
    assert stop.endswith(LABEL) and "bootout" in stop


def test_hub_schedule_install_uses_the_setting_and_prints_instructions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "settings.json").write_text('{"nightly_run_time": "05:45"}')
    assert main(["schedule", "install"], InMemoryKeyStore()) == 0
    out = capsys.readouterr().out
    plist = tmp_path / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    assert "not running yet" in out and "launchctl bootstrap" in out and str(plist) in out
    assert plistlib.loads(plist.read_bytes())["StartCalendarInterval"] == {"Hour": 5, "Minute": 45}


def test_the_nightly_job_can_require_power_and_the_refresh_job_cannot(tmp_path: Path) -> None:
    """Merge of CH-163 and CH-165: --if-plugged-in goes only on the nightly job's arguments."""
    nightly = plistlib.loads(
        render_plist("03:30", python="/p", logs=tmp_path, command="nightly", require_power=True)
    )
    assert nightly["ProgramArguments"][-2:] == ["nightly", "--if-plugged-in"]
    refresh = plistlib.loads(render_plist("12:30", python="/p", logs=tmp_path, command="refresh"))
    assert refresh["ProgramArguments"][-1] == "refresh"
    with pytest.raises(ValueError):
        render_plist("12:30", python="/p", logs=tmp_path, command="refresh", require_power=True)


def test_schedule_install_writes_the_morning_notification_unless_turned_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bug CH-233: `hub attention --notify` worked, but nothing ever ran it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    settings = tmp_path / "data" / "settings.json"
    settings.write_text('{"morning_notification_time": "07:45"}')
    assert main(["schedule", "install"], InMemoryKeyStore()) == 0
    path = tmp_path / "Library" / "LaunchAgents" / "com.careerhub.notify.plist"
    job = plistlib.loads(path.read_bytes())
    assert job["ProgramArguments"][1:] == ["-m", "careerhub.cli", "attention", "--notify", "--wait"]
    assert job["StartCalendarInterval"] == {"Hour": 7, "Minute": 45}
    assert "com.careerhub.notify" in capsys.readouterr().out
    other = path.with_name("com.example.other.plist")
    other.write_text("not ours")
    settings.write_text('{"morning_notification_on": false}')
    assert main(["schedule", "install"], InMemoryKeyStore()) == 0
    out = capsys.readouterr().out
    assert not path.exists() and other.exists()  # only our own file, and only the one turned off
    assert "Removed the com.careerhub.notify job" in out
    assert "launchctl bootout" in out.split("Removed the com.careerhub.notify")[1]
    assert (path.parent / "com.careerhub.nightly.plist").exists()


def test_installing_again_says_how_to_reload_the_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """macOS keeps a loaded job's old time until it is unloaded (CH-275)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    assert main(["schedule", "install"], InMemoryKeyStore()) == 0
    first = capsys.readouterr().out
    assert "not running yet" in first and "Updated" not in first
    (tmp_path / "data" / "settings.json").write_text(
        '{"nightly_run_time": "01:00"}', encoding="utf-8"
    )
    assert main(["schedule", "install"], InMemoryKeyStore()) == 0
    again = capsys.readouterr().out
    assert "not running yet" not in again
    assert 0 < again.index("launchctl bootout") < again.index("launchctl bootstrap")
