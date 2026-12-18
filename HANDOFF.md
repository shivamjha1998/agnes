# Agnes: handoff

Written 2026-12-18. The code was last changed on 2026-12-01; everything below was re-checked on the 18th unless a line says otherwise.

Agnes is a private AI companion for one person (the owner). She runs on the owner's HP ZGX Nano, a small NVIDIA GB10 machine at their home, and is reached from their other devices over Tailscale. The design rule everything hangs off is the owner's: **models get swapped as better ones appear, but what Agnes knows about them must survive every swap.**

## Start here

From this directory on the owner's Mac:

```
.venv/bin/pytest -q            # 249 tests, all passing
.venv/bin/agnes /status        # is the live Agnes awake? (read-only)
.venv/bin/agnes                # chat with the live Agnes from the terminal
./deploy/deploy.sh             # ship this directory to the ZGX (asks for the SSH password once)
```

The web page is at **https://zgx-8913.tailaa9eb1.ts.net/** from any device signed in to the owner's Tailscale account.

Read "Agreements with the owner" before touching the live system. The owner has been using the live Agnes daily since 2026-12-01 and she now holds 39 remembered facts and real conversations.

## Where things stand

| Area | State |
|---|---|
| Text chat, streaming | Working, in daily use |
| Memory (facts learned from conversations) | Working; 39 facts on the 18th |
| Terminal client (`agnes`) | Working |
| Web page (phone and desktop) | Working; the owner confirmed it on their iPhone |
| Internet access (search and read pages) | Working as of 2026-12-01 |
| Yielding the machine to the other model server | Working as of 2026-12-01 |
| Replies cut off mid-sentence | Fixed 2026-12-01; the owner has not yet confirmed it in use |
| Voice, iOS app | Not started. The owner said text first, voice later |
| Version control | **None.** This directory is not a git repository |
| Backups of her memory | **None set up** |

## How it fits together

```
phone / Mac browser ──https──▶ Tailscale Serve (:443 on the ZGX) ─┐
terminal client ──http :8787 over Tailscale──────────────────────┤
                                                                  ▼
                                        agnes-core  (this repo, FastAPI, port 8787)
                                          ├─ memory: SQLite file in ~/agnes-data
                                          ├─ agnes-ollama   her model, 127.0.0.1:11434
                                          ├─ agnes-searxng  her search engine, 127.0.0.1:8888
                                          └─ reads usage counters of vllm-server (:8000), which is NOT ours
```

Clients only ever talk to `agnes-core`. It builds the prompt from the database on every reply (persona, facts, conversation), so a different model can be dropped in and still be Agnes.

| File | What it does |
|---|---|
| [agnes.toml](agnes.toml) | All settings. Which model plays which role, power rule, web access. Start here to change behaviour |
| [persona.md](persona.md) | Her character, as plain text given to the model |
| [src/agnes/app.py](src/agnes/app.py) | The HTTP API, who is let in, the chat endpoint |
| [src/agnes/agent.py](src/agnes/agent.py) | One reply: runs lookups between model turns, and resumes a reply the model ended mid-sentence |
| [src/agnes/llm.py](src/agnes/llm.py) | Client for any OpenAI-compatible chat endpoint, including tool calls |
| [src/agnes/prompt.py](src/agnes/prompt.py) | Turns persona, facts and history into what the model reads |
| [src/agnes/store.py](src/agnes/store.py) | SQLite: conversations, messages, facts. Has numbered migrations |
| [src/agnes/memory.py](src/agnes/memory.py) | After a conversation pauses, asks the model what is worth remembering |
| [src/agnes/power.py](src/agnes/power.py) | The "governor": loads and unloads her model depending on the other server's activity |
| [src/agnes/web.py](src/agnes/web.py) | Search and page reading, with the safety limits |
| [src/agnes/tailnet.py](src/agnes/tailnet.py) | Asks Tailscale which account a connecting device belongs to |
| [src/agnes/cli.py](src/agnes/cli.py) | The terminal client |
| [src/agnes/web/](src/agnes/web/) | The web page: plain HTML, CSS and JavaScript, no build step |
| [deploy/](deploy/) | Dockerfile, compose file, deploy script, search engine settings |

## On the ZGX

HP ZGX Nano G1n: NVIDIA GB10, 121 GB of memory shared between CPU and GPU, Ubuntu 24.04 on ARM. Hostname `zgx-8913.local`, Tailscale name `zgx-8913.tailaa9eb1.ts.net`. User `bob` is in the docker group, so Docker needs no sudo.

| Thing | Where | Notes |
|---|---|---|
| Her memory | `~/agnes-data/agnes.db` | **Irreplaceable.** Outside the code directory on purpose |
| API key | `~/agnes-data/agnes.env` | Created by the first deploy |
| Code copy | `~/agnes/` | Overwritten by every deploy; disposable |
| `agnes-core` | host network, port 8787 | Rebuilt and recreated by every deploy |
| `agnes-ollama` | `ollama/ollama:0.40.18`, 127.0.0.1:11434 | Model `huihui_ai/Qwen3.8-abliterated:27b`, 17 GB, context 32,768 |
| `agnes-searxng` | 127.0.0.1:8888 | Version pinned in the compose file |
| `vllm-server` | port 8000, model `qwen3.8-27b` | **The owner's other service. Not part of Agnes. Do not modify or restart it** |
| Tailscale Serve | https on 443 → 127.0.0.1:8787 | Set up once with `sudo tailscale serve --bg 8787`; survives reboots |

On the Mac, `~/.config/agnes/client.toml` holds the server address and API key for the terminal client.

With her model and the other server both loaded, about 100 of 121 GB is in use (measured 2026-12-01). The other server reserves about 71 GB on its own.

