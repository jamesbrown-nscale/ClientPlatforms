"""Knowledge base (/kb): how-tos, runbooks and guides, written in the page with full formatting and pictures.

Spaces hold articles, and articles can sit under other articles (a tree you drag to reorder). An article
has its published version, which readers see, and a draft, which editors change: the editor saves the
draft as you type, and Publish makes it the published version (every publish is kept as a version, to
compare or restore). An article that has never been published is a draft only editors see.

Access is the tool's level (Settings → Permissions): view reads, comments and says whether it helped;
edit writes, publishes, moves, imports and deletes articles; admin also manages spaces and templates
and sees the recycle bin.

Pictures and attachments are uploaded as you paste or drop them (kb_files, in the database) and served
to signed-in people only. Article HTML is cleaned on every save (kbhtml.clean).

Search is SQLite full-text search (FTS5) over published titles, text and tags.

Articles can be linked to people (an email), devices (a hostname), platforms (Mac, Windows, Linux),
departments, Team Planning plans and projects; /api/linked finds the articles for any of those, so
Users, Team Planning and Projects can show them.
"""
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from . import access, kbhtml
from .inbox import notify
from .store import Store

TOOL = "kb"
LEVELS = {"view": 1, "edit": 2, "admin": 3}
MAX_FILE = 25 * 1024 * 1024
IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
LINK_KINDS = {"user": "Person", "device": "Device", "platform": "Platform", "department": "Department", "plan": "Team Planning plan",
              "project": "Project", "github": "GitHub"}
GITHUB = re.compile(r"^(?:https?://)?(?:www\.)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(/[^\s?#]*)?(?:[?#]\S*)?$", re.I)
PLATFORMS = ["Mac", "Windows", "Linux", "iOS", "Android"]
REVIEW_MONTHS = (0, 1, 3, 6, 12, 24)
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

router = APIRouter()
_EDITOR_V = ""
_store: Store | None = None
STATIC: Path | None = None


class KBUser:
    def __init__(self, email: str, name: str, level: str, admin: bool):
        self.email, self.name, self.level = email, name, level
        self.admin = admin or level == "admin"

    @property
    def can_edit(self) -> bool:
        return LEVELS.get(self.level, 0) >= 2 or self.admin


def current(request: Request) -> KBUser | None:
    who = access.identity(request, TOOL)
    if not who:
        return None
    return KBUser(who["email"], who["name"], who.get("level") or "edit", bool(who.get("admin")))


def require(request: Request) -> KBUser:
    u = current(request)
    if not u:
        raise HTTPException(401, access.sign_in_message())
    if request.method not in ("GET", "HEAD") and request.headers.get("x-requested-with") != "nscale-admin":
        raise HTTPException(403, "Missing request header.")
    return u


def editor(user: KBUser = Depends(require)) -> KBUser:
    if not user.can_edit:
        raise HTTPException(403, "You can read the knowledge base, but not change it.")
    return user


def kb_admin(user: KBUser = Depends(require)) -> KBUser:
    if not user.admin:
        raise HTTPException(403, "Only knowledge base admins can do that.")
    return user


def bin_admin(user: KBUser = Depends(require)) -> str:
    if not user.admin:
        raise HTTPException(403, "Only admins can see the recycle bin.")
    return user.email


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def db():
    return _store.db()


def setup(store: Store, static_dir: Path) -> None:
    global _store, STATIC
    _store, STATIC = store, static_dir
    with store.lock, store.db() as d:
        d.executescript("""
        CREATE TABLE IF NOT EXISTS kb_spaces (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '', icon TEXT DEFAULT 'book',
            position INTEGER DEFAULT 0, created_by TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS kb_articles (
            id TEXT PRIMARY KEY, space_id TEXT NOT NULL REFERENCES kb_spaces(id) ON DELETE CASCADE,
            parent_id TEXT REFERENCES kb_articles(id) ON DELETE CASCADE, position INTEGER DEFAULT 0,
            title TEXT NOT NULL DEFAULT '', body TEXT DEFAULT '', published INTEGER DEFAULT 0, version INTEGER DEFAULT 0,
            draft_title TEXT, draft_body TEXT, draft_by TEXT, draft_by_name TEXT, draft_at TEXT,
            tags TEXT DEFAULT '[]', owner TEXT DEFAULT '', owner_name TEXT DEFAULT '',
            review_months INTEGER DEFAULT 6, review_by TEXT DEFAULT '', reviewed_at TEXT DEFAULT '',
            views INTEGER DEFAULT 0, created_by TEXT, created_by_name TEXT, created_at TEXT,
            updated_by TEXT, updated_by_name TEXT, updated_at TEXT, published_at TEXT);
        CREATE INDEX IF NOT EXISTS kb_articles_space ON kb_articles(space_id, parent_id, position);
        CREATE TABLE IF NOT EXISTS kb_versions (
            id TEXT PRIMARY KEY, article_id TEXT NOT NULL REFERENCES kb_articles(id) ON DELETE CASCADE, n INTEGER NOT NULL,
            title TEXT, body TEXT, note TEXT DEFAULT '', by TEXT, by_name TEXT, at TEXT);
        CREATE INDEX IF NOT EXISTS kb_versions_article ON kb_versions(article_id, n);
        CREATE TABLE IF NOT EXISTS kb_files (
            id TEXT PRIMARY KEY, article_id TEXT REFERENCES kb_articles(id) ON DELETE CASCADE, name TEXT NOT NULL,
            type TEXT NOT NULL, size INTEGER NOT NULL, data BLOB NOT NULL, created_by TEXT, created_at TEXT);
        CREATE INDEX IF NOT EXISTS kb_files_article ON kb_files(article_id);
        CREATE TABLE IF NOT EXISTS kb_comments (
            id TEXT PRIMARY KEY, article_id TEXT NOT NULL REFERENCES kb_articles(id) ON DELETE CASCADE,
            author TEXT, author_name TEXT, body TEXT NOT NULL, created_at TEXT);
        CREATE TABLE IF NOT EXISTS kb_feedback (
            article_id TEXT NOT NULL REFERENCES kb_articles(id) ON DELETE CASCADE, email TEXT NOT NULL, name TEXT,
            helpful INTEGER NOT NULL, note TEXT DEFAULT '', at TEXT, PRIMARY KEY (article_id, email));
        CREATE TABLE IF NOT EXISTS kb_links (
            article_id TEXT NOT NULL REFERENCES kb_articles(id) ON DELETE CASCADE, kind TEXT NOT NULL, ref TEXT NOT NULL,
            label TEXT DEFAULT '', PRIMARY KEY (article_id, kind, ref));
        CREATE INDEX IF NOT EXISTS kb_links_ref ON kb_links(kind, ref);
        CREATE TABLE IF NOT EXISTS kb_templates (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT DEFAULT '', body TEXT DEFAULT '', builtin INTEGER DEFAULT 0,
            position INTEGER DEFAULT 0, created_by TEXT, created_at TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(article_id UNINDEXED, title, body, tags, tokenize='porter unicode61');
        """)
        # Folders sit in the tree like articles, to group them; they have no text of their own.
        if "folder" not in {c[1] for c in d.execute("PRAGMA table_info(kb_articles)")}:
            d.execute("ALTER TABLE kb_articles ADD COLUMN folder INTEGER DEFAULT 0")
        if not d.execute("SELECT 1 FROM kb_templates LIMIT 1").fetchone():
            for i, (name, about, body) in enumerate(TEMPLATES):
                d.execute("INSERT INTO kb_templates (id, name, description, body, builtin, position, created_at) VALUES (?, ?, ?, ?, 1, ?, ?)",
                          (uuid.uuid4().hex, name, about, body, i, now()))


