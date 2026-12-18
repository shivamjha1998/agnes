# Agnes: handoff

Written 2026-12-18. Backups of her memory and incognito chat were written and deployed that day; the rest of the code was last changed on 2026-12-01. Everything below was re-checked on the 18th unless a line says otherwise.

Agnes is a private AI companion for one person (the owner). She runs on the owner's HP ZGX Nano, a small NVIDIA GB10 machine at their home, and is reached from their other devices over Tailscale. The design rule everything hangs off is the owner's: **models get swapped as better ones appear, but what Agnes knows about them must survive every swap.**

## Start here

From this directory on the owner's Mac:

```
.venv/bin/pytest -q            # 322 tests, all passing
.venv/bin/agnes /status        # is the live Agnes awake, and when was her memory last copied? (read-only)
.venv/bin/agnes                # chat with the live Agnes from the terminal
.venv/bin/agnes -i             # the same, incognito: nothing from the chat is kept
.venv/bin/agnes /backup        # fetch a copy of her memory to ~/agnes-backups on this Mac
./deploy/deploy.sh             # ship this directory to the ZGX
./deploy/restore.sh            # list the copies kept on the ZGX; given a name or a file, put one back
```

The web page is at **https://zgx-8913.tailaa9eb1.ts.net/** from any device signed in to the owner's Tailscale account.

Read "Agreements with the owner" before touching the live system. The owner has been using the live Agnes since 2026-12-01 and she holds 39 remembered facts. On the 18th she held no conversations: 122 messages had been stored since the 1st and every conversation had been deleted before the first backup was taken. Who deleted them was not established; the owner has been asked.

## Where things stand

| Area | State |
|---|---|
| Text chat, streaming | Working, in daily use |
| Memory (facts learned from conversations) | Working; 39 facts on the 18th, and no stored conversations (see "Start here") |
| Terminal client (`agnes`) | Working |
| Web page (phone and desktop) | Working; the owner confirmed it on their iPhone |
| Internet access (search and read pages) | Working as of 2026-12-01 |
| Yielding the machine to the other model server | Working as of 2026-12-01 |
| Replies cut off mid-sentence | Fixed 2026-12-01. On 2026-12-18 the owner said they think it is fixed |
| Voice, iOS app | Not started. The owner said text first, voice later |
| Version control | A git repository with `origin` on GitHub, set up by the owner on 2026-12-18. The repository is public. The backup and incognito work was committed and pushed to `main` that day, at the owner's request |
| Backups of her memory | Working since 2026-12-18. Daily on the ZGX by herself; on the Mac only when `agnes /backup` is run. One copy in each place so far |
| Incognito chat | Working since 2026-12-18, on the web page and in the terminal client. Checked live with one throwaway message. The owner has not tried it yet |

## How it fits together

