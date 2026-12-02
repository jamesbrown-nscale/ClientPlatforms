"""Nscale Team Planning (once called Tasks): shared plans of scheduled jobs, on Client Platforms at /tasks/.

The tool's id, its URL and its tables keep the old name "tasks", so roles, links and data carry on;
everything people see says Team Planning. In this file a "task" is a plan.

It runs in the Projects service and keeps its plans in the same database, so a plan can
belong to a project and follow that project's Members.

A plan has a title, description, assignee, due date, priority, status, progress and optionally a
project, and a list of jobs. A job has a title, description, note, expected start date, duration
in days (so an end date), an assignee and a status; scheduled jobs show on the calendar
(GET /api/calendar). A plan's activity is one thread of:
    comment   discussion
    question  waits on one person (the assignee, or the creator if the assignee asked) until
              someone answers it
    answer    a reply to a question; it closes the question
    update    a progress note, optionally with a percentage, which becomes the plan's progress
    change    written by the app: assigned, due date moved, status changed, job added …
@name or @email in a comment mentions that person; their mentions are listed for them.

Who sees a plan:
    no project      everyone with the Team Planning tool
    in a project    that project's members, plus whoever created it, is assigned it or has a job in it
Who changes it (and its jobs): whoever can see it, except that in a project, viewers can only comment.
Only its creator, a project owner or a Client Platforms admin can delete it.
"""
import json
import math
import re
import uuid
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel, Field

from . import access
from .inbox import notify
from .auth import TASKS, User, current_user, require_task_user
from .store import Store, now

STATUSES = ["To do", "In progress", "Blocked", "Done"]
PRIORITIES = ["Low", "Medium", "High", "Urgent"]
KINDS = ["comment", "question", "answer", "update"]
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MENTION = re.compile(r"@([\w.+-]+@[\w-]+\.[\w.-]+|[\w.-]+)")

router = APIRouter()
_store: Store | None = None
STATIC = None


def setup(store: Store, static_dir) -> None:
    """Called by main.py with the shared store (whose tables include Tasks', see store.py)."""
    global _store, STATIC
    _store, STATIC = store, static_dir
    bin = getattr(store, "bin", None)
    if bin:
        bin.restore_custom("Sub job")(_restore_sub)


def _restore_sub(db, data: dict) -> None:
    """Puts a deleted sub job back in its job's list, where it was (the recycle bin, see recycle.py)."""
    from .recycle import BinError
    r = db.execute("SELECT subs FROM pipeline_jobs WHERE id = ?", (data["job"],)).fetchone()
    if not r:
        raise BinError("The job it was in has been deleted since. Restore that first.")
    subs = json.loads(r[0] or "[]")
    if any(x.get("id") == data["sub"].get("id") for x in subs):
        raise BinError("It's already back in its job.")
    subs.insert(min(int(data.get("position") or 0), len(subs)), data["sub"])
    db.execute("UPDATE pipeline_jobs SET subs = ?, updated_at = ? WHERE id = ?", (json.dumps(subs), now(), data["job"]))


def store() -> Store:
    return _store


# ---------- Reading ----------

def _task(r) -> dict:
    return {k: r[k] for k in r.keys()}


def get_task(tid: str) -> dict | None:
    with store().db() as db:
        r = db.execute("SELECT t.*, p.doc AS project_doc FROM tasks t LEFT JOIN projects p ON p.id = t.project_id "
                       "WHERE t.id = ?", (tid,)).fetchone()
    return _view(r) if r else None


def _view(r) -> dict:
    t = _task(r)
    doc = t.pop("project_doc", None)
    t["project"] = {"id": t["project_id"], "name": json.loads(doc)["name"]} if doc else None
    return {"id": t["id"], "ref": t["ref"], "title": t["title"], "description": t["description"], "status": t["status"],
            "priority": t["priority"], "assignee": t["assignee"], "assigneeName": t["assignee_name"], "due": t["due"],
            "progress": t["progress"], "project": t["project"], "createdBy": t["created_by"],
            "createdByName": t["created_by_name"], "createdAt": t["created_at"], "updatedAt": t["updated_at"],
            "doneAt": t["done_at"]}


def project_role(pid: str | None, user: User) -> str | None:
    if not pid:
        return None
    return store().role(pid, user.email) or ("Owner" if user.admin else None)


def _people_of(r) -> list[dict]:
    """Everyone on a job ([{email, name}], the first is also its `assignee`)."""
    try:
        people = json.loads(r["people"] or "[]")
    except (ValueError, TypeError, IndexError, KeyError):
        people = []
    if not people and r["assignee"]:
        people = [{"email": r["assignee"], "name": r["assignee_name"]}]
    return [p for p in people if isinstance(p, dict) and p.get("email")]


def _job_people(tid: str) -> set[str]:
    with store().db() as db:
        rows = db.execute("SELECT assignee, assignee_name, people FROM pipeline_jobs WHERE task_id = ?", (tid,)).fetchall()
    return {p["email"] for r in rows for p in _people_of(r)}


def can_see(t: dict, user: User) -> bool:
    if user.admin or not t["project"] or user.email in (t["createdBy"], t["assignee"]) or user.email in _job_people(t["id"]):
        return True
    return project_role(t["project"]["id"], user) is not None


def can_change(t: dict, user: User) -> bool:
    if user.admin or not t["project"] or user.email in (t["createdBy"], t["assignee"]) or user.email in _job_people(t["id"]):
        return True
    return project_role(t["project"]["id"], user) in ("Owner", "Editor")


def can_delete(t: dict, user: User) -> bool:
    return user.admin or user.email == t["createdBy"] or (
        bool(t["project"]) and project_role(t["project"]["id"], user) == "Owner")


def visible_tasks(user: User) -> list[dict]:
    with store().db() as db:
        rows = db.execute("SELECT t.*, p.doc AS project_doc FROM tasks t LEFT JOIN projects p ON p.id = t.project_id").fetchall()
        mine = {r["project_id"] for r in db.execute("SELECT project_id FROM members WHERE email = ?", (user.email,))}
        my_jobs = {r["task_id"] for r in db.execute("SELECT task_id, assignee, assignee_name, people FROM pipeline_jobs")
                   if any(p["email"] == user.email for p in _people_of(r))}
    out = []
    for r in rows:
        t = _view(r)
        if user.admin or not t["project"] or t["project"]["id"] in mine or user.email in (t["createdBy"], t["assignee"]) \
                or t["id"] in my_jobs:
            out.append(t)
    return out


def _activity(tid: str) -> list[dict]:
    with store().db() as db:
        rows = db.execute("SELECT * FROM task_activity WHERE task_id = ? ORDER BY created_at, rowid", (tid,)).fetchall()
    return [{"id": r["id"], "kind": r["kind"], "author": r["author"], "authorName": r["author_name"], "body": r["body"],
             "progress": r["progress"], "waitingOn": r["waiting_on"], "answers": r["answers"],
             "answeredAt": r["answered_at"], "answeredBy": r["answered_by"], "mentions": json.loads(r["mentions"] or "[]"),
             "data": json.loads(r["data"]) if r["data"] else None, "createdAt": r["created_at"]} for r in rows]


def _stats(user: User) -> dict:
    """Per-task comment counts and open questions, and what's waiting on this person."""
    with store().db() as db:
        counts = {r["task_id"]: r["n"] for r in db.execute(
            "SELECT task_id, COUNT(*) AS n FROM task_activity WHERE kind IN ('comment','question','answer','update') GROUP BY task_id")}
        open_q = {}
        for r in db.execute("SELECT task_id, waiting_on FROM task_activity WHERE kind = 'question' AND answered_at IS NULL"):
            open_q.setdefault(r["task_id"], []).append(r["waiting_on"])
        mentioned = {r["task_id"] for r in db.execute(
            "SELECT DISTINCT task_id FROM task_activity, json_each(task_activity.mentions) WHERE json_each.value = ?",
            (user.email,))}
    return {"counts": counts, "openQuestions": open_q, "mentioned": mentioned}


# ---------- Writing ----------

def _add_activity(tid: str, kind: str, user: User, body: str = "", **kw) -> None:
    with store().lock, store().db() as db:
        db.execute("INSERT INTO task_activity (id, task_id, kind, author, author_name, body, progress, waiting_on, "
                   "answers, mentions, data, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (uuid.uuid4().hex, tid, kind, user.email, user.name, body, kw.get("progress"), kw.get("waiting_on"),
                    kw.get("answers"), json.dumps(kw.get("mentions") or []),
                    json.dumps(kw["data"]) if kw.get("data") else None, now()))
        db.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (now(), tid))


def _next_ref() -> str:
    with store().db() as db:
        refs = [r["ref"] for r in db.execute("SELECT ref FROM tasks")]
    n = max([int(re.sub(r"\D", "", r) or 0) for r in refs if r] or [0])
    return f"PL-{n + 1:03d}"


def picked_mentions(text: str, picked: list | None) -> list[str]:
    """People chosen from the @ list whose @tag (first.last) is still in the text."""
    out = []
    for e in picked or []:
        e = str(e).strip().lower()
        if EMAIL.match(e) and re.search(rf"(^|[\s(])@{re.escape(e.split('@')[0])}\b", text or "", re.I) and e not in out:
            out.append(e)
    return out


def mentions_in(text: str, people: list[dict]) -> list[str]:
    """Emails of the people @mentioned: @first.last, @first or @full@email (matched to known people)."""
    found = []
    for tag in MENTION.findall(text or ""):
        tag = tag.lower().rstrip(".")
        for p in people:
            local = p["email"].split("@")[0]
            first = local.split(".")[0]
            if tag in (p["email"], local, first) and p["email"] not in found:
                found.append(p["email"])
    if not people:   # nobody to match against: full addresses only
        found = [t.lower() for t in MENTION.findall(text or "") if EMAIL.match(t)]
    return found


