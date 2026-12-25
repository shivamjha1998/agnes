"use strict";

const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const LENGTHS = ["short", "medium", "long"];

const state = {
  conversationId: null,
  // An incognito conversation exists only here, in `unsaved`, and is sent whole with
  // each message. Leaving it, or reloading the page, is the end of it.
  incognito: false,
  unsaved: [],
  conversations: [],
  status: null, // the server's last word on whether Agnes is awake; null when unreachable
  reply: null, // AbortController of the reply being received
  key: readStored("agnes-key"),
  think: readStored("agnes-think") === "on",
  length: LENGTHS.find((length) => length === readStored("agnes-length")) || null, // null: whatever the server is set to
};

class NeedsKey extends Error {}
class Unreachable extends Error {}

function readStored(name) {
  try {
    return localStorage.getItem(name);
  } catch {
    return null;
  }
}

function store(name, value) {
  try {
    localStorage.setItem(name, value);
  } catch {
    // private browsing: the setting simply lasts for this visit only
  }
}

// --- talking to the server ---------------------------------------------------

async function request(path, options = {}) {
  const headers = {};
  if (options.body) headers["Content-Type"] = "application/json";
  if (state.key) headers.Authorization = `Bearer ${state.key}`;
  let response;
  try {
    response = await fetch(path, { ...options, headers });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Unreachable();
  }
  if (response.status === 401) {
    askForKey();
    throw new NeedsKey();
  }
  return response;
}

async function problemIn(response) {
  try {
    const detail = (await response.json()).detail;
    return typeof detail === "string" ? detail : `Request failed (${response.status}).`;
  } catch {
    return `Request failed (${response.status}).`;
  }
}

async function call(path, method = "GET", body) {
  const response = await request(path, { method, body: body === undefined ? undefined : JSON.stringify(body) });
  if (!response.ok) throw new Error(await problemIn(response));
  return response.json();
}

// Runs something the user asked for and tells them if it didn't work.
async function attempt(action) {
  try {
    return await action();
  } catch (error) {
    if (error instanceof NeedsKey) return undefined;
    alert(error instanceof Unreachable ? UNREACHABLE : error.message);
    return undefined;
  }
}

// --- status: is she awake? -----------------------------------------------------

const UNREACHABLE = "Can't reach Agnes. Check that Tailscale is connected on this device.";

function seconds(count) {
  return count >= 90 ? `${Math.round(count / 60)} minutes` : `${count} seconds`;
}

function describe(status) {
  if (!status) return { pill: "Unreachable", tone: "bad", text: UNREACHABLE };
  const other = status.other_model?.name || "the other model";
  if (status.state === "awake") {
    const keptOn = status.mode === "on" && status.other_model;
    return { pill: keptOn ? "Awake · kept on" : "Awake", tone: "awake", text: "Agnes is awake." };
  }
  if (status.state === "waking" || status.state === "starting") {
    return { pill: "Waking up", tone: "waking", text: "Agnes is waking up." };
  }
  if (status.state === "unavailable") {
    return { pill: "Unreachable", tone: "bad", text: "Agnes's model server isn't responding." };
  }
  if (status.mode === "off") {
    return { pill: "Asleep", tone: "asleep", text: "Agnes is switched off.", wake: "Wake her" };
  }
  if (status.state === "yielding") {
    return { pill: "Going to sleep", tone: "asleep", text: `Agnes is going to sleep because ${other} is in use.`, wake: "Wake her anyway" };
  }
  if (status.other_model?.busy) {
    return { pill: "Asleep", tone: "asleep", text: `Agnes is asleep while ${other} is in use.`, wake: "Wake her anyway" };
  }
  if (status.wakes_in != null) {
    return { pill: "Asleep", tone: "asleep", text: `Agnes is asleep. ${other} was just in use, so she wakes in about ${seconds(status.wakes_in)}.`, wake: "Wake her now" };
  }
  return { pill: "Asleep", tone: "asleep", text: "Agnes is asleep.", wake: "Wake her" };
}

