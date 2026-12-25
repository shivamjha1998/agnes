"""Talk to Agnes from a terminal.

    agnes                      chat
    agnes -c                   chat, picking up the most recent conversation
    agnes -i                   chat incognito: nothing is saved, and she learns nothing from it
    agnes "what's the plan?"   ask one thing and exit
    agnes /status              run one command and exit (see /help)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import tomllib
from collections.abc import Iterator
from datetime import datetime, tzinfo
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from .backup import KEEP_DAILY, KEEP_MONTHLY, BackupError, Snapshot, check, keep, prune, snapshots, summary
from .config import LENGTHS

CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "agnes" / "client.toml"

HELP = """\
/new              start a fresh conversation
/incognito        start one that is not saved, and that she learns nothing from
/think            she thinks each reply through first: slower, fewer slips (again to stop)
/length NAME      how long her replies are: short, medium or long
/list             recent conversations
/open ID          continue one of them
/facts            what Agnes knows about you
/remember TEXT    tell her a fact directly
/forget ID        delete a fact
/status           is she awake, and why
/backup           save a copy of her memory on this machine
/wake  /sleep     keep her model loaded / unloaded regardless of the other model
/auto             go back to yielding to the other model automatically
/quit             leave (Ctrl-D works too)"""

LIMIT_NOTE = "(that reply reached its length limit: ask her to go on)"


class ApiError(Exception):
    pass


class Asleep(Exception):
    """Agnes's model isn't loaded. Carries the server's status."""

    def __init__(self, status: dict):
        super().__init__(describe(status))
        self.status = status


def load_settings() -> tuple[str, str]:
    """Server URL and API key: environment first, then the client config file."""
    url, key = os.environ.get("AGNES_URL"), os.environ.get("AGNES_API_KEY")
    if not (url and key) and CONFIG_PATH.exists():
        saved = tomllib.loads(CONFIG_PATH.read_text())
        url, key = url or saved.get("url"), key or saved.get("api_key")
    if not (url and key):
        sys.exit(
            f"Agnes isn't set up on this machine. Run deploy/deploy.sh, or put\n"
            f'  url = "http://<server>:8787"\n  api_key = "..."\nin {CONFIG_PATH}'
        )
    return url.rstrip("/"), key


def backup_dir() -> Path:
    """Where this machine keeps its copies of her memory: environment, client config, or ~/agnes-backups."""
    chosen = os.environ.get("AGNES_BACKUP_DIR")
    if not chosen and CONFIG_PATH.exists():
        chosen = tomllib.loads(CONFIG_PATH.read_text()).get("backup_dir")
    return Path(chosen).expanduser() if chosen else Path.home() / "agnes-backups"


def describe(status: dict) -> str:
    """One line saying whether Agnes can talk right now, and if not, why."""
    state, mode = status.get("state"), status.get("mode")
    other = status.get("other_model") or {}
    name = other.get("name") or "the other model"
    if state == "awake":
        return "awake" + (" (kept on; /auto to hand control back)" if mode == "on" and other else "")
    if state in ("waking", "starting"):
        return "waking up"
    if state == "unavailable":
        return f"her model server isn't responding ({status.get('error')})"
    if mode == "off":
        return "asleep (switched off; /auto or /wake to bring her back)"
    if state == "yielding":
        return f"going to sleep: {name} is in use"
    if other.get("busy"):
        return f"asleep: {name} is in use (/wake to override)"
    if status.get("wakes_in") is not None:
        return f"asleep: {name} was in use {other.get('quiet_for')}s ago; waking in about {status['wakes_in']}s"
    return "asleep"


def describe_backups(server: dict | None, here: list[Snapshot], tz: tzinfo | None = None) -> str:
    """One line saying how recently her memory was copied, on the server and on this machine.

    ``server`` is the status the server gave for its own snapshots, None when it
    takes none. ``here`` is this machine's snapshots, newest first.
    """
    if server is None:
        there = "not on the server (switched off there)"
    elif server["error"]:
        last = f"; the last good one is from {when(server['last'], tz)}" if server["last"] else ""
        there = f"FAILING on the server ({server['error']}{last})"
    elif server["last"]:
        there = f"on the server {when(server['last'], tz)} ({server['kept']} kept)"
    else:
        there = "not on the server yet"
    if here:
        mine = f"on this machine {when(here[0].taken_at.isoformat(), tz)} ({len(here)} kept)"
    else:
        mine = "not on this machine (/backup makes a copy)"
    return f"memory backed up: {there} · {mine}"