TEMPLATES = [
    ("How-to", "Steps to get something done, with what you need first.",
     "<h2>Before you start</h2><ul><li><p>What you need (access, a device, a licence)</p></li></ul>"
     "<h2>Steps</h2><ol><li><p>First step</p></li><li><p>Second step</p></li></ol>"
     "<div class=\"kb-callout\" data-kind=\"tip\"><p>A tip that saves time.</p></div><h2>Check it worked</h2><p>What you should see.</p>"),
    ("Troubleshooting", "A problem, its causes and how to fix each.",
     "<h2>Symptoms</h2><p>What the person sees, and any error message.</p><h2>Cause</h2><p>Why it happens.</p>"
     "<h2>Fix</h2><ol><li><p>Step</p></li></ol><pre><code class=\"language-bash\"># command</code></pre>"
     "<h2>If that didn't work</h2><p>Escalate to …</p>"),
    ("Runbook", "An operational procedure: when to run it, how, and how to roll back.",
     "<div class=\"kb-callout\" data-kind=\"warning\"><p>Who can run this, and when.</p></div><h2>When to use</h2><p></p>"
     "<h2>Procedure</h2><ol><li><p>Step</p></li></ol><h2>Roll back</h2><ol><li><p>Step</p></li></ol>"
     "<h2>Contacts</h2><table><tbody><tr><th><p>Role</p></th><th><p>Who</p></th></tr><tr><td><p>Owner</p></td><td><p></p></td></tr></tbody></table>"),
    ("New starter guide", "Everything a new joiner needs in their first week.",
     "<h2>Day one</h2><ul data-type=\"taskList\"><li data-type=\"taskItem\" data-checked=\"false\"><label><input type=\"checkbox\"><span></span></label><div><p>Collect your laptop</p></div></li>"
     "<li data-type=\"taskItem\" data-checked=\"false\"><label><input type=\"checkbox\"><span></span></label><div><p>Sign in with Okta</p></div></li></ul>"
     "<h2>Your accounts</h2><p></p><h2>Getting help</h2><p></p>"),
]


# ---------- Shapes ----------

def _tags(v) -> list[str]:
    try:
        return json.loads(v or "[]")
    except ValueError:
        return []


def _stale(r) -> bool:
    return bool(r["published"] and r["review_by"] and r["review_by"] < date.today().isoformat())


def _summary(r, extra: dict | None = None) -> dict:
    return {"id": r["id"], "spaceId": r["space_id"], "parentId": r["parent_id"], "position": r["position"],
            "title": r["title"] or r["draft_title"] or "Untitled", "published": bool(r["published"]), "folder": bool(r["folder"]),
            "hasDraft": r["draft_body"] is not None, "stale": _stale(r), "tags": _tags(r["tags"]),
            "updatedAt": r["updated_at"], "updatedByName": r["updated_by_name"], "reviewBy": r["review_by"],
            "views": r["views"], "owner": r["owner"], "ownerName": r["owner_name"], **(extra or {})}


def _visible(r, user: KBUser) -> bool:
    return bool(r["published"] or r["folder"]) or user.can_edit


def _shown(rows, user: KBUser) -> set[str]:
    """The ids a person sees in a space: editors see everything; readers see published articles,
    and the folders that hold one somewhere inside them."""
    if user.can_edit:
        return {r["id"] for r in rows}
    shown = {r["id"] for r in rows if r["published"] and not r["folder"]}
    parent = {r["id"]: r["parent_id"] for r in rows}
    folders = {r["id"] for r in rows if r["folder"]}
    for aid in list(shown):
        p, n = parent.get(aid), 0
        while p and n < 50:
            if p in folders:
                shown.add(p)
            p, n = parent.get(p), n + 1
    return shown


def _not_folder(r) -> None:
    if r["folder"]:
        raise HTTPException(422, "That's a folder: it holds articles, and has no text of its own.")


def _article(aid: str, user: KBUser):
    with db() as d:
        r = d.execute("SELECT * FROM kb_articles WHERE id = ?", (aid,)).fetchone()
    if not r or not _visible(r, user):
        raise HTTPException(404, "Article not found.")
    return r


def _space(sid: str):
    with db() as d:
        r = d.execute("SELECT * FROM kb_spaces WHERE id = ?", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, "Space not found.")
    return r


def _index(d, aid: str) -> None:
    """Keeps the article's search entry in step with its published version."""
    d.execute("DELETE FROM kb_fts WHERE article_id = ?", (aid,))
    r = d.execute("SELECT id, title, body, tags, published FROM kb_articles WHERE id = ?", (aid,)).fetchone()
    if r and r["published"]:
        text = kbhtml.text_of(r["body"])
        for fid in re.findall(r"/kb/api/embed/([0-9a-f]{32})", r["body"] or ""):   # pages kept with their design
            f = d.execute("SELECT data FROM kb_files WHERE id = ? AND type = 'text/html'", (fid,)).fetchone()
            if f:
                text += "\n" + kbhtml.text_of(bytes(f["data"]).decode("utf-8", errors="replace"))
        d.execute("INSERT INTO kb_fts (article_id, title, body, tags) VALUES (?, ?, ?, ?)",
                  (r["id"], r["title"], text, " ".join(_tags(r["tags"]))))


def _reindex_if_needed(d) -> None:
    """After a restore from the recycle bin (which puts rows back directly), rebuild the search index."""
    have = d.execute("SELECT COUNT(*) FROM kb_fts").fetchone()[0]
    want = d.execute("SELECT COUNT(*) FROM kb_articles WHERE published = 1").fetchone()[0]
    if have != want:
        d.execute("DELETE FROM kb_fts")
        for (aid,) in d.execute("SELECT id FROM kb_articles WHERE published = 1").fetchall():
            _index(d, aid)


def _months(start: date, n: int) -> date:
    m = start.month - 1 + n
    y, m = start.year + m // 12, m % 12 + 1
    return date(y, m, min(start.day, [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]))


# ---------- Page ----------

