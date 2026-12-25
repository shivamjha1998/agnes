"""Agnes's HTTP API: the only door into her. Clients never talk to a model directly."""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import AwareDatetime, BaseModel, Field

from .agent import reply
from .backup import BackupError, Backups
from .config import Config
from .llm import LLMClient, LLMError
from .memory import Digester
from .power import AlwaysOn, Governor, OllamaSwitch, VllmWatcher
from .prompt import build_messages, fit_history, pick_facts
from .store import MIGRATIONS, Store, now_iso
from .tailnet import Tailnet
from .web import Browser

log = logging.getLogger("agnes")

WEB = Path(__file__).parent / "web"

# The page shows text written by a language model, so it is locked down: it may load
# and run only files served from here, and nothing may embed it.
PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-cache",
}


Length = Literal["short", "medium", "long"]


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=32_000)
    conversation_id: str | None = None
    think: bool = False  # think the reply through first, if her model can
    length: Length | None = None  # None: whatever agnes.toml says


class TurnIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=32_000)
    created_at: AwareDatetime | None = None  # when it was said; the model is shown this on their messages


class IncognitoIn(BaseModel):
    message: str = Field(min_length=1, max_length=32_000)
    # The server keeps nothing of an incognito conversation, so the client sends
    # the whole of it so far with every message.
    history: list[TurnIn] = Field(default_factory=list, max_length=400)
    think: bool = False
    length: Length | None = None


class FactIn(BaseModel):
    text: str = Field(min_length=1, max_length=300)


class PowerIn(BaseModel):
    mode: Literal["auto", "on", "off"]


