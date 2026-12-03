// Shared markdown renderer for the MCP App views (ADR-043 §8), inlined like bridge.js.
// The text it renders is user content (mail bodies, notes, extracted file text), so it
// builds DOM nodes and sets only textContent: no innerHTML, so no markup in the text
// can become an element. Images render as their alt text (views make no network
// requests), and a link is an <a> only when the caller passes onLink and the URL is
// http(s) or mailto. Line breaks inside a paragraph are kept, as mail needs.
// The subset: ATX headings, paragraphs, - * + and 1. lists, > quotes, ``` fences,
// rules, pipe tables, and inline code, **strong** / __strong__, *em*, ~~del~~, links and
// <autolinks>. No _em_: it needs a lookbehind (Safari 16.4+), and mail rarely means it.
// Block regexes don't backtrack. Inline parsing can be quadratic in a line's length, so
// a line longer than MAX_INLINE stays plain text, and quotes nest at most MAX_DEPTH deep,
// so a hostile mail body can't stall or crash the view.
// A marked passage is widened to whole lines, not whole blocks: a passage inside a list,
// table or fence splits that block in three.
// Its one global is mdRender; a view must not declare that name itself.
const mdRender = (() => {
  "use strict";
  const el = (tag, cls) => { const e = document.createElement(tag); if (cls) e.className = cls; return e; };
  const SAFE_URL = /^(https?:\/\/|mailto:)/i;
  const MAX_INLINE = 2000;
  const MAX_DEPTH = 8;

  // Inline: earliest match wins; each rule names the group holding its content.
  const INLINE = [
    { re: /`([^`\n]+)`/, make: (m) => text(el("code"), m[1]) },
    { re: /!\[([^\]\n]*)\]\([^)\s]*\)/, make: (m) => text(el("em", "img"), m[1] || "image") },
    { re: /\[([^\]\n]+)\]\(([^)\s]+)\)/, make: (m, o) => link(m[1], m[2], o) },
    { re: /<((?:https?:\/\/|mailto:)[^>\s]+)>/i, make: (m, o) => link(m[1], m[1], o) },
    { re: /\*\*(?=\S)(.*?\S)\*\*|__(?=\S)(.*?\S)__/, make: (m, o) => nest("strong", m[1] ?? m[2], o) },
    { re: /\*(?=[^\s*])([^*]*?[^\s*])\*/, make: (m, o) => nest("em", m[1], o) },
    { re: /~~(?=\S)([^~]*?\S)~~/, make: (m, o) => nest("del", m[1], o) },
  ];
  function text(node, s) { node.textContent = s; return node; }
  function nest(tag, s, o) { const n = el(tag); n.append(...inline(s, o)); return n; }
  function link(label, url, o) {
    if (!o.onLink || !SAFE_URL.test(url)) { const s = el("span"); s.append(...inline(label, o)); s.title = url; return s; }
    const a = el("a"); a.href = url; a.title = url; a.append(...inline(label, o));
    a.onclick = (e) => { e.preventDefault(); o.onLink(url); };
    return a;
  }
  function inline(s, o) {
    if (s.length > MAX_INLINE) return [s];
    const out = [];
    while (s) {
      let best = null;
      for (const rule of INLINE) {
        const m = rule.re.exec(s);
        if (m && (!best || m.index < best.m.index)) best = { m, rule };
      }
      if (!best) { out.push(s); break; }
      if (best.m.index) out.push(s.slice(0, best.m.index));
      out.push(best.rule.make(best.m, o));
      s = s.slice(best.m.index + best.m[0].length);
    }
    return out;
  }
  // A paragraph keeps its line breaks.
  function lines(node, ls, o) {
    ls.forEach((l, i) => { if (i) node.append(el("br")); node.append(...inline(l.trim(), o)); });
    return node;
  }

  const HEADING = /^ {0,3}(#{1,6})[ \t]+(.*)$/;
  const FENCE = /^ {0,3}(```|~~~)/;
  const isRule = (l) => /^(-{3,}|\*{3,}|_{3,})$/.test(l.replace(/[ \t]/g, ""));
  const QUOTE = /^ {0,3}> ?/;
  // Up to 3 digits, so a line opening "2024. We shipped…" stays a paragraph.
  const ITEM = /^( {0,3})([-*+]|\d{1,3}[.)])[ \t]+(.*)$/;
  const ROW = /^\s*\|.*\|\s*$/;
  const SEP = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
  const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
  const starts = (l) => HEADING.test(l) || FENCE.test(l) || isRule(l) || QUOTE.test(l) || ITEM.test(l) || ROW.test(l);

  function blocks(ls, o, depth = 0) {
    const frag = document.createDocumentFragment();
    let i = 0;
    while (i < ls.length) {
      const l = ls[i];
      let m;
      if (!l.trim()) { i++; continue; }
      if ((m = FENCE.exec(l))) {
        const body = [];
        for (i++; i < ls.length && !ls[i].trimStart().startsWith(m[1]); i++) body.push(ls[i]);
        i++;
        const pre = el("pre"); pre.append(text(el("code"), body.join("\n"))); frag.append(pre);
      } else if ((m = HEADING.exec(l))) {
        // A closing run of #s is decoration; strip it without a backtracking regex.
        let h = m[2].trimEnd();
        const bare = h.replace(/#+$/, "");
        if (bare !== h && (bare === "" || bare.endsWith(" "))) h = bare.trimEnd();
        frag.append(lines(el("h" + m[1].length), [h], o)); i++;
      } else if (isRule(l)) {
        frag.append(el("hr")); i++;
      } else if (QUOTE.test(l) && depth < MAX_DEPTH) {
        const body = [];
        for (; i < ls.length && QUOTE.test(ls[i]); i++) body.push(ls[i].replace(QUOTE, ""));
        const q = el("blockquote"); q.append(blocks(body, o, depth + 1)); frag.append(q);
      } else if ((m = ITEM.exec(l))) {
        const ordered = /\d/.test(m[2]);
        const list = el(ordered ? "ol" : "ul");
        if (ordered && parseInt(m[2], 10) !== 1) list.start = parseInt(m[2], 10);
        // One level: an item's continuation lines join it; a nested marker starts a new item.
        while (i < ls.length && (m = ITEM.exec(ls[i])) && /\d/.test(m[2]) === ordered) {
          const body = [m[3]];
          for (i++; i < ls.length && ls[i].trim() && !ITEM.test(ls[i]) && !starts(ls[i]); i++) body.push(ls[i]);
          list.append(lines(el("li"), body, o));
        }
        frag.append(list);
      } else if (ROW.test(l) && i + 1 < ls.length && SEP.test(ls[i + 1])) {
        const table = el("table"), head = el("tr");
        for (const c of cells(l)) head.append(lines(el("th"), [c], o));
        table.append(head);
        for (i += 2; i < ls.length && ROW.test(ls[i]); i++) {
          const tr = el("tr");
          for (const c of cells(ls[i])) tr.append(lines(el("td"), [c], o));
          table.append(tr);
        }
        const wrap = el("div", "table"); wrap.append(table); frag.append(wrap);
      } else {
        const body = [l];
        for (i++; i < ls.length && ls[i].trim() && !starts(ls[i]); i++) body.push(ls[i]);
        frag.append(lines(el("p"), body, o));
      }
    }
    return frag;
  }

  /**
   * Render markdown into `host` (its children are replaced).
   * opts.onLink(url): makes safe links clickable; without it a link is plain text.
   * opts.mark {start, end}: code-point offsets of a passage. The lines holding it are
   * rendered inside a <div class="mark">, which is returned (null when unmarked).
   */
  function render(host, src, opts = {}) {
    host.replaceChildren();
    const pts = Array.from(src || "");
    const m = opts.mark;
    if (!m || !(m.start >= 0 && m.end > m.start && m.end <= pts.length)) {
      host.append(blocks(pts.join("").split(/\r?\n/), opts));
      return null;
    }
    // Widen to whole lines (not blocks; see the top of the file).
    let s = m.start, e = m.end;
    while (s > 0 && pts[s - 1] !== "\n") s--;
    while (e < pts.length && pts[e] !== "\n") e++;
    const part = (a, b) => blocks(pts.slice(a, b).join("").split(/\r?\n/), opts);
    const box = el("div", "mark");
    box.append(part(s, e));
    host.append(part(0, s), box, part(e, pts.length));
    return box;
  }

  return { render };
})();
