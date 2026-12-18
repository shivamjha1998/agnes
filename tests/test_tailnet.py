import httpx
import pytest

from agnes.tailnet import Tailnet

OWNER, SOMEONE_ELSE = 410935827200748, 555000111222333
MAC, SHARED_IN, TAGGED = "100.93.126.127", "100.70.1.2", "100.80.3.4"

STATUS = {
    "Self": {
        "UserID": OWNER,
        "DNSName": "zgx-8913.tailaa9eb1.ts.net.",
        "HostName": "ZGX-8913",
        "TailscaleIPs": ["100.76.33.35", "fd7a:115c:a1e0::e336:2124"],
    }
}
WHOIS = {
    MAC: {"Node": {"User": OWNER}, "UserProfile": {"ID": OWNER}},
    SHARED_IN: {"Node": {"User": SOMEONE_ELSE}, "UserProfile": {"ID": SOMEONE_ELSE}},
    TAGGED: {"Node": {"User": OWNER, "Tags": ["tag:server"]}, "UserProfile": {"ID": OWNER}},
}


class Daemon:
    """A stand-in for tailscaled's local API that counts what it is asked."""

    def __init__(self, status=STATUS):
        self.status = status
        self.asked: list[str] = []
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("tailscaled is not running")
        self.asked.append(request.url.path + ("?" + request.url.query.decode() if request.url.query else ""))
        if request.url.path == "/localapi/v0/status":
            return httpx.Response(200, json=self.status)
        address = request.url.params["addr"].rsplit(":", 1)[0].strip("[]")
        if address in WHOIS:
            return httpx.Response(200, json=WHOIS[address])
        return httpx.Response(404, text="no match for IP:port")


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def daemon():
    return Daemon()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def tailnet(daemon, clock):
    return Tailnet("unused", transport=httpx.MockTransport(daemon), ttl=60, clock=clock)


async def test_a_device_on_the_owners_account_is_recognised(tailnet):
    assert await tailnet.same_account(MAC) is True


async def test_a_device_shared_in_from_another_account_is_not(tailnet):
    assert await tailnet.same_account(SHARED_IN) is False


async def test_a_tagged_device_belongs_to_nobody(tailnet):
    assert await tailnet.same_account(TAGGED) is False


async def test_an_address_tailscale_does_not_know_is_not_the_owners(tailnet):
    assert await tailnet.same_account("192.168.1.50") is False


async def test_when_this_machine_is_tagged_no_device_shares_its_account(daemon, clock):
    daemon.status = {"Self": {**STATUS["Self"], "Tags": ["tag:server"]}}
    tailnet = Tailnet("unused", transport=httpx.MockTransport(daemon), clock=clock)
    assert await tailnet.same_account(MAC) is False


async def test_this_machines_tailscale_names_and_addresses_are_recognised(tailnet):
    for name in ("zgx-8913.tailaa9eb1.ts.net", "ZGX-8913.TAILAA9EB1.TS.NET", "zgx-8913", "100.76.33.35", "fd7a:115c:a1e0::e336:2124"):
        assert await tailnet.is_this_machine(name) is True
    for name in ("evil.example", "zgx-8913.local", "localhost", "100.93.126.127", ""):
        assert await tailnet.is_this_machine(name) is False


async def test_answers_are_remembered_for_a_while_then_asked_again(tailnet, daemon, clock):
    for _ in range(5):
        await tailnet.same_account(MAC)
        await tailnet.same_account(SHARED_IN)
    assert len(daemon.asked) == 3  # status once, whois once per device

    clock.now = 61
    await tailnet.same_account(MAC)
    assert len(daemon.asked) == 5  # status and that device's whois again


async def test_an_ipv6_address_is_asked_about_in_brackets(tailnet, daemon):
    await tailnet.same_account("fd7a:115c:a1e0::1")
    assert daemon.asked[-1].startswith("/localapi/v0/whois?addr=%5Bfd7a")


async def test_if_tailscale_cannot_be_asked_that_is_an_error_not_a_yes(tailnet, daemon):
    daemon.down = True
    with pytest.raises(httpx.HTTPError):
        await tailnet.same_account(MAC)
