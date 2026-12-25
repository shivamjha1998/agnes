"""Everything about where Agnes runs and which models she uses, read from agnes.toml.

Model choice lives here and nowhere else: the rest of the code asks for a role
("chat", "memory") and gets back whatever this file says that role is today.
"""

from __future__ import annotations

import ipaddress
import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path

from .backup import KEEP_DAILY, KEEP_MONTHLY


@dataclass(frozen=True)
class ModelSpec:
    """Everything needed to reach one model."""

    role: str
    base_url: str
    model: str
    api_key: str | None = None
    params: dict = field(default_factory=dict)
    # Hand a reply that stopped mid-sentence back to the model to be finished. Only for
    # servers that continue a trailing assistant message (Ollama does).
    continue_cut_replies: bool = False
    # How the earlier conversation is shown to the model: "turns" (the usual separate
    # messages) or "transcript" (written out inside one message).
    history: str = "turns"
    # Sent on top of ``params`` for a reply she is asked to think through first.
    # Empty for a model that has no such mode.
    thinking: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8787
    # Networks allowed to connect at all: this machine, and Tailscale's address ranges.
    allow: tuple[str, ...] = ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")
    # Path to the Tailscale daemon's socket. When set, devices signed in to the same
    # Tailscale account as this machine need no API key.
    tailscale_socket: str = ""

    def networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        return [ipaddress.ip_network(n) for n in self.allow]


@dataclass(frozen=True)
class MemoryConfig:
    history_messages: int = 40  # most recent messages of a conversation sent to the model
    history_tokens: int = 8000  # ...and their rough size limit
    max_facts_in_prompt: int = 120  # above this, only the most relevant facts are sent
    digest_after_seconds: float = 20  # quiet time before new messages are mined for facts


@dataclass(frozen=True)
class PowerConfig:
    """Agnes's model yields the machine to another model server while that one is in use."""

    enabled: bool = False
    ollama_url: str = "http://127.0.0.1:11434"
    watch_metrics_url: str = ""  # the other server's Prometheus metrics (vLLM)
    idle_seconds: float = 120  # how long the other model must be quiet before Agnes wakes
    poll_seconds: float = 3
    finish_seconds: float = 60  # longest a reply in progress may hold up powering off


@dataclass(frozen=True)
class WebConfig:
    """Letting Agnes search the internet and read pages."""

    enabled: bool = False
    searxng_url: str = "http://127.0.0.1:8888"  # her own search engine
    results: int = 6  # search results shown to the model
    page_tokens: int = 2500  # how much of one page she reads, in rough model tokens
    max_steps: int = 5  # rounds of looking things up before she must answer


LENGTHS = ("short", "medium", "long")


@dataclass(frozen=True)
class RepliesConfig:
    length: str = "medium"  # one of LENGTHS: how long her replies are when the client doesn't say


@dataclass(frozen=True)
class BackupConfig:
    """Daily snapshots of her memory, kept on the machine she runs on."""

    enabled: bool = False
    keep_daily: int = KEEP_DAILY  # the last snapshot of each of this many days
    keep_monthly: int = KEEP_MONTHLY  # ...and of each of this many months
    check_seconds: float = 600  # how often to look whether today's is still to be taken


@dataclass(frozen=True)
class Config:
    models: dict[str, ModelSpec]
    server: ServerConfig
    memory: MemoryConfig
    power: PowerConfig
    web: WebConfig
    backup: BackupConfig
    replies: RepliesConfig
    api_key: str | None
    data_dir: Path
    backup_dir: Path
    persona: str

    def model(self, role: str) -> ModelSpec:
        """The spec for a role; roles that aren't configured use the chat model."""
        return self.models.get(role, self.models["chat"])

    @property
    def database(self) -> Path:
        return self.data_dir / "agnes.db"


def _section(cls, raw: Mapping, name: str):
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"agnes.toml [{name}]: unknown setting(s) {sorted(unknown)}")
    values = {k: tuple(v) if isinstance(v, list) else v for k, v in raw.items()}
    return cls(**values)


def _one_of(value, allowed: tuple[str, ...], name: str) -> str:
    if value not in allowed:
        raise ValueError(f"agnes.toml {name} must be one of {allowed}, not {value!r}")
    return value


def _models(raw: Mapping, env: Mapping[str, str]) -> dict[str, ModelSpec]:
    if "chat" not in raw:
        raise ValueError("agnes.toml needs a [models.chat] section")
    chat = raw["chat"]
    specs: dict[str, ModelSpec] = {}
    for role, entry in raw.items():
        # Any other role inherits whatever it doesn't set from chat, so "the memory
        # model" can be the chat model with different settings, or a different model.
        merged = {**chat, **entry}
        params = {**chat.get("params", {}), **entry.get("params", {})}
        key_env = merged.get("api_key_env")
        specs[role] = ModelSpec(
            role=role,
            base_url=merged["base_url"].rstrip("/"),
            model=merged["model"],
            api_key=env.get(key_env) if key_env else None,
            params=params,
            continue_cut_replies=bool(merged.get("continue_cut_replies", False)),
            history=_one_of(merged.get("history", "turns"), ("turns", "transcript"), f"models.{role}.history"),
            thinking=dict(merged.get("thinking", {})),
        )
    return specs


def load_config(path: str | Path | None = None, env: Mapping[str, str] | None = None) -> Config:
    """Read agnes.toml. Secrets and machine-specific paths come from the environment.

    ``AGNES_CONFIG``  path to agnes.toml (default: ./agnes.toml)
    ``AGNES_PERSONA`` path to the persona file (default: persona.md beside agnes.toml)
    ``AGNES_DATA``    directory holding the database (default: ./data)
    ``AGNES_BACKUPS`` directory holding snapshots of the database (default: ./backups)
    ``AGNES_API_KEY`` the key clients must present
    """
    env = os.environ if env is None else env
    path = Path(path or env.get("AGNES_CONFIG") or "agnes.toml")
    with open(path, "rb") as f:
        raw = tomllib.load(f)

    persona_path = Path(env.get("AGNES_PERSONA") or path.with_name("persona.md"))
    replies = _section(RepliesConfig, raw.get("replies", {}), "replies")
    _one_of(replies.length, LENGTHS, "replies.length")
    return Config(
        models=_models(raw.get("models", {}), env),
        server=_section(ServerConfig, raw.get("server", {}), "server"),
        memory=_section(MemoryConfig, raw.get("memory", {}), "memory"),
        power=_section(PowerConfig, raw.get("power", {}), "power"),
        web=_section(WebConfig, raw.get("web", {}), "web"),
        backup=_section(BackupConfig, raw.get("backup", {}), "backup"),
        replies=replies,
        api_key=env.get("AGNES_API_KEY") or None,
        data_dir=Path(env.get("AGNES_DATA") or "data"),
        backup_dir=Path(env.get("AGNES_BACKUPS") or "backups"),
        persona=persona_path.read_text(encoding="utf-8").strip(),
    )
