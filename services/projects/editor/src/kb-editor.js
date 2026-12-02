/* The Knowledge base editor: TipTap (ProseMirror) with the formatting a how-to needs, bundled by
 * esbuild into app/static/kb-editor.js (npm ci && npm run build). The page uses:
 *
 *   const ed = KBEditor.create({
 *     element, toolbar,            // where the text and the toolbar go
 *     content,                     // the article's HTML
 *     upload: file => Promise<{url, name, size, type}>,   // pasted or dropped pictures and files
 *     ask: ({title, label, value}) => Promise<string|null>,   // a link's address
 *     onChange: () => {},
 *   });
 *   ed.getHTML(); ed.setContent(html); ed.focus(); ed.destroy(); ed.insertTemplate(html)
 *
 * Pictures are figures (picture + caption), resized by dragging the corner (a % of the page width).
 * Callouts are boxes of Info, Tip, Warning or Danger. Attachments are chips that download the file.
 * Typing / at the start of an empty line opens a menu of blocks to insert.
 */
import { Editor, Node, mergeAttributes } from '@tiptap/core';
import StarterKit from '@tiptap/starter-kit';
import Underline from '@tiptap/extension-underline';
import Link from '@tiptap/extension-link';
import Table from '@tiptap/extension-table';
import TableRow from '@tiptap/extension-table-row';
import TableHeader from '@tiptap/extension-table-header';
import TableCell from '@tiptap/extension-table-cell';
import TaskList from '@tiptap/extension-task-list';
import TaskItem from '@tiptap/extension-task-item';
import Highlight from '@tiptap/extension-highlight';
import TextStyle from '@tiptap/extension-text-style';
import Color from '@tiptap/extension-color';
import TextAlign from '@tiptap/extension-text-align';
import Placeholder from '@tiptap/extension-placeholder';
import CodeBlockLowlight from '@tiptap/extension-code-block-lowlight';
import { createLowlight } from 'lowlight';
import bash from 'highlight.js/lib/languages/bash';
import shell from 'highlight.js/lib/languages/shell';
import powershell from 'highlight.js/lib/languages/powershell';
import dos from 'highlight.js/lib/languages/dos';
import json from 'highlight.js/lib/languages/json';
import yaml from 'highlight.js/lib/languages/yaml';
import xml from 'highlight.js/lib/languages/xml';
import python from 'highlight.js/lib/languages/python';
import javascript from 'highlight.js/lib/languages/javascript';
import sql from 'highlight.js/lib/languages/sql';
import ini from 'highlight.js/lib/languages/ini';
import plaintext from 'highlight.js/lib/languages/plaintext';

const LANGS = { bash, shell, powershell, dos, json, yaml, xml, python, javascript, sql, ini, plaintext };
const LANG_NAMES = { plaintext: 'Plain text', bash: 'Bash', shell: 'Shell session', powershell: 'PowerShell', dos: 'Command prompt',
  json: 'JSON', yaml: 'YAML', xml: 'XML / plist', python: 'Python', javascript: 'JavaScript', sql: 'SQL', ini: 'INI / config' };
const lowlight = createLowlight(LANGS);
const CALLOUTS = { info: 'Info', tip: 'Tip', warning: 'Warning', danger: 'Danger' };
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const human = n => !n ? '' : n < 1024 ? `${n} B` : n < 1048576 ? `${Math.round(n / 1024)} KB` : `${(n / 1048576).toFixed(1)} MB`;

