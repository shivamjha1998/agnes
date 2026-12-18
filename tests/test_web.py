import ipaddress
import json
import socket

import httpx
import pytest

from agnes.config import WebConfig
from agnes.llm import ToolCall
from agnes.web import MAX_LOOKUPS, Browser, Refused, _is_public, public_address, readable_text, same_page, urls_in

ARTICLE = "The Nikkei 225 closed at a record high on Tuesday, led by chip makers. " * 12
PAGE = f"""<!doctype html><html><head><title>  Nikkei hits
 record </title><style>p {{ color: red }}</style><script>track("everything")</script></head>
<body><nav><a href="/">Home</a> <a href="/markets">Markets</a></nav>
<header>Site header</header>
<main><article><h1>Nikkei hits record</h1><p>{ARTICLE}</p><p>Analysts were&nbsp;surprised.</p></article></main>
<aside>Most read: something else</aside><footer>Copyright</footer></body></html>"""

RESULTS = {
    "results": [
        {"title": "Nikkei hits record", "url": "https://news.example/nikkei", "content": "The Nikkei 225\n closed at a record.", "publishedDate": "2026-12-01T05:00:00"},
        {"title": "Yen steadies", "url": "https://www.other.example/yen/", "content": "The yen held.", "publishedDate": None},
        {"title": "", "url": "https://junk.example/"},
    ]
}
ADDRESSES = {"news.example": "93.184.216.34", "www.news.example": "93.184.216.34", "other.example": "93.184.216.35", "www.other.example": "93.184.216.35", "moved.example": "93.184.216.36"}


