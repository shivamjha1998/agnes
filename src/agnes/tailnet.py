"""Recognising the owner's devices by asking the Tailscale daemon on this machine.

An address is only as good as the network it arrived on. Tailscale authenticates the
sender of everything that reaches a 100.x address, so an answer from here can stand in
for a login, but only for a client address the caller has already confirmed is in a
Tailscale range.
"""

from __future__ import annotations

import time

import httpx


class Tailnet:
    def __init__(self, socket_path: str, *, transport=None, ttl: float = 60, clock=time.monotonic):
        self._http = httpx.AsyncClient(
            transport=transport or httpx.AsyncHTTPTransport(uds=socket_path),
            base_url="http://local-tailscaled.sock",
            timeout=5,
        )
        self._ttl = ttl
        self._clock = clock
        self._machine: tuple[float, int | None, frozenset[str]] | None = None
        self._devices: dict[str, tuple[float, bool]] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _this_machine(self) -> tuple[int | None, frozenset[str]]:
        """This machine's Tailscale user and the names it answers to.

        The user is None for a tagged machine: tags replace the owner, so nobody's
        devices count as "the same account".
        """
        if self._machine and self._clock() - self._machine[0] < self._ttl:
            return self._machine[1], self._machine[2]
        response = await self._http.get("/localapi/v0/status")
        response.raise_for_status()
        me = response.json()["Self"]
        user = None if me.get("Tags") else me["UserID"]
        names = frozenset(
            name.lower()
            for name in (me["DNSName"].rstrip("."), me["HostName"], *me.get("TailscaleIPs", []))
        )
        self._machine = (self._clock(), user, names)
        return user, names

    async def is_this_machine(self, hostname: str) -> bool:
        """Is this one of the names or addresses Tailscale gives this machine?"""
        _, names = await self._this_machine()
        return hostname.lower() in names

    async def same_account(self, address: str) -> bool:
        """Is this address a device signed in to the same Tailscale account as this machine?

        False for devices shared in from another account and for tagged devices.
        Raises httpx.HTTPError if the Tailscale daemon can't be asked.
        """
        cached = self._devices.get(address)
        if cached and self._clock() - cached[0] < self._ttl:
            return cached[1]
        owner, _ = await self._this_machine()
        endpoint = f"[{address}]:1" if ":" in address else f"{address}:1"
        response = await self._http.get("/localapi/v0/whois", params={"addr": endpoint})
        if response.status_code == 404:  # not a Tailscale address at all
            same = False
        else:
            response.raise_for_status()
            who = response.json()
            same = (
                owner is not None
                and not who["Node"].get("Tags")
                and who["UserProfile"]["ID"] == owner
            )
        self._devices[address] = (self._clock(), same)
        return same