/* ---------- Picture with a caption ---------- */
const Figure = Node.create({
  name: 'figure',
  group: 'block',
  content: 'inline*',
  draggable: true,
  isolating: true,
  addAttributes() {
    return {
      src: { default: null },
      alt: { default: '' },
      width: { default: 100, parseHTML: el => Math.max(10, Math.min(100, parseInt(el.getAttribute('data-width'), 10) || 100)) },
      align: { default: 'center', parseHTML: el => ['left', 'center', 'right'].includes(el.getAttribute('data-align')) ? el.getAttribute('data-align') : 'center' },
    };
  },
  parseHTML() {
    return [
      { tag: 'figure.kb-img', contentElement: 'figcaption',
        getAttrs: el => { const img = el.querySelector('img'); return img ? { src: img.getAttribute('src'), alt: img.getAttribute('alt') || '' } : false; } },
      { tag: 'img[src]', getAttrs: el => ({ src: el.getAttribute('src'), alt: el.getAttribute('alt') || '',
          width: Math.max(10, Math.min(100, parseInt(el.getAttribute('data-width'), 10) || 100)) }) },
    ];
  },
  renderHTML({ node }) {
    const { src, alt, width, align } = node.attrs;
    return ['figure', { class: 'kb-img', 'data-width': String(width), 'data-align': align, style: `width:${width}%` },
      ['img', { src, alt, loading: 'lazy' }], ['figcaption', 0]];
  },
  addNodeView() {
    return ({ node, getPos, editor }) => {
      let cur = node;
      const dom = document.createElement('figure');
      dom.className = 'kb-img';
      const img = document.createElement('img');
      const cap = document.createElement('figcaption');
      cap.setAttribute('data-placeholder', 'Add a caption');
      const handle = document.createElement('span');
      handle.className = 'kb-resize'; handle.title = 'Drag to resize'; handle.contentEditable = 'false';
      const bar = document.createElement('span');
      bar.className = 'kb-imgbar'; bar.contentEditable = 'false';
      bar.innerHTML = ['left', 'center', 'right'].map(a => `<button type="button" data-al="${a}" title="Align ${a}">${a[0].toUpperCase() + a.slice(1)}</button>`).join('')
        + '<button type="button" data-w="25">25%</button><button type="button" data-w="50">50%</button><button type="button" data-w="100">100%</button>'
        + '<button type="button" data-alt title="Describe the picture for screen readers">Alt text</button>';
      dom.append(img, handle, bar, cap);
      const paint = n => {
        img.src = n.attrs.src || ''; img.alt = n.attrs.alt || '';
        dom.style.width = n.attrs.width + '%';
        dom.dataset.align = n.attrs.align; dom.dataset.width = n.attrs.width;
        cap.classList.toggle('empty', !n.textContent);
      };
      paint(node);
      const set = attrs => { const p = getPos(); if (typeof p === 'number') editor.view.dispatch(editor.view.state.tr.setNodeMarkup(p, undefined, { ...cur.attrs, ...attrs })); };
      bar.addEventListener('mousedown', e => e.preventDefault());
      bar.addEventListener('click', async e => {
        const b = e.target.closest('button'); if (!b) return;
        if (b.dataset.al) set({ align: b.dataset.al });
        else if (b.dataset.w) set({ width: +b.dataset.w });
        else if ('alt' in b.dataset) {
          const v = await editor.storage.figure.ask?.({ title: 'Alt text', label: 'What the picture shows, for someone who can\'t see it', value: cur.attrs.alt });
          if (v !== null && v !== undefined) set({ alt: v.slice(0, 300) });
        }
      });
      handle.addEventListener('mousedown', e => {
        e.preventDefault();
        const page = dom.parentElement.getBoundingClientRect().width, start = e.clientX, w0 = dom.getBoundingClientRect().width;
        const move = ev => { const w = Math.max(10, Math.min(100, Math.round((w0 + (ev.clientX - start) * (cur.attrs.align === 'center' ? 2 : 1)) / page * 100))); dom.style.width = w + '%'; dom.dataset.live = w; };
        const up = () => { removeEventListener('mousemove', move); removeEventListener('mouseup', up); if (dom.dataset.live) set({ width: +dom.dataset.live }); delete dom.dataset.live; };
        addEventListener('mousemove', move); addEventListener('mouseup', up);
      });
      return {
        dom, contentDOM: cap,
        update: n => { if (n.type !== cur.type) return false; cur = n; paint(n); return true; },
        stopEvent: e => bar.contains(e.target) || e.target === handle,
        ignoreMutation: m => m.type === 'attributes' || !cap.contains(m.target),
      };
    };
  },
  addStorage() { return { ask: null }; },
  addCommands() {
    return {
      setFigure: attrs => ({ commands }) => commands.insertContent({ type: this.name, attrs }),
    };
  },
});

