import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from agnes import cli
from agnes.backup import BackupError, Snapshot, check, snapshots, take
from agnes.cli import describe, describe_backups
from agnes.store import Store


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


# --- copies of her memory on this machine ---------------------------------------

JST = timezone(timedelta(hours=9))


def copy_here(moment: str) -> Snapshot:
    return Snapshot(Path("unused"), datetime.fromisoformat(moment))


@pytest.mark.parametrize(
    "server, here, expected",
    [
        (
            {"last": "2026-12-18T05:00:00+00:00", "kept": 14, "error": None},
            [copy_here("2026-12-17T00:12:00+00:00"), copy_here("2026-12-16T00:12:00+00:00")],
            "memory backed up: on the server 2026-12-18 14:00 (14 kept) · on this machine 2026-12-17 09:12 (2 kept)",
        ),
        (
            {"last": None, "kept": 0, "error": None},
            [],
            "memory backed up: not on the server yet · not on this machine (/backup makes a copy)",
        ),
        (
            {"last": "2026-12-10T05:00:00+00:00", "kept": 9, "error": "Could not save a copy (disk full)."},
            [],
            "memory backed up: FAILING on the server (Could not save a copy (disk full).; the last good one is from "
            "2026-12-10 14:00) · not on this machine (/backup makes a copy)",
        ),
        (
            {"last": None, "kept": 0, "error": "Could not save a copy (disk full)."},
            [copy_here("2026-12-17T00:12:00+00:00")],
            "memory backed up: FAILING on the server (Could not save a copy (disk full).) · on this machine 2026-12-17 09:12 (1 kept)",
        ),
        (
            None,
            [],
            "memory backed up: not on the server (switched off there) · not on this machine (/backup makes a copy)",
        ),
    ],
)
def test_how_recently_her_memory_was_copied_is_said_in_one_line(server, here, expected):
    assert describe_backups(server, here, JST) == expected


def test_copies_go_where_the_environment_or_the_client_config_says_or_to_the_home_directory(monkeypatch, tmp_path):
    path = tmp_path / "client.toml"
    path.write_text('url = "http://zgx:8787"\napi_key = "k"\nbackup_dir = "~/elsewhere"\n')
    monkeypatch.setattr(cli, "CONFIG_PATH", path)
    monkeypatch.setenv("AGNES_BACKUP_DIR", str(tmp_path / "from-env"))
    assert cli.backup_dir() == tmp_path / "from-env"

    monkeypatch.delenv("AGNES_BACKUP_DIR")
    assert cli.backup_dir() == Path.home() / "elsewhere"

    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing.toml")
    assert cli.backup_dir() == Path.home() / "agnes-backups"


class FakeApi:
    """Stands in for the server: hands over one download, or fails the way a dead connection does."""

    def __init__(self, download: bytes | None = None):
        self.download = download

    def fetch(self, path):
        assert path == "/v1/backup"
        if self.download is None:
            raise cli.ApiError("Can't reach Agnes at http://zgx:8787 (ConnectError).")
        return self.download

    def call(self, method, path, **kwargs):
        raise cli.ApiError("Can't reach Agnes at http://zgx:8787 (ConnectError).")


@pytest.fixture
def download(tmp_path):
    """What the server sends for /v1/backup: a snapshot of a small memory."""
    store = Store(tmp_path / "server" / "agnes.db")
    store.add_message(store.create_conversation(), "user", "remember me")
    store.add_fact("Has a cat called Miso")
    content = take(tmp_path / "server" / "agnes.db", tmp_path / "server" / "kept").path.read_bytes()
    store.close()
    return content


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "CONFIG_PATH", tmp_path / "missing.toml")
    monkeypatch.setenv("AGNES_BACKUP_DIR", str(tmp_path / "here"))
    return tmp_path / "here"


def test_backup_saves_a_checked_copy_on_this_machine_and_says_what_it_holds(download, here, capsys):
    terminal = cli.Terminal(FakeApi(download), color=False)
    assert terminal.handle("/backup") is True

    (saved,) = snapshots(here)
    assert check(saved.path) == {"conversations": 1, "messages": 1, "facts": 1}
    said = capsys.readouterr().out.splitlines()
    assert said[0] == f"Saved a copy of Agnes's memory to {saved.path}"
    assert said[1].startswith("1 conversation(s), 1 message(s), 1 fact(s), ")
    assert said[1].endswith(f" kB · 1 kept in {here}")


def test_older_copies_on_this_machine_are_thinned_out_as_new_ones_arrive(download, here):
    here.mkdir()
    for day in range(1, 32):
        (here / f"agnes-202610{day:02d}T120000Z.db").write_bytes(download)  # midday: the same date in any timezone

    cli.Terminal(FakeApi(download), color=False).backup()
    kept = snapshots(here)
    # Today's, then the last 13 days of October; the month's last copy is among those.
    assert len(kept) == 14
    assert [snapshot.path.name for snapshot in kept[1:]] == [f"agnes-202610{day:02d}T120000Z.db" for day in range(31, 18, -1)]