@router.get("/")
def page(request: Request):
    if not current(request):
        return HTMLResponse(f"<!doctype html><title>Knowledge base</title><p style='font-family:system-ui;padding:40px'>"
                            f"{access.sign_in_message()}</p>", status_code=403)
    # The editor script's address carries its build, so a browser never runs an old editor against new articles.
    global _EDITOR_V
    if not _EDITOR_V:
        import hashlib
        _EDITOR_V = hashlib.sha256((STATIC / "kb-editor.js").read_bytes()).hexdigest()[:12]
    html = (STATIC / "kb.html").read_text().replace('src="static/kb-editor.js"', f'src="static/kb-editor.js?v={_EDITOR_V}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@router.get("/api/me")
def me(user: KBUser = Depends(require)):
    return {"email": user.email, "name": user.name, "level": user.level, "canEdit": user.can_edit, "admin": user.admin,
            "linkKinds": LINK_KINDS, "platforms": PLATFORMS, "reviewMonths": REVIEW_MONTHS}


# ---------- Spaces ----------

class SpaceIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    icon: str | None = Field(default=None, max_length=30)


@router.get("/api/spaces")
def spaces(user: KBUser = Depends(require)):
    with db() as d:
        rows = d.execute("SELECT * FROM kb_spaces ORDER BY position, name").fetchall()
        counts = {r["space_id"]: r["n"] for r in d.execute(
            f"SELECT space_id, COUNT(*) AS n FROM kb_articles WHERE folder = 0 {'' if user.can_edit else 'AND published = 1'} GROUP BY space_id")}
    return {"spaces": [{"id": r["id"], "name": r["name"], "description": r["description"], "icon": r["icon"],
                        "articles": counts.get(r["id"], 0)} for r in rows]}


@router.post("/api/spaces")
def add_space(body: SpaceIn, user: KBUser = Depends(kb_admin)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "Give the space a name.")
    sid = uuid.uuid4().hex
    with _store.lock, db() as d:
        if d.execute("SELECT 1 FROM kb_spaces WHERE lower(name) = lower(?)", (name,)).fetchone():
            raise HTTPException(409, "There's already a space with that name.")
        pos = d.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM kb_spaces").fetchone()[0]
        d.execute("INSERT INTO kb_spaces (id, name, description, icon, position, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (sid, name, (body.description or "").strip(), body.icon or "book", pos, user.email, now()))
    return {"id": sid, **spaces(user)}


@router.patch("/api/spaces/{sid}")
def edit_space(sid: str, body: SpaceIn, user: KBUser = Depends(kb_admin)):
    _space(sid)
    f = {k: v.strip() for k, v in (("name", body.name), ("description", body.description), ("icon", body.icon)) if v is not None}
    if "name" in f and not f["name"]:
        raise HTTPException(422, "Give the space a name.")
    if f:
        with _store.lock, db() as d:
            d.execute(f"UPDATE kb_spaces SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", (*f.values(), sid))
    return spaces(user)


class OrderIn(BaseModel):
    ids: list[str] = Field(max_length=500)


@router.post("/api/spaces/order")
def order_spaces(body: OrderIn, user: KBUser = Depends(kb_admin)):
    with _store.lock, db() as d:
        for i, sid in enumerate(body.ids):
            d.execute("UPDATE kb_spaces SET position = ? WHERE id = ?", (i, sid))
    return spaces(user)


@router.delete("/api/spaces/{sid}")
def delete_space(sid: str, user: KBUser = Depends(kb_admin)):
    s = _space(sid)
    with _store.lock, db() as d:
        _store.bin.put(d, kind="Knowledge base space", label=s["name"], table="kb_spaces", where={"id": sid}, by=user.email, tool=TOOL)
        ids = [r[0] for r in d.execute("SELECT id FROM kb_articles WHERE space_id = ?", (sid,))]
        d.execute("DELETE FROM kb_spaces WHERE id = ?", (sid,))
        for aid in ids:
            d.execute("DELETE FROM kb_fts WHERE article_id = ?", (aid,))
    return spaces(user)


# ---------- The tree ----------

@router.get("/api/tree")
def tree(space: str, user: KBUser = Depends(require)):
    _space(space)
    with db() as d:
        rows = d.execute("SELECT * FROM kb_articles WHERE space_id = ? ORDER BY position, title", (space,)).fetchall()
    shown = _shown(rows, user)
    # A published article under an unpublished one is shown at the top for readers.
    return {"articles": [_summary(r, {"parentId": r["parent_id"] if r["parent_id"] in shown else None}) for r in rows if r["id"] in shown]}


# ---------- Articles ----------

class NewArticleIn(BaseModel):
    spaceId: str
    parentId: str | None = None
    title: str = Field(default="", max_length=200)
    templateId: str | None = None


@router.post("/api/articles")
def add_article(body: NewArticleIn, user: KBUser = Depends(editor)):
    _space(body.spaceId)
    html = ""
    if body.templateId:
        with db() as d:
            t = d.execute("SELECT body FROM kb_templates WHERE id = ?", (body.templateId,)).fetchone()
        html = t["body"] if t else ""
    return _create(user, body.spaceId, body.parentId, (body.title or "").strip() or "Untitled", html)


def _create(user: KBUser, space_id: str, parent_id: str | None, title: str, html: str, folder: bool = False) -> dict:
    aid, t = uuid.uuid4().hex, now()
    with _store.lock, db() as d:
        if parent_id and not d.execute("SELECT 1 FROM kb_articles WHERE id = ? AND space_id = ?", (parent_id, space_id)).fetchone():
            raise HTTPException(422, "That parent article isn't in this space.")
        if folder and d.execute("SELECT 1 FROM kb_articles WHERE space_id = ? AND parent_id IS ? AND folder = 1 AND lower(title) = lower(?)",
                                (space_id, parent_id, title)).fetchone():
            raise HTTPException(409, "There's already a folder with that name here.")
        pos = d.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM kb_articles WHERE space_id = ? AND parent_id IS ?",
                        (space_id, parent_id)).fetchone()[0]
        d.execute("INSERT INTO kb_articles (id, space_id, parent_id, position, title, draft_title, draft_body, draft_by, draft_by_name, "
                  "draft_at, owner, owner_name, review_months, created_by, created_by_name, created_at, updated_by, updated_by_name, updated_at) "
                  "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 6, ?, ?, ?, ?, ?, ?)",
                  (aid, space_id, parent_id, pos, title[:200], title[:200], kbhtml.clean(html), user.email, user.name, t, user.email, user.name,
                   user.email, user.name, t, user.email, user.name, t))
        if folder:
            d.execute("UPDATE kb_articles SET folder = 1, draft_title = NULL, draft_body = NULL, draft_by = NULL, draft_by_name = NULL, "
                      "draft_at = NULL, review_months = 0, owner = '', owner_name = '' WHERE id = ?", (aid,))
    return {"id": aid}


class FolderIn(BaseModel):
    spaceId: str | None = None
    parentId: str | None = None
    name: str = Field(default="", max_length=200)


@router.post("/api/folders")
def add_folder(body: FolderIn, user: KBUser = Depends(editor)):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "Give the folder a name.")
    _space(body.spaceId or "")
    return _create(user, body.spaceId, body.parentId, name, "", folder=True)


@router.patch("/api/folders/{fid}")
def rename_folder(fid: str, body: FolderIn, user: KBUser = Depends(editor)):
    r = _article(fid, user)
    name = body.name.strip()
    if not r["folder"]:
        raise HTTPException(422, "That's an article, not a folder.")
    if not name:
        raise HTTPException(422, "Give the folder a name.")
    with _store.lock, db() as d:
        if d.execute("SELECT 1 FROM kb_articles WHERE space_id = ? AND parent_id IS ? AND folder = 1 AND lower(title) = lower(?) AND id != ?",
                     (r["space_id"], r["parent_id"], name, fid)).fetchone():
            raise HTTPException(409, "There's already a folder with that name here.")
        d.execute("UPDATE kb_articles SET title = ?, updated_by = ?, updated_by_name = ?, updated_at = ? WHERE id = ?",
                  (name, user.email, user.name, now(), fid))
    return _full(_article(fid, user), user)