def client_allowed(host: str, networks: list) -> bool:
    """Is this client address inside one of the allowed networks?"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in networks)


def sse(event: dict) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


def _hostname(host_header: str) -> str:
    if host_header.startswith("["):  # [IPv6]:port
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0]


def caller(request: Request) -> tuple[str, str]:
    """The address a request really came from, and the host name it asked for.

    Tailscale Serve, the HTTPS front door, runs on this machine and passes requests
    on from 127.0.0.1, naming the real client in X-Forwarded-For. Only a connection
    from this machine is believed about that; from anywhere else the header is just
    something the sender typed.
    """
    peer = request.client.host if request.client else ""
    host = request.headers.get("host", "")
    try:
        local = ipaddress.ip_address(peer).is_loopback
    except ValueError:
        local = False
    if local and "x-forwarded-for" in request.headers:
        # The last entry is the one the proxy on this machine wrote itself.
        forwarded = request.headers["x-forwarded-for"].split(",")[-1].strip()
        return forwarded, request.headers.get("x-forwarded-host", host)
    return peer, host


async def from_owners_device(address: str, host: str, origin: str | None, tailnet: Tailnet | None) -> bool:
    """Whether a request with no API key may be let in on the strength of Tailscale alone.

    That takes more than the device being the owner's, because the request is made
    by a browser, and a browser will make requests on behalf of any page it has open.
    """
    if tailnet is None:
        return False
    # Another website open in the owner's browser must not be able to call the API
    # with the owner's network identity. Browsers name the calling site in Origin.
    if origin is not None and urlsplit(origin).netloc.lower() != host.lower():
        return False
    try:
        # A hostile site can point its own domain at this machine's address, which
        # makes its pages "the same site" as far as Origin goes. It cannot make the
        # browser ask for this machine by one of its real Tailscale names.
        return await tailnet.is_this_machine(_hostname(host)) and await tailnet.same_account(address)
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        log.warning("could not ask Tailscale about %s: %r", address, exc)
        return False


def create_app(
    cfg: Config,
    store: Store,
    llm: LLMClient,
    digester: Digester,
    governor,
    *,
    tailnet: Tailnet | None = None,
    browser: Browser | None = None,
    backups: Backups | None = None,
    background: bool = True,
    on_close=None,
) -> FastAPI:
    networks = cfg.server.networks()
    expected = f"Bearer {cfg.api_key}".encode()
    last_chat = [time.monotonic()]

    async def digest_when_quiet() -> None:
        """Mine new messages for facts, but only once the conversation has paused.

        Doing it between turns would make every reply wait behind a memory job, and
        nothing learned mid-conversation is needed until the next one anyway.
        """
        while True:
            await asyncio.sleep(5)
            paused = time.monotonic() - last_chat[0] >= cfg.memory.digest_after_seconds
            if not (paused and governor.active == 0 and governor.can_chat() and store.count_undigested()):
                continue
            try:
                with governor.chatting():
                    done = await digester.run()
            except Exception:
                log.exception("digesting failed")
                done = 0
            if done == 0:
                await asyncio.sleep(60)  # the model is refusing; don't hammer it

    async def back_up_daily() -> None:
        while True:
            try:
                # On a thread of its own, with its own connection to the database, so
                # that a reply being streamed is not held up while the copy is made.
                await asyncio.to_thread(backups.run_if_due)
            except Exception:
                log.exception("backing up failed")
            await asyncio.sleep(cfg.backup.check_seconds)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        tasks = []
        if background:
            tasks = [asyncio.create_task(governor.run()), asyncio.create_task(digest_when_quiet())]
            if backups:
                tasks.append(asyncio.create_task(back_up_daily()))
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if on_close:
            await on_close()

    async def guard(request: Request, response: Response) -> None:
        # Keeps a browser from ever treating an API answer as a script or a page.
        response.headers["X-Content-Type-Options"] = "nosniff"
        address, host = caller(request)
        if not client_allowed(address, networks):
            raise HTTPException(403, "This address is not allowed to talk to Agnes.")
        path = request.url.path
        if path in ("/", "/healthz") or path.startswith("/assets/"):
            return  # the page's own files hold nothing private
        supplied = request.headers.get("authorization", "").encode()
        if hmac.compare_digest(supplied, expected):
            return
        # Everything she knows, in one file, is handed over only for the key. A link
        # on any website can make the owner's browser fetch an address, and for this
        # address that would drop the file into the downloads of whatever device it was.
        if path != "/v1/backup" and await from_owners_device(address, host, request.headers.get("origin"), tailnet):
            return
        raise HTTPException(401, "Missing or wrong API key.")

    app = FastAPI(
        title="Agnes",
        lifespan=lifespan,
        dependencies=[Depends(guard)],
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def status() -> dict:
        return {
            **governor.status(),
            "model": llm.spec.model,
            "thinking": bool(llm.spec.thinking),  # whether asking her to think first does anything
            "length": cfg.replies.length,
            "web": browser is not None,
            "facts": len(store.facts()),
            "undigested": store.count_undigested(),
            "backup": backups.status() if backups else None,
        }

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    # --- the web page ------------------------------------------------------------

    @app.get("/")
    async def page():
        return FileResponse(WEB / "index.html", headers=PAGE_HEADERS)

    @app.get("/assets/{name:path}")
    async def asset(name: str):
        path = (WEB / name).resolve()
        if WEB.resolve() not in path.parents or not path.is_file():
            raise HTTPException(404, "No such file.")
        headers = dict(PAGE_HEADERS)
        if path.suffix == ".woff2":
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return FileResponse(path, headers=headers)

    @app.get("/v1/status")
    async def get_status():
        return status()

    @app.post("/v1/power")
    async def set_power(body: PowerIn):
        try:
            governor.set_mode(body.mode)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return status()

    # --- chat ------------------------------------------------------------------

    def answer(history: list[dict], conversation_id: str | None, think: bool, length: str | None) -> StreamingResponse:
        """Stream her reply to the last message of ``history``.

        With a ``conversation_id`` the reply is stored in that conversation, cut short
        or not. Without one nothing is stored anywhere: the conversation is incognito.
        """
        incognito = conversation_id is None
        last_chat[0] = time.monotonic()
        history = fit_history(history, cfg.memory.history_messages, cfg.memory.history_tokens)
        everything = store.facts()
        recent_talk = "\n".join(message["content"] for message in history[-3:])
        facts = pick_facts(everything, recent_talk, cfg.memory.max_facts_in_prompt)
        messages = build_messages(
            cfg.persona,
            facts,
            len(everything),
            history,
            web=browser is not None,
            transcript=llm.spec.history == "transcript",
            incognito=incognito,
            length=length or cfg.replies.length,
        )
        toolbox = None
        if browser:
            toolbox = browser.session([m["content"] for m in history if m["role"] == "user"])

        async def events():
            pieces: list[str] = []
            saved = False
            opening = {"type": "start", "conversation_id": conversation_id}
            if incognito:
                # The client keeps the conversation, and sends this time back with it.
                opening["created_at"] = history[-1]["created_at"]
            yield sse(opening)
            try:
                with governor.chatting():
                    async for event in reply(
                        llm, messages, toolbox, cfg.web.max_steps, finish_cut=llm.spec.continue_cut_replies, think=think
                    ):
                        if event["type"] == "delta":
                            pieces.append(event["text"])
                        elif event["type"] == "limit":
                            log.warning("a reply was cut off at max_tokens = %s", llm.spec.params.get("max_tokens"))
                        yield sse(event)
                said = "".join(pieces).strip()
                if not said:
                    yield sse({"type": "error", "message": "The model returned an empty reply."})
                elif incognito:
                    yield sse({"type": "done"})
                else:
                    message = store.add_message(conversation_id, "assistant", said, model=llm.spec.model)
                    saved = True
                    yield sse({"type": "done", "message_id": message["id"]})
            except LLMError as exc:
                log.warning("chat failed: %s", exc)
                yield sse({"type": "error", "message": str(exc)})
            finally:
                # If the client hung up or the model died part-way, keep what was said.
                partial = "".join(pieces).strip()
                if partial and not saved and not incognito:
                    store.add_message(conversation_id, "assistant", partial, model=llm.spec.model)
                last_chat[0] = time.monotonic()

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/v1/chat")
    async def chat(body: ChatIn):
        if not governor.can_chat():
            raise HTTPException(503, detail=status())
        conversation_id = body.conversation_id or store.create_conversation()
        if store.conversation(conversation_id) is None:
            raise HTTPException(404, "No such conversation.")
        store.add_message(conversation_id, "user", body.message)
        history = store.messages(conversation_id, limit=cfg.memory.history_messages)
        return answer(history, conversation_id, body.think, body.length)

    # Its own address, not a flag on /v1/chat: a server too old to know the flag would
    # ignore it and store the conversation. An address it doesn't know, it refuses.
    @app.post("/v1/chat/incognito")
    async def chat_incognito(body: IncognitoIn):
        if not governor.can_chat():
            raise HTTPException(503, detail=status())
        now = now_iso()
        history = [
            {"role": turn.role, "content": turn.content, "created_at": turn.created_at.isoformat() if turn.created_at else now}
            for turn in body.history
        ]
        history.append({"role": "user", "content": body.message, "created_at": now})
        return answer(history, None, body.think, body.length)

    # --- conversations ---------------------------------------------------------

    @app.get("/v1/conversations")
    async def list_conversations(limit: int = 20):
        return store.conversations(limit=max(1, min(limit, 200)))

    @app.get("/v1/conversations/{conversation_id}")
    async def get_conversation(conversation_id: str):
        conversation = store.conversation(conversation_id)
        if conversation is None:
            raise HTTPException(404, "No such conversation.")
        return {**conversation, "messages": store.messages(conversation_id)}

    @app.delete("/v1/conversations/{conversation_id}")
    async def delete_conversation(conversation_id: str):
        if not store.delete_conversation(conversation_id):
            raise HTTPException(404, "No such conversation.")
        return {"deleted": conversation_id}

    # --- what she knows --------------------------------------------------------

    @app.get("/v1/facts")
    async def list_facts():
        return store.facts()

    @app.post("/v1/facts", status_code=201)
    async def add_fact(body: FactIn):
        return store.add_fact(body.text, source="you")

    @app.put("/v1/facts/{fact_id}")
    async def update_fact(fact_id: int, body: FactIn):
        if not store.update_fact(fact_id, body.text):
            raise HTTPException(404, "No such fact.")
        return store.fact(fact_id)

    @app.delete("/v1/facts/{fact_id}")
    async def delete_fact(fact_id: int):
        if not store.delete_fact(fact_id):
            raise HTTPException(404, "No such fact.")
        return {"deleted": fact_id}

    # --- copies of her memory ----------------------------------------------------

    @app.get("/v1/backup")
    async def download_backup():
        if backups is None:
            raise HTTPException(404, "Backups are switched off on the server.")
        try:
            content = await asyncio.to_thread(backups.fresh)
        except BackupError as exc:
            log.error("could not hand over a backup: %s", exc)
            raise HTTPException(500, str(exc)) from exc
        return Response(content, media_type="application/vnd.sqlite3", headers={"Cache-Control": "no-store"})

    return app


def build_app(cfg: Config) -> FastAPI:
    """Wire the real thing together from the config."""
    http = httpx.AsyncClient()
    backups = None
    if cfg.backup.enabled:
        backups = Backups(cfg.database, cfg.backup_dir, cfg.backup.keep_daily, cfg.backup.keep_monthly)
        # Opening the store is what upgrades an older database, so the copy comes first.
        # If it can't be made this raises, and she doesn't start: better than changing
        # the only copy of her memory with no way back.
        backups.before_upgrade(len(MIGRATIONS))
    store = Store(cfg.database)
    chat_model = cfg.model("chat")
    if cfg.power.enabled:
        governor = Governor(
            cfg.power,
            OllamaSwitch(cfg.power.ollama_url, chat_model.model, http),
            VllmWatcher(cfg.power.watch_metrics_url, http),
        )
    else:
        governor = AlwaysOn()
    tailnet = Tailnet(cfg.server.tailscale_socket) if cfg.server.tailscale_socket else None
    # Its own connection pool: these requests go to strangers' servers, and share
    # nothing (no cookies, no keep-alive) with the ones to her own model.
    outside = httpx.AsyncClient() if cfg.web.enabled else None
    browser = Browser(cfg.web, outside) if outside else None

    async def close() -> None:
        await http.aclose()
        if outside:
            await outside.aclose()
        if tailnet:
            await tailnet.aclose()
        store.close()

    return create_app(
        cfg,
        store,
        LLMClient(chat_model, http),
        Digester(store, LLMClient(cfg.model("memory"), http)),
        governor,
        tailnet=tailnet,
        browser=browser,
        backups=backups,
        on_close=close,
    )