/* ---------- Callout box ---------- */
const Callout = Node.create({
  name: 'callout',
  group: 'block',
  content: 'block+',
  defining: true,
  addAttributes() {
    return { kind: { default: 'info', parseHTML: el => CALLOUTS[el.getAttribute('data-kind')] ? el.getAttribute('data-kind') : 'info' } };
  },
  parseHTML() { return [{ tag: 'div.kb-callout' }]; },
  renderHTML({ node }) { return ['div', { class: 'kb-callout', 'data-kind': node.attrs.kind }, 0]; },
  addNodeView() {
    return ({ node, getPos, editor }) => {
      let cur = node;
      const dom = document.createElement('div');
      dom.className = 'kb-callout';
      const pick = document.createElement('select');
      pick.className = 'kb-calloutkind'; pick.contentEditable = 'false'; pick.setAttribute('aria-label', 'Callout type');
      pick.innerHTML = Object.entries(CALLOUTS).map(([k, t]) => `<option value="${k}">${t}</option>`).join('');
      const body = document.createElement('div');
      dom.append(pick, body);
      const paint = n => { dom.dataset.kind = n.attrs.kind; pick.value = n.attrs.kind; pick.hidden = !editor.isEditable; };
      paint(node);
      pick.addEventListener('change', () => { const p = getPos(); if (typeof p === 'number') editor.view.dispatch(editor.view.state.tr.setNodeMarkup(p, undefined, { kind: pick.value })); });
      return { dom, contentDOM: body, update: n => { if (n.type !== cur.type) return false; cur = n; paint(n); return true; },
        stopEvent: e => e.target === pick, ignoreMutation: m => !body.contains(m.target) };
    };
  },
  addCommands() {
    return {
      setCallout: kind => ({ commands, state }) => {
        const { $from } = state.selection;
        for (let d = $from.depth; d > 0; d--) if ($from.node(d).type.name === this.name) return commands.lift(this.name);
        return commands.wrapIn(this.name, { kind });
      },
    };
  },
});

/* ---------- Attachment chip ---------- */
const FileChip = Node.create({
  name: 'fileChip',
  group: 'inline',
  inline: true,
  atom: true,
  priority: 1100,   // ahead of Link, which would otherwise take the <a>
  addAttributes() {
    return { href: { default: null }, name: { default: 'file' }, size: { default: 0, parseHTML: el => +el.getAttribute('data-size') || 0 } };
  },
  parseHTML() {
    return [{ tag: 'a.kb-file[href]', getAttrs: el => ({ href: el.getAttribute('href'), name: el.getAttribute('data-name') || el.textContent.trim() || 'file' }) }];
  },
  renderHTML({ node }) {
    const { href, name, size } = node.attrs;
    return ['a', { class: 'kb-file', href, 'data-name': name, 'data-size': String(size || 0), download: name }, `${name}${size ? ' · ' + human(size) : ''}`];
  },
});

/* ---------- A web page kept with its own design ---------- */
/* Shown in a frame that can't run scripts (sandbox, and the server's policy), sized to the page. */
function frameFor(src, title) {
  const f = document.createElement('iframe');
  f.className = 'kb-embedframe';
  f.setAttribute('sandbox', 'allow-same-origin allow-popups allow-popups-to-escape-sandbox');
  f.setAttribute('referrerpolicy', 'no-referrer');
  f.title = title || 'Web page';
  f.loading = 'lazy';
  f.src = src;
  const fit = () => {
    try {
      const doc = f.contentDocument;
      if (!doc?.documentElement) return;
      f.style.height = Math.max(80, Math.ceil(doc.documentElement.scrollHeight)) + 'px';
    } catch { /* not ours to measure: keep the default height */ }
  };
  f.addEventListener('load', () => {
    fit();
    try { new ResizeObserver(fit).observe(f.contentDocument.documentElement); } catch {}
    setTimeout(fit, 400); setTimeout(fit, 1500);   // after web fonts arrive
  });
  return f;
}
function mountEmbeds(root) {
  root.querySelectorAll('div.kb-embed[data-src]').forEach(div => {
    if (div.querySelector('iframe')) return;
    div.append(frameFor(div.getAttribute('data-src'), div.getAttribute('data-title')));
  });
}

const Embed = Node.create({
  name: 'embed',
  group: 'block',
  atom: true,
  draggable: true,
  addAttributes() {
    return { src: { default: null }, title: { default: '' } };
  },
  parseHTML() {
    return [{ tag: 'div.kb-embed[data-src]', getAttrs: el => ({ src: el.getAttribute('data-src'), title: el.getAttribute('data-title') || '' }) }];
  },
  renderHTML({ node }) {
    return ['div', { class: 'kb-embed', 'data-src': node.attrs.src, 'data-title': node.attrs.title || '' }];
  },
  addNodeView() {
    return ({ node, getPos, editor }) => {
      let cur = node;
      const dom = document.createElement('div');
      dom.className = 'kb-embed';
      const bar = document.createElement('div');
      bar.className = 'kb-embedbar'; bar.contentEditable = 'false';
      const paint = n => {
        bar.innerHTML = `<b>Web page</b><span>${esc(n.attrs.title || '')}</span><span style="flex:1"></span>`
          + `<button type="button" data-replace>Replace</button><a href="${esc(n.attrs.src)}" target="_blank" rel="noopener">Open</a>`;
        dom.querySelector('iframe')?.remove();
        dom.append(frameFor(n.attrs.src, n.attrs.title));
      };
      dom.append(bar);
      paint(node);
      bar.addEventListener('mousedown', e => { if (e.target.closest('button')) e.preventDefault(); });
      bar.addEventListener('click', e => {
        if (!e.target.closest('[data-replace]')) return;
        editor.storage.embed.pick?.(r => {
          const p = getPos();
          if (typeof p === 'number') editor.view.dispatch(editor.view.state.tr.setNodeMarkup(p, undefined, { src: r.url, title: r.title || cur.attrs.title }));
        });
      });
      return { dom, update: n => { if (n.type !== cur.type) return false; const changed = n.attrs.src !== cur.attrs.src; cur = n; if (changed) paint(n); return true; },
        stopEvent: e => bar.contains(e.target), ignoreMutation: () => true };
    };
  },
  addStorage() { return { pick: null }; },
});