def _people_known() -> list[dict]:
    """Everyone the Team Planning data knows by email (assignees, creators, authors, project members)."""
    with store().db() as db:
        rows = db.execute("SELECT assignee AS email, assignee_name AS name FROM tasks WHERE assignee != '' "
                          "UNION SELECT json_extract(p.value, '$.email'), json_extract(p.value, '$.name') "
                          "FROM pipeline_jobs, json_each(pipeline_jobs.people) p "
                          "UNION SELECT created_by, created_by_name FROM tasks "
                          "UNION SELECT author, author_name FROM task_activity "
                          "UNION SELECT email, name FROM members").fetchall()
    seen = {}
    for r in rows:
        if r["email"] and r["email"] not in seen:
            seen[r["email"]] = r["name"] or access.display_name(r["email"])
    return [{"email": e, "name": n} for e, n in seen.items()]


# ---------- API ----------

class TaskIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    status: str | None = None
    priority: str | None = None
    assignee: str | None = Field(default=None, max_length=254)
    assigneeName: str | None = Field(default=None, max_length=100)
    due: str | None = None
    projectId: str | None = None


class ActivityIn(BaseModel):
    kind: str = "comment"
    body: str = Field(default="", max_length=10000)
    progress: int | None = Field(default=None, ge=0, le=100)
    answers: str | None = None
    to: str | None = Field(default=None, max_length=254)
    mentions: list[str] = Field(default_factory=list, max_length=50)   # picked from the @ list


def _found(tid: str, user: User) -> dict:
    t = get_task(tid)
    if not t or not can_see(t, user):
        raise HTTPException(404, "Plan not found.")
    return t


@router.get("/")
def page(request: Request):
    if not current_user(request, TASKS):
        return HTMLResponse(f"<!doctype html><title>Team Planning</title><p style='font-family:system-ui;padding:40px'>"
                            f"{access.sign_in_message()}</p>", status_code=403)
    return FileResponse(STATIC / "tasks.html", headers={"Cache-Control": "no-store"})


@router.get("/api/me")
def me(user: User = Depends(require_task_user)):
    return {"email": user.email, "name": user.name, "admin": user.admin, "statuses": STATUSES, "priorities": PRIORITIES, "recur": RECUR}


VIEWS = ("mine", "asked", "waiting", "mentioned", "all", "done")


@router.get("/api/tasks")
def list_tasks(view: str = "mine", project: str = "", user: User = Depends(require_task_user)):
    if view not in VIEWS:
        raise HTTPException(422, f"view must be one of {', '.join(VIEWS)}")
    tasks = visible_tasks(user)
    st = _stats(user)
    summary = _job_summary(user)
    for t in tasks:
        t["jobs"] = summary.get(t["id"], {"total": 0, "done": 0, "start": "", "end": "", "mine": 0})
        t["comments"] = st["counts"].get(t["id"], 0)
        t["openQuestions"] = len(st["openQuestions"].get(t["id"], []))
        t["waitingOnMe"] = user.email in st["openQuestions"].get(t["id"], [])
    if project:
        tasks = [t for t in tasks if t["project"] and t["project"]["id"] == project]
    open_ = [t for t in tasks if t["status"] != "Done"]
    views = {
        "mine": [t for t in open_ if t["assignee"] == user.email or t["jobs"]["mine"]],
        "asked": [t for t in open_ if t["createdBy"] == user.email and t["assignee"] != user.email],
        "waiting": [t for t in tasks if t["waitingOnMe"]],
        "mentioned": [t for t in tasks if t["id"] in st["mentioned"]],
        "all": open_,
        "done": sorted((t for t in tasks if t["status"] == "Done"), key=lambda t: t["doneAt"] or "", reverse=True),
    }
    rows = views[view]
    if view != "done":
        order = {p: i for i, p in enumerate(reversed(PRIORITIES))}
        rows.sort(key=lambda t: (t["due"] or "9999", order.get(t["priority"], 9), t["createdAt"]))
    return {"tasks": rows[:2000], "counts": {k: len(v) for k, v in views.items()}}


@router.get("/api/counts")
def counts(user: User = Depends(require_task_user)):
    """For the sidebar badge: open tasks assigned to me, and questions waiting on me."""
    tasks = visible_tasks(user)
    st = _stats(user)
    summary = _job_summary(user)
    mine = sum(1 for t in tasks if t["status"] != "Done" and (t["assignee"] == user.email or summary.get(t["id"], {}).get("mine")))
    waiting = sum(1 for t in tasks if user.email in st["openQuestions"].get(t["id"], []))
    overdue = sum(1 for t in tasks if t["assignee"] == user.email and t["status"] != "Done"
                  and t["due"] and t["due"] < date.today().isoformat())
    return {"mine": mine, "waiting": waiting, "overdue": overdue, "badge": mine + waiting}


def _clean(body: TaskIn, t: dict | None) -> dict:
    out = {}
    if body.title is not None:
        if not body.title.strip():
            raise HTTPException(422, "Give the plan a title.")
        out["title"] = body.title.strip()
    if body.description is not None:
        out["description"] = body.description.strip()
    if body.status is not None:
        if body.status not in STATUSES:
            raise HTTPException(422, f"Status must be one of {', '.join(STATUSES)}.")
        out["status"] = body.status
    if body.priority is not None:
        if body.priority not in PRIORITIES:
            raise HTTPException(422, f"Priority must be one of {', '.join(PRIORITIES)}.")
        out["priority"] = body.priority
    if body.assignee is not None:
        a = body.assignee.strip().lower()
        if a and not EMAIL.match(a):
            raise HTTPException(422, "Assign it to someone's email address.")
        out["assignee"] = a
        out["assignee_name"] = (body.assigneeName or "").strip() or (access.display_name(a) if a else "")
    if body.due is not None:
        if body.due and not re.match(r"^\d{4}-\d{2}-\d{2}$", body.due):
            raise HTTPException(422, "Due date must be a date (YYYY-MM-DD).")
        out["due"] = body.due
    return out


def _check_project(pid: str, user: User) -> None:
    if project_role(pid, user) not in ("Owner", "Editor"):
        raise HTTPException(403, "You can only add tasks to projects where you're an owner or editor.")


@router.post("/api/tasks")
def create_task(body: TaskIn, user: User = Depends(require_task_user)):
    fields = _clean(body, None)
    if not fields.get("title"):
        raise HTTPException(422, "Give the plan a title.")
    pid = body.projectId or None
    if pid:
        _check_project(pid, user)
    tid = uuid.uuid4().hex
    t = now()
    with store().lock, store().db() as db:
        db.execute("INSERT INTO tasks (id, ref, title, description, status, priority, assignee, assignee_name, due, "
                   "project_id, created_by, created_by_name, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (tid, _next_ref(), fields["title"], fields.get("description", ""), fields.get("status", "To do"),
                    fields.get("priority", "Medium"), fields.get("assignee", ""), fields.get("assignee_name", ""),
                    fields.get("due", ""), pid, user.email, user.name, t, t))
    t = get_task(tid)
    if fields.get("assignee") and fields["assignee"] != user.email:
        _add_activity(tid, "change", user, data={"field": "assignee", "to": fields["assignee_name"], "toEmail": fields["assignee"]})
        notify(fields["assignee"], "task_assigned", f"{user.name} assigned you {t['ref']} {t['title']}", user,
               _due_line(t), link(tid))
    return t


def link(tid: str) -> str:
    return f"/tasks/#view=all&task={tid}"


def nice_date(iso: str) -> str:
    """2026-11-20 → 20 Nov (the year too if it isn't this year)."""
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return f"{d.day} {d:%b}" + ("" if d.year == date.today().year else f" {d.year}")


def _due_line(t: dict) -> str:
    bits = [f"Due {nice_date(t['due'])}" if t.get("due") else "", t["priority"] if t.get("priority") in ("High", "Urgent") else "",
            (t.get("project") or {}).get("name", "")]
    return " · ".join(b for b in bits if b)


@router.get("/api/tasks/{tid}")
def read_task(tid: str, user: User = Depends(require_task_user)):
    t = _found(tid, user)
    return {**t, "jobs": jobs_of(tid), "activity": _activity(tid), "canChange": can_change(t, user), "canDelete": can_delete(t, user)}


LABEL = {"title": "title", "status": "status", "priority": "priority", "assignee": "assignee", "due": "due date",
         "project": "project"}


@router.patch("/api/tasks/{tid}")
def update_task(tid: str, body: TaskIn, user: User = Depends(require_task_user)):
    t = _found(tid, user)
    if not can_change(t, user):
        raise HTTPException(403, "Only the project's owners and editors can change this task.")
    fields = _clean(body, t)
    changes = []
    if "projectId" in body.model_fields_set:
        pid = body.projectId or None
        if pid != (t["project"] or {}).get("id"):
            if pid:
                _check_project(pid, user)
            fields["project_id"] = pid
            name = (store().project(pid) or {}).get("name") if pid else ""
            changes.append({"field": "project", "from": (t["project"] or {}).get("name", ""), "to": name})
    current = {"title": t["title"], "description": t["description"], "status": t["status"], "priority": t["priority"],
               "assignee": t["assignee"], "assignee_name": t["assigneeName"], "due": t["due"]}
    for k in ("title", "status", "priority", "due"):
        if k in fields and fields[k] != current[k]:
            changes.append({"field": k, "from": current[k], "to": fields[k]})
    if "assignee" in fields and fields["assignee"] != current["assignee"]:
        changes.append({"field": "assignee", "from": current["assignee_name"], "to": fields["assignee_name"],
                        "toEmail": fields["assignee"]})
    if "status" in fields and fields["status"] != current["status"]:
        fields["done_at"] = now() if fields["status"] == "Done" else None
        if fields["status"] == "Done":
            fields["progress"] = 100
    if fields:
        cols = ", ".join(f"{k} = ?" for k in fields)
        with store().lock, store().db() as db:
            db.execute(f"UPDATE tasks SET {cols}, updated_at = ? WHERE id = ?", (*fields.values(), now(), tid))
    for c in changes:
        _add_activity(tid, "change", user, data=c)
    _tell_about_changes(t, changes, user)
    return read_task(tid, user)