function showStatus() {
  const told = describe(state.status);
  $("status").textContent = told.pill;
  $("status").dataset.tone = told.tone;

  const awake = told.tone === "awake";
  $("notice").hidden = awake;
  $("notice-text").textContent = told.text;
  $("notice-wake").hidden = !told.wake;
  $("notice-wake").textContent = told.wake || "";

  $("power-text").textContent = told.text;
  $("power-model").textContent = state.status ? `Model: ${state.status.model}` : "";
  $("power-modes").hidden = !state.status?.other_model;
  if (state.status?.other_model) {
    const other = state.status.other_model.name || "the other model";
    $("power-auto").textContent = `Automatic: sleeps while ${other} is in use`;
    for (const radio of document.querySelectorAll('input[name="mode"]')) radio.checked = radio.value === state.status.mode;
  }
  showOptions();
}

function canThink() {
  return Boolean(state.status?.thinking);
}

function showOptions() {
  $("think").hidden = !canThink();
  $("think").setAttribute("aria-pressed", String(state.think));
  const length = state.length || state.status?.length || "medium";
  for (const radio of document.querySelectorAll('input[name="length"]')) radio.checked = radio.value === length;
}

async function refreshStatus() {
  try {
    state.status = await call("/v1/status");
  } catch (error) {
    if (error instanceof NeedsKey) return;
    state.status = null;
  }
  showStatus();
}

async function setMode(mode) {
  await attempt(() => call("/v1/power", "POST", { mode }));
  // Loading or unloading the model takes a moment; look again once it has had time.
  await refreshStatus();
  for (const wait of [1500, 4000]) setTimeout(refreshStatus, wait);
}

// --- the conversation on screen ----------------------------------------------------

function nearBottom() {
  const thread = $("thread");
  return thread.scrollHeight - thread.scrollTop - thread.clientHeight < 120;
}

function scrollToBottom() {
  $("thread").scrollTop = $("thread").scrollHeight;
}

function addMessage(role, text) {
  const bubble = document.createElement("div");
  bubble.className = `msg ${role === "user" ? "user" : "agnes"}`;
  setText(bubble, role, text);
  $("messages").append(bubble);
  $("welcome").hidden = true;
  return bubble;
}

function setText(bubble, role, text) {
  if (role === "user") bubble.textContent = text;
  else bubble.replaceChildren(renderMarkdown(text));
}

function showConversation(messages) {
  $("messages").replaceChildren();
  $("welcome").hidden = messages.length > 0;
  for (const message of messages) addMessage(message.role, message.content);
  scrollToBottom();
}

function showConversations() {
  const items = state.conversations.map((conversation) => {
    const open = document.createElement("button");
    open.className = "conv-open";
    open.type = "button";
    open.textContent = conversation.title || "New conversation";
    if (conversation.id === state.conversationId) open.setAttribute("aria-current", "true");
    open.addEventListener("click", () => {
      location.hash = `#/c/${conversation.id}`;
      closeSide();
    });

    const remove = document.createElement("button");
    remove.className = "conv-delete";
    remove.type = "button";
    remove.setAttribute("aria-label", `Delete "${open.textContent}"`);
    remove.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 5l14 14M19 5L5 19"/></svg>';
    remove.addEventListener("click", () => deleteConversation(conversation));

    const item = document.createElement("li");
    item.className = "conv";
    item.append(open, remove);
    return item;
  });
  $("conversations").replaceChildren(...items);
  $("no-conversations").hidden = items.length > 0;
}

async function loadConversations() {
  try {
    state.conversations = await call("/v1/conversations?limit=100");
  } catch {
    return; // the status pill already says what's wrong
  }
  showConversations();
}

async function deleteConversation(conversation) {
  if (!confirm("Delete this conversation? What Agnes learned from it stays.")) return;
  const done = await attempt(() => call(`/v1/conversations/${conversation.id}`, "DELETE"));
  if (!done) return;
  if (conversation.id === state.conversationId) location.hash = "";
  await loadConversations();
}

function showIncognito() {
  $("incognito-strip").hidden = !state.incognito;
  $("incognito").setAttribute("aria-pressed", String(state.incognito));
}