def _full(r, user: KBUser) -> dict:
    aid = r["id"]
    with db() as d:
        comments = d.execute("SELECT * FROM kb_comments WHERE article_id = ? ORDER BY created_at", (aid,)).fetchall()
        fb = d.execute("SELECT helpful, COUNT(*) AS n FROM kb_feedback WHERE article_id = ? GROUP BY helpful", (aid,)).fetchall()
        mine = d.execute("SELECT helpful, note FROM kb_feedback WHERE article_id = ? AND email = ?", (aid, user.email)).fetchone()
        notes = d.execute("SELECT name, email, note, at FROM kb_feedback WHERE article_id = ? AND helpful = 0 AND note != '' ORDER BY at DESC LIMIT 20",
                          (aid,)).fetchall() if user.can_edit else []
        links = d.execute("SELECT kind, ref, label FROM kb_links WHERE article_id = ? ORDER BY kind, label", (aid,)).fetchall()
        space = d.execute("SELECT id, name FROM kb_spaces WHERE id = ?", (r["space_id"],)).fetchone()
        crumbs, p = [], r["parent_id"]
        while p and len(crumbs) < 20:
            x = d.execute("SELECT id, parent_id, title, draft_title, published, folder FROM kb_articles WHERE id = ?", (p,)).fetchone()
            if not x:
                break
            if _visible(x, user):
                crumbs.insert(0, {"id": x["id"], "title": x["title"] or x["draft_title"] or "Untitled", "folder": bool(x["folder"])})
            p = x["parent_id"]
        children = d.execute("SELECT * FROM kb_articles WHERE parent_id = ? ORDER BY position, title", (aid,)).fetchall()
        everything = d.execute("SELECT id, parent_id, published, folder FROM kb_articles WHERE space_id = ?", (r["space_id"],)).fetchall() \
            if children and not user.can_edit else []
    shown = _shown(everything, user) if everything else None
    counts = {x["helpful"]: x["n"] for x in fb}
    out = {**_summary(r), "body": r["body"] if r["published"] else "", "version": r["version"], "reviewMonths": r["review_months"],
           "reviewedAt": r["reviewed_at"], "publishedAt": r["published_at"], "createdAt": r["created_at"], "createdByName": r["created_by_name"],
           "headings": kbhtml.headings(r["body"]), "space": {"id": space["id"], "name": space["name"]} if space else None, "crumbs": crumbs,
           "children": [_summary(c) for c in children if shown is None or c["id"] in shown],
           "comments": [{"id": c["id"], "author": c["author"], "authorName": c["author_name"], "body": c["body"], "createdAt": c["created_at"],
                         "canDelete": user.admin or c["author"] == user.email} for c in comments],
           "feedback": {"yes": counts.get(1, 0), "no": counts.get(0, 0), "mine": None if not mine else bool(mine["helpful"]),
                        "notes": [dict(n) for n in notes]},
           "links": [{"kind": x["kind"], "ref": x["ref"], "label": x["label"] or x["ref"]} for x in links]}
    if user.can_edit and r["draft_body"] is not None:
        out["draft"] = {"title": r["draft_title"] or "", "body": r["draft_body"], "by": r["draft_by"], "byName": r["draft_by_name"], "at": r["draft_at"]}
    return out


@router.get("/api/articles/{aid}")
def read_article(aid: str, view: bool = False, user: KBUser = Depends(require)):
    r = _article(aid, user)
    if view and r["published"]:
        with _store.lock, db() as d:
            d.execute("UPDATE kb_articles SET views = views + 1 WHERE id = ?", (aid,))
    return _full(_article(aid, user), user)


class DraftIn(BaseModel):
    title: str = Field(max_length=200)
    body: str = Field(max_length=kbhtml.MAX_HTML)
    base: str | None = None   # the draft_at the editor started from, so two people don't overwrite each other


@router.put("/api/articles/{aid}/draft")
def save_draft(aid: str, body: DraftIn, user: KBUser = Depends(editor)):
    r = _article(aid, user)
    _not_folder(r)
    if body.base is not None and r["draft_at"] and r["draft_at"] != body.base and r["draft_by"] != user.email:
        raise HTTPException(409, f"{r['draft_by_name'] or r['draft_by']} changed this draft since you opened it. Reload to see their changes.")
    try:
        html = kbhtml.clean(body.body)
    except ValueError as e:
        raise HTTPException(413, str(e))
    t = now()
    with _store.lock, db() as d:
        d.execute("UPDATE kb_articles SET draft_title = ?, draft_body = ?, draft_by = ?, draft_by_name = ?, draft_at = ? WHERE id = ?",
                  (body.title.strip()[:200], html, user.email, user.name, t, aid))
    return {"savedAt": t}


@router.delete("/api/articles/{aid}/draft")
def discard_draft(aid: str, user: KBUser = Depends(editor)):
    r = _article(aid, user)
    if not r["published"]:
        raise HTTPException(409, "This article has never been published: delete it instead.")
    with _store.lock, db() as d:
        d.execute("UPDATE kb_articles SET draft_title = NULL, draft_body = NULL, draft_by = NULL, draft_by_name = NULL, draft_at = NULL WHERE id = ?", (aid,))
    return _full(_article(aid, user), user)


class PublishIn(BaseModel):
    note: str = Field(default="", max_length=300)