def _tell_about_changes(t: dict, changes: list[dict], user: User) -> None:
    label = f"{t['ref']} {t['title']}"
    for c in changes:
        if c["field"] == "assignee" and c.get("toEmail"):
            notify(c["toEmail"], "task_assigned", f"{user.name} assigned you {label}", user, _due_line(t), link(t["id"]))
    others = [c for c in changes if c["field"] != "assignee"]
    if not others:
        return
    done = any(c["field"] == "status" and c["to"] == "Done" for c in others)
    what = "marked done" if done else "changed " + ", ".join(LABEL.get(c["field"], c["field"]) for c in others)
    current = get_task(t["id"]) or t
    notify([current["assignee"], t["createdBy"]], "task_done" if done else "task_change", f"{user.name} {what}: {label}", user,
           "; ".join(f"{LABEL.get(c['field'], c['field'])} → {c['to'] or 'none'}" for c in others), link(t["id"]))


@router.delete("/api/tasks/{tid}")
def delete_task(tid: str, user: User = Depends(require_task_user)):
    t = _found(tid, user)
    if not can_delete(t, user):
        raise HTTPException(403, "Only whoever created this task (or a project owner) can delete it.")
    with store().lock, store().db() as db:   # its jobs and comments go into the bin with it
        store().bin.put(db, kind="Plan", label=f"{t.get('ref', '')} {t.get('title', '')}".strip(), table="tasks",
                        where={"id": tid}, by=user.email, tool="tasks")
        db.execute("DELETE FROM tasks WHERE id = ?", (tid,))
    return {"ok": True}


@router.post("/api/tasks/{tid}/activity")
def add_activity(tid: str, body: ActivityIn, user: User = Depends(require_task_user)):
    t = _found(tid, user)
    if body.kind not in KINDS:
        raise HTTPException(422, f"kind must be one of {', '.join(KINDS)}.")
    text = body.body.strip()
    if not text and not (body.kind == "update" and body.progress is not None):
        raise HTTPException(422, "Write something first.")
    if body.kind == "update" and not can_change(t, user):
        raise HTTPException(403, "Only the project's owners and editors can post updates.")
    kw = {"mentions": list(dict.fromkeys(picked_mentions(text, body.mentions) + mentions_in(text, _people_known())))}
    if body.kind == "question":
        to = (body.to or "").strip().lower()
        if not to:   # ask the assignee, or the creator if the assignee is asking
            to = t["createdBy"] if user.email == t["assignee"] or not t["assignee"] else t["assignee"]
        if not EMAIL.match(to):
            raise HTTPException(422, "Ask someone by their email address.")
        kw["waiting_on"] = to
    if body.kind == "answer":
        with store().db() as db:
            q = db.execute("SELECT id FROM task_activity WHERE id = ? AND task_id = ? AND kind = 'question'",
                           (body.answers or "", tid)).fetchone()
        if not q:
            raise HTTPException(404, "Question not found.")
        kw["answers"] = q["id"]
    if body.kind == "update":
        kw["progress"] = body.progress
    _add_activity(tid, body.kind, user, text, **kw)
    if body.kind == "answer":
        with store().lock, store().db() as db:
            db.execute("UPDATE task_activity SET answered_at = ?, answered_by = ? WHERE id = ? AND answered_at IS NULL",
                       (now(), user.name, kw["answers"]))
    if body.kind == "update" and body.progress is not None:
        with store().lock, store().db() as db:
            db.execute("UPDATE tasks SET progress = ? WHERE id = ?", (body.progress, tid))
        if t["status"] == "To do" and body.progress > 0:   # work has started
            update_task(tid, TaskIn(status="In progress"), user)
    _tell_about_activity(t, body, kw, text, user)
    return read_task(tid, user)


def _tell_about_activity(t: dict, body: "ActivityIn", kw: dict, text: str, user: User) -> None:
    label, url = f"{t['ref']} {t['title']}", link(t["id"])
    mentioned = set(kw.get("mentions") or [])
    told = set()
    if mentioned:
        notify(mentioned, "mention", f"{user.name} mentioned you on {label}", user, text, url)
        told |= mentioned
    if body.kind == "question":
        notify(kw["waiting_on"], "task_question", f"{user.name} asked you a question on {label}", user, text, url)
        told.add(kw["waiting_on"])
    if body.kind == "answer":
        with store().db() as db:
            q = db.execute("SELECT author FROM task_activity WHERE id = ?", (kw["answers"],)).fetchone()
        if q and q["author"] not in told:
            notify(q["author"], "task_answer", f"{user.name} answered your question on {label}", user, text, url)
            told.add(q["author"])
    what = {"comment": "commented on", "update": "posted an update on", "question": "asked a question on",
            "answer": "answered a question on"}[body.kind]
    if body.kind == "update" and kw.get("progress") is not None:
        what = f"posted an update ({kw['progress']}%) on"
    rest = [e for e in (t["assignee"], t["createdBy"]) if e and e not in told]
    notify(rest, "task_comment", f"{user.name} {what} {label}", user, text, url)


@router.delete("/api/tasks/{tid}/activity/{aid}")
def delete_activity(tid: str, aid: str, user: User = Depends(require_task_user)):
    _found(tid, user)
    with store().lock, store().db() as db:
        r = db.execute("SELECT author, kind, answers FROM task_activity WHERE id = ? AND task_id = ?", (aid, tid)).fetchone()
        if not r or r["kind"] == "change":
            raise HTTPException(404, "Not found.")
        if r["author"] != user.email and not user.admin:
            raise HTTPException(403, "You can only delete what you wrote.")
        body = db.execute("SELECT body FROM task_activity WHERE id = ?", (aid,)).fetchone()["body"] or ""
        plan = get_task(tid) or {}
        store().bin.put(db, kind="Comment", label=(body[:80] + ("…" if len(body) > 80 else "")) or "Comment",
                        context=f"{plan.get('ref', '')} {plan.get('title', '')}".strip(), table="task_activity", where={"id": aid},
                        by=user.email, tool="tasks",
                        fields=[("task_activity", {"id": r["answers"]}, ["answered_at", "answered_by"])] if r["answers"] else [])
        db.execute("DELETE FROM task_activity WHERE id = ?", (aid,))
        if r["answers"]:   # deleting an answer reopens its question
            db.execute("UPDATE task_activity SET answered_at = NULL, answered_by = NULL WHERE id = ?", (r["answers"],))
    return read_task(tid, user)


@router.get("/api/projects")
def linkable_projects(user: User = Depends(require_task_user)):
    """Projects this person can put tasks in (owner or editor; admins: all)."""
    rows = store().projects_for(user.email, every=user.admin)
    return {"projects": sorted(({"id": p["id"], "name": p["name"]} for p in rows
                                if user.admin or p.get("role") in ("Owner", "Editor")), key=lambda p: p["name"].lower())}


@router.get("/api/people")
def people(user: User = Depends(require_task_user)):
    """People the Team Planning data already knows, for when the portal's people list isn't available."""
    return {"people": sorted(_people_known(), key=lambda p: p["name"].lower())}


# ---------- Jobs ----------

def workday(d: date) -> date:
    """The day itself on a weekday; the Monday after on a weekend."""
    return d + timedelta(days=(7 - d.weekday()) if d.weekday() >= 5 else 0)


