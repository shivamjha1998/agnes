"use strict";

// Turns a model's Markdown into DOM nodes. Text only ever enters the page through
// text nodes, never as HTML, so nothing a model writes can become markup or script.

const FENCE = /^\s*(`{3,}|~{3,})/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(?:\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const TABLE_ROW = /^\s*\|.*\|\s*$/;
const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;

function renderMarkdown(source) {
  const root = document.createDocumentFragment();
  renderBlocks(source.replace(/\r\n?/g, "\n").split("\n"), root);
  return root;
}

function make(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

function indentOf(line) {
  return line.length - line.trimStart().length;
}

function isTableStart(lines, i) {
  return TABLE_ROW.test(lines[i]) && i + 1 < lines.length && TABLE_RULE.test(lines[i + 1]) && lines[i + 1].includes("-");
}

function startsBlock(lines, i) {
  const line = lines[i];
  return FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || ITEM.test(line) || isTableStart(lines, i);
}

function renderBlocks(lines, parent) {
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }
    const fence = FENCE.exec(line);
    if (fence) {
      // An unclosed fence runs to the end, which is what a half-streamed reply needs.
      const closing = new RegExp(`^\\s*${fence[1][0]}{${fence[1].length},}\\s*$`);
      const body = [];
      for (i++; i < lines.length && !closing.test(lines[i]); i++) body.push(lines[i]);
      i++;
      const pre = make("pre");
      pre.append(make("code", body.join("\n")));
      parent.append(pre);
    } else if (HEADING.test(line)) {
      const [, hashes, text] = HEADING.exec(line);
      // Shifted down two levels: a reply's "# Title" is a heading inside a message, not of the page.
      renderInline(text, parent.appendChild(make(`h${Math.min(hashes.length + 2, 6)}`)));
      i++;
    } else if (RULE.test(line)) {
      parent.append(make("hr"));
      i++;
    } else if (QUOTE.test(line)) {
      const quoted = [];
      for (; i < lines.length && QUOTE.test(lines[i]); i++) quoted.push(lines[i].replace(QUOTE, ""));
      renderBlocks(quoted, parent.appendChild(make("blockquote")));
    } else if (isTableStart(lines, i)) {
      i = renderTable(lines, i, parent);
    } else if (ITEM.test(line)) {
      i = renderList(lines, i, parent);
    } else {
      const text = [lines[i++].trim()];
      while (i < lines.length && lines[i].trim() && !startsBlock(lines, i)) text.push(lines[i++].trim());
      renderInline(text.join("\n"), parent.appendChild(make("p")));
    }
  }
}

function renderList(lines, start, parent) {
  const first = ITEM.exec(lines[start]);
  const indent = first[1].length;
  const ordered = /\d/.test(first[2]);
  const list = parent.appendChild(make(ordered ? "ol" : "ul"));
  if (ordered && parseInt(first[2], 10) !== 1) list.start = parseInt(first[2], 10);

  let i = start;
  while (i < lines.length) {
    const item = ITEM.exec(lines[i]);
    if (!item || item[1].length < indent || /\d/.test(item[2]) !== ordered) break;
    i++;
    // Everything indented deeper than the marker belongs to this item, including
    // nested lists and paragraphs separated from it by a single blank line.
    const rest = [];
    while (i < lines.length) {
      const blank = !lines[i].trim();
      const deeper = (line) => line.trim() && indentOf(line) > indent;
      if (blank ? i + 1 < lines.length && deeper(lines[i + 1]) : deeper(lines[i])) rest.push(lines[i++]);
      else break;
    }
    const li = list.appendChild(make("li"));
    renderInline(item[3], li);
    if (rest.length) {
      const dedent = Math.min(...rest.filter((line) => line.trim()).map(indentOf));
      renderBlocks(rest.map((line) => line.slice(dedent)), li);
    }
    // Blank lines between items don't end the list.
    let next = i;
    while (next < lines.length && !lines[next].trim()) next++;
    const more = next < lines.length && ITEM.exec(lines[next]);
    if (more && more[1].length === indent) i = next;
  }
  return i;
}

function renderTable(lines, start, parent) {
  const cells = (row) => row.trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim());
  const table = make("table");
  const head = table.appendChild(make("thead")).appendChild(make("tr"));
  for (const cell of cells(lines[start])) renderInline(cell, head.appendChild(make("th")));
  const body = table.appendChild(make("tbody"));
  let i = start + 2;
  for (; i < lines.length && TABLE_ROW.test(lines[i]); i++) {
    const row = body.appendChild(make("tr"));
    for (const cell of cells(lines[i])) renderInline(cell, row.appendChild(make("td")));
  }
  const wrap = parent.appendChild(make("div"));
  wrap.className = "table-wrap";
  wrap.append(table);
  return i;
}

function wrapped(tag) {
  return (match) => {
    const node = make(tag);
    renderInline(match[1], node);
    return node;
  };
}

function link(url, label) {
  const a = make("a");
  a.href = url;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  if (label === null) a.textContent = url;
  else renderInline(label, a);
  return a;
}

// Tried at every position; the earliest match wins, and earlier rules win ties.
// Only http(s) links become links, so a reply can't smuggle in a javascript: URL.
const INLINE = [
  { re: /\\([\\`*_{}[\]()#+\-.!~|>])/, node: (m) => document.createTextNode(m[1]) },
  { re: /`([^`\n]+)`/, node: (m) => make("code", m[1]) },
  { re: /\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/, node: (m) => link(m[2], m[1]) },
  { re: /\*\*\*(?=[^\s*])([^\n]*?[^\s*])\*\*\*/, node: (m) => {
    const strong = make("strong");
    strong.append(wrapped("em")(m));
    return strong;
  } },
  { re: /\*\*(?=\S)([^\n]*?\S)\*\*/, node: wrapped("strong") },
  { re: /(?<!\w)__(?=\S)([^\n]*?\S)__(?!\w)/, node: wrapped("strong") },
  { re: /(?<![*\w])\*(?=[^\s*])([^*\n]*?[^\s*])\*(?!\*)/, node: wrapped("em") },
  { re: /(?<!\w)_(?=[^\s_])([^_\n]*?[^\s_])_(?!\w)/, node: wrapped("em") },
  { re: /~~(?=\S)([^\n]*?\S)~~/, node: wrapped("del") },
  { re: /https?:\/\/[^\s<>]*[^\s<>.,;:!?'")\]]/, node: (m) => link(m[0], null) },
];

function renderInline(text, parent) {
  let rest = text;
  while (rest) {
    let first = null;
    for (const rule of INLINE) {
      const match = rule.re.exec(rest);
      if (match && (!first || match.index < first.match.index)) first = { match, rule };
    }
    if (!first) break;
    appendText(rest.slice(0, first.match.index), parent);
    parent.append(first.rule.node(first.match));
    rest = rest.slice(first.match.index + first.match[0].length);
  }
  appendText(rest, parent);
}

function appendText(text, parent) {
  text.split("\n").forEach((line, n) => {
    if (n) parent.append(make("br"));
    if (line) parent.append(document.createTextNode(line));
  });
}