```
phone / Mac browser ──https──▶ Tailscale Serve (:443 on the ZGX) ─┐
terminal client ──http :8787 over Tailscale──────────────────────┤
                                                                  ▼
                                        agnes-core  (this repo, FastAPI, port 8787)
                                          ├─ memory: SQLite file in ~/agnes-data
                                          ├─ daily copies of it in ~/agnes-backups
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
| [src/agnes/backup.py](src/agnes/backup.py) | Copies of her memory: taking one, checking it, thinning out old ones, putting one back |
| [src/agnes/power.py](src/agnes/power.py) | The "governor": loads and unloads her model depending on the other server's activity |
| [src/agnes/web.py](src/agnes/web.py) | Search and page reading, with the safety limits |
| [src/agnes/tailnet.py](src/agnes/tailnet.py) | Asks Tailscale which account a connecting device belongs to |
| [src/agnes/cli.py](src/agnes/cli.py) | The terminal client |
| [src/agnes/web/](src/agnes/web/) | The web page: plain HTML, CSS and JavaScript, no build step |
| [deploy/](deploy/) | Dockerfile, compose file, deploy script, restore script, search engine settings |

## On the ZGX

HP ZGX Nano G1n: NVIDIA GB10, 121 GB of memory shared between CPU and GPU, Ubuntu 24.04 on ARM. Hostname `zgx-8913.local`, Tailscale name `zgx-8913.tailaa9eb1.ts.net`. User `bob` is in the docker group, so Docker needs no sudo.

| Thing | Where | Notes |
|---|---|---|
| Her memory | `~/agnes-data/agnes.db` | **Irreplaceable.** Outside the code directory on purpose |
| Copies of her memory | `~/agnes-backups/` | One a day, taken by `agnes-core`. On the same disk as the memory itself |
| API key | `~/agnes-data/agnes.env` | Created by the first deploy. Not backed up: a fresh deploy makes a new one |
| Code copy | `~/agnes/` | Overwritten by every deploy; disposable |
| `agnes-core` | host network, port 8787 | Rebuilt and recreated by every deploy |
| `agnes-ollama` | `ollama/ollama:0.40.18`, 127.0.0.1:11434 | Model `huihui_ai/Qwen3.8-abliterated:27b`, 17 GB, context 32,768 |
| `agnes-searxng` | 127.0.0.1:8888 | Version pinned in the compose file |
| `vllm-server` | port 8000, model `qwen3.8-27b` | **The owner's other service. Not part of Agnes. Do not modify or restart it** |
| Tailscale Serve | https on 443 → 127.0.0.1:8787 | Set up once with `sudo tailscale serve --bg 8787`; survives reboots |

On the Mac, `~/.config/agnes/client.toml` holds the server address and API key for the terminal client, and `agnes /backup` keeps its copies of her memory in `~/agnes-backups`.

With her model and the other server both loaded, about 100 of 121 GB is in use (measured 2026-12-01). The other server reserves about 71 GB on its own.

## Agreements with the owner

These came from the owner directly and are not negotiable without asking them.

- **Write complete, tested code.** They do not want stubs to fill in.
- **She is a "companion", never a "butler".** A test fails if that word appears in her persona.
- **Agnes stays separate from the other model server.** She must not use its model or port 8000.
- **The other server has priority.** While it is in use her model is unloaded; she comes back 120 seconds after it goes quiet.
- **Never delete or overwrite `~/agnes-data`** without asking.
- **Do not test on their real data.** Test against a local stand-in (fake model, throwaway database). If a live check is unavoidable, send one throwaway message, delete that conversation immediately, and do not print or screenshot their conversations.
- **SSH uses a password that is not written down anywhere.** Ask the owner once per session and offer "for this session". Never store it. (On 2026-12-18 the Mac logged in to the ZGX by key, with no password asked. If a password prompt comes back, this still applies.)
- **Ask before using sudo** on the ZGX. It was approved once, for the Tailscale Serve setup only.
- **Say plainly what leaves the machine** whenever a new ability is added. Today that is web searches and page visits, and, when `agnes /backup` is run on one of the owner's machines, a copy of her whole memory to that machine.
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

**Agnes backs up her own memory; nothing on the ZGX is scheduled to do it for her.** Once a day (`[backup]` in agnes.toml) she saves a snapshot to `~/agnes-backups`, checks that it opens and is undamaged, and thins out old ones: the last of each of 14 days and of each of 12 months. Doing it inside `agnes-core` needs no sudo and no timer to keep alive, and it lets `/v1/status` and `agnes /status` say when the last one was taken and whether the latest attempt failed. A backup that fails silently was the thing to avoid.

**A snapshot is taken through SQLite, not by copying the file.** The newest messages sit in a separate log file beside the database until SQLite folds them in, so a copied `agnes.db` can be missing the latest conversation.

**The snapshots on the ZGX share a disk with the memory.** They cover a damaged database, a deleted `~/agnes-data` and a bad upgrade. They do not cover the disk failing. `agnes /backup` covers that: it downloads a fresh snapshot to the machine it is run on.

**The download needs the API key, even from the owner's own devices.** Everywhere else a device on the owner's Tailscale account gets in without the key. A link on any web page can make a browser fetch an address, and for this one that would leave her whole memory in the downloads of whichever device followed the link.

**Before a new version changes how the memory is laid out, the old memory is snapshotted, and Agnes refuses to start if that fails.** Changing the layout is the likeliest way for code to damage the memory. These snapshots are named `...-before-upgrade.db` and the newest five are kept.

**Restoring sets the current memory aside instead of deleting it.** `deploy/restore.sh` stops `agnes-core`, moves the database into `~/agnes-data/replaced-<time>/`, puts the chosen snapshot in its place and starts her again. Those `replaced-*` directories are never cleaned up automatically.

**An incognito chat is kept by the device, not by Agnes.** The page or the terminal holds the conversation and sends all of it with each message; `agnes-core` answers and writes nothing down: no conversation, no messages, no half-finished reply, and so nothing for her to learn from and nothing in a backup. Closing or reloading the page, leaving incognito, or quitting the terminal client ends the chat for good. That is the intent, and it also means an incognito chat cannot be picked up on another device.

**Incognito has its own address, `POST /v1/chat/incognito`,** not a switch on the ordinary one. An `agnes-core` too old to know the address refuses the message. With a switch, it would have ignored the switch and stored the conversation.

**In incognito she still knows the owner.** The facts she has already learned are in her instructions as usual, plus a note saying the chat is off the record so that she does not promise to remember anything from it. The note states a fact about the chat; her character is unchanged.

**Incognito changes what is kept, not what leaves the machine.** If she searches the web or opens a page during an incognito chat, that request goes out to the internet exactly as in an ordinary chat.

**What incognito does not reach.** The model server holds the latest prompt in working memory until the next reply or until the model is unloaded. That is how llama.cpp-based servers work and it was not measured here. Nothing is written to disk: after the live check, a made-up word from the test message appeared nowhere in the database, the backups, or the logs of `agnes-core` and `agnes-ollama`.

**A live check no longer has to touch her memory.** One incognito message exercises the model, the prompt and the streaming, and leaves nothing to delete.

**Drafting stays on.** Turning the model server's drafting feature off halved her speed (12.5 against 22 tokens a second) and did not stop the cut-offs.

## Open items

In rough order of importance.

1. **Nothing copies her memory off the ZGX on a schedule.** `agnes /backup` has to be run by hand on the Mac; it was run once, on 2026-12-18. Until it is run again the only up-to-date copies share a disk with the memory. The owner was offered a daily job on the Mac on the 18th and said to leave it as it is.
2. **All stored conversations were gone on 2026-12-18**, before any backup existed, so they cannot be brought back. If the owner did not delete them, find out what did before trusting anything else here.
3. **A restore has never been done on the ZGX.** The restore itself is tested, and was run for real on the Mac against a throwaway database. On the ZGX, `./deploy/restore.sh` has only listed the snapshots, which exercises the one-off container a restore runs in but not the stopping and starting of `agnes-core`. A restore replaces the live memory, so trying one needs the owner's say-so.
4. **Only the first day of daily snapshots has been seen.** The first was taken when the new code started. Look at `agnes /status` on a later day to see that the next one arrived.
5. **The GitHub repository is public, and this file is in it**, including what it says about the SSH password, the machine's names and port 8000. That has been so since the owner's first commit. The owner was told on 2026-12-18. No key or password is in the repository.
6. **The web page says nothing about backups.** Only `agnes /status` does.
7. **Replies to big questions may now run long.** After the fix, test replies to one heavy question ran 1,800 to 3,800 characters, against 1,300 to 1,900 before. Her persona asks for brevity. The owner was told and has not said whether they want it tuned.
8. **Short replies with no final punctuation** (such as "ok") trigger a needless resume attempt, costing a second or two.
9. **No browser tests in the repo.** The page, incognito included, was checked by driving a real browser against a stand-in server, using throwaway scripts that were not kept. Incognito on the live page has not been opened in a browser; the live check went through the terminal client, and the live server was seen to serve the new page files.
10. **The other server's port 8000 answers anyone on the home Wi-Fi without a key.** The owner was told twice and left it; it is their service.
11. **Some news search engines refuse the search service** from this address (Google News, DuckDuckGo News). Others cover for them.
12. **On the web page, "New chat" and "Incognito chat" are inside the sidebar**, so they are hidden while the sidebar is collapsed.
13. **An incognito chat on the web page is lost on reload**, including an accidental one. The page does not ask before leaving. Keeping it anywhere that survives a reload would mean storing it.
14. **Thinking is switched off** for speed. There is no way yet to ask her to think harder for one question.
15. **Newer Ollama exists** (0.40.23 on 2026-12-18); only 0.40.18 has been used. Qwen4, the model generation after hers, needs 0.40.21 or later; its uncensored build from the same publisher is `huihui_ai/Qwen4-abliterated` (35B, 36 GB at her current quality setting). Not tried.
16. **The Python docstrings were not all checked** against the owner's team conventions. Files written before those conventions were loaded were left as they were.

An empty file, `001.md`, was in this directory before any work began. It is the owner's and has not been touched.

## If you need to investigate the model's behaviour

Two things made the cut-off investigation possible:

- Ollama's `/api/chat` accepts `"_debug_render_only": true` and returns the exact prompt text it would give the model, without generating anything.
- The model runner inside `agnes-ollama` is a `llama-server` on a local port (visible in the container's process list). Its `/completion` endpoint takes a raw prompt and reports why generation stopped and the probability of each next token.

Do this kind of work on the ZGX only, print sizes rather than content, and expect Agnes to respond slowly to the owner while it runs.
