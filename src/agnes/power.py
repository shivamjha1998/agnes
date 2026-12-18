"""Sharing the machine: Agnes's model is in memory only while the other model is not in use.

Another model server on the same box (the qwen vLLM container) has priority. While it
is serving requests, Agnes's model is unloaded. Once it has been quiet for a while,
her model is loaded again. Agnes herself (this program, her memory) stays up the whole
time; only the model comes and goes.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import contextmanager
from dataclasses import dataclass

import httpx

from .config import PowerConfig

log = logging.getLogger("agnes.power")

MODES = ("auto", "on", "off")
_IN_FLIGHT = {"vllm:num_requests_running", "vllm:num_requests_waiting"}
_WORK_DONE = {"vllm:request_success_total", "vllm:prompt_tokens_total", "vllm:generation_tokens_total"}
_MODEL_NAME = re.compile(r'model_name="([^"]*)"')


@dataclass(frozen=True)
class Activity:
    """One reading of the other model server."""

    model: str | None
    in_flight: float  # requests running or queued right now
    work_done: float  # requests finished + tokens processed so far; only ever grows


def parse_vllm_metrics(text: str) -> Activity:
    """Boil vLLM's Prometheus metrics page down to "is anyone using this?"."""
    model = None
    in_flight = work_done = 0.0
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        series, _, value = line.rpartition(" ")
        name = series.split("{", 1)[0]
        if name not in _IN_FLIGHT and name not in _WORK_DONE:
            continue
        try:
            number = float(value)
        except ValueError:
            continue
        if name in _IN_FLIGHT:
            in_flight += number
        else:
            work_done += number
        if model is None and (match := _MODEL_NAME.search(series)):
            model = match.group(1)
    return Activity(model=model, in_flight=in_flight, work_done=work_done)


class VllmWatcher:
    """Reads the other server's activity. None means it isn't running at all."""

    def __init__(self, metrics_url: str, http: httpx.AsyncClient):
        self.metrics_url = metrics_url
        self._http = http

    async def sample(self) -> Activity | None:
        try:
            response = await self._http.get(self.metrics_url, timeout=5)
            response.raise_for_status()
        except httpx.HTTPError:
            return None
        return parse_vllm_metrics(response.text)


class OllamaSwitch:
    """Loads and unloads one model in an Ollama server."""

    def __init__(self, base_url: str, model: str, http: httpx.AsyncClient):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self._http = http

    async def is_on(self) -> bool:
        response = await self._http.get(f"{self.base_url}/api/ps", timeout=10)
        response.raise_for_status()
        loaded = {m.get("name", "").lower() for m in response.json().get("models", [])}
        return self.model.lower() in loaded

    async def _keep_alive(self, value: int, timeout: float) -> None:
        response = await self._http.post(
            f"{self.base_url}/api/generate",
            json={"model": self.model, "keep_alive": value},
            timeout=timeout,
        )
        response.raise_for_status()

    async def on(self) -> None:
        """Load the model and keep it loaded. Returns once it is ready."""
        await self._keep_alive(-1, timeout=900)

    async def off(self) -> None:
        await self._keep_alive(0, timeout=60)


class Governor:
    """Decides whether Agnes's model should be loaded, and makes it so.

    ``mode`` is "auto" (follow the other model's activity), or "on"/"off" to pin it.
    ``state`` is what is true right now: starting, awake, asleep, waking, yielding
    (finishing a reply before powering off) or unavailable (her model server is down).
    """

    def __init__(self, cfg: PowerConfig, switch, watcher, clock=time.monotonic, sleep=asyncio.sleep):
        self.cfg = cfg
        self.switch = switch
        self.watcher = watcher
        self.mode = "auto"
        self.state = "starting"
        self.active = 0  # replies being generated right now
        self.error: str | None = None
        self._clock = clock
        self._sleep = sleep
        self._previous: Activity | None = None
        self._other: Activity | None = None
        self._busy = False
        self._last_busy: float | None = None
        self._lock = asyncio.Lock()
        self._kick = asyncio.Event()

    def can_chat(self) -> bool:
        return self.state == "awake"

    @contextmanager
    def chatting(self):
        """Wrap any use of the model, so it isn't powered off mid-sentence."""
        self.active += 1
        try:
            yield
        finally:
            self.active -= 1

    def set_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.mode = mode
        self._kick.set()  # act on it now rather than at the next poll

    def _quiet_for(self) -> float | None:
        """Seconds since the other model was last seen working. None: never seen working."""
        return None if self._last_busy is None else self._clock() - self._last_busy

    def _should_be_on(self) -> bool:
        if self.mode != "auto":
            return self.mode == "on"
        quiet = self._quiet_for()
        return quiet is None or quiet >= self.cfg.idle_seconds

    async def tick(self) -> None:
        """Take one reading of the other model and load or unload ours to match."""
        async with self._lock:
            sample = await self.watcher.sample()
            # In use = something in flight now, or work completed since the last look
            # (which catches requests short enough to start and finish between polls).
            self._busy = sample is not None and (
                sample.in_flight > 0
                or (self._previous is not None and sample.work_done != self._previous.work_done)
            )
            if sample is not None:
                self._previous = sample
            self._other = sample
            if self._busy:
                self._last_busy = self._clock()

            try:
                is_on = await self.switch.is_on()
                if self._should_be_on() and not is_on:
                    self.state = "waking"
                    log.info("powering on %s", getattr(self.switch, "model", "the model"))
                    await self.switch.on()
                    self.state = "awake"
                elif not self._should_be_on() and is_on:
                    self.state = "yielding"
                    await self._let_replies_finish()
                    log.info("powering off (mode=%s, other model busy=%s)", self.mode, self._busy)
                    await self.switch.off()
                    self.state = "asleep"
                else:
                    self.state = "awake" if is_on else "asleep"
                self.error = None
            except httpx.HTTPError as exc:
                self.state = "unavailable"
                self.error = repr(exc)

    async def _let_replies_finish(self) -> None:
        deadline = self._clock() + self.cfg.finish_seconds
        while self.active > 0 and self._clock() < deadline:
            await self._sleep(0.2)

    async def run(self) -> None:
        """Poll forever. A failed tick is logged and retried, never fatal."""
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("governor tick failed")
            try:
                await asyncio.wait_for(self._kick.wait(), timeout=self.cfg.poll_seconds)
            except asyncio.TimeoutError:
                pass
            self._kick.clear()

    def status(self) -> dict:
        quiet = self._quiet_for()
        wakes_in = None
        if self.mode == "auto" and self.state == "asleep" and not self._busy and quiet is not None:
            wakes_in = round(max(0.0, self.cfg.idle_seconds - quiet))
        return {
            "state": self.state,
            "mode": self.mode,
            "wakes_in": wakes_in,
            "error": self.error,
            "other_model": {
                "name": self._other.model if self._other else None,
                "running": self._other is not None,
                "busy": self._busy,
                "quiet_for": None if quiet is None else round(quiet),
            },
        }


class AlwaysOn:
    """Stands in for the governor when power management is switched off in agnes.toml."""

    mode = "on"
    state = "awake"
    active = 0

    def can_chat(self) -> bool:
        return True

    @contextmanager
    def chatting(self):
        yield

    def set_mode(self, mode: str) -> None:
        raise ValueError("power management is disabled in agnes.toml")

    async def run(self) -> None:
        return None

    def status(self) -> dict:
        return {"state": "awake", "mode": "on", "wakes_in": None, "error": None, "other_model": None}