/* ---------- The / menu ---------- */
const BLOCKS = [
  { k: 'Heading 2', s: 'h2 title section', run: c => c.setNode('heading', { level: 2 }) },
  { k: 'Heading 3', s: 'h3 subheading', run: c => c.setNode('heading', { level: 3 }) },
  { k: 'Bulleted list', s: 'ul bullet', run: c => c.toggleBulletList() },
  { k: 'Numbered list', s: 'ol steps number', run: c => c.toggleOrderedList() },
  { k: 'Checklist', s: 'todo task check', run: c => c.toggleTaskList() },
  { k: 'Table', s: 'grid', run: c => c.insertTable({ rows: 3, cols: 3, withHeaderRow: true }) },
  { k: 'Code block', s: 'command terminal script', run: c => c.setCodeBlock({ language: 'bash' }) },
  { k: 'Info callout', s: 'note box', run: c => c.setCallout('info') },
  { k: 'Tip callout', s: 'hint box', run: c => c.setCallout('tip') },
  { k: 'Warning callout', s: 'caution box', run: c => c.setCallout('warning') },
  { k: 'Danger callout', s: 'error box', run: c => c.setCallout('danger') },
  { k: 'Quote', s: 'blockquote', run: c => c.setBlockquote() },
  { k: 'Divider', s: 'hr line rule', run: c => c.setHorizontalRule() },
  { k: 'Picture', s: 'image screenshot photo', pick: 'image/*' },
  { k: 'Attachment', s: 'file upload pdf', pick: '*/*' },
  { k: 'Web page (keeps its design)', s: 'html embed page', page: true },
];

function slashMenu(editor, filePick) {
  let menu = null, items = [], at = 0, range = null;
  const close = () => { menu?.remove(); menu = null; range = null; };
  const choose = b => {
    const r = range; close();
    const chain = editor.chain().focus().deleteRange(r);
    if (b.pick) { chain.run(); filePick(b.pick); return; }
    if (b.page) { chain.run(); editor.storage.embed.pick?.(); return; }
    b.run(chain).run();
  };
  const paint = () => {
    menu.innerHTML = items.length ? items.map((b, i) => `<button type="button" role="option" aria-selected="${i === at}" data-i="${i}">${esc(b.k)}</button>`).join('')
      : '<div class="kb-slash-none">No block called that</div>';
  };
  editor.on('update', check); editor.on('selectionUpdate', check);
  function check() {
    const { state } = editor, { $from, empty } = state.selection;
    if (!empty || !editor.isEditable) return close();
    const text = $from.parent.textBetween(0, $from.parentOffset, '\n', '\0');
    const m = /^\/([\w ]{0,20})$/.exec(text);
    if (!m || $from.parent.type.name !== 'paragraph') return close();
    const q = m[1].trim().toLowerCase();
    items = BLOCKS.filter(b => !q || (b.k + ' ' + b.s).toLowerCase().includes(q));
    at = Math.min(at, Math.max(0, items.length - 1));
    range = { from: $from.pos - text.length, to: $from.pos };
    if (!menu) {
      menu = document.createElement('div');
      menu.className = 'kb-slash'; menu.setAttribute('role', 'listbox');
      menu.addEventListener('mousedown', e => { e.preventDefault(); const b = e.target.closest('button'); if (b) choose(items[+b.dataset.i]); });
      document.body.append(menu);
    }
    paint();
    const c = editor.view.coordsAtPos($from.pos);
    menu.style.left = (c.left + scrollX) + 'px';
    menu.style.top = (c.bottom + scrollY + 6) + 'px';
  }
  editor.view.dom.addEventListener('keydown', e => {
    if (!menu) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); at = (at + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % Math.max(1, items.length); paint(); }
    else if (e.key === 'Enter' && items.length) { e.preventDefault(); e.stopPropagation(); choose(items[at]); }
    else if (e.key === 'Escape') { e.preventDefault(); close(); }
  }, true);
  editor.on('blur', () => setTimeout(close, 150));
  return close;
}