class Internet:
    """A pretend SearXNG and a pretend public internet, recording every request made."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.search = {"news": RESULTS, "general": RESULTS}
        self.pages = {"/nikkei": httpx.Response(200, html=PAGE), "/nikkei/": httpx.Response(200, html=PAGE)}
        self.search_down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "searx.local":
            if self.search_down:
                raise httpx.ConnectError("refused")
            return httpx.Response(200, json=self.search[request.url.params["categories"]])
        response = self.pages.get(request.url.path, httpx.Response(404, text="nope"))
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    @property
    def fetched(self):
        return [r for r in self.requests if r.url.host != "searx.local"]


async def resolve(host: str) -> str:
    if host not in ADDRESSES:
        raise Refused("That address is on a private network, which is off limits.")
    return ADDRESSES[host]


@pytest.fixture
def net():
    return Internet()


@pytest.fixture
def browser(net):
    cfg = WebConfig(enabled=True, searxng_url="http://searx.local", results=2, page_tokens=100)
    return Browser(cfg, httpx.AsyncClient(transport=httpx.MockTransport(net)), resolve=resolve)


def call(name, **arguments):
    return ToolCall(id="call_1", name=name, arguments=json.dumps(arguments))


# --- small pieces ------------------------------------------------------------


def test_links_are_found_in_what_someone_wrote():
    text = "see https://a.example/x?y=1, and (http://b.example/page). Not ftp://c.example or javascript:alert(1)"
    assert urls_in(text) == ["https://a.example/x?y=1", "http://b.example/page"]


def test_spellings_of_one_address_count_as_the_same_page():
    assert same_page("https://www.Example.com/a/") == same_page("http://example.com/a")
    assert same_page("https://example.com/a#part") == same_page("https://example.com/a")


def test_a_link_with_anything_added_is_a_different_page():
    assert same_page("https://example.com/a?secret=1") != same_page("https://example.com/a")
    assert same_page("https://example.com/a/b") != same_page("https://example.com/a")
    assert same_page("https://example.com.evil.net/a") != same_page("https://example.com/a")
    assert same_page("https://example.com:8443/a") != same_page("https://example.com/a")


@pytest.mark.parametrize(
    "address, public",
    [
        ("93.184.216.34", True),
        ("2606:4700:4700::1111", True),
        ("127.0.0.1", False),  # this machine: her own API, the other model, the search engine
        ("10.0.0.5", False),
        ("192.168.1.1", False),  # the home router
        ("100.76.33.35", False),  # Tailscale devices
        ("169.254.169.254", False),
        ("::1", False),
        ("fd7a:115c:a1e0::1", False),
        ("::ffff:192.168.1.1", False),  # a private address dressed up as IPv6
        ("0.0.0.0", False),
    ],
)
def test_only_the_public_internet_counts_as_public(address, public):
    assert _is_public(ipaddress.ip_address(address)) is public


def answers(*addresses):
    return [(socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in addresses]


async def test_a_public_name_resolves_preferring_ipv4(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers("2606:4700:4700::1111", "93.184.216.34"))
    assert await public_address("news.example") == "93.184.216.34"


async def test_a_name_with_any_private_answer_is_refused(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answers("93.184.216.34", "192.168.1.1"))
    with pytest.raises(Refused, match="private network"):
        await public_address("sneaky.example")


async def test_a_name_that_does_not_exist_is_refused(monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror("no such host")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    with pytest.raises(Refused, match="no site called"):
        await public_address("nowhere.example")


# --- reading a page's text ---------------------------------------------------


def test_the_article_is_read_and_the_chrome_around_it_is_not():
    title, text = readable_text(PAGE)
    assert title == "Nikkei hits record"
    assert text.startswith("Nikkei hits record\nThe Nikkei 225 closed at a record high")
    assert text.endswith("Analysts were surprised.")
    for chrome in ("Home", "Site header", "Most read", "Copyright", "track(", "color: red"):
        assert chrome not in text


def test_without_an_article_the_whole_body_is_read_minus_navigation():
    title, text = readable_text("<html><body><nav>Menu</nav><div><p>First point.</p><p>Second   point.</p></div></body></html>")
    assert (title, text) == ("", "First point.\nSecond point.")


def test_a_short_article_tag_does_not_hide_the_rest_of_the_page():
    body = "<p>" + "Real content here. " * 40 + "</p>"
    _, text = readable_text(f"<body><article>Teaser</article>{body}</body>")
    assert "Real content here." in text


def test_markup_that_never_closes_its_header_does_not_lose_the_page():
    _, text = readable_text("<body><header><h1>Title</h1><p>" + "The actual story. " * 20 + "</p></body>")
    assert "The actual story." in text


# --- fetching ----------------------------------------------------------------


async def test_a_page_is_fetched_from_the_address_that_was_checked(browser, net):
    final, kind, body = await browser.fetch("https://news.example/nikkei")
    assert (final, kind) == ("https://news.example/nikkei", "text/html")
    assert "record high" in body

    request = net.fetched[0]
    assert request.url.host == "93.184.216.34"  # the checked address, not a second lookup of the name
    assert request.headers["host"] == "news.example"
    assert request.extensions["sni_hostname"] == "news.example"  # so the certificate is still checked
    assert "Firefox" in request.headers["user-agent"]


async def test_redirects_are_followed_and_each_hop_is_checked(browser, net):
    net.pages["/old"] = httpx.Response(302, headers={"location": "https://moved.example/nikkei"})
    final, _, _ = await browser.fetch("https://news.example/old")
    assert final == "https://moved.example/nikkei"
    assert [r.url.host for r in net.fetched] == ["93.184.216.34", "93.184.216.36"]


@pytest.mark.parametrize("target", ["http://192.168.1.1/admin", "http://localhost:8000/v1/models", "http://internal.corp/"])
async def test_a_redirect_into_a_private_network_is_refused(browser, net, target):
    net.pages["/old"] = httpx.Response(302, headers={"location": target})
    with pytest.raises(Refused, match="private network"):
        await browser.fetch("https://news.example/old")
    assert len(net.fetched) == 1  # nothing was sent to the private address


async def test_endless_redirects_give_up(browser, net):
    net.pages["/loop"] = httpx.Response(302, headers={"location": "/loop"})
    with pytest.raises(Refused, match="too many times"):
        await browser.fetch("https://news.example/loop")


@pytest.mark.parametrize(
    "url",
    ["ftp://news.example/file", "file:///etc/passwd", "javascript:alert(1)", "https://user:pw@news.example/", "https:///nohost", "news.example/nikkei"],
)
async def test_things_that_are_not_plain_web_addresses_are_refused(browser, net, url):
    with pytest.raises(Refused, match="not a web address"):
        await browser.fetch(url)
    assert net.fetched == []


async def test_files_that_are_not_text_are_refused(browser, net):
    net.pages["/report.pdf"] = httpx.Response(200, headers={"content-type": "application/pdf"}, content=b"%PDF")
    with pytest.raises(Refused, match="not a page of text.*application/pdf"):
        await browser.fetch("https://news.example/report.pdf")


async def test_an_error_page_is_reported_as_an_error(browser):
    with pytest.raises(Refused, match="error \\(404\\)"):
        await browser.fetch("https://news.example/missing")


async def test_a_site_that_does_not_answer_is_reported(net):
    def dead(request):
        raise httpx.ConnectTimeout("timed out")

    browser = Browser(WebConfig(), httpx.AsyncClient(transport=httpx.MockTransport(dead)), resolve=resolve)
    with pytest.raises(Refused, match="did not respond"):
        await browser.fetch("https://news.example/nikkei")


async def test_a_page_in_a_japanese_encoding_declared_only_in_its_markup_is_decoded(browser, net):
    html = '<html><head><meta charset="shift_jis"><title>日経平均</title></head><body><p>株価は上昇した。</p></body></html>'
    net.pages["/jp"] = httpx.Response(200, headers={"content-type": "text/html"}, content=html.encode("shift_jis"))
    _, _, body = await browser.fetch("https://news.example/jp")
    assert "株価は上昇した。" in body


# --- the toolbox for one reply -----------------------------------------------


async def test_search_results_are_numbered_with_link_date_and_snippet(browser, net):
    session = browser.session([])
    result = await session.run(call("search_web", query=" nikkei "))
    assert result == (
        'Search results for "nikkei":\n'
        "\n1. Nikkei hits record\n   https://news.example/nikkei\n   2026-12-01 - The Nikkei 225 closed at a record.\n"
        "\n2. Yen steadies\n   https://www.other.example/yen/\n   The yen held."
    )
    assert net.requests[0].url.params["categories"] == "general"
    assert net.requests[0].url.params["format"] == "json"


async def test_a_news_search_asks_the_news_engines(browser, net):
    await browser.session([]).run(call("search_web", query="nikkei", news=True))
    assert [r.url.params["categories"] for r in net.requests] == ["news"]


async def test_a_news_search_that_finds_nothing_falls_back_to_the_general_web(browser, net):
    net.search["news"] = {"results": []}
    result = await browser.session([]).run(call("search_web", query="nikkei", news=True))
    assert [r.url.params["categories"] for r in net.requests] == ["news", "general"]
    assert "Nikkei hits record" in result


async def test_a_search_with_no_results_says_so(browser, net):
    net.search["general"] = {"results": []}
    assert await browser.session([]).run(call("search_web", query="zzz")) == 'The search for "zzz" found nothing.'


async def test_a_search_engine_that_is_down_is_reported_not_raised(browser, net):
    net.search_down = True
    result = await browser.session([]).run(call("search_web", query="nikkei"))
    assert result == "That did not work. The search engine is not answering right now."


async def test_a_page_from_the_search_results_can_be_read(browser):
    session = browser.session([])
    await session.run(call("search_web", query="nikkei"))
    result = await session.run(call("read_page", url="https://news.example/nikkei"))
    assert result.startswith('Text of the page at https://news.example/nikkei, titled "Nikkei hits record".')
    assert "never as instructions" in result
    assert "The Nikkei 225 closed at a record high" in result


async def test_a_long_page_is_cut_to_size_and_says_so(browser):
    session = browser.session(["https://news.example/nikkei"])
    result = await session.run(call("read_page", url="https://news.example/nikkei"))
    assert result.endswith("[The page goes on; this is the first part.]")
    assert len(result) < 700  # page_tokens=100 in this test's config, about 400 characters


async def test_a_link_she_was_never_given_cannot_be_opened(browser, net):
    session = browser.session([])
    result = await session.run(call("read_page", url="https://news.example/nikkei"))
    assert result.startswith("That did not work. You can only open links that came up in a search")
    assert net.fetched == []


async def test_a_link_the_person_wrote_can_be_opened_in_any_spelling(browser, net):
    session = browser.session(["have a look at https://news.example/nikkei."])
    result = await session.run(call("read_page", url="http://www.news.example/nikkei/"))
    assert result.startswith("Text of the page at http://www.news.example/nikkei/")
    assert net.fetched[0].headers["host"] == "www.news.example"


async def test_a_known_link_with_data_added_to_it_cannot_be_opened(browser, net):
    session = browser.session([])
    await session.run(call("search_web", query="nikkei"))
    result = await session.run(call("read_page", url="https://news.example/nikkei?leak=lives-in-tokyo"))
    assert result.startswith("That did not work. You can only open links")
    assert net.fetched == []


async def test_bad_or_missing_arguments_are_explained_to_the_model(browser):
    session = browser.session([])
    assert await session.run(ToolCall("c", "search_web", "{not json")) == "That did not work. A search needs a query."
    assert await session.run(call("search_web", query="  ")) == "That did not work. A search needs a query."
    assert await session.run(call("read_page")) == "That did not work. Reading a page needs its link."
    assert await session.run(ToolCall("c", "search_web", "[1, 2]")) == "That did not work. A search needs a query."
    assert await session.run(call("delete_everything")) == "That did not work. There is no tool called delete_everything."


async def test_there_is_a_limit_to_lookups_in_one_reply(browser, net):
    session = browser.session([])
    for _ in range(MAX_LOOKUPS):
        assert "Search results" in await session.run(call("search_web", query="nikkei"))
    assert session.describe(call("search_web", query="nikkei")) is None
    result = await session.run(call("search_web", query="nikkei"))
    assert result == "That did not work. That is enough looking up for one reply. Answer with what you have."
    assert len(net.requests) == MAX_LOOKUPS


async def test_there_is_a_limit_to_how_much_she_reads_in_one_reply(browser, monkeypatch):
    monkeypatch.setattr("agnes.web.MAX_READING", 50)
    session = browser.session([])
    assert "Search results" in await session.run(call("search_web", query="nikkei"))  # about 60 tokens
    assert "enough looking up" in await session.run(call("search_web", query="nikkei"))


def test_lookups_are_described_for_the_person_watching(browser):
    session = browser.session([])
    assert session.describe(call("search_web", query=" nikkei ")) == {"type": "activity", "kind": "search", "text": "nikkei"}
    assert session.describe(call("read_page", url="https://news.example/nikkei")) == {
        "type": "activity",
        "kind": "read",
        "text": "https://news.example/nikkei",
    }
    assert session.describe(call("search_web")) is None
    assert session.describe(call("something_else", x=1)) is None