def end_of(start: str, duration: float) -> str:
    """The last day of a job that starts on `start` and lasts `duration` working days (the start day counts).
    Weekends don't count: five days from a Thursday ends the Wednesday after. A half day (0.5, 1.5 …)
    ends on the day it's part of: half a day ends the day it starts."""
    try:
        d = workday(date.fromisoformat(start))
    except (TypeError, ValueError):
        return ""
    left = max(1, math.ceil(duration or 1)) - 1
    d += timedelta(days=7 * (left // 5))
    for _ in range(left % 5):
        d = workday(d + timedelta(days=1))
    return d.isoformat()


RECUR = {"weekly": "Weekly", "biweekly": "Every 2 weeks", "monthly": "Monthly", "quarterly": "Quarterly", "yearly": "Yearly"}
REPEAT_YEARS = 2       # repeats are worked out this far ahead
MAX_REPEATS = 120


def _add_months(d: date, n: int, day: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    y, m = d.year + y, m + 1
    last = (date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)).day
    return date(y, m, min(day, last))


def repeats(start: str, duration: int, recur: str, until: str = "") -> list[dict]:
    """Every later occurrence of a recurring job: [{start, end}], each lasting `duration` working days.
    Monthly, quarterly and yearly keep the first one's day of the month (the 31st falls back to the
    month's last day); each starts on a working day (a weekend moves to the Monday). They stop at
    `until`, or REPEAT_YEARS from today."""
    if recur not in RECUR or not start:
        return []
    try:
        first = date.fromisoformat(start)
    except ValueError:
        return []
    stop = date.today() + timedelta(days=365 * REPEAT_YEARS)
    if until:
        try:
            stop = min(stop, date.fromisoformat(until))
        except ValueError:
            pass
    out = []
    for k in range(1, MAX_REPEATS + 1):
        if recur in ("weekly", "biweekly"):
            d = first + timedelta(days=(7 if recur == "weekly" else 14) * k)
        else:
            d = _add_months(first, k * {"monthly": 1, "quarterly": 3, "yearly": 12}[recur], first.day)
        d = workday(d)
        if d > stop:
            break
        s = d.isoformat()
        out.append({"start": s, "end": end_of(s, duration)})
    return out


def _subs_of(r) -> list[dict]:
    try:
        subs = json.loads(r["subs"] or "[]") if "subs" in r.keys() else []
    except ValueError:
        return []
    return subs if isinstance(subs, list) else []


def _job(r) -> dict:
    subs = _subs_of(r)
    keys = r.keys()
    recur = (r["recur"] if "recur" in keys else "") or ""
    until = (r["recur_until"] if "recur_until" in keys else "") or ""
    done = sum(1 for s in subs if s.get("done"))
    # With a checklist, an unfinished job's % is how much of it is ticked off.
    progress = 100 if r["status"] == "Done" else round(done * 100 / len(subs)) if subs else (r["progress"] or 0)
    return {"id": r["id"], "pipelineId": r["task_id"], "position": r["position"], "title": r["title"],
            "description": r["description"], "note": r["note"], "start": r["start"], "duration": r["duration"],
            "end": end_of(r["start"], r["duration"]) if r["start"] else "", "assignee": r["assignee"],
            "assigneeName": r["assignee_name"], "people": _people_of(r), "status": r["status"],
            "progress": progress, "subs": subs, "subsDone": done, "createdAt": r["created_at"], "updatedAt": r["updated_at"],
            "recur": recur, "recurUntil": until, "priority": None,   # its place in the plan: set by ranked()
            "reusable": bool(r["reusable"]) if "reusable" in keys else False,
            # A finished recurring job stops repeating.
            "repeats": [] if r["status"] == "Done" else repeats(r["start"], r["duration"], recur, until)}


def ranked(jobs: list[dict]) -> list[dict]:
    """A plan's jobs in its order, each with its priority: its place in that order (1 is the top).
    Dragging a job up or down the plan changes it."""
    for i, j in enumerate(jobs, start=1):
        j["priority"] = i
    return jobs


def jobs_of(tid: str) -> list[dict]:
    with store().db() as db:
        rows = db.execute("SELECT * FROM pipeline_jobs WHERE task_id = ? ORDER BY position, created_at", (tid,)).fetchall()
    return ranked([_job(r) for r in rows])


def _job_summary(user: User) -> dict:
    """Per plan: how many jobs, how many done, the first start and last end, and how many open are mine."""
    out = {}
    with store().db() as db:
        rows = db.execute("SELECT task_id, start, duration, status, assignee, assignee_name, people FROM pipeline_jobs").fetchall()
    for r in rows:
        s = out.setdefault(r["task_id"], {"total": 0, "done": 0, "start": "", "end": "", "mine": 0})
        s["total"] += 1
        s["done"] += r["status"] == "Done"
        s["mine"] += any(p["email"] == user.email for p in _people_of(r)) and r["status"] != "Done"
        if r["start"]:
            e = end_of(r["start"], r["duration"])
            s["start"] = min(s["start"] or r["start"], r["start"])
            s["end"] = max(s["end"], e)
    return out


class PersonIn(BaseModel):
    email: str = Field(max_length=254)
    name: str = Field(default="", max_length=100)


class JobIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=10000)
    note: str | None = Field(default=None, max_length=10000)
    start: str | None = None
    duration: float | None = Field(default=None, ge=0.5, le=365)       # working days, in halves: 0.5, 1, 1.5 …
    assignee: str | None = Field(default=None, max_length=254)        # one person (older pages); `people` for several
    assigneeName: str | None = Field(default=None, max_length=100)
    people: list[PersonIn] | None = Field(default=None, max_length=30)
    status: str | None = None
    progress: int | None = Field(default=None, ge=0, le=100)          # % complete, shown while In progress
    mentions: list[str] = Field(default_factory=list, max_length=50)   # picked from the @ list in the note or description
    recur: str | None = Field(default=None, max_length=20)             # "" (doesn't repeat), weekly, biweekly, monthly, quarterly, yearly
    recurUntil: str | None = Field(default=None, max_length=10)        # last day it can repeat on; "" for no end
    reusable: bool | None = None                                        # offered to copy when adding a job (Add job, the + beside a person)


class OrderIn(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=500)


class SubIn(BaseModel):
    """A sub job: one line of a job's checklist. email "" takes the person off it."""
    title: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    done: bool | None = None


MAX_SUBS = 50


def _clean_job(body: JobIn) -> dict:
    out = {}
    if body.title is not None:
        if not body.title.strip():
            raise HTTPException(422, "Give the job a title.")
        out["title"] = body.title.strip()
    for k in ("description", "note"):
        if getattr(body, k) is not None:
            out[k] = getattr(body, k).strip()
    if body.start is not None:
        if body.start and not re.match(r"^\d{4}-\d{2}-\d{2}$", body.start):
            raise HTTPException(422, "Start must be a date (YYYY-MM-DD).")
        try:
            body.start and date.fromisoformat(body.start)
        except ValueError:
            raise HTTPException(422, "Start must be a real date.")
        out["start"] = workday(date.fromisoformat(body.start)).isoformat() if body.start else ""   # jobs start on a working day
    if body.duration is not None:
        if body.duration * 2 != int(body.duration * 2):
            raise HTTPException(422, "Duration is in whole or half days: 0.5, 1, 1.5 …")
        out["duration"] = int(body.duration) if body.duration == int(body.duration) else body.duration
    if body.reusable is not None:
        out["reusable"] = 1 if body.reusable else 0
    if body.recur is not None:
        if body.recur and body.recur not in RECUR:
            raise HTTPException(422, f"How often must be one of: {', '.join(RECUR.values())}.")
        out["recur"] = body.recur
    if body.recurUntil is not None:
        if body.recurUntil:
            try:
                date.fromisoformat(body.recurUntil)
            except ValueError:
                raise HTTPException(422, "Repeat until must be a date.")
        out["recur_until"] = body.recurUntil
    if body.status is not None:
        if body.status not in STATUSES:
            raise HTTPException(422, f"Status must be one of {', '.join(STATUSES)}.")
        out["status"] = body.status
        if body.status == "Done":
            out["progress"] = 100
    if body.progress is not None and "progress" not in out:
        out["progress"] = body.progress
    people = body.people
    if people is None and body.assignee is not None:
        people = [PersonIn(email=body.assignee, name=body.assigneeName or "")] if body.assignee.strip() else []
    if people is not None:
        seen, clean = set(), []
        for p in people:
            a = p.email.strip().lower()
            if not EMAIL.match(a):
                raise HTTPException(422, f"“{p.email}” isn't an email address: assign the job to people's emails.")
            if a not in seen:
                seen.add(a)
                clean.append({"email": a, "name": p.name.strip() or access.display_name(a)})
        out["people"] = json.dumps(clean)
        out["assignee"] = clean[0]["email"] if clean else ""
        out["assignee_name"] = clean[0]["name"] if clean else ""
    return out


def _changeable(tid: str, user: User) -> dict:
    t = _found(tid, user)
    if not can_change(t, user):
        raise HTTPException(403, "Only the project's owners and editors can change this plan's jobs.")
    return t


def _job_row(tid: str, jid: str) -> dict:
    with store().db() as db:
        r = db.execute("SELECT * FROM pipeline_jobs WHERE id = ? AND task_id = ?", (jid, tid)).fetchone()
    if not r:
        raise HTTPException(404, "Job not found.")
    return _job(r)


def _when(j: dict) -> str:
    if not j.get("start"):
        return "Not scheduled yet"
    days = j["duration"] or 1
    rec = RECUR.get(j.get("recur") or "")
    n = ("½" if days == 0.5 else f"{int(days)}½") if days != int(days) else str(int(days))
    return (f"Starts {nice_date(j['start'])} · {n} working day{'s' if days > 1 else ''}"
            + (f" · repeats {rec.lower()}" + (f" until {nice_date(j['recurUntil'])}" if j.get("recurUntil") else "") if rec else ""))


def _job_mentions(j: dict, picked: list[str]) -> set[str]:
    text = f"{j.get('description', '')}\n{j.get('note', '')}"
    return set(picked_mentions(text, picked) + mentions_in(text, _people_known()))


def _tell_job_mentions(t: dict, j: dict, body: "JobIn", before: dict | None, user: User) -> None:
    """Tell people @mentioned in a job's note or description, the first time they're mentioned there."""
    new = _job_mentions(j, body.mentions) - (_job_mentions(before, body.mentions) if before else set())
    if new:
        notify(new, "mention", f"{user.name} mentioned you on {t['ref']} {t['title']}: {j['title']}", user,
               (j.get("note") or j.get("description") or "")[:300], link(t["id"]) + f"&job={j['id']}")


def _tell_job_assignee(t: dict, j: dict, user: User, before: dict | None = None) -> None:
    """Tell the people newly on a job (not whoever made the change)."""
    new = {p["email"] for p in j["people"]} - {p["email"] for p in (before or {}).get("people", [])} - {user.email}
    if not new:
        return
    notify(sorted(new), "job_assigned", f"{user.name} gave you a job on {t['ref']} {t['title']}: {j['title']}", user,
           _when(j), link(t["id"]) + f"&job={j['id']}")


@router.post("/api/tasks/{tid}/jobs")
def add_job(tid: str, body: JobIn, user: User = Depends(require_task_user)):
    t = _changeable(tid, user)
    f = _clean_job(body)
    if not f.get("title"):
        raise HTTPException(422, "Give the job a title.")
    jid, stamp = uuid.uuid4().hex, now()
    with store().lock, store().db() as db:
        pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 AS n FROM pipeline_jobs WHERE task_id = ?", (tid,)).fetchone()["n"]
        db.execute("INSERT INTO pipeline_jobs (id, task_id, position, title, description, note, start, duration, assignee, "
                   "assignee_name, people, status, progress, recur, recur_until, reusable, created_by, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (jid, tid, pos, f["title"], f.get("description", ""), f.get("note", ""), f.get("start", ""),
                    f.get("duration", 1), f.get("assignee", ""), f.get("assignee_name", ""), f.get("people", "[]"), f.get("status", "To do"),
                    f.get("progress", 0), f.get("recur", ""), f.get("recur_until", ""), f.get("reusable", 0), user.email, stamp, stamp))
    _add_activity(tid, "change", user, data={"field": "job", "action": "added", "to": f["title"]})
    j = _job_row(tid, jid)
    _tell_job_assignee(t, j, user)
    _tell_job_mentions(t, j, body, None, user)
    return read_task(tid, user)


