"""Knowledge base HTML: making an article's HTML safe, its plain text for search, and turning other
documents into article HTML (Word .docx, a web page, a Confluence page or space export).

Every article is saved through clean(): only the tags and attributes the editor makes are kept, links
can only be http(s), mailto or on this site, and pictures can only come from this site (pasted pictures
are uploaded first, so a data: picture is dropped). Styles are cut down to width, colour and alignment.

Imports return (title, html, files): files are [(name, type, bytes)] for the pictures and attachments
the document holds; the caller saves each and swaps `kbfile:N` (N its place in the list) for its address.
"""
import html as htmllib
import io
import posixpath
import re
import zipfile
from html.parser import HTMLParser

import nh3

TAGS = {"p", "br", "h1", "h2", "h3", "h4", "strong", "b", "em", "i", "u", "s", "del", "code", "pre", "mark", "span", "a",
        "ul", "ol", "li", "blockquote", "hr", "table", "thead", "tbody", "tr", "th", "td", "colgroup", "col", "figure",
        "figcaption", "img", "div", "label", "input", "sub", "sup"}
ATTRS = {
    "*": {"class"},
    "a": {"href", "data-name", "data-size", "download", "title"},
    "img": {"src", "alt", "data-width"},
    "figure": {"style", "data-width", "data-align"},
    "div": {"data-kind", "data-type", "data-src", "data-title", "data-height"},
    "ul": {"data-type"},
    "li": {"data-type", "data-checked"},
    "input": {"type", "checked", "disabled"},
    "p": {"style"}, "h1": {"style"}, "h2": {"style"}, "h3": {"style"}, "h4": {"style"},
    "span": {"style"}, "mark": {"data-color", "style"},
    "td": {"colspan", "rowspan", "colwidth"}, "th": {"colspan", "rowspan", "colwidth"},
    "ol": {"start"}, "col": {"style"},
}
CLASSES = re.compile(r"^(kb-img|kb-callout|kb-file|kb-embed|language-[a-z]+|hljs[\w-]*)$")
STYLE = {"width": re.compile(r"^\d{1,3}(\.\d+)?(%|px)$"), "min-width": re.compile(r"^\d{1,4}px$"),
         "color": re.compile(r"^(#[0-9a-fA-F]{3,8}|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\))$"),
         "background-color": re.compile(r"^(#[0-9a-fA-F]{3,8}|rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\))$"),
         "text-align": re.compile(r"^(left|right|center|justify)$")}
LOCAL = re.compile(r"^(/|#)")
MAX_HTML = 2_000_000


def _filter(tag: str, attr: str, value: str):
    if attr == "class":
        keep = [c for c in value.split() if CLASSES.match(c)]
        return " ".join(keep) or None
    if attr == "style":
        out = []
        for part in value.split(";"):
            k, _, v = part.partition(":")
            k, v = k.strip().lower(), v.strip()
            if k in STYLE and STYLE[k].match(v):
                out.append(f"{k}: {v}")
        return "; ".join(out) or None
    if tag == "div" and attr == "data-src":
        return value if re.fullmatch(r"/kb/api/embed/[0-9a-f]{32}", value) else None   # a page kept with its design (below)
    if tag == "div" and attr == "data-height":
        return value if re.fullmatch(r"\d{2,5}", value) else None
    if tag == "img" and attr == "src":
        return value if value.startswith("/kb/api/files/") else None   # only pictures uploaded here
    if tag == "input" and attr == "type":
        return value if value == "checkbox" else None
    return value


def clean(html: str) -> str:
    if len(html or "") > MAX_HTML:
        raise ValueError("That article is too long to save (2 MB of text at most). Split it into a few articles.")
    return nh3.clean(html or "", tags=TAGS, attributes=ATTRS, attribute_filter=_filter,
                     url_schemes={"http", "https", "mailto"}, link_rel="noopener noreferrer", strip_comments=True)