## Agreements with the owner

These came from the owner directly and are not negotiable without asking them.

- **Write complete, tested code.** They do not want stubs to fill in.
- **She is a "companion", never a "butler".** A test fails if that word appears in her persona.
- **Agnes stays separate from the other model server.** She must not use its model or port 8000.
- **The other server has priority.** While it is in use her model is unloaded; she comes back 120 seconds after it goes quiet.
- **Never delete or overwrite `~/agnes-data`** without asking.
- **Do not test on their real data.** Test against a local stand-in (fake model, throwaway database). If a live check is unavoidable, send one throwaway message, delete that conversation immediately, and do not print or screenshot their conversations.
- **SSH uses a password that is not written down anywhere.** Ask the owner once per session and offer "for this session". Never store it.
- **Ask before using sudo** on the ZGX. It was approved once, for the Tailscale Serve setup only.
- **Say plainly what leaves the machine** whenever a new ability is added. Today that is only web searches and page visits.
- **The look of any interface follows their site, https://jlpts.net**: paper background, 3px borders, hard offset shadows, flat colour fills, Zen Kaku Gothic New.
- They chose her personality ("teasing best friend") from four options. Changes to her character are theirs to decide.
- They declined, for now, to change the ZGX's weak SSH password. Do not raise it unprompted.

## Decisions worth knowing the reason for

**Model settings live in agnes.toml, never in code.** Code asks for a role (`chat`, `memory`); the file says which model plays it and what quirks it needs. Swapping the model is an edit there plus a deploy, which also downloads the model.

**Memory is plain text.** Conversations are stored verbatim and facts are short sentences. Nothing stored depends on a model, so a better model can re-read the conversations later.

**Who gets in.** Connections are accepted only from the ZGX itself and from Tailscale addresses. A request then needs either the API key or to come from a device on the owner's own Tailscale account, which `agnes-core` checks with the Tailscale daemon. Because that second route needs no secret, it also checks that the request names the ZGX's real Tailscale host and was not made by another website. A forwarded client address is believed only from the ZGX itself, which is how Tailscale Serve passes requests on. The tests in [tests/test_app.py](tests/test_app.py) spell each case out.

**https exists because the owner's iPhone refused plain http.** The terminal client still uses http on port 8787 directly.

**Web access is fenced in.** The model that decides what to fetch has just read text written by strangers. She can fetch only public addresses, and only links that a search returned or that the owner typed. The second rule stops a hostile page from getting her to "open" an address with private details packed into it.

**The conversation is given to the model as a transcript** (`history = "transcript"`), not as separate turns. This fixed replies that stopped mid-sentence. The cause took a long time to find, so in short:

- Qwen's own chat format puts an empty thinking block before each earlier assistant reply. With several in view, the model becomes inclined to end its reply at any point.
- Replaying one real conversation point with the standard layout, 13 of 114 generated replies stopped mid-sentence. With the transcript layout, 0 of 24 did. The deployed code then produced 10 complete replies out of 10.
- The unmodified Qwen on the other server showed the same behaviour, more strongly. So it is not caused by the uncensored variant, her persona, the web tools, the server's speculative "drafting" feature, or the connection. All of those were tested and ruled out.
- A trap for anyone re-measuring: checking the chance of "end of reply" only at points where a cut already happened flatters every alternative. Count cuts in fresh generations instead.

**A second safety net** (`continue_cut_replies = true`): if a reply still ends mid-sentence, the unfinished text is handed back and the model continues from that exact point. It is not used when the reply ran into the length limit.

**Drafting stays on.** Turning the model server's drafting feature off halved her speed (12.5 against 22 tokens a second) and did not stop the cut-offs.

## Open items

In rough order of importance.

1. **No version control.** Nothing here is committed anywhere. A `.gitignore` exists; `git init` has not been run because the owner had not asked for it.
2. **No backup of `~/agnes-data`.** One directory holds everything she knows.
3. **The cut-off fix is unconfirmed by the owner.** It was deployed at the end of the last session and they have not reported back.
4. **Replies to big questions may now run long.** After the fix, test replies to one heavy question ran 1,800 to 3,800 characters, against 1,300 to 1,900 before. Her persona asks for brevity. The owner was told and has not said whether they want it tuned.
5. **Short replies with no final punctuation** (such as "ok") trigger a needless resume attempt, costing a second or two.
6. **No browser tests in the repo.** The page was checked by driving a real browser against a stand-in server, using throwaway scripts that were not kept.
7. **The other server's port 8000 answers anyone on the home Wi-Fi without a key.** The owner was told twice and left it; it is their service.
8. **Some news search engines refuse the search service** from this address (Google News, DuckDuckGo News). Others cover for them.
9. **On the web page, "New chat" is inside the sidebar**, so it is hidden while the sidebar is collapsed.
10. **Thinking is switched off** for speed. There is no way yet to ask her to think harder for one question.
11. **Newer Ollama exists** (0.40.19); only 0.40.18 has been used.
12. **The Python docstrings were not all checked** against the owner's team conventions. Files written before those conventions were loaded were left as they were.

An empty file, `001.md`, was in this directory before any work began. It is the owner's and has not been touched.

## If you need to investigate the model's behaviour

Two things made the cut-off investigation possible:

- Ollama's `/api/chat` accepts `"_debug_render_only": true` and returns the exact prompt text it would give the model, without generating anything.
- The model runner inside `agnes-ollama` is a `llama-server` on a local port (visible in the container's process list). Its `/completion` endpoint takes a raw prompt and reports why generation stopped and the probability of each next token.

Do this kind of work on the ZGX only, print sizes rather than content, and expect Agnes to respond slowly to the owner while it runs.