// The address bar decides which conversation is open, so reload and back/forward work.
async function route() {
  if (state.reply) state.reply.abort();
  const incognito = location.hash === "#/incognito";
  const id = /^#\/c\/([\w-]+)$/.exec(location.hash)?.[1] || null;
  if (incognito ? state.incognito : id && id === state.conversationId) return;
  state.incognito = incognito;
  state.unsaved = [];
  state.conversationId = id;
  showIncognito();
  if (!id) {
    showConversation([]);
  } else {
    try {
      showConversation((await call(`/v1/conversations/${id}`)).messages);
    } catch (error) {
      if (error instanceof NeedsKey) return;
      location.hash = ""; // it no longer exists
      return;
    }
  }
  showConversations();
}

// --- sending --------------------------------------------------------------------

async function readEvents(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer += decoder.decode(value, { stream: true });
    let end;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      for (const line of buffer.slice(0, end).split("\n")) {
        if (line.startsWith("data: ")) onEvent(JSON.parse(line.slice(6)));
      }
      buffer = buffer.slice(end + 2);
    }
  }
}

// While a reply is still arriving, a bold or code span that has opened but not yet
// closed would flash its raw ** or ` on screen. This closes it, for display only.
function settle(text) {
  if ((text.match(/^\s*(`{3,}|~{3,})/gm) || []).length % 2) return text; // inside a code block
  text = text.replace(/(\*{1,2}|`)$/, ""); // a marker with nothing after it yet
  const line = text.slice(text.lastIndexOf("\n") + 1);
  if ((line.match(/`/g) || []).length % 2) return `${text}\``;
  if ((line.match(/\*\*/g) || []).length % 2) return `${text}**`;
  return text;
}

function lookingUp(event) {
  if (event.kind === "thinking") return "Thinking";
  if (event.kind === "read") {
    let site = event.text;
    try {
      site = new URL(event.text).hostname.replace(/^www\./, "");
    } catch {
      // not a well-formed address; show what she asked for
    }
    return `Reading ${site}`;
  }
  return `Searching the web: ${event.text}`;
}

function setReplying(replying) {
  $("send").textContent = replying ? "Stop" : "Send";
  $("send").classList.toggle("stop", replying);
}

async function send(text) {
  const mine = addMessage("user", text);
  const hers = addMessage("agnes", "");
  hers.classList.add("streaming");
  scrollToBottom();

  const reply = new AbortController();
  state.reply = reply;
  setReplying(true);

  const working = document.createElement("p");
  working.className = "working";
  working.setAttribute("role", "status");
  // Fixed now: if they leave incognito while she is still replying, the rest of
  // this reply belongs to the conversation that was dropped, not to the next one.
  const unsaved = state.incognito ? state.unsaved : null;
  let askedAt = null; // incognito: when the server took the message, once it has
  let said = "";
  let limited = false; // the reply ran into her length limit
  let problem = null;
  let refused = false; // she was asleep, so the server took nothing
  const giveUpWaking = Date.now() + 180_000;
  let drawing = false;
  const draw = () => {
    if (drawing) return;
    drawing = true;
    requestAnimationFrame(() => {
      drawing = false;
      const follow = nearBottom();
      if (state.reply === reply) setText(hers, "agnes", settle(said));
      if (follow) scrollToBottom();
    });
  };

  try {
    for (;;) {
      const response = await request(unsaved ? "/v1/chat/incognito" : "/v1/chat", {
        method: "POST",
        body: JSON.stringify({
          message: text,
          ...(unsaved ? { history: unsaved } : { conversation_id: state.conversationId }),
          think: state.think && canThink(),
          length: state.length || undefined,
        }),
        signal: reply.signal,
      });
      if (response.status === 503) {
        state.status = (await response.json()).detail;
        showStatus();
        const waking = state.status.state === "waking" || state.status.state === "starting";
        if (waking && Date.now() < giveUpWaking) {
          await sleep(2000);
          if (reply.signal.aborted) throw new DOMException("stopped", "AbortError");
          continue;
        }
        refused = true;
      } else if (!response.ok) {
        problem = await problemIn(response);
      } else {
        await readEvents(response, (event) => {
          if (event.type === "start") {
            if (unsaved) {
              askedAt = event.created_at;
            } else if (!state.conversationId) {
              state.conversationId = event.conversation_id;
              history.replaceState(null, "", `#/c/${event.conversation_id}`);
            }
          } else if (event.type === "delta") {
            if (working.dataset.kind === "thinking") working.remove(); // she has started to speak
            said += event.text;
            draw();
          } else if (event.type === "activity" && state.reply === reply) {
            const follow = nearBottom();
            working.dataset.kind = event.kind;
            working.textContent = lookingUp(event);
            hers.after(working);
            if (follow) scrollToBottom();
          } else if (event.type === "limit") {
            limited = true;
          } else if (event.type === "error") {
            problem = event.message;
          }
        });
      }
      break;
    }
  } catch (error) {
    if (error instanceof NeedsKey) refused = true;
    else if (error instanceof Unreachable) problem = UNREACHABLE;
    else if (error.name !== "AbortError") problem = "The connection to Agnes was lost.";
  }

  state.reply = null;
  setReplying(false);
  working.remove();
  hers.classList.remove("streaming");
  if (refused) {
    // Nothing was sent, so put the words back where they can be sent again.
    mine.remove();
    hers.remove();
    $("welcome").hidden = $("messages").childElementCount > 0;
    if (!$("input").value) $("input").value = text;
    resizeInput();
  } else {
    if (askedAt) {
      unsaved.push({ role: "user", content: text, created_at: askedAt });
      if (said) unsaved.push({ role: "assistant", content: said });
    }
    if (said) setText(hers, "agnes", said);
    else hers.remove();
    if (said && limited) {
      const note = document.createElement("p");
      note.className = "limit";
      note.setAttribute("role", "status");
      note.textContent = "This reply reached its length limit. Ask Agnes to go on.";
      hers.after(note);
    }
    if (problem) {
      const failed = addMessage("agnes", "");
      failed.classList.add("problem");
      failed.textContent = `Agnes couldn't reply. ${problem}`;
    }
    if (nearBottom()) scrollToBottom();
    loadConversations();
  }
  refreshStatus();
}

function resizeInput() {
  const input = $("input");
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight + 6}px`; // +6 for the 3px borders
}

// --- what she knows ---------------------------------------------------------------

async function showFacts() {
  const facts = await attempt(() => call("/v1/facts"));
  if (!facts) return false;
  const rows = facts.map((fact) => {
    const text = document.createElement("span");
    text.className = "fact-text";
    text.textContent = fact.text;
    if (fact.source === "you") {
      const source = document.createElement("span");
      source.className = "fact-source";
      source.textContent = "You told her";
      text.append(source);
    }
    const forget = document.createElement("button");
    forget.className = "btn btn-sm";
    forget.type = "button";
    forget.textContent = "Forget";
    forget.addEventListener("click", async () => {
      if (await attempt(() => call(`/v1/facts/${fact.id}`, "DELETE"))) showFacts();
    });
    const row = document.createElement("li");
    row.append(text, forget);
    return row;
  });
  $("facts-list").replaceChildren(...rows);
  $("facts-list").hidden = rows.length === 0;
  $("no-facts").hidden = rows.length > 0;
  return true;
}

// --- the API key, for devices Tailscale can't vouch for --------------------------

function askForKey() {
  if (!$("key").open) $("key").showModal();
}

async function tryKey(key) {
  let response;
  try {
    response = await fetch("/v1/status", { headers: { Authorization: `Bearer ${key}` } });
  } catch {
    response = null;
  }
  if (!response?.ok) {
    $("key-problem").hidden = false;
    return;
  }
  state.key = key;
  store("agnes-key", key);
  $("key-problem").hidden = true;
  $("key").close();
  start();
}

// --- wiring ------------------------------------------------------------------------

// On a wide screen the sidebar sits beside the chat and can be collapsed, which is
// remembered. On a narrow one it is a drawer over the chat that always starts shut.
const narrow = matchMedia("(width < 56rem)");

function sideIsOpen() {
  if (narrow.matches) return $("app").classList.contains("side-open");
  return document.documentElement.dataset.side !== "closed";
}

function toggleSide() {
  if (narrow.matches) {
    $("app").classList.toggle("side-open");
  } else {
    const next = sideIsOpen() ? "closed" : "open";
    document.documentElement.dataset.side = next;
    store("agnes-side", next);
  }
  $("menu").setAttribute("aria-expanded", String(sideIsOpen()));
}

// Puts the drawer away after a choice is made in it. A sidebar beside the chat stays.
function closeSide() {
  $("app").classList.remove("side-open");
  $("menu").setAttribute("aria-expanded", String(sideIsOpen()));
}

function setTheme(dark) {
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  $("theme").setAttribute("aria-pressed", String(dark));
  document.querySelector('meta[name="theme-color"]').content = dark ? "#18181b" : "#f5f2eb";
}

async function start() {
  await refreshStatus();
  await loadConversations();
  await route();
}

$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  if (state.reply) {
    state.reply.abort();
    return;
  }
  const text = $("input").value.trim();
  if (!text) return;
  $("input").value = "";
  resizeInput();
  send(text);
});

$("input").addEventListener("input", resizeInput);
$("input").addEventListener("keydown", (event) => {
  // Enter sends, except while an input method is still composing (Japanese, etc.)
  // and on touch keyboards, where Enter is the only way to start a new line.
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  if (matchMedia("(pointer: coarse)").matches) return;
  event.preventDefault();
  $("composer").requestSubmit();
});

for (const starter of document.querySelectorAll("[data-prompt]")) {
  starter.addEventListener("click", () => {
    if (!state.reply) send(starter.dataset.prompt);
  });
}

$("new").addEventListener("click", () => {
  location.hash = "";
  closeSide();
  $("input").focus();
});
$("incognito").addEventListener("click", () => {
  if (state.incognito) {
    // Already there: asking again starts over, with nothing carried across.
    if (state.reply) state.reply.abort();
    state.unsaved = [];
    showConversation([]);
  } else {
    location.hash = "#/incognito";
  }
  closeSide();
  $("input").focus();
});
$("incognito-leave").addEventListener("click", () => {
  location.hash = "";
  $("input").focus();
});
$("think").addEventListener("click", () => {
  state.think = !state.think;
  store("agnes-think", state.think ? "on" : "off");
  showOptions();
});
$("lengths").addEventListener("change", (event) => {
  state.length = event.target.value;
  store("agnes-length", state.length);
});
$("menu").addEventListener("click", toggleSide);
narrow.addEventListener("change", closeSide);
$("side-close").addEventListener("click", closeSide);
$("scrim").addEventListener("click", closeSide);
window.addEventListener("hashchange", route);

$("theme").addEventListener("click", () => {
  const dark = document.documentElement.dataset.theme !== "dark";
  setTheme(dark);
  store("agnes-theme", dark ? "dark" : "light");
});

$("status").addEventListener("click", () => $("power").showModal());
$("notice-wake").addEventListener("click", () => setMode("on"));
$("power-modes").addEventListener("change", (event) => setMode(event.target.value));

$("facts-open").addEventListener("click", async () => {
  closeSide();
  if (await showFacts()) $("facts").showModal();
});
$("fact-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("fact-text").value.trim();
  if (!text) return;
  if (await attempt(() => call("/v1/facts", "POST", { text }))) {
    $("fact-text").value = "";
    showFacts();
  }
});

$("key-form").addEventListener("submit", (event) => {
  event.preventDefault();
  tryKey($("key-text").value.trim());
});
$("key").addEventListener("cancel", (event) => event.preventDefault()); // nothing works without it

for (const sheet of document.querySelectorAll("dialog.sheet")) {
  sheet.addEventListener("click", (event) => {
    // A click on the dimmed backdrop lands on the dialog element itself, outside its box.
    const box = sheet.getBoundingClientRect();
    const outside =
      event.target === sheet &&
      (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom);
    if ((outside && sheet.id !== "key") || event.target.closest("[data-close]")) sheet.close();
  });
}

setTheme(document.documentElement.dataset.theme === "dark");
$("menu").setAttribute("aria-expanded", String(sideIsOpen()));
setInterval(() => {
  if (!document.hidden) refreshStatus();
}, 5000);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshStatus();
});
start();