@router.patch("/api/tasks/{tid}/jobs/{jid}")
def update_job(tid: str, jid: str, body: JobIn, user: User = Depends(require_task_user)):
    t = _changeable(tid, user)
    before = _job_row(tid, jid)
    f = _clean_job(body)
    if f:
        cols = ", ".join(f"{k} = ?" for k in f)
        with store().lock, store().db() as db:
            db.execute(f"UPDATE pipeline_jobs SET {cols}, updated_at = ? WHERE id = ?", (*f.values(), now(), jid))
    j = _job_row(tid, jid)
    if j["status"] != before["status"] and j["status"] == "Done":
        _add_activity(tid, "change", user, data={"field": "job", "action": "done", "to": j["title"]})
    elif before["start"] != j["start"] or before["duration"] != j["duration"]:
        _add_activity(tid, "change", user, data={"field": "job", "action": "scheduled", "to": j["title"], "when": _when(j)})
    _tell_job_assignee(t, j, user, before)
    _tell_job_mentions(t, j, body, before, user)
    return read_task(tid, user)


class MoveIn(BaseModel):
    plan: str = Field(min_length=1, max_length=64)


@router.post("/api/tasks/{tid}/jobs/{jid}/move")
def move_job(tid: str, jid: str, body: MoveIn, user: User = Depends(require_task_user)):
    """Moves a job, as it is (dates, people, sub jobs, note), to the end of another plan. You must be
    able to change both plans. Answers with the plan it's now in."""
    src = _changeable(tid, user)
    j = _job_row(tid, jid)
    if body.plan == tid:
        return read_task(tid, user)
    dst = _changeable(body.plan, user)
    with store().lock, store().db() as db:
        pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 AS n FROM pipeline_jobs WHERE task_id = ?", (dst["id"],)).fetchone()["n"]
        db.execute("UPDATE pipeline_jobs SET task_id = ?, position = ?, updated_at = ? WHERE id = ?", (dst["id"], pos, now(), jid))
    _add_activity(tid, "change", user, data={"field": "job", "action": "moved_out", "to": j["title"], "when": f"to {dst['ref']} {dst['title']}"})
    _add_activity(dst["id"], "change", user, data={"field": "job", "action": "moved_in", "to": j["title"], "when": f"from {src['ref']} {src['title']}"})
    return read_task(dst["id"], user)


@router.delete("/api/tasks/{tid}/jobs/{jid}")
def delete_job(tid: str, jid: str, user: User = Depends(require_task_user)):
    _changeable(tid, user)
    j = _job_row(tid, jid)
    plan = get_task(tid) or {}
    with store().lock, store().db() as db:
        store().bin.put(db, kind="Job", label=j["title"], context=f"{plan.get('ref', '')} {plan.get('title', '')}".strip(),
                        table="pipeline_jobs", where={"id": jid}, by=user.email, tool="tasks")
        db.execute("DELETE FROM pipeline_jobs WHERE id = ?", (jid,))
    _add_activity(tid, "change", user, data={"field": "job", "action": "removed", "to": j["title"]})
    return read_task(tid, user)


# ---------- Sub jobs: a checklist inside a job ----------

def _sub_person(email: str) -> tuple[str, str]:
    email = (email or "").strip().lower()
    if not email:
        return "", ""
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise HTTPException(422, f"“{email}” isn't an email address: pick someone from the list.")
    known = {p["email"]: p["name"] for p in _people_known()}
    return email, known.get(email) or access.display_name(email)


def _save_subs(tid: str, jid: str, subs: list[dict], status: str | None = None) -> None:
    with store().lock, store().db() as db:
        if status:
            db.execute("UPDATE pipeline_jobs SET subs = ?, status = ?, updated_at = ? WHERE id = ? AND task_id = ?",
                       (json.dumps(subs), status, now(), jid, tid))
        else:
            db.execute("UPDATE pipeline_jobs SET subs = ?, updated_at = ? WHERE id = ? AND task_id = ?",
                       (json.dumps(subs), now(), jid, tid))


def _tell_sub_person(t: dict, j: dict, sub: dict, user: User) -> None:
    if sub.get("email") and sub["email"] != user.email:
        notify([sub["email"]], "job_assigned", f"{user.name} gave you part of a job on {t['ref']} {t['title']}: {sub['title']}", user,
               f"In the job {j['title']}", link(t["id"]) + f"&job={j['id']}")


@router.post("/api/tasks/{tid}/jobs/{jid}/subs")
def add_sub(tid: str, jid: str, body: SubIn, user: User = Depends(require_task_user)):
    t = _changeable(tid, user)
    j = _job_row(tid, jid)
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(422, "Give the sub job a title.")
    if len(j["subs"]) >= MAX_SUBS:
        raise HTTPException(422, f"A job can have up to {MAX_SUBS} sub jobs.")
    email, name = _sub_person(body.email or "")
    sub = {"id": uuid.uuid4().hex[:12], "title": title, "email": email, "name": name, "done": False}
    _save_subs(tid, jid, j["subs"] + [sub])
    _tell_sub_person(t, j, sub, user)
    return read_task(tid, user)


@router.patch("/api/tasks/{tid}/jobs/{jid}/subs/{sid}")
def update_sub(tid: str, jid: str, sid: str, body: SubIn, user: User = Depends(require_task_user)):
    t = _changeable(tid, user)
    j = _job_row(tid, jid)
    subs = j["subs"]
    sub = next((s for s in subs if s["id"] == sid), None)
    if not sub:
        raise HTTPException(404, "Sub job not found.")
    before = dict(sub)
    if body.title is not None:
        if not body.title.strip():
            raise HTTPException(422, "Give the sub job a title.")
        sub["title"] = body.title.strip()
    if body.email is not None:
        sub["email"], sub["name"] = _sub_person(body.email)
    if body.done is not None:
        sub["done"] = body.done
    # Ticking off the first part of a job that hadn't started means it has.
    status = "In progress" if sub["done"] and not before["done"] and j["status"] == "To do" else None
    _save_subs(tid, jid, subs, status)
    if sub["email"] != before["email"]:
        _tell_sub_person(t, j, sub, user)
    return read_task(tid, user)


@router.delete("/api/tasks/{tid}/jobs/{jid}/subs/{sid}")
def delete_sub(tid: str, jid: str, sid: str, user: User = Depends(require_task_user)):
    _changeable(tid, user)
    j = _job_row(tid, jid)
    subs = [s for s in j["subs"] if s["id"] != sid]
    if len(subs) == len(j["subs"]):
        raise HTTPException(404, "Sub job not found.")
    pos = next(i for i, s in enumerate(j["subs"]) if s["id"] == sid)
    with store().lock, store().db() as db:   # kept with its place in the list, to go back there
        store().bin.put_custom(db, kind="Sub job", label=j["subs"][pos].get("title") or "Sub job", context=j["title"],
                               data={"job": jid, "sub": j["subs"][pos], "position": pos}, by=user.email, tool="tasks")
    _save_subs(tid, jid, subs)
    return read_task(tid, user)


@router.post("/api/tasks/{tid}/jobs/{jid}/subs/order")
def order_subs(tid: str, jid: str, body: OrderIn, user: User = Depends(require_task_user)):
    _changeable(tid, user)
    j = _job_row(tid, jid)
    by_id = {s["id"]: s for s in j["subs"]}
    subs = [by_id.pop(i) for i in body.ids if i in by_id] + list(by_id.values())
    _save_subs(tid, jid, subs)
    return read_task(tid, user)


@router.post("/api/tasks/{tid}/jobs/order")
def order_jobs(tid: str, body: OrderIn, user: User = Depends(require_task_user)):
    _changeable(tid, user)
    with store().lock, store().db() as db:
        for i, jid in enumerate(body.ids):
            db.execute("UPDATE pipeline_jobs SET position = ? WHERE id = ? AND task_id = ?", (i, jid, tid))
    return read_task(tid, user)


@router.get("/api/calendar")
def calendar(start: str, end: str, project: str = "", mine: bool = False, user: User = Depends(require_task_user)):
    """Scheduled jobs that overlap start..end (inclusive), and open plans due in that range."""
    try:
        a, b = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise HTTPException(422, "start and end must be dates (YYYY-MM-DD).")
    if b < a or (b - a).days > 400:
        raise HTTPException(422, "Pick a range of up to 400 days.")
    seen = {t["id"]: t for t in visible_tasks(user) if not project or (t["project"] and t["project"]["id"] == project)}
    with store().db() as db:
        rows = db.execute("SELECT * FROM pipeline_jobs WHERE start != '' AND start <= ? ORDER BY start, position",
                          (b.isoformat(),)).fetchall()
        waiting = db.execute("SELECT task_id, COUNT(*) AS n FROM pipeline_jobs WHERE start = '' AND status != 'Done' "
                             "GROUP BY task_id").fetchall()
    jobs = []
    for r in rows:
        j = _job(r)
        t = seen.get(j["pipelineId"])
        if not t or j["end"] < a.isoformat() or (mine and user.email not in {p["email"] for p in j["people"]}):
            continue
        j["pipeline"] = {"id": t["id"], "ref": t["ref"], "title": t["title"], "status": t["status"],
                         "project": (t["project"] or {}).get("name", "")}
        jobs.append(j)
    due = [{"id": t["id"], "ref": t["ref"], "title": t["title"], "due": t["due"]} for t in seen.values()
           if t["due"] and a.isoformat() <= t["due"] <= b.isoformat() and t["status"] != "Done"
           and (not mine or t["assignee"] == user.email)]
    unscheduled = sum(r["n"] for r in waiting if r["task_id"] in seen)
    return {"jobs": jobs, "due": due, "unscheduled": unscheduled}