def text_of(html: str) -> str:
    """The words in an article, for search and the summary line."""
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html or "", flags=re.S | re.I)
    s = re.sub(r"<(br|/p|/h\d|/li|/td|/th|/tr|/div|/pre|/figcaption|hr)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    return re.sub(r"[ \t\r\f\v]+", " ", re.sub(r"\n\s*\n+", "\n", s)).strip()


def headings(html: str) -> list[dict]:
    return [{"level": int(m[1]), "text": text_of(m[2])[:200]} for m in re.finditer(r"<h([1-4])[^>]*>(.*?)</h\1>", html or "", re.S)]


def file_ids(html: str) -> set[str]:
    """The uploaded files an article's HTML uses."""
    return set(re.findall(r"/kb/api/(?:files|embed)/([0-9a-f]{32})", html or ""))


# ---------- A small DOM, for imports ----------

class El:
    __slots__ = ("tag", "attrs", "kids", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag, self.attrs, self.kids, self.parent = tag, dict(attrs or {}), [], parent

    def find_all(self, pred):
        for k in self.kids:
            if isinstance(k, El):
                if pred(k):
                    yield k
                yield from k.find_all(pred)

    def find(self, pred):
        return next(self.find_all(pred), None)

    def cls(self) -> set:
        return set((self.attrs.get("class") or "").split())

    def text(self) -> str:
        return "".join(k if isinstance(k, str) else k.text() for k in self.kids)


VOID = {"br", "img", "hr", "input", "meta", "link", "col", "area", "base", "source", "wbr"}


class _Tree(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = El("#root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        el = El(tag, {k: v or "" for k, v in attrs}, self.cur)
        self.cur.kids.append(el)
        if tag not in VOID:
            self.cur = el

    def handle_startendtag(self, tag, attrs):
        self.cur.kids.append(El(tag, {k: v or "" for k, v in attrs}, self.cur))

    def handle_endtag(self, tag):
        x = self.cur
        while x is not self.root and x.tag != tag:
            x = x.parent
        if x is not self.root:
            self.cur = x.parent

    def handle_data(self, data):
        self.cur.kids.append(data)


def parse(html: str) -> El:
    t = _Tree()
    t.feed(html)
    t.close()
    return t.root


def render(el, out=None) -> str:
    out = [] if out is None else out
    for k in el.kids:
        if isinstance(k, str):
            out.append(k if el.tag in ("style", "script") else htmllib.escape(k, quote=False))   # CSS is kept as it is
            continue
        attrs = "".join(f' {a}="{htmllib.escape(v)}"' for a, v in k.attrs.items())
        out.append(f"<{k.tag}{attrs}>")
        if k.tag not in VOID:
            render(k, out)
            out.append(f"</{k.tag}>")
    return "".join(out)


# ---------- Web pages and Confluence ----------

CONFLUENCE_CALLOUT = {"information": "info", "info": "info", "note": "warning", "warning": "danger", "tip": "tip"}


def _from_web(root: El, resolve) -> str:
    """Body HTML from a page: Confluence's macros turned into callouts and code blocks, pictures and
    attachments (resolve(src) → 'kbfile:N' or None) pointed at the uploaded copies."""
    body = (root.find(lambda e: e.attrs.get("id") == "main-content")
            or root.find(lambda e: e.tag == "body") or root)
    for e in list(body.find_all(lambda e: e.tag in ("script", "style", "noscript"))):
        e.parent.kids.remove(e)
    for e in list(body.find_all(lambda e: e.tag == "div" and any(c.startswith("confluence-information-macro") for c in e.cls()))):
        kind = next((CONFLUENCE_CALLOUT[c.rsplit("-", 1)[-1]] for c in e.cls() if c.rsplit("-", 1)[-1] in CONFLUENCE_CALLOUT), "info")
        inner = e.find(lambda x: "confluence-information-macro-body" in x.cls()) or e
        e.tag, e.attrs, e.kids = "div", {"class": "kb-callout", "data-kind": kind}, inner.kids if inner is not e else e.kids
    for e in list(body.find_all(lambda e: e.tag == "pre")):
        txt = e.text()
        lang = re.search(r"brush:\s*(\w+)", e.attrs.get("data-syntaxhighlighter-params", "")) or re.search(r"language-(\w+)", e.attrs.get("class", ""))
        e.attrs = {}
        e.kids = [El("code", {"class": f"language-{_lang(lang[1] if lang else '')}"}, e)]
        e.kids[0].kids = [txt]
    for e in list(body.find_all(lambda e: e.tag == "img")):
        src = resolve(e.attrs.get("src", ""))
        if src:
            fig = El("figure", {"class": "kb-img", "data-width": "100"}, e.parent)
            img = El("img", {"src": src, "alt": e.attrs.get("alt", "")}, fig)
            fig.kids = [img, El("figcaption", {}, fig)]
            e.parent.kids[e.parent.kids.index(e)] = fig
        else:
            e.parent.kids.remove(e)
    for e in list(body.find_all(lambda e: e.tag == "a" and e.attrs.get("href"))):
        h = e.attrs["href"]
        if not re.match(r"^(https?:|mailto:)", h, re.I):
            src = resolve(h)
            if src and src.startswith("kbfile:"):
                e.attrs = {"class": "kb-file", "href": src, "data-name": posixpath.basename(h.split("?")[0]) or e.text()}
            else:
                e.attrs = {}
    return render(body)


LANG = {"sh": "bash", "bash": "bash", "shell": "shell", "powershell": "powershell", "ps": "powershell", "ps1": "powershell",
        "cmd": "dos", "bat": "dos", "json": "json", "yaml": "yaml", "yml": "yaml", "xml": "xml", "html": "xml", "py": "python",
        "python": "python", "js": "javascript", "javascript": "javascript", "sql": "sql", "ini": "ini"}


def _lang(x: str) -> str:
    return LANG.get((x or "").lower(), "plaintext")


def _title_of(root: El, fallback: str) -> str:
    t = root.find(lambda e: e.attrs.get("id") == "title-text") or root.find(lambda e: e.tag == "title")
    s = re.sub(r"\s+", " ", t.text()).strip() if t else ""
    if " : " in s:   # Confluence: "Space : Page"
        s = s.split(" : ", 1)[1]
    return (s or fallback)[:200]


IMAGE_EXT = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def _type_of(name: str) -> str:
    e = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return IMAGE_EXT.get(e) or {"pdf": "application/pdf", "txt": "text/plain", "csv": "text/csv", "zip": "application/zip"}.get(e, "application/octet-stream")


def from_html(data: bytes, name: str) -> tuple[str, str, list]:
    """One web page (or a Confluence page saved as HTML). Pictures on other sites are left out."""
    root = parse(data.decode("utf-8", errors="replace"))
    return _title_of(root, name.rsplit(".", 1)[0]), _from_web(root, lambda src: None), []


def from_confluence_zip(data: bytes) -> list[dict]:
    """A Confluence space exported as HTML (a zip): every page, with its place in the page tree (from
    index.html), its pictures and attachments. [{key, parent, title, html, files}]."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ValueError("That isn't a zip file.")
    names = [n for n in z.namelist() if not n.endswith("/")]
    if sum(z.getinfo(n).file_size for n in names) > 300 * 1024 * 1024:
        raise ValueError("That export is too big to import (300 MB unzipped at most).")
    pages = [n for n in names if n.lower().endswith(".html") and posixpath.basename(n).lower() != "index.html"]
    if not pages:
        raise ValueError("There are no pages in that zip. Export the space from Confluence as HTML.")
    by_base = {posixpath.basename(n): n for n in pages}
    parent: dict[str, str | None] = {}
    index = next((n for n in names if posixpath.basename(n).lower() == "index.html"), None)
    if index:   # the page tree: nested <ul>s of links
        root = parse(z.read(index).decode("utf-8", errors="replace"))

        def walk(ul, up):
            for li in (k for k in ul.kids if isinstance(k, El) and k.tag == "li"):
                a = next((k for k in li.kids if isinstance(k, El) and k.tag == "a"), None) or li.find(lambda e: e.tag == "a")
                key = posixpath.basename(a.attrs.get("href", "")) if a else ""
                if key in by_base:
                    parent.setdefault(key, up)
                for sub in (k for k in li.kids if isinstance(k, El) and k.tag == "ul"):
                    walk(sub, key if key in by_base else up)
        for ul in root.find_all(lambda e: e.tag == "ul" and not (e.parent and e.parent.tag == "li")):
            walk(ul, None)
    out = []
    for key in sorted(by_base, key=lambda k: (list(parent).index(k) if k in parent else 10 ** 6, k)):
        path = by_base[key]
        root = parse(z.read(path).decode("utf-8", errors="replace"))
        files, seen = [], {}

        def resolve(src, base=posixpath.dirname(path)):
            src = htmllib.unescape(src.split("?")[0].split("#")[0])
            if not src or re.match(r"^[a-z]+:", src, re.I):
                return None
            full = posixpath.normpath(posixpath.join(base, src))
            if full not in names or full.lower().endswith(".html"):
                return None
            if full not in seen:
                if z.getinfo(full).file_size > 25 * 1024 * 1024:
                    return None
                seen[full] = len(files)
                files.append((posixpath.basename(full), _type_of(full), z.read(full)))
            return f"kbfile:{seen[full]}"
        out.append({"key": key, "parent": parent.get(key), "title": _title_of(root, key.rsplit(".", 1)[0].replace("_", " ")),
                    "html": _from_web(root, resolve), "files": files})
    return out


# ---------- Word ----------

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def from_docx(data: bytes, name: str) -> tuple[str, str, list]:
    """A Word document: headings, paragraphs (bold, italic, underline, strikethrough, links), bulleted
    and numbered lists, tables and pictures."""
    import docx
    try:
        d = docx.Document(io.BytesIO(data))
    except Exception:
        raise ValueError("That isn't a Word document (.docx).")
    files, title = [], ""
    rels = d.part.rels
    numfmt = _numbering(d)

    def runs(p_el) -> str:
        out = []
        for ch in p_el:
            if ch.tag == W + "r":
                out.append(run(ch))
            elif ch.tag == W + "hyperlink":
                rid = ch.get(R + "id")
                href = rels[rid].target_ref if rid in rels and rels[rid].is_external else ""
                inner = "".join(run(r) for r in ch.iter(W + "r"))
                out.append(f'<a href="{htmllib.escape(href)}">{inner}</a>' if href.startswith(("http", "mailto")) else inner)
        return "".join(out)

    def run(r) -> str:
        bits = []
        for ch in r:
            if ch.tag == W + "t":
                bits.append(htmllib.escape(ch.text or "", quote=False))
            elif ch.tag == W + "tab":
                bits.append(" ")
            elif ch.tag == W + "br":
                bits.append("<br>")
            elif ch.tag == W + "drawing":
                for blip in ch.iter(A + "blip"):
                    rid = blip.get(R + "embed")
                    if rid in rels and not rels[rid].is_external:
                        part = rels[rid].target_part
                        ext = posixpath.basename(part.partname).rsplit(".", 1)[-1].lower()
                        if ext in IMAGE_EXT:
                            files.append((f"picture{len(files) + 1}.{ext}", IMAGE_EXT[ext], part.blob))
                            bits.append(f'</p-split><figure class="kb-img" data-width="100"><img src="kbfile:{len(files) - 1}"><figcaption></figcaption></figure><p-split>')
        s = "".join(bits)
        rpr = r.find(W + "rPr")
        if rpr is not None and s.strip():
            on = lambda t: (x := rpr.find(W + t)) is not None and x.get(W + "val") not in ("0", "false", "none")   # noqa: E731
            if on("b"):
                s = f"<strong>{s}</strong>"
            if on("i"):
                s = f"<em>{s}</em>"
            if on("u"):
                s = f"<u>{s}</u>"
            if on("strike"):
                s = f"<s>{s}</s>"
            font = rpr.find(W + "rFonts")
            if font is not None and re.search(r"courier|consolas|mono", font.get(W + "ascii") or "", re.I):
                s = f"<code>{s}</code>"
        return s

    def para(p) -> tuple[str, str]:
        """(kind, html): kind is h1..h4, p, or li:<ul|ol>:<level>."""
        style = (p.style.name if p.style is not None else "") or ""
        inner = runs(p._p)
        num = p._p.find(f"{W}pPr/{W}numPr")
        m = re.match(r"heading\s*(\d)", style, re.I)
        if style.lower() == "title":
            return "title", inner
        if m:
            return f"h{min(4, max(1, int(m[1])))}", inner
        if num is not None or re.match(r"list", style, re.I):
            lvl = int((num.find(W + "ilvl").get(W + "val") if num is not None and num.find(W + "ilvl") is not None else 0) or 0)
            nid = num.find(W + "numId").get(W + "val") if num is not None and num.find(W + "numId") is not None else ""
            kind = "ol" if numfmt.get((nid, lvl), "bullet" if "bullet" in style.lower() else "decimal" if "number" in style.lower() else "bullet") != "bullet" else "ul"
            return f"li:{kind}:{min(lvl, 4)}", inner
        return "p", inner

    def table(t) -> str:
        rows = []
        for i, r in enumerate(t.rows):
            cells = []
            for c in r.cells:
                body = "".join(f"<p>{runs(p._p)}</p>" for p in c.paragraphs)
                cells.append(f"<{'th' if i == 0 else 'td'}>{body}</{'th' if i == 0 else 'td'}>")
            rows.append(f"<tr>{''.join(cells)}</tr>")
        return f"<table><tbody>{''.join(rows)}</tbody></table>"

    out, stack = [], []   # stack: open lists [(kind, level)]

    def close_lists(to=0):
        while len(stack) > to:
            out.append(f"</li></{stack.pop()[0]}>")
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    for el in d.element.body.iterchildren():
        if el.tag == W + "tbl":
            close_lists()
            out.append(table(Table(el, d)))
            continue
        if el.tag != W + "p":
            continue
        kind, inner = para(Paragraph(el, d))
        if kind == "title":
            title = title or re.sub(r"<[^>]+>", "", inner).strip()
            continue
        if kind.startswith("li:"):
            _, lk, lvl = kind.split(":")
            lvl = int(lvl)
            while len(stack) > lvl + 1:
                out.append(f"</li></{stack.pop()[0]}>")
            if len(stack) == lvl + 1 and stack[-1][0] != lk:   # a bulleted list straight after a numbered one
                out.append(f"</li></{stack.pop()[0]}>")
            if len(stack) == lvl + 1:
                out.append("</li>")
            while len(stack) < lvl + 1:
                out.append(f"<{lk}>")
                stack.append((lk, len(stack)))
            out.append(f"<li><p>{inner}</p>")
            continue
        close_lists()
        if not re.sub(r"<[^>]+>", "", inner).strip() and "<figure" not in inner:
            continue
        tag = "p" if kind == "p" else kind
        out.append(f"<{tag}>{inner}</{tag}>")
    close_lists()
    html = "".join(out)
    html = re.sub(r"<(p|h\d)></p-split>", "", html)                       # a picture at the start of a paragraph
    html = re.sub(r"<p-split></(p|h\d)>", "", html)                       # … or at its end
    html = re.sub(r"</p-split>", lambda m: "</p>", html).replace("<p-split>", "<p>")
    html = re.sub(r"<p>\s*</p>", "", html)
    if not title:
        title = (d.core_properties.title or "").strip() or name.rsplit(".", 1)[0]
    return title[:200], html, files


def _numbering(d) -> dict:
    """(numId, level) → numFmt ('bullet', 'decimal' …) from the document's numbering part."""
    try:
        part = d.part.numbering_part
    except (NotImplementedError, KeyError, AttributeError):
        return {}
    el = part.element
    abstract = {}
    for an in el.iter(W + "abstractNum"):
        aid = an.get(W + "abstractNumId")
        for lvl in an.iter(W + "lvl"):
            f = lvl.find(W + "numFmt")
            abstract[(aid, int(lvl.get(W + "ilvl") or 0))] = f.get(W + "val") if f is not None else "bullet"
    out = {}
    for num in el.iter(W + "num"):
        nid = num.get(W + "numId")
        a = num.find(W + "abstractNumId")
        aid = a.get(W + "val") if a is not None else None
        for (x, lvl), fmt in abstract.items():
            if x == aid:
                out[(nid, lvl)] = fmt
    return out


# ---------- Pages kept with their own design ----------
# A designed page (a flowchart, cards, its own CSS) can't become editable article text without losing
# its look, so it can be kept whole and shown in the article in a frame. What's kept can't run anything:
# scripts, frames, forms, plugins, event handlers and javascript: links are taken out here, and the page
# is served with a policy that blocks scripts and anything from other sites (fonts from Google Fonts aside).

EMBED_DROP = {"script", "iframe", "frame", "frameset", "object", "embed", "applet", "base", "form", "noscript", "portal"}
EMBED_MAX = 5 * 1024 * 1024
FONT_CSS = re.compile(r"^https://fonts\.(googleapis|gstatic)\.com(/|$)", re.I)


def embed_page(data: bytes, name: str = "") -> tuple[str, str, str]:
    """(title, the page made safe to show, its text for search)."""
    if len(data) > EMBED_MAX:
        raise ValueError("That page is too big to keep as it is (5 MB at most).")
    root = parse(data.decode("utf-8", errors="replace"))

    def scrub(el):
        for k in list(el.kids):
            if not isinstance(k, El):
                continue
            font_link = k.tag == "link" and k.attrs.get("rel", "").lower() in ("stylesheet", "preconnect") and FONT_CSS.match(k.attrs.get("href", ""))
            if k.tag in EMBED_DROP or (k.tag == "meta" and "http-equiv" in k.attrs) or (k.tag == "link" and not font_link):
                el.kids.remove(k)
                continue
            for a in list(k.attrs):
                v = (k.attrs[a] or "").strip()
                if a.lower().startswith("on") or a.lower() in ("formaction", "srcdoc", "ping") or \
                        (a.lower() in ("href", "src", "xlink:href", "action", "poster", "background") and re.match(r"^\s*(javascript|vbscript|data:text)", v, re.I)):
                    del k.attrs[a]
            if k.tag == "a" and re.match(r"^https?:", k.attrs.get("href", ""), re.I):
                k.attrs["target"], k.attrs["rel"] = "_blank", "noopener noreferrer"
            scrub(k)
    scrub(root)
    title_el = root.find(lambda e: e.tag == "title") or root.find(lambda e: e.tag == "h1")
    title = re.sub(r"\s+", " ", title_el.text()).strip() if title_el else ""
    body = root.find(lambda e: e.tag == "body") or root
    style_free = El("#x")
    style_free.kids = [k for k in body.kids]
    text = text_of(render(style_free))
    return (title or name.rsplit(".", 1)[0])[:200], "<!doctype html>\n" + render(root), text