def size(count: int) -> str:
    return f"{count / 1_000_000:.1f} MB" if count >= 1_000_000 else f"{max(1, round(count / 1000))} kB"


class Api:
    def __init__(self, url: str, key: str):
        self.http = httpx.Client(
            base_url=url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=httpx.Timeout(300, connect=10),
        )

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = self.http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(f"Can't reach Agnes at {self.http.base_url} ({exc.__class__.__name__}).") from exc
        if response.status_code >= 400:
            raise ApiError(_error_text(response.status_code, response.text))
        return response

    def call(self, method: str, path: str, **kwargs):
        return self._send(method, path, **kwargs).json()

    def fetch(self, path: str) -> bytes:
        return self._send("GET", path).content

    def chat(
        self,
        message: str,
        conversation_id: str | None,
        unsaved: list[dict] | None = None,
        think: bool = False,
        length: str | None = None,
    ) -> Iterator[dict]:
        """The events of one reply.

        ``unsaved`` makes it incognito: it is the conversation so far, which the server
        answers from and does not keep. An empty list is an incognito conversation
        that is just starting; None is an ordinary, stored one.

        ``length`` is one of ``LENGTHS``; None leaves it to the server's setting.
        """
        if unsaved is None:
            path, body = "/v1/chat", {"message": message, "conversation_id": conversation_id}
        else:
            path, body = "/v1/chat/incognito", {"message": message, "history": unsaved}
        if think:
            body["think"] = True
        if length:
            body["length"] = length
        try:
            with self.http.stream("POST", path, json=body) as response:
                if response.status_code != 200:
                    text = response.read().decode("utf-8", "replace")
                    if response.status_code == 503:
                        raise Asleep(json.loads(text)["detail"])
                    if response.status_code in (404, 405) and unsaved is not None:
                        raise ApiError("This Agnes is too old to chat incognito. Nothing was saved.")
                    raise ApiError(_error_text(response.status_code, text))
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        yield json.loads(line[6:])
        except httpx.HTTPError as exc:
            raise ApiError(f"Lost the connection to Agnes ({exc.__class__.__name__}).") from exc


def looking_up(event: dict) -> str:
    """One line for something Agnes has just started doing before she answers."""
    if event.get("kind") == "thinking":
        return "(thinking)"
    if event.get("kind") == "read":
        return f"(reading {urlsplit(event['text']).hostname or event['text']})"
    return f"(searching the web: {event['text']})"


def when(timestamp: str, tz: tzinfo | None = None) -> str:
    """A stored UTC timestamp as local date and time."""
    return datetime.fromisoformat(timestamp).astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _error_text(code: int, body: str) -> str:
    try:
        detail = json.loads(body).get("detail")
    except (json.JSONDecodeError, AttributeError):
        detail = None
    return f"{detail or body.strip() or 'request failed'} (HTTP {code})"