# ---------- Leave: when someone's away, shown on their row of the timeline ----------

class LeaveIn(BaseModel):
    email: str | None = Field(default=None, max_length=254)
    start: str | None = None
    end: str | None = None
    note: str | None = Field(default=None, max_length=200)


def _leave(r) -> dict:
    return {"id": r["id"], "email": r["email"], "name": r["name"], "start": r["start"], "end": r["end"], "note": r["note"] or "",
            "createdBy": r["created_by"], "updatedAt": r["updated_at"]}


def leave_from(since: str) -> list[dict]:
    with store().db() as db:
        return [_leave(r) for r in db.execute("SELECT * FROM team_leave WHERE end >= ? ORDER BY start", (since,))]


def _leave_fields(body: LeaveIn, old: dict | None = None) -> dict:
    f = dict(old or {})
    if body.email is not None:
        email, name = _sub_person(body.email)
        if not email:
            raise HTTPException(422, "Whose leave is it? Pick someone.")
        f["email"], f["name"] = email, name
    for k in ("start", "end"):
        v = getattr(body, k)
        if v is not None:
            try:
                f[k] = date.fromisoformat(v).isoformat()
            except ValueError:
                raise HTTPException(422, "Leave needs a first and last day.")
    if body.note is not None:
        f["note"] = re.sub(r"\s+", " ", body.note).strip()
    if not f.get("email") or not f.get("start") or not f.get("end"):
        raise HTTPException(422, "Leave needs a person, a first day and a last day.")
    if f["end"] < f["start"]:
        raise HTTPException(422, "The last day of leave can't be before the first.")
    if (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days > 366:
        raise HTTPException(422, "Leave can be at most a year at a time.")
    return f


def _found_leave(lid: str) -> dict:
    with store().db() as db:
        r = db.execute("SELECT * FROM team_leave WHERE id = ?", (lid,)).fetchone()
    if not r:
        raise HTTPException(404, "That leave isn't there any more.")
    return _leave(r)


@router.post("/api/leave")
def add_leave(body: LeaveIn, user: User = Depends(require_task_user)):
    f = _leave_fields(body)
    lid, stamp = uuid.uuid4().hex, now()
    with store().lock, store().db() as db:
        db.execute("INSERT INTO team_leave (id, email, name, start, end, note, created_by, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (lid, f["email"], f["name"], f["start"], f["end"], f.get("note", ""), user.email, stamp, stamp))
    return _found_leave(lid)


@router.patch("/api/leave/{lid}")
def change_leave(lid: str, body: LeaveIn, user: User = Depends(require_task_user)):
    f = _leave_fields(body, _found_leave(lid))
    with store().lock, store().db() as db:
        db.execute("UPDATE team_leave SET email = ?, name = ?, start = ?, end = ?, note = ?, updated_at = ? WHERE id = ?",
                   (f["email"], f["name"], f["start"], f["end"], f.get("note", ""), now(), lid))
    return _found_leave(lid)


@router.delete("/api/leave/{lid}")
def delete_leave(lid: str, user: User = Depends(require_task_user)):
    _found_leave(lid)
    with store().lock, store().db() as db:
        db.execute("DELETE FROM team_leave WHERE id = ?", (lid,))
    return {"ok": True}


# ---------- Regular work: the team's standing duties (a ticket queue, a weekly check), given to people
# like leave: on their own row of the timeline, never as a job in a plan. ----------

class RegularIn(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    saved: bool | None = None   # Save and re-use: listed in the + beside a person, to add again
    duration: float | None = Field(default=None, ge=0.5, le=365)
    recur: str | None = Field(default=None, max_length=20)
    description: str | None = Field(default=None, max_length=10000)
    note: str | None = Field(default=None, max_length=10000)


class SlotIn(BaseModel):
    workId: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=254)
    start: str | None = None
    duration: float | None = Field(default=None, ge=0.5, le=365)
    recur: str | None = Field(default=None, max_length=20)
    recurUntil: str | None = Field(default=None, max_length=10)
    note: str | None = Field(default=None, max_length=200)


def _num(v):
    return int(v) if v == int(v) else v


def _halves(v: float) -> float:
    if v * 2 != int(v * 2):
        raise HTTPException(422, "Duration is in whole or half days: 0.5, 1, 1.5 …")
    return _num(v)


def _recur_ok(v: str) -> str:
    if v and v not in RECUR:
        raise HTTPException(422, f"How often must be one of: {', '.join(RECUR.values())}.")
    return v


def _regular(r) -> dict:
    return {"id": r["id"], "title": r["title"], "duration": _num(r["duration"] or 1), "recur": r["recur"] or "",
            "description": r["description"] or "", "note": r["note"] or "",
            "saved": bool(r["saved"]) if "saved" in r.keys() else True, "createdBy": r["created_by"], "updatedAt": r["updated_at"]}


def _slot(r, titles: dict) -> dict:
    dur = _num(r["duration"] or 1)
    return {"id": r["id"], "workId": r["work_id"], "title": titles.get(r["work_id"], ""), "email": r["email"], "name": r["name"],
            "start": r["start"], "duration": dur, "end": end_of(r["start"], dur), "recur": r["recur"] or "",
            "recurUntil": r["recur_until"] or "", "note": r["note"] or "",
            "repeats": repeats(r["start"], dur, r["recur"] or "", r["recur_until"] or "")}


def regular_all() -> dict:
    with store().db() as db:
        work = [_regular(r) for r in db.execute("SELECT * FROM regular_work ORDER BY title COLLATE NOCASE")]
        titles = {w["id"]: w["title"] for w in work}
        slots = [_slot(r, titles) for r in db.execute("SELECT * FROM regular_slots ORDER BY start")]
    return {"regular": work, "regularSlots": slots}


def _found_regular(wid: str) -> dict:
    with store().db() as db:
        r = db.execute("SELECT * FROM regular_work WHERE id = ?", (wid,)).fetchone()
    if not r:
        raise HTTPException(404, "That regular work isn't there any more.")
    return _regular(r)


@router.get("/api/regular-work")
def list_regular(user: User = Depends(require_task_user)):
    return regular_all()


@router.post("/api/regular-work")
def add_regular(body: RegularIn, user: User = Depends(require_task_user)):
    title = (body.title or "").strip()
    if not title:
        raise HTTPException(422, "Give the regular work a title.")
    wid, stamp = uuid.uuid4().hex, now()
    with store().lock, store().db() as db:
        db.execute("INSERT INTO regular_work (id, title, duration, recur, description, note, saved, created_by, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (wid, title, _halves(body.duration or 1), _recur_ok(body.recur or ""), (body.description or "").strip(),
                    (body.note or "").strip(), 0 if body.saved is False else 1, user.email, stamp, stamp))
    return {**regular_all(), "added": _found_regular(wid)}


@router.patch("/api/regular-work/{wid}")
def change_regular(wid: str, body: RegularIn, user: User = Depends(require_task_user)):
    w = _found_regular(wid)
    if body.title is not None:
        if not body.title.strip():
            raise HTTPException(422, "Give the regular work a title.")
        w["title"] = body.title.strip()
    if body.duration is not None:
        w["duration"] = _halves(body.duration)
    if body.recur is not None:
        w["recur"] = _recur_ok(body.recur)
    for k in ("description", "note"):
        if getattr(body, k) is not None:
            w[k] = getattr(body, k).strip()
    if body.saved is not None:
        w["saved"] = body.saved
    with store().lock, store().db() as db:
        db.execute("UPDATE regular_work SET title = ?, duration = ?, recur = ?, description = ?, note = ?, saved = ?, updated_at = ? WHERE id = ?",
                   (w["title"], w["duration"], w["recur"], w["description"], w["note"], 1 if w["saved"] else 0, now(), wid))
    return regular_all()


@router.delete("/api/regular-work/{wid}")
def delete_regular(wid: str, user: User = Depends(require_task_user)):
    """Takes it off everyone it was given to, so it's for Team Planning admins."""
    if not user.admin:
        raise HTTPException(403, "Only Team Planning admins can delete regular work (it comes off everyone's timeline). Take it off one person instead.")
    _found_regular(wid)
    with store().lock, store().db() as db:
        db.execute("DELETE FROM regular_slots WHERE work_id = ?", (wid,))   # who it was given to goes with it
        db.execute("DELETE FROM regular_work WHERE id = ?", (wid,))
    return regular_all()


def _slot_fields(body: SlotIn, old: dict | None = None) -> dict:
    f = dict(old or {})
    if body.workId is not None:
        f["workId"] = _found_regular(body.workId)["id"]
    if body.email is not None:
        email, name = _sub_person(body.email)
        if not email:
            raise HTTPException(422, "Who is doing it? Pick someone.")
        f["email"], f["name"] = email, name
    if body.start is not None:
        try:
            f["start"] = workday(date.fromisoformat(body.start)).isoformat()
        except ValueError:
            raise HTTPException(422, "Pick the first day.")
    if body.duration is not None:
        f["duration"] = _halves(body.duration)
    if body.recur is not None:
        f["recur"] = _recur_ok(body.recur)
    if body.recurUntil is not None:
        if body.recurUntil:
            try:
                date.fromisoformat(body.recurUntil)
            except ValueError:
                raise HTTPException(422, "Repeat until must be a date.")
        f["recurUntil"] = body.recurUntil
    if body.note is not None:
        f["note"] = re.sub(r"\s+", " ", body.note).strip()
    if not f.get("workId") or not f.get("email") or not f.get("start"):
        raise HTTPException(422, "Regular work needs what it is, who's doing it and a first day.")
    return f


def _found_slot(sid: str) -> dict:
    with store().db() as db:
        r = db.execute("SELECT * FROM regular_slots WHERE id = ?", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, "That regular work isn't on their timeline any more.")
    return _slot(r, {})


@router.post("/api/regular-slots")
def add_slot(body: SlotIn, user: User = Depends(require_task_user)):
    f = _slot_fields(body)
    w = _found_regular(f["workId"])
    sid, stamp = uuid.uuid4().hex, now()
    with store().lock, store().db() as db:
        db.execute("INSERT INTO regular_slots (id, work_id, email, name, start, duration, recur, recur_until, note, created_by, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (sid, f["workId"], f["email"], f["name"], f["start"], f.get("duration", w["duration"]), f.get("recur", w["recur"]),
                    f.get("recurUntil", ""), f.get("note", ""), user.email, stamp, stamp))
    return regular_all()