@router.post("/api/articles/{aid}/publish")
def publish(aid: str, body: PublishIn, user: KBUser = Depends(editor)):
    r = _article(aid, user)
    _not_folder(r)
    if r["draft_body"] is None:
        raise HTTPException(409, "There's nothing new to publish.")
    title = (r["draft_title"] or r["title"] or "").strip()
    if not title or title == "Untitled":
        raise HTTPException(422, "Give the article a title before publishing it.")
    t, n = now(), (r["version"] or 0) + 1
    review_by = r["review_by"] or (_months(date.today(), r["review_months"]).isoformat() if r["review_months"] else "")
    with _store.lock, db() as d:
        d.execute("UPDATE kb_articles SET title = ?, body = ?, published = 1, version = ?, draft_title = NULL, draft_body = NULL, draft_by = NULL, "
                  "draft_by_name = NULL, draft_at = NULL, updated_by = ?, updated_by_name = ?, updated_at = ?, published_at = ?, review_by = ? WHERE id = ?",
                  (title, r["draft_body"], n, user.email, user.name, t, t, review_by, aid))
        d.execute("INSERT INTO kb_versions (id, article_id, n, title, body, note, by, by_name, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                  (uuid.uuid4().hex, aid, n, title, r["draft_body"], body.note.strip(), user.email, user.name, t))
        _index(d, aid)
        _tidy_files(d, aid)
    if r["owner"] and r["owner"] != user.email:
        notify(r["owner"], "kb_published", f"{user.name} published {title}", _actor(user), body.note.strip(), f"/kb/#/a/{aid}")
    return _full(_article(aid, user), user)


def _actor(user: KBUser):
    from .auth import User
    return User(user.email, user.name, user.admin)


def _tidy_files(d, aid: str) -> None:
    """Uploads no version, draft or comment uses any more (a picture pasted then deleted), once a day old."""
    used = set()
    for (h,) in d.execute("SELECT body FROM kb_versions WHERE article_id = ?", (aid,)):
        used |= kbhtml.file_ids(h)
    r = d.execute("SELECT body, draft_body FROM kb_articles WHERE id = ?", (aid,)).fetchone()
    used |= kbhtml.file_ids(r["body"]) | kbhtml.file_ids(r["draft_body"])
    cutoff = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for (fid,) in d.execute("SELECT id FROM kb_files WHERE article_id = ? AND created_at < ?", (aid, cutoff)).fetchall():
        if fid not in used:
            d.execute("DELETE FROM kb_files WHERE id = ?", (fid,))


class MetaIn(BaseModel):
    tags: list[str] | None = Field(default=None, max_length=30)
    owner: str | None = Field(default=None, max_length=254)
    ownerName: str | None = Field(default=None, max_length=100)
    reviewMonths: int | None = None
    reviewBy: str | None = Field(default=None, max_length=10)


@router.patch("/api/articles/{aid}")
def edit_meta(aid: str, body: MetaIn, user: KBUser = Depends(editor)):
    _not_folder(_article(aid, user))
    f = {}
    if body.tags is not None:
        tags = []
        for x in body.tags:
            x = re.sub(r"\s+", " ", x).strip()[:40]
            if x and x.lower() not in (t.lower() for t in tags):
                tags.append(x)
        f["tags"] = json.dumps(tags)
    if body.owner is not None:
        o = body.owner.strip().lower()
        if o and not EMAIL.match(o):
            raise HTTPException(422, "The owner is someone's email address.")
        f["owner"], f["owner_name"] = o, (body.ownerName or "").strip() or (access.display_name(o) if o else "")
    if body.reviewMonths is not None:
        if body.reviewMonths not in REVIEW_MONTHS:
            raise HTTPException(422, "Review every 1, 3, 6, 12 or 24 months, or never.")
        f["review_months"] = body.reviewMonths
        base = date.today()
        f["review_by"] = _months(base, body.reviewMonths).isoformat() if body.reviewMonths else ""
    if body.reviewBy is not None:
        if body.reviewBy:
            try:
                date.fromisoformat(body.reviewBy)
            except ValueError:
                raise HTTPException(422, "Review by is a date.")
        f["review_by"] = body.reviewBy
    if f:
        with _store.lock, db() as d:
            d.execute(f"UPDATE kb_articles SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", (*f.values(), aid))
            _index(d, aid)
    return _full(_article(aid, user), user)


@router.post("/api/articles/{aid}/reviewed")
def mark_reviewed(aid: str, user: KBUser = Depends(editor)):
    r = _article(aid, user)
    _not_folder(r)
    months = r["review_months"] or 6
    with _store.lock, db() as d:
        d.execute("UPDATE kb_articles SET reviewed_at = ?, review_by = ? WHERE id = ?",
                  (now(), _months(date.today(), months).isoformat(), aid))
    return _full(_article(aid, user), user)


class MoveIn(BaseModel):
    spaceId: str
    parentId: str | None = None
    position: int = Field(default=0, ge=0)


@router.post("/api/articles/{aid}/move")
def move(aid: str, body: MoveIn, user: KBUser = Depends(editor)):
    _article(aid, user)
    _space(body.spaceId)
    with _store.lock, db() as d:
        if body.parentId:
            p = body.parentId
            while p:   # not under itself
                if p == aid:
                    raise HTTPException(422, "An article can't go under itself.")
                row = d.execute("SELECT parent_id, space_id FROM kb_articles WHERE id = ?", (p,)).fetchone()
                if not row:
                    raise HTTPException(404, "That parent article isn't there any more.")
                if p == body.parentId and row["space_id"] != body.spaceId:
                    raise HTTPException(422, "That parent article isn't in this space.")
                p = row["parent_id"]
        sibs = [x[0] for x in d.execute("SELECT id FROM kb_articles WHERE space_id = ? AND parent_id IS ? AND id != ? ORDER BY position, title",
                                         (body.spaceId, body.parentId, aid))]
        sibs.insert(min(body.position, len(sibs)), aid)
        d.execute("UPDATE kb_articles SET space_id = ?, parent_id = ? WHERE id = ?", (body.spaceId, body.parentId, aid))
        for i, x in enumerate(sibs):
            d.execute("UPDATE kb_articles SET position = ? WHERE id = ?", (i, x))
        d.execute("""WITH RECURSIVE sub(id) AS (SELECT id FROM kb_articles WHERE parent_id = ? UNION ALL
                     SELECT a.id FROM kb_articles a JOIN sub ON a.parent_id = sub.id)
                     UPDATE kb_articles SET space_id = ? WHERE id IN (SELECT id FROM sub)""", (aid, body.spaceId))
    return tree(body.spaceId, user)


@router.delete("/api/articles/{aid}")
def delete_article(aid: str, user: KBUser = Depends(editor)):
    r = _article(aid, user)
    with _store.lock, db() as d:
        sub = [x[0] for x in d.execute("""WITH RECURSIVE sub(id) AS (SELECT ? UNION ALL SELECT a.id FROM kb_articles a JOIN sub ON a.parent_id = sub.id)
                                          SELECT id FROM sub""", (aid,))]
        space = d.execute("SELECT name FROM kb_spaces WHERE id = ?", (r["space_id"],)).fetchone()
        _store.bin.put(d, kind="Knowledge base folder" if r["folder"] else "Knowledge base article", label=r["title"] or r["draft_title"] or "Untitled",
                       context=(space["name"] if space else "") + (f" · with {len(sub) - 1} under it" if len(sub) > 1 else ""),
                       table="kb_articles", where={"id": aid}, by=user.email, tool=TOOL)
        d.execute("DELETE FROM kb_articles WHERE id = ?", (aid,))
        for x in sub:
            d.execute("DELETE FROM kb_fts WHERE article_id = ?", (x,))
    return {"deleted": len(sub)}


# ---------- Versions ----------

@router.get("/api/articles/{aid}/versions")
def versions(aid: str, user: KBUser = Depends(require)):
    _article(aid, user)
    with db() as d:
        rows = d.execute("SELECT n, title, note, by, by_name, at FROM kb_versions WHERE article_id = ? ORDER BY n DESC", (aid,)).fetchall()
    return {"versions": [{"n": r["n"], "title": r["title"], "note": r["note"], "by": r["by"], "byName": r["by_name"], "at": r["at"]} for r in rows]}


@router.get("/api/articles/{aid}/versions/{n}")
def version(aid: str, n: int, user: KBUser = Depends(require)):
    _article(aid, user)
    with db() as d:
        r = d.execute("SELECT * FROM kb_versions WHERE article_id = ? AND n = ?", (aid, n)).fetchone()
    if not r:
        raise HTTPException(404, "No such version.")
    return {"n": r["n"], "title": r["title"], "body": r["body"], "note": r["note"], "byName": r["by_name"], "at": r["at"]}


@router.post("/api/articles/{aid}/versions/{n}/restore")
def restore_version(aid: str, n: int, user: KBUser = Depends(editor)):
    v = version(aid, n, user)
    with _store.lock, db() as d:
        d.execute("UPDATE kb_articles SET draft_title = ?, draft_body = ?, draft_by = ?, draft_by_name = ?, draft_at = ? WHERE id = ?",
                  (v["title"], v["body"], user.email, user.name, now(), aid))
    return _full(_article(aid, user), user)


# ---------- Files ----------

@router.post("/api/articles/{aid}/files")
async def upload(aid: str, request: Request, user: KBUser = Depends(editor)):
    _not_folder(_article(aid, user))
    data = await request.body()
    name = (request.headers.get("x-file-name") or "file").strip()
    try:
        from urllib.parse import unquote
        name = unquote(name)
    except Exception:
        pass
    return _save_file(aid, name, (request.headers.get("content-type") or "").split(";")[0].strip().lower(), data, user)


def _save_file(aid: str, name: str, ctype: str, data: bytes, user: KBUser) -> dict:
    if not data:
        raise HTTPException(422, "That file is empty.")
    if len(data) > MAX_FILE:
        raise HTTPException(413, "That file is too big (25 MB at most).")
    name = re.sub(r"[\x00-\x1f\\/:*?\"<>|]+", "_", name).strip(". ")[-150:] or "file"
    sniff = _image_type(data)
    if ctype.startswith("image/") and not sniff:
        ctype = "application/octet-stream"   # says it's a picture but isn't one we show (SVG, HEIC…): kept as a file
    ctype = sniff or ("application/pdf" if data[:5] == b"%PDF-" else "application/octet-stream" if ctype.startswith("image/") or not ctype else ctype)
    if sniff and "." not in name:
        name += "." + IMAGE_TYPES[sniff]
    fid = uuid.uuid4().hex
    with _store.lock, db() as d:
        d.execute("INSERT INTO kb_files (id, article_id, name, type, size, data, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                  (fid, aid, name, ctype, len(data), data, user.email, now()))
    return {"id": fid, "url": f"/kb/api/files/{fid}/{quote(name)}", "name": name, "size": len(data), "type": ctype}


def _image_type(b: bytes) -> str | None:
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if b[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.post("/api/articles/{aid}/embed")
async def upload_page(aid: str, request: Request, user: KBUser = Depends(editor)):
    """A web page kept with its own design, to show in the article (see kbhtml.embed_page)."""
    _not_folder(_article(aid, user))
    from urllib.parse import unquote
    name = unquote(request.headers.get("x-file-name") or "page.html")
    try:
        title, html, _ = kbhtml.embed_page(await request.body(), name)
    except ValueError as e:
        raise HTTPException(413, str(e))
    return {**_save_page(aid, html, user), "title": title}


def _save_page(aid: str, html: str, user: KBUser) -> dict:
    fid = uuid.uuid4().hex
    data = html.encode()
    with _store.lock, db() as d:
        d.execute("INSERT INTO kb_files (id, article_id, name, type, size, data, created_by, created_at) VALUES (?, ?, 'page.html', 'text/html', ?, ?, ?, ?)",
                  (fid, aid, len(data), data, user.email, now()))
    return {"id": fid, "url": f"/kb/api/embed/{fid}"}


EMBED_CSP = ("default-src 'none'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com data:; "
             "img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'")


@router.get("/api/embed/{fid}")
def get_page(fid: str, user: KBUser = Depends(require)):
    """A kept page, for the article's frame: no scripts, nothing from other sites but Google Fonts."""
    with db() as d:
        r = d.execute("SELECT f.data, f.type, f.article_id, a.published FROM kb_files f LEFT JOIN kb_articles a ON a.id = f.article_id WHERE f.id = ?",
                      (fid,)).fetchone()
    if not r or r["type"] != "text/html" or (r["article_id"] and not r["published"] and not user.can_edit):
        raise HTTPException(404, "Page not found.")
    return Response(r["data"], media_type="text/html; charset=utf-8", headers={
        "Content-Security-Policy": EMBED_CSP, "X-Frame-Options": "SAMEORIGIN", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer", "Cache-Control": "private, max-age=86400"})


@router.get("/api/files/{fid}/{name}")
def get_file(fid: str, name: str, download: bool = False, user: KBUser = Depends(require)):
    with db() as d:
        r = d.execute("SELECT f.*, a.published FROM kb_files f LEFT JOIN kb_articles a ON a.id = f.article_id WHERE f.id = ?", (fid,)).fetchone()
    if not r or (r["article_id"] and not r["published"] and not user.can_edit):
        raise HTTPException(404, "File not found.")
    inline = r["type"] in IMAGE_TYPES or (r["type"] == "application/pdf" and not download)
    return Response(r["data"], media_type=r["type"] if inline else "application/octet-stream", headers={
        "Content-Disposition": f"{'inline' if inline and not download else 'attachment'}; filename*=UTF-8''{quote(r['name'])}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, max-age=86400",
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; frame-ancestors 'self'"})


# ---------- Search and home ----------

@router.get("/api/search")
def search(q: str = "", space: str = "", user: KBUser = Depends(require)):
    words = re.findall(r"\w+", q.lower())[:12]
    if not words:
        return {"results": []}
    match = " ".join(f'"{w}"*' for w in words)
    with _store.lock, db() as d:
        _reindex_if_needed(d)
        rows = d.execute(
            "SELECT a.*, snippet(kb_fts, 2, '[[', ']]', '…', 18) AS snip, bm25(kb_fts, 0, 10.0, 1.0, 4.0) AS score, s.name AS space_name "
            "FROM kb_fts JOIN kb_articles a ON a.id = kb_fts.article_id JOIN kb_spaces s ON s.id = a.space_id "
            f"WHERE kb_fts MATCH ? {'AND a.space_id = ?' if space else ''} ORDER BY score LIMIT 50",
            (match, space) if space else (match,)).fetchall()
        out = [_summary(r, {"snippet": r["snip"], "spaceName": r["space_name"]}) for r in rows]
        if user.can_edit:   # unpublished drafts, by their title
            seen = {r["id"] for r in rows}
            like = "%" + "%".join(words) + "%"
            for r in d.execute("SELECT a.*, s.name AS space_name FROM kb_articles a JOIN kb_spaces s ON s.id = a.space_id "
                               "WHERE a.published = 0 AND a.folder = 0 AND lower(COALESCE(a.draft_title, a.title)) LIKE ? LIMIT 20", (like,)):
                if r["id"] not in seen:
                    out.append(_summary(r, {"snippet": "", "spaceName": r["space_name"]}))
    return {"results": out}


@router.get("/api/home")
def home(user: KBUser = Depends(require)):
    with db() as d:
        spaces_ = {r["id"]: r["name"] for r in d.execute("SELECT id, name FROM kb_spaces")}
        pub = "a.published = 1"
        recent = d.execute(f"SELECT a.* FROM kb_articles a WHERE {pub} ORDER BY a.updated_at DESC LIMIT 8").fetchall()
        popular = d.execute(f"SELECT a.* FROM kb_articles a WHERE {pub} AND a.views > 0 ORDER BY a.views DESC LIMIT 8").fetchall()
        due = d.execute(f"SELECT a.* FROM kb_articles a WHERE {pub} AND a.review_by != '' AND a.review_by <= ? ORDER BY a.review_by LIMIT 30",
                        ((date.today() + timedelta(days=14)).isoformat(),)).fetchall() if user.can_edit else []
        drafts = d.execute("SELECT a.* FROM kb_articles a WHERE a.draft_body IS NOT NULL AND (a.draft_by = ? OR a.created_by = ?) "
                           "ORDER BY a.draft_at DESC LIMIT 20", (user.email, user.email)).fetchall() if user.can_edit else []
        unhelpful = d.execute("SELECT a.*, SUM(f.helpful = 0) AS no, SUM(f.helpful = 1) AS yes FROM kb_articles a JOIN kb_feedback f ON f.article_id = a.id "
                              f"WHERE {pub} GROUP BY a.id HAVING no > yes ORDER BY no DESC LIMIT 8").fetchall() if user.can_edit else []
        total = d.execute(f"SELECT COUNT(*) FROM kb_articles a WHERE {pub}").fetchone()[0]
    sp = lambda r: {"spaceName": spaces_.get(r["space_id"], "")}   # noqa: E731
    return {"total": total, "recent": [_summary(r, sp(r)) for r in recent], "popular": [_summary(r, sp(r)) for r in popular],
            "review": [_summary(r, sp(r)) for r in due], "drafts": [_summary(r, sp(r)) for r in drafts],
            "unhelpful": [_summary(r, {**sp(r), "no": r["no"], "yes": r["yes"]}) for r in unhelpful]}


@router.get("/api/titles")
def titles(q: str = "", user: KBUser = Depends(require)):
    """Articles by title, for linking one article from another."""
    like = "%" + "%".join(re.findall(r"\w+", q.lower())) + "%"
    with db() as d:
        rows = d.execute("SELECT a.*, s.name AS space_name FROM kb_articles a JOIN kb_spaces s ON s.id = a.space_id "
                         "WHERE a.folder = 0 AND lower(COALESCE(NULLIF(a.title, ''), a.draft_title)) LIKE ? ORDER BY a.title LIMIT 12", (like,)).fetchall()
    return {"articles": [_summary(r, {"spaceName": r["space_name"]}) for r in rows if _visible(r, user)]}


# ---------- Comments and feedback ----------

class CommentIn(BaseModel):
    body: str = Field(min_length=1, max_length=5000)


@router.post("/api/articles/{aid}/comments")
def add_comment(aid: str, body: CommentIn, user: KBUser = Depends(require)):
    r = _article(aid, user)
    _not_folder(r)
    text = body.body.strip()
    if not text:
        raise HTTPException(422, "Write a comment first.")
    with _store.lock, db() as d:
        d.execute("INSERT INTO kb_comments (id, article_id, author, author_name, body, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                  (uuid.uuid4().hex, aid, user.email, user.name, text, now()))
    if r["owner"]:
        notify(r["owner"], "kb_comment", f"{user.name} commented on {r['title'] or r['draft_title']}", _actor(user), text[:300], f"/kb/#/a/{aid}")
    return _full(_article(aid, user), user)


@router.delete("/api/comments/{cid}")
def delete_comment(cid: str, user: KBUser = Depends(require)):
    with db() as d:
        c = d.execute("SELECT * FROM kb_comments WHERE id = ?", (cid,)).fetchone()
    if not c:
        raise HTTPException(404, "Comment not found.")
    if not (user.admin or c["author"] == user.email):
        raise HTTPException(403, "You can only delete your own comments.")
    with _store.lock, db() as d:
        _store.bin.put(d, kind="Knowledge base comment", label=c["body"][:80], table="kb_comments", where={"id": cid}, by=user.email, tool=TOOL)
        d.execute("DELETE FROM kb_comments WHERE id = ?", (cid,))
    return _full(_article(c["article_id"], user), user)


class FeedbackIn(BaseModel):
    helpful: bool
    note: str = Field(default="", max_length=1000)


@router.post("/api/articles/{aid}/feedback")
def feedback(aid: str, body: FeedbackIn, user: KBUser = Depends(require)):
    r = _article(aid, user)
    _not_folder(r)
    with _store.lock, db() as d:
        d.execute("INSERT INTO kb_feedback (article_id, email, name, helpful, note, at) VALUES (?, ?, ?, ?, ?, ?) "
                  "ON CONFLICT(article_id, email) DO UPDATE SET helpful = excluded.helpful, note = excluded.note, at = excluded.at, name = excluded.name",
                  (aid, user.email, user.name, int(body.helpful), body.note.strip(), now()))
    if not body.helpful and body.note.strip() and r["owner"]:
        notify(r["owner"], "kb_feedback", f"{user.name} said {r['title']} didn't help", _actor(user), body.note.strip()[:300], f"/kb/#/a/{aid}")
    return _full(_article(aid, user), user)


# ---------- Templates ----------

class TemplateIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    body: str | None = Field(default=None, max_length=kbhtml.MAX_HTML)
    fromArticle: str | None = None


@router.get("/api/templates")
def templates(user: KBUser = Depends(require)):
    with db() as d:
        rows = d.execute("SELECT * FROM kb_templates ORDER BY builtin DESC, position, name").fetchall()
    return {"templates": [{"id": r["id"], "name": r["name"], "description": r["description"], "body": r["body"],
                           "builtin": bool(r["builtin"])} for r in rows]}


@router.post("/api/templates")
def add_template(body: TemplateIn, user: KBUser = Depends(editor)):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(422, "Give the template a name.")
    html = body.body or ""
    if body.fromArticle:
        r = _article(body.fromArticle, user)
        html = r["draft_body"] if r["draft_body"] is not None else r["body"]
    with _store.lock, db() as d:
        pos = d.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM kb_templates").fetchone()[0]
        d.execute("INSERT INTO kb_templates (id, name, description, body, builtin, position, created_by, created_at) VALUES (?, ?, ?, ?, 0, ?, ?, ?)",
                  (uuid.uuid4().hex, name, (body.description or "").strip(), kbhtml.clean(html), pos, user.email, now()))
    return templates(user)


@router.patch("/api/templates/{tid}")
def edit_template(tid: str, body: TemplateIn, user: KBUser = Depends(kb_admin)):
    f = {}
    if body.name is not None:
        if not body.name.strip():
            raise HTTPException(422, "Give the template a name.")
        f["name"] = body.name.strip()
    if body.description is not None:
        f["description"] = body.description.strip()
    if body.body is not None:
        f["body"] = kbhtml.clean(body.body)
    with _store.lock, db() as d:
        if not d.execute("SELECT 1 FROM kb_templates WHERE id = ?", (tid,)).fetchone():
            raise HTTPException(404, "Template not found.")
        if f:
            d.execute(f"UPDATE kb_templates SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", (*f.values(), tid))
    return templates(user)


@router.delete("/api/templates/{tid}")
def delete_template(tid: str, user: KBUser = Depends(kb_admin)):
    with _store.lock, db() as d:
        t = d.execute("SELECT name FROM kb_templates WHERE id = ?", (tid,)).fetchone()
        if not t:
            raise HTTPException(404, "Template not found.")
        _store.bin.put(d, kind="Knowledge base template", label=t["name"], table="kb_templates", where={"id": tid}, by=user.email, tool=TOOL)
        d.execute("DELETE FROM kb_templates WHERE id = ?", (tid,))
    return templates(user)


# ---------- Links to the rest of the site ----------

class LinkIn(BaseModel):
    kind: str
    ref: str = Field(min_length=1, max_length=500)
    label: str = Field(default="", max_length=200)


def _check_link(kind: str, ref: str, label: str, user: KBUser) -> tuple[str, str]:
    ref = ref.strip()
    if kind not in LINK_KINDS:
        raise HTTPException(422, f"Link to one of: {', '.join(LINK_KINDS.values())}.")
    if kind == "user":
        ref = ref.lower()
        if not EMAIL.match(ref):
            raise HTTPException(422, "A person is their email address.")
        label = label or access.display_name(ref)
    elif kind == "device":
        ref = ref.upper() if re.fullmatch(r"[\w.-]+", ref) else ref
    elif kind == "platform":
        p = next((x for x in PLATFORMS if x.lower() == ref.lower()), None)
        if not p:
            raise HTTPException(422, f"Platform is one of {', '.join(PLATFORMS)}.")
        ref = label = p
    elif kind == "plan":
        with db() as d:
            t = d.execute("SELECT ref, title FROM tasks WHERE id = ?", (ref,)).fetchone()
        if not t:
            raise HTTPException(404, "That plan isn't there.")
        label = f"{t['ref']} {t['title']}"
    elif kind == "project":
        with db() as d:
            p = d.execute("SELECT doc FROM projects WHERE id = ?", (ref,)).fetchone()
        if not p:
            raise HTTPException(404, "That project isn't there.")
        label = json.loads(p["doc"]).get("name") or "Project"
    elif kind == "github":
        # A repository (owner/repo or its address), or anything in one: a file, folder, pull request or issue.
        m = GITHUB.match(ref) or re.fullmatch(r"([\w.-]+)/([\w.-]+?)(?:\.git)?", ref)
        if not m:
            raise HTTPException(422, "Paste a GitHub address (https://github.com/owner/repo…) or owner/repo.")
        owner, repo = m.group(1), m.group(2)
        rest = (m.group(3) if m.re is GITHUB else "") or ""
        rest = rest.rstrip("/")
        ref = f"https://github.com/{owner}/{repo}{rest}" + (ref[len(ref.split("#")[0]):] if m.re is GITHUB and "#" in ref else "")
        if not label:
            label = f"{owner}/{repo}"
            parts = rest.strip("/").split("/")
            if parts[0] in ("pull", "issues") and len(parts) > 1:
                label += ("#" if parts[0] == "issues" else " PR #") + parts[1]
            elif parts[0] in ("blob", "tree") and len(parts) > 2:
                label += " · " + "/".join(parts[2:])
            elif parts[0]:
                label += " · " + "/".join(parts)
    return ref, (label or ref)[:200]


@router.post("/api/articles/{aid}/links")
def add_link(aid: str, body: LinkIn, user: KBUser = Depends(editor)):
    _not_folder(_article(aid, user))
    ref, label = _check_link(body.kind, body.ref, body.label.strip(), user)
    with _store.lock, db() as d:
        d.execute("INSERT OR REPLACE INTO kb_links (article_id, kind, ref, label) VALUES (?, ?, ?, ?)", (aid, body.kind, ref, label))
    return _full(_article(aid, user), user)


@router.delete("/api/articles/{aid}/links")
def remove_link(aid: str, kind: str, ref: str, user: KBUser = Depends(editor)):
    _article(aid, user)
    with _store.lock, db() as d:
        d.execute("DELETE FROM kb_links WHERE article_id = ? AND kind = ? AND ref = ?", (aid, kind, ref))
    return _full(_article(aid, user), user)


@router.get("/api/link-options")
def link_options(kind: str, q: str = "", user: KBUser = Depends(editor)):
    """Plans and projects to pick from when linking (by name or reference)."""
    like = f"%{q.strip().lower()}%"
    with db() as d:
        if kind == "plan":
            rows = d.execute("SELECT id, ref, title FROM tasks WHERE lower(ref || ' ' || title) LIKE ? ORDER BY updated_at DESC LIMIT 20", (like,)).fetchall()
            return {"options": [{"ref": r["id"], "label": f"{r['ref']} {r['title']}"} for r in rows]}
        if kind == "project":
            rows = d.execute("SELECT id, doc FROM projects").fetchall()
            opts = [{"ref": r["id"], "label": json.loads(r["doc"]).get("name") or "Project"} for r in rows]
            return {"options": sorted([o for o in opts if q.strip().lower() in o["label"].lower()], key=lambda o: o["label"].lower())[:20]}
    return {"options": []}


@router.get("/api/linked")
def linked(request: Request, device: str = "", platform: str = "", department: str = "", plan: str = "", project: str = "",
           user: KBUser = Depends(require)):
    """Published articles linked to any of these (Users, Team Planning and Projects show them). ?user= is
    the person's email (read from the query, since `user` here is whoever is signed in)."""
    who = request.query_params.get("user", "")
    asks = [(k, v.strip()) for k, v in (("user", who.lower()), ("device", device.upper()), ("platform", platform), ("department", department),
                                         ("plan", plan), ("project", project)) if v and v.strip()]
    if not asks:
        return {"articles": []}
    with db() as d:
        out, seen = [], {}
        for kind, ref in asks:
            q = "SELECT a.*, l.kind AS lk, l.label AS ll, s.name AS space_name FROM kb_links l JOIN kb_articles a ON a.id = l.article_id " \
                "JOIN kb_spaces s ON s.id = a.space_id WHERE l.kind = ? AND " + ("lower(l.ref) = lower(?)" if kind == "department" else "l.ref = ?") + \
                " AND a.published = 1 ORDER BY a.title"
            for r in d.execute(q, (kind, ref)):
                why = f"{LINK_KINDS[kind]}: {r['ll']}"
                if r["id"] in seen:
                    seen[r["id"]]["why"].append(why)
                    continue
                seen[r["id"]] = _summary(r, {"spaceName": r["space_name"], "why": [why], "url": f"/kb/#/a/{r['id']}"})
                out.append(seen[r["id"]])
    return {"articles": out}


# ---------- Import ----------

@router.post("/api/import")
async def import_doc(request: Request, space: str, parent: str = "", keep: bool = False, user: KBUser = Depends(editor)):
    """A Word document (.docx), a web page (.html) or a Confluence space exported as HTML (.zip), as
    draft articles in the space (under `parent`). A Confluence export keeps its page tree. keep=true keeps
    a web page with its own design (shown as it is in the article) instead of turning it into article text."""
    _space(space)
    data = await request.body()
    from urllib.parse import unquote
    name = unquote(request.headers.get("x-file-name") or "document")
    if len(data) > 200 * 1024 * 1024:
        raise HTTPException(413, "That file is too big (200 MB at most).")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if keep and ext in ("html", "htm"):
        try:
            title, html, _ = kbhtml.embed_page(data, name)
        except ValueError as e:
            raise HTTPException(413, str(e))
        aid = _create(user, space, parent or None, title or "Untitled", "")["id"]
        page = _save_page(aid, html, user)
        with _store.lock, db() as d:
            d.execute("UPDATE kb_articles SET draft_body = ? WHERE id = ?",
                      (kbhtml.clean(f'<div class="kb-embed" data-src="{page["url"]}" data-title="{_esc(title)}"></div>'), aid))
        return {"articles": [{"id": aid, "title": title}], "skipped": 0}
    try:
        if ext == "docx":
            docs = [dict(zip(("title", "html", "files"), kbhtml.from_docx(data, name)), key="1", parent=None)]
        elif ext in ("html", "htm"):
            docs = [dict(zip(("title", "html", "files"), kbhtml.from_html(data, name)), key="1", parent=None)]
        elif ext == "zip":
            docs = kbhtml.from_confluence_zip(data)
        else:
            raise ValueError("Import a Word document (.docx), a web page (.html) or a Confluence space export (.zip).")
    except ValueError as e:
        raise HTTPException(422, str(e))
    made, ids = [], {}
    for doc in docs[:500]:
        up = ids.get(doc["parent"]) if doc["parent"] else (parent or None)
        aid = _create(user, space, up, doc["title"] or "Untitled", "")["id"]
        ids[doc["key"]] = aid
        html = doc["html"]
        for i, (fname, ftype, blob) in enumerate(doc["files"]):
            try:
                f = _save_file(aid, fname, ftype, blob, user)
            except HTTPException:
                continue
            html = html.replace(f"kbfile:{i}\"", f"{f['url']}\"")
        html = re.sub(r'kbfile:\d+', "", html)
        try:
            clean = kbhtml.clean(html)
        except ValueError as e:
            clean = f"<p>{e}</p>"
        with _store.lock, db() as d:
            d.execute("UPDATE kb_articles SET draft_body = ? WHERE id = ?", (clean, aid))
        made.append({"id": aid, "title": doc["title"]})
    return {"articles": made, "skipped": max(0, len(docs) - 500)}


def _esc(s: str) -> str:
    import html
    return html.escape(s or "", quote=True)