class Terminal:
    def __init__(self, api: Api, color: bool):
        self.api = api
        self.conversation_id: str | None = None
        # An incognito conversation so far. It exists nowhere but here, and is gone
        # when it is left. None outside incognito.
        self.unsaved: list[dict] | None = None
        self.think = False
        self.length: str | None = None  # None: whatever the server is set to
        self.color = color

    def tint(self, text: str, code: str) -> str:
        return f"\033[{code}m{text}\033[0m" if self.color else text

    def note(self, text: str) -> None:
        print(self.tint(text, "2"))

    # --- talking ---------------------------------------------------------------

    def say(self, text: str) -> None:
        deadline = time.monotonic() + 180
        announced = False
        while True:
            try:
                self._stream(text)
                return
            except Asleep as exc:
                # Waking takes a little while (the model is being loaded); wait for it.
                if exc.status.get("state") in ("waking", "starting") and time.monotonic() < deadline:
                    if not announced:
                        self.note("(Agnes is waking up; one moment)")
                        announced = True
                    time.sleep(2)
                    continue
                self.note(f"Agnes is {exc}.")
                return

    def _stream(self, text: str) -> None:
        started = False
        limited = False
        said: list[str] = []
        asked_at = None  # incognito: when the server took the message, once it has
        try:
            for event in self.api.chat(text, self.conversation_id, self.unsaved, think=self.think, length=self.length):
                if event["type"] == "start":
                    if self.unsaved is None:
                        self.conversation_id = event["conversation_id"]
                    else:
                        asked_at = event["created_at"]
                elif event["type"] == "delta":
                    said.append(event["text"])
                    piece = event["text"] if started else event["text"].lstrip("\n")
                    if not piece:
                        continue
                    if not started:
                        print(self.tint("agnes> ", "1;36"), end="")
                        started = True
                    print(piece, end="", flush=True)
                elif event["type"] == "activity":
                    if started:  # she said something first ("let me check"); finish that line
                        print()
                        started = False
                    self.note(looking_up(event))
                elif event["type"] == "limit":
                    limited = True
                elif event["type"] == "error":
                    print()
                    self.note(f"(something went wrong: {event['message']})")
                    return
        except KeyboardInterrupt:
            print()
            self.note("(stopped)")
            return
        finally:
            if asked_at:
                self.unsaved.append({"role": "user", "content": text, "created_at": asked_at})
                if reply := "".join(said).strip():
                    self.unsaved.append({"role": "assistant", "content": reply})
        if started:
            print()
        if limited:
            self.note(LIMIT_NOTE)

    # --- commands --------------------------------------------------------------

    def command(self, line: str) -> bool:
        """Run a /command. Returns False when it's time to leave."""
        name, _, rest = line.partition(" ")
        rest = rest.strip()
        if name in ("/quit", "/exit", "/q"):
            return False
        if name == "/help":
            print(HELP)
        elif name == "/new":
            self.conversation_id, self.unsaved = None, None
            self.note("New conversation.")
        elif name == "/incognito":
            self.go_incognito()
        elif name == "/think":
            self.set_thinking(not self.think)
        elif name == "/length":
            if rest in LENGTHS:
                self.length = rest
                self.note(f"Her replies are {rest} from here on.")
            else:
                self.note(f"Say which: {', '.join('/length ' + name for name in LENGTHS)}.")
        elif name == "/list":
            for c in self.api.call("GET", "/v1/conversations"):
                marker = "*" if c["id"] == self.conversation_id else " "
                print(f"{marker} {c['id']}  {when(c['updated_at'])}  {c['messages']:>3} msgs  {c['title'] or ''}")
        elif name == "/open" and rest:
            conversation = self.api.call("GET", f"/v1/conversations/{rest}")
            self.conversation_id, self.unsaved = conversation["id"], None
            self.show_tail(conversation)
        elif name == "/facts":
            facts = self.api.call("GET", "/v1/facts")
            if not facts:
                self.note("Agnes doesn't know anything about you yet.")
            for fact in facts:
                print(f"{fact['id']:>4}  {fact['text']}" + self.tint("  (you told her)" if fact["source"] == "you" else "", "2"))
        elif name == "/remember" and rest:
            fact = self.api.call("POST", "/v1/facts", json={"text": rest})
            self.note(f"Remembered as #{fact['id']}.")
        elif name == "/forget" and rest.isdigit():
            self.api.call("DELETE", f"/v1/facts/{rest}")
            self.note(f"Forgot #{rest}.")
        elif name == "/status":
            self.show_status(self.api.call("GET", "/v1/status"))
        elif name == "/backup":
            self.backup()
        elif name in ("/wake", "/sleep", "/auto"):
            mode = {"/wake": "on", "/sleep": "off", "/auto": "auto"}[name]
            self.api.call("POST", "/v1/power", json={"mode": mode})
            time.sleep(1)  # give the governor a moment to act before reporting
            self.show_status(self.api.call("GET", "/v1/status"))
        else:
            self.note("Didn't understand that. /help lists the commands.")
        return True

    def go_incognito(self) -> None:
        self.conversation_id, self.unsaved = None, []
        self.note("Incognito. This conversation isn't saved, and Agnes learns nothing from it. /new goes back to normal.")

    def set_thinking(self, on: bool) -> None:
        if on and not self.api.call("GET", "/v1/status").get("thinking"):
            self.note("The model she runs on has no way to think first.")
            return
        self.think = on
        self.note("She thinks each reply through first now. /think again to stop." if on else "She answers straight away again.")

    def show_status(self, status: dict) -> None:
        print(f"Agnes is {describe(status)}.")
        waiting = f", {status['undigested']} message(s) still to learn from" if status["undigested"] else ""
        self.note(f"model {status['model']} · knows {status['facts']} fact(s) about you{waiting}")
        self.note(describe_backups(status.get("backup"), [s for s in snapshots(backup_dir()) if not s.label]))

    def backup(self) -> None:
        directory = backup_dir()
        try:
            snapshot = keep(self.api.fetch("/v1/backup"), directory)
            prune(directory, KEEP_DAILY, KEEP_MONTHLY)
            kept = len(snapshots(directory))
        except OSError as exc:
            raise BackupError(f"Could not keep the copy in {directory} ({exc}).") from exc
        print(f"Saved a copy of Agnes's memory to {snapshot.path}")
        self.note(f"{summary(check(snapshot.path))}, {size(snapshot.path.stat().st_size)} · {kept} kept in {directory}")

    def show_tail(self, conversation: dict, count: int = 4) -> None:
        self.note(f"Continuing: {conversation['title'] or conversation['id']}")
        for message in conversation["messages"][-count:]:
            who = "you>   " if message["role"] == "user" else "agnes> "
            self.note(who + message["content"])

    # --- the loop ---------------------------------------------------------------

    def run(self, line: str) -> bool:
        """Send a message or run a /command. Returns False when it's time to leave."""
        if line.startswith("/"):
            return self.command(line)
        self.say(line)
        return True

    def handle(self, line: str) -> bool:
        try:
            return self.run(line)
        except (ApiError, BackupError) as exc:
            self.note(str(exc))
        return True

    def loop(self) -> None:
        try:
            import readline  # noqa: F401  (line editing and history for input())
        except ImportError:
            pass
        while True:
            try:
                line = input(self.tint("you>   " if self.unsaved is None else "you (incognito)> ", "1")).strip()
            except EOFError:
                print()
                return
            except KeyboardInterrupt:
                print()
                continue
            if line and not self.handle(line):
                return