@router.patch("/api/regular-slots/{sid}")
def change_slot(sid: str, body: SlotIn, user: User = Depends(require_task_user)):
    f = _slot_fields(body, _found_slot(sid))
    with store().lock, store().db() as db:
        db.execute("UPDATE regular_slots SET work_id = ?, email = ?, name = ?, start = ?, duration = ?, recur = ?, recur_until = ?, "
                   "note = ?, updated_at = ? WHERE id = ?",
                   (f["workId"], f["email"], f["name"], f["start"], f["duration"], f["recur"], f["recurUntil"], f["note"], now(), sid))
    return regular_all()


@router.delete("/api/regular-slots/{sid}")
def delete_slot(sid: str, user: User = Depends(require_task_user)):
    _found_slot(sid)
    with store().lock, store().db() as db:
        db.execute("DELETE FROM regular_slots WHERE id = ?", (sid,))
    return regular_all()


@router.get("/api/reusable-jobs")
def reusable_jobs(user: User = Depends(require_task_user)):
    """Jobs marked Reusable, in plans you can see (finished plans too): the starting points Add job offers.
    A copy takes the title, duration, description and note; who, when and its status are its own."""
    plans = {t["id"]: t for t in visible_tasks(user)}
    with store().db() as db:
        rows = db.execute("SELECT * FROM pipeline_jobs WHERE reusable = 1 ORDER BY title COLLATE NOCASE").fetchall()
    return {"items": [{"id": r["id"], "planId": r["task_id"], "planRef": plans[r["task_id"]]["ref"],
                       "planTitle": plans[r["task_id"]]["title"], "title": r["title"], "duration": r["duration"],
                       "description": r["description"] or "", "note": r["note"] or ""}
                      for r in rows if r["task_id"] in plans]}


@router.get("/api/timeline")
def timeline(project: str = "", mine: bool = False, done: bool = False, user: User = Depends(require_task_user)):
    """Open plans with all their jobs (scheduled or not), for the timeline: one group per plan.
    mine=true keeps plans you own or have a job in, and only your jobs within them.
    done=true includes finished plans too (the All Tasks list)."""
    plans = [t for t in visible_tasks(user) if (done or t["status"] != "Done")
             and (not project or (t["project"] and t["project"]["id"] == project))]
    with store().db() as db:
        rows = db.execute("SELECT * FROM pipeline_jobs ORDER BY position, created_at").fetchall()
    by_plan = {}
    for r in rows:
        by_plan.setdefault(r["task_id"], []).append(_job(r))
    out = []
    for t in plans:
        jobs = ranked(by_plan.get(t["id"], []))   # numbered before "mine" leaves some out
        if mine:
            jobs = [j for j in jobs if user.email in {p["email"] for p in j["people"]}]
            if not jobs and t["assignee"] != user.email:
                continue
        starts = [j["start"] for j in jobs if j["start"]]
        out.append({"id": t["id"], "ref": t["ref"], "title": t["title"], "status": t["status"], "due": t["due"],
                    "priority": t["priority"], "assignee": t["assignee"], "assigneeName": t["assigneeName"],
                    "project": (t["project"] or {}).get("name", ""), "canChange": can_change(t, user),
                    "start": min(starts) if starts else "", "end": max((j["end"] for j in jobs if j["end"]), default=""),
                    "jobs": jobs})
    out.sort(key=lambda p: (p["start"] or p["due"] or "9999", p["ref"]))
    # Leave from the last year onwards: drawn on each person's own row, never as a job.
    return {"plans": out, "leave": leave_from((date.today() - timedelta(days=365)).isoformat()), **regular_all()}


# ---------- Export: the jobs as a PDF, in Nscale's look ----------

EXPORTS = {"all": ("All jobs", "Every job in the open plans."),
           "unassigned": ("Unassigned jobs", "Jobs nobody has been given yet."),
           "scheduled": ("Scheduled jobs", "Jobs with a start date, in date order.")}


def _export_groups(which: str, project: str, done: bool, user: User) -> tuple[list[dict], dict]:
    """The plans and their jobs for an export: which is all, unassigned (nobody on it) or scheduled (has a
    start date). done=true keeps finished jobs (and finished plans). project: just that project's plans.
    Plans you can't see aren't in it."""
    if which not in EXPORTS:
        raise HTTPException(422, "Export all, unassigned or scheduled jobs.")
    data = timeline(project=project, mine=False, done=done, user=user)
    keep = {"all": lambda j: True, "unassigned": lambda j: not j["people"], "scheduled": lambda j: bool(j["start"])}[which]
    groups = []
    for p in data["plans"]:
        jobs = [j for j in p["jobs"] if (done or j["status"] != "Done") and keep(j)]
        if which == "scheduled":
            jobs.sort(key=lambda j: (j["start"], j["priority"] or 0))
        if jobs:
            groups.append({**p, "jobs": jobs})
    if which == "scheduled":
        groups.sort(key=lambda g: (g["jobs"][0]["start"], g["ref"]))
    return groups, data


@router.get("/api/export.pdf")
def export_pdf(which: str = "all", project: str = "", done: bool = False, user: User = Depends(require_task_user)):
    """The jobs as an Nscale-styled PDF (see _export_groups for which ones)."""
    from .export import build_pdf   # reportlab only loads when someone exports
    groups, data = _export_groups(which, project, done, user)
    jobs = [j for g in groups for j in g["jobs"]]
    today = date.today().isoformat()
    late = sum(1 for j in jobs if j["status"] != "Done" and j["end"] and j["end"] < today)
    counts = [("Jobs", len(jobs)), ("Plans", len(groups))]
    counts += [(st, n) for st in STATUSES if (n := sum(1 for j in jobs if j["status"] == st))]
    if late:
        counts.append(("Overdue", late))
    if which != "unassigned":
        counts.append(("Unassigned", sum(1 for j in jobs if not j["people"])))
    # The project's name, from a plan you can see in it (so an export never names a project you can't).
    proj = next((p["project"] for p in data["plans"] if p["project"]), "One project") if project else ""
    title, what = EXPORTS[which]
    d = date.today()
    sub = " · ".join(x for x in (f"{d.day} {d.strftime('%B %Y')}", proj or "All projects", what,
                                 "Including finished jobs" if done else "", f"Exported by {user.name or user.email}") if x)
    pdf = build_pdf(groups, heading=title, sub=sub, counts=counts, footer=f"Nscale · Client Platforms · Team Planning · {title}", today=today)
    name = f"team-planning-{which}-{d.isoformat()}.pdf"
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


CSV_COLUMNS = ["Plan ref", "Plan", "Project", "Plan status", "Plan due", "Job", "Description", "Priority",
               "Assigned to", "Emails", "Start", "End", "Working days", "Status", "Overdue", "Progress %",
               "Sub jobs", "Sub jobs done", "Repeats"]


def _csv_cell(v) -> str:
    """Text for a CSV cell; a leading = + - @ is quoted so a spreadsheet doesn't run it as a formula."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@router.get("/api/export.csv")
def export_csv(which: str = "all", project: str = "", done: bool = False, user: User = Depends(require_task_user)):
    """The same jobs as the PDF, one row per job, to open in a spreadsheet."""
    import csv
    import io
    groups, _ = _export_groups(which, project, done, user)
    today = date.today().isoformat()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for p in groups:
        for j in p["jobs"]:
            people = j.get("people") or []
            late = j["status"] != "Done" and bool(j.get("end")) and j["end"] < today
            dur = j.get("duration")
            w.writerow([_csv_cell(x) for x in (
                p.get("ref"), p.get("title"), p.get("project"), p.get("status"), p.get("due"),
                j.get("title"), (j.get("description") or "").strip(), j.get("priority") or "",
                ", ".join(x.get("name") or x.get("email", "") for x in people) or "Unassigned",
                ", ".join(x.get("email", "") for x in people),
                j.get("start"), j.get("end"), (dur if dur != int(dur) else int(dur)) if j.get("start") and dur else "",
                j.get("status") or "To do", "Yes" if late else "", j.get("progress") or "",
                len(j.get("subs") or []) or "", j.get("subsDone", 0) if j.get("subs") else "",
                "Yes" if j.get("recur") else "")])
    name = f"team-planning-{which}-{date.today().isoformat()}.csv"
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


# ---------- Import CSV ----------
# The same columns as Export CSV, so an export can be edited and brought back. Each row is a job:
#   Plan ref / Plan   the plan it goes in: by ref, else by name, else a new plan of that name
#   Project, Plan due, Plan status   only used when the row makes a new plan
#   Job *, Description, Emails (or Assigned to), Start, End or Working days, Status, Progress %
# A job already in the plan with the same name and start is left alone, so importing an export twice adds nothing.
# Ref, Priority, Overdue, Sub jobs and Repeats are ignored.

IMPORT_MAX_BYTES = 2 * 1024 * 1024
IMPORT_MAX_ROWS = 2000


def _imp_norm(s) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _imp_date(s: str) -> str:
    """YYYY-MM-DD or DD/MM/YYYY → YYYY-MM-DD; '' stays ''. ValueError if it isn't a date."""
    s = (s or "").strip()
    if not s:
        return ""
    try:
        m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", s)
        if m:
            return date(int(m[3]), int(m[2]), int(m[1])).isoformat()
        m = re.fullmatch(r"(\d{4}-\d{2}-\d{2})(?:[ T].*)?", s)
        return date.fromisoformat(m[1]).isoformat() if m else date.fromisoformat("x")
    except ValueError:
        raise ValueError(s) from None


