from datetime import timedelta, timezone

import pytest

from agnes import cli
from agnes.cli import describe


def status(state, mode="auto", busy=False, quiet_for=None, wakes_in=None, error=None, other=True):
    other_model = {"name": "qwen3.8-27b", "running": True, "busy": busy, "quiet_for": quiet_for} if other else None
    return {"state": state, "mode": mode, "wakes_in": wakes_in, "error": error, "other_model": other_model}


@pytest.mark.parametrize(
    "given, expected",
    [
        (status("awake"), "awake"),
        (status("awake", mode="on"), "awake (kept on; /auto to hand control back)"),
        (status("awake", mode="on", other=False), "awake"),  # power management disabled
        (status("waking"), "waking up"),
        (status("starting"), "waking up"),
        (status("asleep", busy=True, quiet_for=0), "asleep: qwen3.8-27b is in use (/wake to override)"),
        (status("asleep", quiet_for=80, wakes_in=40), "asleep: qwen3.8-27b was in use 80s ago; waking in about 40s"),
        (status("asleep", mode="off"), "asleep (switched off; /auto or /wake to bring her back)"),
        (status("yielding", busy=True), "going to sleep: qwen3.8-27b is in use"),
        (status("unavailable", error="ConnectError('refused')"), "her model server isn't responding (ConnectError('refused'))"),
    ],
)
def test_status_is_explained_in_one_line(given, expected):
    assert describe(given) == expected


def test_times_are_shown_in_local_time():
    jst = timezone(timedelta(hours=9))
    assert cli.when("2026-12-01T05:16:09+00:00", jst) == "2026-12-01 14:16"
    assert cli.when("2026-12-01T20:30:00+00:00", jst) == "2026-12-02 05:30"


def test_settings_come_from_the_environment_first(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing.toml")
    monkeypatch.setenv("AGNES_URL", "http://box:8787/")
    monkeypatch.setenv("AGNES_API_KEY", "from-env")
    assert cli.load_settings() == ("http://box:8787", "from-env")


def test_settings_fall_back_to_the_client_config_file(monkeypatch, tmp_path):
    path = tmp_path / "client.toml"
    path.write_text('url = "http://zgx:8787"\napi_key = "from-file"\n')
    monkeypatch.setattr(cli, "CONFIG_PATH", path)
    monkeypatch.delenv("AGNES_URL", raising=False)
    monkeypatch.delenv("AGNES_API_KEY", raising=False)
    assert cli.load_settings() == ("http://zgx:8787", "from-file")


def test_without_settings_it_explains_how_to_set_up(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing.toml")
    monkeypatch.delenv("AGNES_URL", raising=False)
    monkeypatch.delenv("AGNES_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="isn't set up"):
        cli.load_settings()


def test_lookups_are_shown_as_one_short_line():
    assert cli.looking_up({"kind": "search", "text": "nikkei today"}) == "(searching the web: nikkei today)"
    assert cli.looking_up({"kind": "read", "text": "https://www.nikkei.com/article/x?y=1"}) == "(reading www.nikkei.com)"
    assert cli.looking_up({"kind": "read", "text": "not a link"}) == "(reading not a link)"