def main() -> None:
    parser = argparse.ArgumentParser(prog="agnes", description="Talk to Agnes.", epilog=HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("words", nargs="*", help="a message or /command to send; leave empty to chat")
    how = parser.add_mutually_exclusive_group()
    how.add_argument("-c", "--continue", dest="resume", action="store_true",
                     help="pick up the most recent conversation")
    how.add_argument("-i", "--incognito", action="store_true",
                     help="chat without the conversation being saved or learned from")
    args = parser.parse_args()

    terminal = Terminal(Api(*load_settings()), color=sys.stdout.isatty())
    try:
        if args.resume:
            recent = terminal.api.call("GET", "/v1/conversations", params={"limit": 1})
            if recent:
                conversation = terminal.api.call("GET", f"/v1/conversations/{recent[0]['id']}")
                terminal.conversation_id = conversation["id"]
                if not args.words:
                    terminal.show_tail(conversation)
        if args.incognito and args.words:
            terminal.unsaved = []
        if args.words:
            # Not handle(): run on a schedule, a failure has to show in the exit status.
            terminal.run(" ".join(args.words))
            return
        terminal.show_status(terminal.api.call("GET", "/v1/status"))
    except (ApiError, BackupError) as exc:
        sys.exit(str(exc))
    terminal.note("/help for commands.")
    if args.incognito:
        terminal.go_incognito()
    terminal.loop()


if __name__ == "__main__":
    main()