/* ---------- Toolbar ---------- */
const I = p => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${p}</svg>`;
const ICONS = {
  bold: I('<path d="M7 5h6a3.5 3.5 0 0 1 0 7H7zM7 12h7a3.5 3.5 0 0 1 0 7H7z"/>'),
  italic: I('<path d="M19 4h-9M14 20H5M15 4 9 20"/>'),
  underline: I('<path d="M6 4v6a6 6 0 0 0 12 0V4M4 21h16"/>'),
  strike: I('<path d="M16 6a4 4 0 0 0-4-2c-2.5 0-4 1.5-4 3.5S10 10 12 10.5M4 12h16M8 17c.5 1.8 2 3 4 3 2.5 0 4-1.5 4-3.5"/>'),
  code: I('<path d="m16 18 6-6-6-6M8 6l-6 6 6 6"/>'),
  highlight: I('<path d="m9 11-6 6v3h9l3-3M22 12l-4.6 4.6a2 2 0 0 1-2.8 0l-5.2-5.2a2 2 0 0 1 0-2.8L14 4"/>'),
  ul: I('<path d="M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01"/>'),
  ol: I('<path d="M10 6h11M10 12h11M10 18h11M4 6h1v4M4 10h2M6 18H4c0-1 2-2 2-3s-1-1.5-2-1"/>'),
  task: I('<rect x="3" y="5" width="6" height="6" rx="1"/><path d="m3 17 2 2 4-4M13 6h8M13 12h8M13 18h8"/>'),
  quote: I('<path d="M3 21c3 0 7-1 7-8V5H3v7h4c0 4-2 5-4 5zM14 21c3 0 7-1 7-8V5h-7v7h4c0 4-2 5-4 5z"/>'),
  link: I('<path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/>'),
  image: I('<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="9" cy="9" r="2"/><path d="m21 15-5-5L5 21"/>'),
  file: I('<path d="m21.4 11.1-9.2 9.2a6 6 0 0 1-8.5-8.5l9.2-9.2a4 4 0 0 1 5.7 5.7l-9.2 9.2a2 2 0 0 1-2.8-2.8l8.5-8.5"/>'),
  table: I('<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M3 15h18M9 3v18M15 3v18"/>'),
  codeblock: I('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="m8 10-2 2 2 2M16 10l2 2-2 2M13 9l-2 6"/>'),
  callout: I('<circle cx="12" cy="12" r="9"/><path d="M12 8h.01M11 12h1v4h1"/>'),
  hr: I('<path d="M3 12h18"/>'),
  page: I('<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 9h18M7 6.5h.01M10 6.5h.01M8 13l-2 2 2 2M16 13l2 2-2 2"/>'),
  left: I('<path d="M3 6h18M3 12h12M3 18h16"/>'), center: I('<path d="M3 6h18M6 12h12M4 18h16"/>'), right: I('<path d="M3 6h18M9 12h12M5 18h16"/>'),
  undo: I('<path d="M9 14 4 9l5-5"/><path d="M4 9h11a5 5 0 0 1 0 10h-3"/>'), redo: I('<path d="m15 14 5-5-5-5"/><path d="M20 9H9a5 5 0 0 0 0 10h3"/>'),
  clear: I('<path d="M4 7V4h16v3M9 20h6M12 4v16M3 3l18 18"/>'),
};
const COLORS = [['', 'Default'], ['#B42318', 'Red'], ['#B54708', 'Orange'], ['#067647', 'Green'], ['#0F41F3', 'Blue'], ['#6941C6', 'Purple'], ['#475467', 'Grey']];

function buildToolbar(el, editor, filePick, askLink) {
  const btn = (id, title, icon) => `<button type="button" class="kb-tb" data-act="${id}" title="${title}" aria-label="${title}">${icon}</button>`;
  el.innerHTML = `
    <select class="kb-tbsel" data-act="block" aria-label="Text style">
      <option value="p">Normal text</option><option value="h1">Heading 1</option><option value="h2">Heading 2</option><option value="h3">Heading 3</option><option value="h4">Heading 4</option>
    </select><span class="kb-sep"></span>
    ${btn('bold', 'Bold (⌘B)', ICONS.bold)}${btn('italic', 'Italic (⌘I)', ICONS.italic)}${btn('underline', 'Underline (⌘U)', ICONS.underline)}${btn('strike', 'Strikethrough', ICONS.strike)}${btn('code', 'Inline code', ICONS.code)}${btn('highlight', 'Highlight', ICONS.highlight)}
    <select class="kb-tbsel kb-color" data-act="color" aria-label="Text colour">${COLORS.map(([v, n]) => `<option value="${v}">${n === 'Default' ? 'Colour' : n}</option>`).join('')}</select>
    <span class="kb-sep"></span>
    ${btn('ul', 'Bulleted list', ICONS.ul)}${btn('ol', 'Numbered list', ICONS.ol)}${btn('task', 'Checklist', ICONS.task)}${btn('quote', 'Quote', ICONS.quote)}
    <span class="kb-sep"></span>
    ${btn('left', 'Align left', ICONS.left)}${btn('center', 'Centre', ICONS.center)}${btn('right', 'Align right', ICONS.right)}
    <span class="kb-sep"></span>
    ${btn('link', 'Link (⌘K)', ICONS.link)}${btn('image', 'Picture (or paste one)', ICONS.image)}${btn('file', 'Attach a file', ICONS.file)}${btn('page', 'Web page, shown with its own design (.html)', ICONS.page)}${btn('table', 'Table', ICONS.table)}${btn('codeblock', 'Code block', ICONS.codeblock)}${btn('callout', 'Callout box', ICONS.callout)}${btn('hr', 'Divider', ICONS.hr)}
    <span class="kb-sep"></span>
    ${btn('clear', 'Clear formatting', ICONS.clear)}${btn('undo', 'Undo (⌘Z)', ICONS.undo)}${btn('redo', 'Redo (⇧⌘Z)', ICONS.redo)}
    <span class="kb-ctx" data-ctx="table" hidden><span class="kb-sep"></span>
      <button type="button" class="kb-tbt" data-act="addRowAfter">+ Row</button><button type="button" class="kb-tbt" data-act="addColumnAfter">+ Column</button>
      <button type="button" class="kb-tbt" data-act="deleteRow">− Row</button><button type="button" class="kb-tbt" data-act="deleteColumn">− Column</button>
      <button type="button" class="kb-tbt" data-act="toggleHeaderRow">Header row</button><button type="button" class="kb-tbt" data-act="mergeOrSplit">Merge / split</button>
      <button type="button" class="kb-tbt danger" data-act="deleteTable">Delete table</button></span>
    <span class="kb-ctx" data-ctx="code" hidden><span class="kb-sep"></span>
      <select class="kb-tbsel" data-act="lang" aria-label="Code language">${Object.entries(LANG_NAMES).map(([v, n]) => `<option value="${v}">${n}</option>`).join('')}</select></span>`;
  const c = () => editor.chain().focus();
  const acts = {
    bold: () => c().toggleBold().run(), italic: () => c().toggleItalic().run(), underline: () => c().toggleUnderline().run(),
    strike: () => c().toggleStrike().run(), code: () => c().toggleCode().run(), highlight: () => c().toggleHighlight().run(),
    ul: () => c().toggleBulletList().run(), ol: () => c().toggleOrderedList().run(), task: () => c().toggleTaskList().run(),
    quote: () => c().toggleBlockquote().run(), hr: () => c().setHorizontalRule().run(),
    left: () => c().setTextAlign('left').run(), center: () => c().setTextAlign('center').run(), right: () => c().setTextAlign('right').run(),
    link: askLink, image: () => filePick('image/*'), file: () => filePick('*/*'), page: () => editor.storage.embed.pick?.(),
    table: () => c().insertTable({ rows: 3, cols: 3, withHeaderRow: true }).run(),
    codeblock: () => c().toggleCodeBlock({ language: 'bash' }).run(), callout: () => c().setCallout('info').run(),
    clear: () => c().unsetAllMarks().clearNodes().run(), undo: () => c().undo().run(), redo: () => c().redo().run(),
    addRowAfter: () => c().addRowAfter().run(), addColumnAfter: () => c().addColumnAfter().run(), deleteRow: () => c().deleteRow().run(),
    deleteColumn: () => c().deleteColumn().run(), toggleHeaderRow: () => c().toggleHeaderRow().run(), mergeOrSplit: () => c().mergeOrSplit().run(),
    deleteTable: () => c().deleteTable().run(),
  };
  el.addEventListener('mousedown', e => { if (e.target.closest('button')) e.preventDefault(); });
  el.addEventListener('click', e => { const b = e.target.closest('button[data-act]'); if (b && acts[b.dataset.act]) acts[b.dataset.act](); });
  el.addEventListener('change', e => {
    const s = e.target, v = s.value;
    if (s.dataset.act === 'block') v === 'p' ? c().setParagraph().run() : c().setHeading({ level: +v[1] }).run();
    if (s.dataset.act === 'color') v ? c().setColor(v).run() : c().unsetColor().run();
    if (s.dataset.act === 'lang') c().updateAttributes('codeBlock', { language: v }).run();
  });
  const on = {
    bold: () => editor.isActive('bold'), italic: () => editor.isActive('italic'), underline: () => editor.isActive('underline'),
    strike: () => editor.isActive('strike'), code: () => editor.isActive('code'), highlight: () => editor.isActive('highlight'),
    ul: () => editor.isActive('bulletList'), ol: () => editor.isActive('orderedList'), task: () => editor.isActive('taskList'),
    quote: () => editor.isActive('blockquote'), link: () => editor.isActive('link'), codeblock: () => editor.isActive('codeBlock'),
    callout: () => editor.isActive('callout'), left: () => editor.isActive({ textAlign: 'left' }), center: () => editor.isActive({ textAlign: 'center' }),
    right: () => editor.isActive({ textAlign: 'right' }),
  };
  const sync = () => {
    el.querySelectorAll('button[data-act]').forEach(b => { const f = on[b.dataset.act]; if (f) b.setAttribute('aria-pressed', f() ? 'true' : 'false'); });
    const h = [1, 2, 3, 4].find(l => editor.isActive('heading', { level: l }));
    el.querySelector('[data-act=block]').value = h ? 'h' + h : 'p';
    el.querySelector('[data-act=color]').value = editor.getAttributes('textStyle').color || '';
    el.querySelector('[data-ctx=table]').hidden = !editor.isActive('table');
    el.querySelector('[data-ctx=code]').hidden = !editor.isActive('codeBlock');
    if (editor.isActive('codeBlock')) el.querySelector('[data-act=lang]').value = editor.getAttributes('codeBlock').language || 'plaintext';
    el.querySelector('[data-act=undo]').disabled = !editor.can().undo();
    el.querySelector('[data-act=redo]').disabled = !editor.can().redo();
  };
  editor.on('selectionUpdate', sync); editor.on('transaction', sync);
  sync();
}

/* ---------- The editor ---------- */
function create({ element, toolbar, content = '', upload, uploadPage, ask, onChange, placeholder = 'Write here. Paste or drop pictures, or type / to add a block.' }) {
  let busy = 0;
  const status = () => element.classList.toggle('kb-uploading', busy > 0);
  const insertFiles = async (files, pos) => {
    for (const f of files) {
      busy++; status();
      try {
        const r = await upload(f);
        const node = /^image\//.test(r.type || f.type)
          ? { type: 'figure', attrs: { src: r.url, alt: '', width: 100 } }
          : { type: 'paragraph', content: [{ type: 'fileChip', attrs: { href: r.url, name: r.name || f.name, size: r.size || f.size } }] };
        if (typeof pos === 'number') editor.chain().focus().insertContentAt(pos, node).run();
        else editor.chain().focus().insertContent(node).run();
      } catch (e) { alert(`${f.name}: ${e.message}`); }
      finally { busy--; status(); }
    }
  };
  // Pictures pasted as HTML (from Word, a web page) arrive as data: addresses: upload them as files.
  const uploadInline = async () => {
    const todo = [];
    editor.state.doc.descendants((n, p) => { if (n.type.name === 'figure' && /^data:image\//.test(n.attrs.src || '')) todo.push(n.attrs.src); });
    for (const src of todo) {
      try {
        const blob = await (await fetch(src)).blob();
        const ext = (blob.type.split('/')[1] || 'png').replace('jpeg', 'jpg');
        const r = await upload(new File([blob], `pasted.${ext}`, { type: blob.type }));
        editor.state.doc.descendants((n, p) => {
          if (n.type.name === 'figure' && n.attrs.src === src) editor.view.dispatch(editor.state.tr.setNodeMarkup(p, undefined, { ...n.attrs, src: r.url }));
        });
      } catch { /* left as it is; the server drops data: pictures when saving */ }
    }
  };
  const filePick = accept => {
    const inp = Object.assign(document.createElement('input'), { type: 'file', accept, multiple: true });
    inp.onchange = () => insertFiles([...inp.files]);
    inp.click();
  };
  const askLink = async () => {
    const prev = editor.getAttributes('link').href || '';
    const v = await ask({ title: prev ? 'Change link' : 'Add a link', label: 'Address, or the name of another article', value: prev, link: true });
    if (v === null || v === undefined) return;
    if (!v.trim()) { editor.chain().focus().extendMarkRange('link').unsetLink().run(); return; }
    const href = /^(https?:|mailto:|\/|#)/i.test(v.trim()) ? v.trim() : 'https://' + v.trim();
    if (editor.state.selection.empty && !editor.isActive('link')) editor.chain().focus().insertContent({ type: 'text', text: v.label || href, marks: [{ type: 'link', attrs: { href } }] }).run();
    else editor.chain().focus().extendMarkRange('link').setLink({ href }).run();
  };

  const editor = new Editor({
    element,
    content,
    extensions: [
      StarterKit.configure({ codeBlock: false, heading: { levels: [1, 2, 3, 4] } }),
      Underline, Highlight, TextStyle, Color,
      Link.configure({ openOnClick: false, autolink: true, HTMLAttributes: { rel: 'noopener noreferrer', target: null } }),
      TextAlign.configure({ types: ['heading', 'paragraph'] }),
      Table.configure({ resizable: false }), TableRow, TableHeader, TableCell,
      TaskList, TaskItem.configure({ nested: true }),
      CodeBlockLowlight.configure({ lowlight, defaultLanguage: 'plaintext' }),
      Placeholder.configure({ placeholder }),
      Figure, Callout, FileChip, Embed,
    ],
    editorProps: {
      attributes: { class: 'kb-body kb-editing', spellcheck: 'true' },
      handlePaste: (view, e) => {
        const files = [...(e.clipboardData?.files || [])];
        if (files.length && !e.clipboardData.getData('text/html')) { e.preventDefault(); insertFiles(files); return true; }
        setTimeout(uploadInline, 0);
        return false;
      },
      handleDrop: (view, e, slice, moved) => {
        const files = [...(e.dataTransfer?.files || [])];
        if (moved || !files.length) return false;
        e.preventDefault();
        const pos = view.posAtCoords({ left: e.clientX, top: e.clientY })?.pos;
        insertFiles(files, pos);
        return true;
      },
      handleKeyDown: (view, e) => {
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') { e.preventDefault(); askLink(); return true; }
        return false;
      },
    },
    onUpdate: () => onChange?.(),
  });
  editor.storage.figure.ask = ask;
  // Pick an .html file and keep it as a page; done(r) replaces one, otherwise it's inserted.
  editor.storage.embed.pick = done => {
    if (!uploadPage) return;
    const inp = Object.assign(document.createElement('input'), { type: 'file', accept: '.html,.htm,text/html' });
    inp.onchange = async () => {
      const f = inp.files[0]; if (!f) return;
      busy++; status();
      try {
        const r = await uploadPage(f);
        if (done) done(r);
        else editor.chain().focus().insertContent({ type: 'embed', attrs: { src: r.url, title: r.title || f.name } }).run();
      } catch (e) { alert(`${f.name}: ${e.message}`); }
      finally { busy--; status(); }
    };
    inp.click();
  };
  if (toolbar) buildToolbar(toolbar, editor, filePick, askLink);
  const closeSlash = slashMenu(editor, filePick);
  return {
    editor,
    getHTML: () => editor.getHTML(),
    isEmpty: () => editor.isEmpty,
    busy: () => busy > 0,
    setContent: html => editor.commands.setContent(html || '', false),
    insertTemplate: html => editor.chain().focus().insertContent(html).run(),
    focus: () => editor.commands.focus('end'),
    destroy: () => { closeSlash(); editor.destroy(); },
  };
}

/* Highlight code blocks in a saved article (reading, not editing). */
function highlight(root) {
  root.querySelectorAll('pre code').forEach(code => {
    const lang = (/language-(\w+)/.exec(code.className) || [])[1];
    if (!lang || !LANGS[lang] || code.dataset.hl) return;
    const tree = lowlight.highlight(lang, code.textContent);
    const html = n => n.type === 'text' ? esc(n.value)
      : n.type === 'element' ? `<span class="${esc((n.properties.className || []).join(' '))}">${n.children.map(html).join('')}</span>`
      : (n.children || []).map(html).join('');
    code.innerHTML = html(tree);
    code.dataset.hl = '1';
  });
}

window.KBEditor = { create, highlight, mountEmbeds, LANG_NAMES };