def _weekdays(start: str, end: str) -> int:
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    return sum(1 for i in range((b - a).days + 1) if (a + timedelta(days=i)).weekday() < 5)


@router.get("/api/import-template.csv")
def import_template(user: User = Depends(require_task_user)):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    w.writerow(["", "Laptop refresh", "", "", "", "Order laptops", "Twenty MacBooks for the new starters", "",
                "", user.email, date.today().isoformat(), "", "3", "To do", "", "", "", "", ""])
    return Response("﻿" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="team-planning-import-template.csv"', "Cache-Control": "no-store"})


@router.post("/api/import.csv")
async def import_csv(request: Request, preview: bool = False, skip: str = "", user: User = Depends(require_task_user)):
    """Add the jobs in a CSV (the body), and bring jobs already there up to date with it.
    preview=true only checks it and lists what would change: each new job, and each field of an existing job
    that the CSV fills in differently (a blank cell leaves the field alone). skip: row numbers left out
    (the ones unticked in the review)."""
    import csv
    import io
    from pydantic import ValidationError
    raw = await request.body()
    if len(raw) > IMPORT_MAX_BYTES:
        raise HTTPException(413, "That file is too big: 2 MB at most.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    head = {_imp_norm(h): i for i, h in reversed(list(enumerate(rows[0] if rows else [])))}
    if "job" not in head or not ({"plan", "planref"} & head.keys()):
        raise HTTPException(422, "The CSV needs a Job column and a Plan (or Plan ref) column. Download the template to see the layout.")
    if len(rows) - 1 > IMPORT_MAX_ROWS:
        raise HTTPException(422, f"That's more than {IMPORT_MAX_ROWS:,} rows: split it into smaller files.")

    plans = visible_tasks(user)
    by_ref = {t["ref"].lower(): t for t in plans if t.get("ref")}
    by_title: dict[str, dict] = {}
    for t in sorted(plans, key=lambda t: t["status"] == "Done"):   # an open plan wins over a finished one of the same name
        by_title.setdefault(t["title"].strip().lower(), t)
    projects = {p["name"].strip().lower(): p for p in linkable_projects(user)["projects"]}
    have: dict[str, dict] = {}         # plan id (or "new:title") → {(job title, start): the job, or None if it's earlier in this file}
    new_plans: dict[str, dict] = {}    # title.lower() → {title, projectId, due, status}
    adds: list[dict] = []              # {row, key, body, plan, job, start}
    updates: list[dict] = []           # {row, tid, jid, body, plan, job, changes}
    problems: list[str] = []
    skipped = 0
    try:
        left_out = {int(x) for x in skip.split(",") if x.strip()}
    except ValueError:
        raise HTTPException(422, "skip is a list of row numbers.")

    for n, row in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in row):
            continue
        col = lambda name: (row[head[name]].strip() if name in head and head[name] < len(row) else "")   # noqa: E731
        bad = lambda msg: problems.append(f"Row {n}: {msg}")   # noqa: E731
        title, ref, ptitle = col("job"), col("planref"), col("plan")
        if not title:
            bad("it has no Job.")
            continue
        t = by_ref.get(ref.lower()) if ref else None
        if t is None and ptitle:
            t = by_title.get(ptitle.lower())
        if t is not None:
            if not can_change(t, user):
                bad(f"you can't add jobs to {t['ref']} {t['title']}.")
                continue
            key = t["id"]
            if key not in have:
                have[key] = {(j["title"].strip().lower(), j["start"]): j for j in jobs_of(t["id"])}
            plan_label = f"{t['ref']} {t['title']}"
        elif not ptitle:
            bad(f"there's no plan {ref} that you can see. Give a Plan name to make a new one." if ref else "it has no Plan.")
            continue
        else:
            key = "new:" + ptitle.lower()
            if ptitle.lower() not in new_plans:
                pname, pid = col("project"), None
                if pname:
                    p = projects.get(pname.lower())
                    if not p:
                        bad(f"there's no project “{pname}” you can add plans to.")
                        continue
                    pid = p["id"]
                try:
                    due = _imp_date(col("plandue"))
                except ValueError:
                    bad(f"Plan due “{col('plandue')}” isn't a date.")
                    continue
                st = next((s for s in STATUSES if s.lower() == col("planstatus").lower()), "To do")
                new_plans[ptitle.lower()] = {"title": ptitle[:200], "projectId": pid, "due": due, "status": st}
                have[key] = {}
            plan_label = new_plans[ptitle.lower()]["title"]
        try:
            start = _imp_date(col("start"))
            end = _imp_date(col("end"))
        except ValueError as e:
            bad(f"“{e}” isn't a date (use YYYY-MM-DD or DD/MM/YYYY).")
            continue
        days = col("workingdays")
        if days:
            try:
                duration = float(days)
            except ValueError:
                bad(f"Working days “{days}” isn't a number.")
                continue
        elif start and end and end >= start:
            duration = max(1, _weekdays(start, end))
        else:
            duration = 1
        dur_given = bool(days) or bool(start and end and end >= start)
        status = col("status")
        st = next((s for s in STATUSES if s.lower() == status.lower()), None) if status else "To do"
        if st is None:
            bad(f"Status “{status}” isn't one of {', '.join(STATUSES)}.")
            continue
        prog = col("progress")
        try:
            progress = max(0, min(100, int(float(prog.rstrip("%"))))) if prog else None
        except ValueError:
            bad(f"Progress “{prog}” isn't a number.")
            continue
        emails = [e for e in re.split(r"[,;\s]+", col("emails").lower()) if e]
        names = [x.strip() for x in col("assignedto").split(",") if x.strip()]
        if not emails and names and all(EMAIL.match(x) for x in names):   # emails put in Assigned to
            emails, names = [x.lower() for x in names], []
        if len(names) != len(emails):
            names = [""] * len(emails)
        try:
            body = JobIn(title=title[:200], description=col("description")[:10000], start=start, duration=duration,
                         people=[PersonIn(email=e, name=nm[:100]) for e, nm in zip(emails, names)], status=st, progress=progress)
            _clean_job(body)
        except ValidationError as e:
            bad(e.errors()[0].get("msg", "something isn't right.").replace("Value error, ", ""))
            continue
        except HTTPException as e:
            bad(e.detail)
            continue
        k = (title.strip().lower(), workday(date.fromisoformat(start)).isoformat() if start else "")
        if k in have[key]:
            ex = have[key][k]
            if ex is None:                     # the same job twice in the file: the first one counts
                skipped += 1
                continue
            changes, upd = _job_changes(ex, col("description")[:10000], emails, names, duration if dur_given else None,
                                        st if status else None, progress)
            if changes:
                updates.append({"row": n, "tid": t["id"], "jid": ex["id"], "body": JobIn(**upd), "plan": plan_label,
                                "job": ex["title"], "changes": changes})
            else:
                skipped += 1
            continue
        have[key][k] = None
        adds.append({"row": n, "key": key, "body": body, "plan": plan_label, "job": title[:200], "start": start,
                     "new": key.startswith("new:")})

    summary = {"adds": [{x: a[x] for x in ("row", "plan", "job", "start", "new")} for a in adds],
               "updates": [{x: u[x] for x in ("row", "plan", "job", "changes")} for u in updates],
               "skipped": skipped, "problems": problems[:50], "moreProblems": max(0, len(problems) - 50)}
    if problems or preview:
        return {**summary, "imported": False}
    adds = [a for a in adds if a["row"] not in left_out]
    updates = [u for u in updates if u["row"] not in left_out]
    ids = {}
    for lk, p in new_plans.items():
        if any(a["key"] == "new:" + lk for a in adds):
            ids["new:" + lk] = create_task(TaskIn(title=p["title"], projectId=p["projectId"], due=p["due"], status=p["status"]), user)["id"]
    for a in adds:
        add_job(ids.get(a["key"], a["key"]), a["body"], user)
    for u in updates:
        update_job(u["tid"], u["jid"], u["body"], user)
    return {**summary, "imported": True, "added": len(adds), "updated": len(updates)}


def _job_changes(ex: dict, desc: str, emails: list[str], names: list[str], duration, status, progress):
    """What a CSV row would change on a job already there: [{field, from, to}] and the JobIn fields for it.
    Only cells that are filled in count: a blank one leaves the job's field as it is."""
    changes, upd = [], {}
    def note(field, old, new):
        changes.append({"field": field, "from": old, "to": new})
    if desc and desc != (ex.get("description") or "").strip():
        note("Description", ex.get("description") or "", desc)
        upd["description"] = desc
    have = [p["email"] for p in ex.get("people") or []]
    if emails and sorted(set(emails)) != sorted(set(have)):
        note("Assigned to", ", ".join(p.get("name") or p["email"] for p in ex.get("people") or []) or "Unassigned",
             ", ".join(nm or access.display_name(e) for e, nm in zip(emails, names)))
        upd["people"] = [PersonIn(email=e, name=nm[:100]) for e, nm in zip(emails, names)]
    fmt = lambda d: f"{int(d) if float(d) == int(d) else d} day" + ("" if float(d) == 1 else "s")   # noqa: E731
    if duration is not None and ex.get("start") and float(duration) != float(ex.get("duration") or 1):
        note("Working days", fmt(ex.get("duration") or 1), fmt(duration))
        upd["duration"] = duration
    if status and status != ex.get("status"):
        note("Status", ex.get("status") or "To do", status)
        upd["status"] = status
    if progress is not None and (status or ex.get("status")) == "In progress" and not ex.get("subs") and progress != ex.get("progress"):
        note("Progress", f"{ex.get('progress') or 0}%", f"{progress}%")
        upd["progress"] = progress
    return changes, upd