def test_a_download_that_arrives_damaged_is_not_kept(download, here, capsys):
    terminal = cli.Terminal(FakeApi(download[: len(download) // 2]), color=False)
    with pytest.raises(BackupError):
        terminal.backup()
    assert snapshots(here) == []
    assert list(here.iterdir()) == []

    assert terminal.handle("/backup") is True  # in a chat, it is said and the chat goes on
    assert capsys.readouterr().out.strip() != ""


def test_status_shows_the_backup_line_and_copes_with_a_server_too_old_to_send_one(download, here, capsys):
    terminal = cli.Terminal(FakeApi(download), color=False)
    status = {"state": "awake", "mode": "on", "other_model": None, "model": "m", "facts": 3, "undigested": 0}

    terminal.show_status({**status, "backup": {"last": None, "kept": 0, "error": None}})
    assert "not on the server yet · not on this machine" in capsys.readouterr().out

    terminal.backup()
    terminal.show_status(status)
    assert "not on the server (switched off there) · on this machine" in capsys.readouterr().out


def test_run_as_a_single_command_a_failed_backup_ends_with_a_failing_exit_status(here, monkeypatch):
    monkeypatch.setattr(cli, "load_settings", lambda: ("http://zgx:8787", "key"))
    monkeypatch.setattr(cli, "Api", lambda url, key: FakeApi(None))
    monkeypatch.setattr(sys, "argv", ["agnes", "/backup"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == "Can't reach Agnes at http://zgx:8787 (ConnectError)."  # a message means status 1

    monkeypatch.setattr(cli, "Api", lambda url, key: FakeApi(b"not a database"))
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert "can't be read" in stopped.value.code


# --- incognito ----------------------------------------------------------------------


class ChatApi:
    """Stands in for the server's two chat addresses and records what each call was given.

    A reply is a list of pieces: text she says, or a whole event such as an error.
    An exception in place of a reply is raised the way a refusal is, before anything starts.
    """

    def __init__(self, *replies, thinking=True):
        self.replies = list(replies)
        self.calls: list[tuple] = []
        self.options: list[dict] = []  # how each reply was asked for
        self.thinking = thinking

    def chat(self, message, conversation_id, unsaved=None, **options):
        self.calls.append((message, conversation_id, None if unsaved is None else [dict(turn) for turn in unsaved]))
        self.options.append(options)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if unsaved is None:
            yield {"type": "start", "conversation_id": "stored-1"}
        else:
            yield {"type": "start", "conversation_id": None, "created_at": f"2026-12-18T05:00:0{len(self.calls)}+00:00"}
        for piece in reply:
            yield piece if isinstance(piece, dict) else {"type": "delta", "text": piece}
        yield {"type": "done"}

    def call(self, method, path, **kwargs):
        if path == "/v1/status":
            return {"thinking": self.thinking}
        return {"id": "older-9", "title": "An older one", "messages": []}


def test_think_switches_thinking_first_on_and_off_for_the_replies_that_follow(capsys):
    api = ChatApi([{"type": "activity", "kind": "thinking"}, "Twenty minutes to spare."], ["Yes."])
    terminal = cli.Terminal(api, color=False)

    terminal.handle("/think")
    assert "thinks each reply through first" in capsys.readouterr().out
    terminal.handle("do I make the train?")
    assert capsys.readouterr().out == "(thinking)\nagnes> Twenty minutes to spare.\n"

    terminal.handle("/think")
    assert "straight away" in capsys.readouterr().out
    terminal.handle("sure?")

    assert [options["think"] for options in api.options] == [True, False]


def test_think_says_so_when_her_model_cannot_and_stays_off(capsys):
    api = ChatApi(["Hello."], thinking=False)
    terminal = cli.Terminal(api, color=False)

    terminal.handle("/think")
    assert "no way to think first" in capsys.readouterr().out
    terminal.handle("hi")
    assert api.options == [{"think": False, "length": None}]


def test_length_sets_how_long_her_replies_are_until_it_is_changed(capsys):
    api = ChatApi(["Hello."], ["Hm."], ["Well."])
    terminal = cli.Terminal(api, color=False)

    terminal.handle("hi")
    terminal.handle("/length short")
    assert "short" in capsys.readouterr().out.splitlines()[-1]
    terminal.handle("and?")
    terminal.handle("/length")
    assert "/length short, /length medium, /length long" in capsys.readouterr().out
    terminal.handle("/length enormous")
    terminal.handle("go on")

    assert [options["length"] for options in api.options] == [None, "short", "short"]


def test_thinking_and_length_are_sent_only_when_asked_for():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, text='data: {"type": "done"}\n\n')

    api = over_http(handler)
    list(api.chat("hi", None))
    list(api.chat("hi", "stored-1", think=True, length="short"))
    list(api.chat("hi", None, [], think=True, length="medium"))

    assert seen == [
        {"message": "hi", "conversation_id": None},
        {"message": "hi", "conversation_id": "stored-1", "think": True, "length": "short"},
        {"message": "hi", "history": [], "think": True, "length": "medium"},
    ]


def test_an_incognito_conversation_is_kept_only_by_the_terminal_and_sent_whole_each_time(capsys):
    api = ChatApi(["Go ", "on."], ["Bold move."])
    terminal = cli.Terminal(api, color=False)

    terminal.handle("/incognito")
    assert "isn't saved" in capsys.readouterr().out
    terminal.handle("I'm thinking of quitting")
    terminal.handle("tomorrow")

    first = {"role": "user", "content": "I'm thinking of quitting", "created_at": "2026-12-18T05:00:01+00:00"}
    assert api.calls == [
        ("I'm thinking of quitting", None, []),
        ("tomorrow", None, [first, {"role": "assistant", "content": "Go on."}]),
    ]
    assert terminal.conversation_id is None
    assert [turn["content"] for turn in terminal.unsaved] == ["I'm thinking of quitting", "Go on.", "tomorrow", "Bold move."]


def test_a_reply_that_reached_the_length_limit_is_followed_by_a_note_saying_so(capsys):
    terminal = cli.Terminal(ChatApi(["Ask if they ", "can", {"type": "limit"}], ["All done."]), color=False)

    terminal.handle("what should I ask?")
    assert capsys.readouterr().out == f"agnes> Ask if they can\n{cli.LIMIT_NOTE}\n"

    terminal.handle("thanks")
    assert capsys.readouterr().out == "agnes> All done.\n"


def test_leaving_incognito_drops_the_conversation_and_goes_back_to_stored_ones():
    api = ChatApi(["Mm."], ["Hello."], ["Hm."], ["Back."])
    terminal = cli.Terminal(api, color=False)
    terminal.handle("/incognito")
    terminal.handle("a secret")

    terminal.handle("/new")
    assert terminal.unsaved is None
    terminal.handle("hello")
    assert api.calls[-1] == ("hello", None, None)
    assert terminal.conversation_id == "stored-1"

    terminal.handle("/incognito")  # and starting incognito again starts from nothing
    assert (terminal.conversation_id, terminal.unsaved) == (None, [])
    terminal.handle("another secret")
    assert api.calls[-1] == ("another secret", None, [])

    terminal.handle("/open older-9")
    assert (terminal.conversation_id, terminal.unsaved) == ("older-9", None)
    terminal.handle("where were we")
    assert api.calls[-1] == ("where were we", "older-9", None)


def test_what_arrived_of_a_reply_that_broke_off_is_part_of_the_incognito_conversation():
    api = ChatApi(["Half a ", "thought", {"type": "error", "message": "model crashed"}])
    terminal = cli.Terminal(api, color=False)
    terminal.handle("/incognito")
    terminal.handle("go on")
    assert [(turn["role"], turn["content"]) for turn in terminal.unsaved] == [("user", "go on"), ("assistant", "Half a thought")]


def test_a_message_she_was_asleep_for_is_not_added_to_the_incognito_conversation():
    asleep = cli.Asleep({"state": "asleep", "mode": "off", "other_model": None})
    terminal = cli.Terminal(ChatApi(asleep), color=False)
    terminal.handle("/incognito")
    terminal.handle("anyone there?")
    assert terminal.unsaved == []


def over_http(handler) -> cli.Api:
    api = cli.Api("http://zgx:8787", "key")
    api.http = httpx.Client(base_url="http://zgx:8787", transport=httpx.MockTransport(handler))
    return api


def test_incognito_messages_go_to_their_own_address_with_the_conversation_so_far():
    seen = []

    def server(request):
        seen.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, text='data: {"type": "start", "conversation_id": null, "created_at": "2026-12-18T05:00:00+00:00"}\n\n')

    api = over_http(server)
    earlier = [{"role": "user", "content": "hi", "created_at": "2026-12-18T04:59:00+00:00"}]
    assert [event["type"] for event in api.chat("psst", None, earlier)] == ["start"]
    list(api.chat("hello", "c1"))
    assert seen == [
        ("/v1/chat/incognito", {"message": "psst", "history": earlier}),
        ("/v1/chat", {"message": "hello", "conversation_id": "c1"}),
    ]


def test_a_server_too_old_for_incognito_says_so_instead_of_saving_the_message():
    api = over_http(lambda request: httpx.Response(404, json={"detail": "Not Found"}))
    with pytest.raises(cli.ApiError, match="too old to chat incognito"):
        list(api.chat("psst", None, []))
    with pytest.raises(cli.ApiError, match="HTTP 404"):
        list(api.chat("hello", "gone"))


def test_started_with_the_incognito_flag_a_single_question_is_asked_incognito(monkeypatch):
    api = ChatApi(["Nobody will know."])
    monkeypatch.setattr(cli, "load_settings", lambda: ("http://zgx:8787", "key"))
    monkeypatch.setattr(cli, "Api", lambda url, key: api)
    monkeypatch.setattr(sys, "argv", ["agnes", "-i", "is", "this", "weird?"])
    cli.main()
    assert api.calls == [("is this weird?", None, [])]


def test_incognito_cannot_be_combined_with_picking_up_a_stored_conversation(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["agnes", "-i", "-c"])
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2
