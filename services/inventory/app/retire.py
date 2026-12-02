"""Device retirement (/retire/): a leaver's devices taken off every platform, once their Okta account is off.

Someone picks a person (from Users - FTE or Users - CT), ticks which of their devices go, optionally gives
the Jira ticket, and types the person's name to confirm. The run then goes, on the server, step by step:

    1  Okta account     suspended or deprovisioned, or the run stops there (nothing is touched)
       for each device:
    2  Okta device      the user's Okta device with this serial (or name): deactivated, then deleted
    3  Wipe             through Intune or Jamf; the run waits until the device confirms it
    4  Delete           from Intune or Jamf (only once wiped, or a person chose to delete without wiping)
    5  CrowdStrike      the host hidden                         (computers only)
    6  Patch Manager    the computer removed                    (computers only)
    7  Orion            a person removes it in Orion and marks it done here (Orion has no public API)
    8  Okta group       the person taken out of the group set under Settings (the Intune licence group),
                        last, once every device is wiped and deleted, so Intune can still reach them

Before anything is changed, Okta is asked again (at most every RECHECK seconds): an account switched back
on stops the run. A device already gone from a platform counts as done. A step that fails stops the steps
after it for that device, and waits for Retry or Skip. Dry run does every lookup and changes nothing.

If a Jira ticket was given, the run posts to it through the portal's Jira connection (Settings → Connections
→ Integrations): when it starts, as each device finishes, whenever something needs a person, and a summary
with the full log as a CSV when it's done. A Jira problem never stops the run; it's noted in the activity.

Tables (in the inventory database): retire_runs, retire_devices (what each device was, kept after it's
gone from Jamf or Intune), retire_steps, retire_events.
"""
import csv
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from . import access, auth
from . import retire_platforms as P
from .auth import RETIRE, User
from .connectors import SyncError

log = logging.getLogger("inventory")

PORTAL_INTERNAL = os.environ.get("PORTAL_INTERNAL_URL", "http://portal:8080").rstrip("/")
WORKER_ON = os.environ.get("RETIRE_WORKER", "1") != "0"
TICK = 15            # seconds between passes over the runs
POLL = 120           # seconds between asking whether a wipe has happened
LATE_HOURS = 24      # a wipe not confirmed after this long is flagged (once) on the page and the ticket
RECHECK = 300        # seconds an Okta check is good for, before anything is changed
STUCK = 600          # a step still "running" this long was cut off (the service restarted): it fails, for Retry
JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,19}-[1-9][0-9]{0,9}$")

DEVICE_STEPS = ("okta_device", "wipe", "mdm_delete", "crowdstrike", "pmp", "orion")
STEP_NAMES = {"okta_account": "Okta account", "okta_device": "Okta device", "wipe": "Wipe", "mdm_delete": "Delete in Intune or Jamf",
              "crowdstrike": "CrowdStrike", "pmp": "Patch Manager Plus", "orion": "Orion", "okta_group": "Okta group"}
DONE = ("done", "na", "skipped")             # finished, one way or another
CHANGES = ("okta_device", "wipe", "mdm_delete", "crowdstrike", "pmp", "okta_group")   # these change something


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _t(s: str) -> datetime:
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return datetime.fromtimestamp(0, timezone.utc)


def _ago(s: str) -> float:
    return (datetime.now(timezone.utc) - _t(s)).total_seconds()


def platform_of(device_id: str) -> str:
    return "Intune" if device_id.startswith("intune:") else "Jamf" if device_id.startswith("jamf:") else ""


# ---------- Jira, through the portal (its connection: Settings → Connections → Integrations) ----------

class JiraError(Exception):
    pass


def _internal_headers() -> dict:
    return {"X-CP-Internal": access.issue("inventory@internal", "Inventory", "internal:jira"), "Accept": "application/json"}


def jira_issue(client: httpx.Client, key: str) -> dict:
    """{key, summary, status, url} or raises JiraError."""
    try:
        r = client.get(f"{PORTAL_INTERNAL}/internal/jira/issue/{key}", headers=_internal_headers(), timeout=25)
    except httpx.HTTPError as e:
        raise JiraError(f"Couldn't reach the portal for Jira ({type(e).__name__}).")
    if r.status_code >= 400:
        try:
            raise JiraError(r.json().get("detail") or f"Jira answered {r.status_code}.")
        except ValueError:
            raise JiraError(f"Jira answered {r.status_code}.")
    return r.json()


def jira_comment(client: httpx.Client, key: str, doc: dict) -> None:
    try:
        r = client.post(f"{PORTAL_INTERNAL}/internal/jira/issue/{key}/comment", json={"body": doc}, headers=_internal_headers(), timeout=25)
    except httpx.HTTPError as e:
        raise JiraError(f"Couldn't reach the portal for Jira ({type(e).__name__}).")
    if r.status_code >= 400:
        raise JiraError(_detail(r))


def jira_attach(client: httpx.Client, key: str, name: str, data: bytes) -> None:
    try:
        r = client.post(f"{PORTAL_INTERNAL}/internal/jira/issue/{key}/attachments", content=data,
                        headers={**_internal_headers(), "Content-Type": "text/csv", "X-File-Name": name}, timeout=60)
    except httpx.HTTPError as e:
        raise JiraError(f"Couldn't reach the portal for Jira ({type(e).__name__}).")
    if r.status_code >= 400:
        raise JiraError(_detail(r))


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail") or f"Jira answered {r.status_code}.")
    except ValueError:
        return f"Jira answered {r.status_code}."


def adf(heading: str, lines: list[str] = (), table: list[list[str]] | None = None) -> dict:
    """A Jira comment (Atlassian document format): a bold first line, paragraphs, and optionally a table."""
    content = [{"type": "paragraph", "content": [{"type": "text", "text": heading, "marks": [{"type": "strong"}]}]}]
    content += [{"type": "paragraph", "content": [{"type": "text", "text": ln}]} for ln in lines if ln]
    if table:
        rows = []
        for i, row in enumerate(table):
            cell = "tableHeader" if i == 0 else "tableCell"
            rows.append({"type": "tableRow", "content": [
                {"type": cell, "content": [{"type": "paragraph", "content": [{"type": "text", "text": str(v or "–")}]}]} for v in row]})
        content.append({"type": "table", "content": rows})
    return {"type": "doc", "version": 1, "content": content}


# ---------- The runs ----------

class Engine:
    def __init__(self, get_store: Callable, make_client: Callable, people: Callable, clear_primary: Callable):
        """get_store(): the inventory Store (devices and connections). people(): everyone on the users lists,
        each with their devices. clear_primary(list, email, device_ids, by): after a run."""
        self.get_store, self.make_client, self.people, self.clear_primary = get_store, make_client, people, clear_primary
        self._ready: set[str] = set()
        self._tick_lock = threading.Lock()
        self._wake = threading.Event()

    # ----- storage -----

    def db(self):
        st = self.get_store()
        db = st._db()
        if st.path not in self._ready:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS retire_runs (
                    id TEXT PRIMARY KEY, ref TEXT NOT NULL, email TEXT NOT NULL, name TEXT DEFAULT '', list TEXT DEFAULT '',
                    jira_key TEXT DEFAULT '', dry INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'running',
                    okta_user_id TEXT DEFAULT '', okta_status TEXT DEFAULT '', okta_checked_at TEXT DEFAULT '',
                    group_id TEXT DEFAULT '', group_name TEXT DEFAULT '', posted TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL, created_by TEXT DEFAULT '', finished_at TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS retire_devices (
                    run_id TEXT NOT NULL, device_id TEXT NOT NULL, position INTEGER NOT NULL, name TEXT DEFAULT '', serial TEXT DEFAULT '',
                    platform TEXT DEFAULT '', kind TEXT DEFAULT '', model TEXT DEFAULT '', os TEXT DEFAULT '', primary_device INTEGER DEFAULT 0,
                    PRIMARY KEY (run_id, device_id));
                CREATE TABLE IF NOT EXISTS retire_steps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, device_id TEXT NOT NULL DEFAULT '', step TEXT NOT NULL,
                    position INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', detail TEXT DEFAULT '', data TEXT NOT NULL DEFAULT '{}',
                    started_at TEXT DEFAULT '', updated_at TEXT DEFAULT '', finished_at TEXT DEFAULT '', by TEXT DEFAULT '');
                CREATE INDEX IF NOT EXISTS retire_steps_run ON retire_steps(run_id);
                CREATE TABLE IF NOT EXISTS retire_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL, level TEXT DEFAULT 'info');
                CREATE INDEX IF NOT EXISTS retire_events_run ON retire_events(run_id);
            """)
            self._ready.add(st.path)
        return db

    def lock(self):
        return self.get_store()._lock

    def event(self, db, run_id: str, text: str, level: str = "info") -> None:
        db.execute("INSERT INTO retire_events (run_id, at, text, level) VALUES (?, ?, ?, ?)", (run_id, now(), text[:1000], level))

    def run(self, run_id: str) -> dict | None:
        with self.db() as db:
            r = db.execute("SELECT * FROM retire_runs WHERE id = ?", (run_id,)).fetchone()
            if not r:
                return None
            run = dict(r)
            run["devices"] = [dict(x) for x in db.execute("SELECT * FROM retire_devices WHERE run_id = ? ORDER BY position", (run_id,))]
            run["steps"] = [{**dict(x), "data": json.loads(x["data"] or "{}")}
                            for x in db.execute("SELECT * FROM retire_steps WHERE run_id = ? ORDER BY position, id", (run_id,))]
            run["events"] = [dict(x) for x in db.execute("SELECT at, text, level FROM retire_events WHERE run_id = ? ORDER BY id DESC", (run_id,))]
        run["posted"] = json.loads(run["posted"] or "[]")
        return run

    def runs(self, limit: int = 200) -> list[dict]:
        with self.db() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM retire_runs ORDER BY created_at DESC, ref DESC LIMIT ?", (limit,))]
            for r in rows:
                r["deviceCount"] = db.execute("SELECT COUNT(*) FROM retire_devices WHERE run_id = ?", (r["id"],)).fetchone()[0]
        return rows

    def create(self, person: dict, devices: list[dict], jira_key: str, dry: bool, by: str) -> str:
        okta = self.get_store().connection("okta") or {}
        s = okta.get("settings") or {}
        rid = secrets.token_hex(8)
        t = now()
        with self.lock(), self.db() as db:
            n = db.execute("SELECT COUNT(*) FROM retire_runs").fetchone()[0] + 1
            db.execute("INSERT INTO retire_runs (id, ref, email, name, list, jira_key, dry, status, group_id, group_name, created_at, created_by) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?)",
                       (rid, f"RT-{n:04d}", person["email"], person.get("name", ""), person.get("list", ""), jira_key, int(dry),
                        s.get("group_id", ""), s.get("group_name", ""), t, by))
            pos = 0

            def step(device_id, name, status="pending", detail=""):
                nonlocal pos
                pos += 1
                db.execute("INSERT INTO retire_steps (run_id, device_id, step, position, status, detail, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (rid, device_id, name, pos, status, detail, t))

            step("", "okta_account")
            for i, d in enumerate(devices):
                db.execute("INSERT INTO retire_devices (run_id, device_id, position, name, serial, platform, kind, model, os, primary_device) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                           (rid, d["id"], i, d.get("name", ""), d.get("serial", ""), d.get("platform", ""), d.get("kind", ""),
                            d.get("model", ""), d.get("os", ""), int(bool(d.get("primary")))))
                mobile = d.get("kind") == "mobile"
                for name in DEVICE_STEPS:
                    if mobile and name in ("crowdstrike", "pmp", "orion"):
                        step(d["id"], name, "na", "Phones and tablets are skipped")
                    else:
                        step(d["id"], name)
            step("", "okta_group")
            self.event(db, rid, f"{'Dry run' if dry else 'Run'} started by {by} for {person.get('name') or person['email']}: "
                               f"{len(devices)} device{'' if len(devices) == 1 else 's'}.")
        self.wake()
        return rid

    def set_step(self, db, sid: int, status: str, detail: str = "", data: dict | None = None, by: str = "") -> None:
        t = now()
        sets, args = ["status = ?", "detail = ?", "updated_at = ?"], [status, detail[:500], t]
        if status == "running":
            sets.append("started_at = CASE WHEN started_at = '' THEN ? ELSE started_at END")
            args.append(t)
        if status in DONE or status in ("failed", "stopped"):
            sets.append("finished_at = ?")
            args.append(t)
        if data is not None:
            sets.append("data = ?")
            args.append(json.dumps(data))
        if by:
            sets.append("by = ?")
            args.append(by)
        db.execute(f"UPDATE retire_steps SET {', '.join(sets)} WHERE id = ?", (*args, sid))

    # ----- what people do on a run -----

    def act(self, run_id: str, sid: int, action: str, by: str, reason: str = "") -> None:
        run = self.run(run_id)
        if not run:
            raise HTTPException(404, "No such run.")
        st = next((s for s in run["steps"] if s["id"] == sid), None)
        if not st:
            raise HTTPException(404, "No such step.")
        dev = next((d for d in run["devices"] if d["device_id"] == st["device_id"]), {})
        what = f"{STEP_NAMES[st['step']]}{' for ' + dev['name'] if dev.get('name') else ''}"
        with self.lock(), self.db() as db:
            if action == "retry":
                if st["status"] not in ("failed", "stopped"):
                    raise HTTPException(409, "Only a step that failed or stopped can be tried again.")
                self.set_step(db, sid, "pending", "", data={} if st["step"] != "wipe" else st["data"])
                self.event(db, run_id, f"{by} tried {what} again.")
            elif action == "skip":
                if st["status"] not in ("failed", "waiting_device", "waiting_user", "pending"):
                    raise HTTPException(409, "That step can't be skipped now.")
                if st["step"] == "okta_account":
                    raise HTTPException(409, "The Okta check can't be skipped.")
                label = "Not wiped: deleted without wiping" if st["step"] == "wipe" else "Skipped"
                self.set_step(db, sid, "skipped", f"{label}{': ' + reason if reason else ''}", by=by)
                self.event(db, run_id, f"{by} skipped {what}{': ' + reason if reason else ''}.", "warn")
            elif action == "done":
                if st["status"] != "waiting_user":
                    raise HTTPException(409, "That step isn't waiting for you.")
                self.set_step(db, sid, "done", f"Removed, confirmed by {by}", by=by)
                self.event(db, run_id, f"{by} confirmed {what}.")
            else:
                raise HTTPException(400, "Unknown action.")
            db.execute("UPDATE retire_runs SET status = 'running' WHERE id = ? AND status != 'done'", (run_id,))
        self.wake()

    # ----- the worker -----

    def wake(self) -> None:
        self._wake.set()

    def loop(self) -> None:
        while True:
            try:
                self.tick()
            except Exception:
                log.exception("retire tick")
            self._wake.wait(TICK)
            self._wake.clear()

    def start(self) -> None:
        if WORKER_ON:
            threading.Thread(target=self.loop, daemon=True, name="retire").start()

    def tick(self) -> None:
        """One pass over every run that isn't finished."""
        with self._tick_lock:
            with self.db() as db:
                ids = [r[0] for r in db.execute("SELECT id FROM retire_runs WHERE status NOT IN ('done', 'stopped')")]
            for rid in ids:
                try:
                    self.advance(rid)
                except Exception:
                    log.exception(f"retire run {rid}")

    def advance(self, run_id: str) -> None:
        run = self.run(run_id)
        cache: dict = {}
        steps = run["steps"]
        first = steps[0]
        if first["status"] == "pending":
            self.do_okta_account(run, first, cache)
            run = self.run(run_id)
            steps = run["steps"]
            first = steps[0]
        if first["status"] != "done":
            self.settle(run)
            return
        for d in run["devices"]:
            # This device's steps in order, as far as they go: each waits for the one before it.
            for _ in range(len(DEVICE_STEPS) + 1):
                s = next((x for x in run["steps"] if x["device_id"] == d["device_id"] and x["status"] not in DONE), None)
                if not s:
                    break
                if s["status"] == "pending":
                    self.do(run, d, s, cache)
                elif s["status"] == "waiting_device" and _ago(s["data"].get("polled_at") or s["data"].get("sent_at") or "") >= POLL:
                    self.poll_wipe(run, d, s, cache)
                elif s["status"] == "running" and _ago(s["updated_at"]) > STUCK:
                    with self.lock(), self.db() as db:   # the service restarted part way through it
                        self.set_step(db, s["id"], "failed", "Interrupted part way through. Retry it.")
                else:
                    break
                run = self.run(run_id)
                if run["status"] == "stopped":
                    return
                if next(x for x in run["steps"] if x["id"] == s["id"])["status"] not in DONE:
                    break
        steps = run["steps"]
        group = steps[-1]
        if group["status"] == "pending":
            mdm = [s for s in steps if s["step"] in ("wipe", "mdm_delete")]
            if all(s["status"] in DONE for s in mdm):
                self.do(run, {}, group, cache)
        self.settle(self.run(run_id))

    # ----- one step -----

    def conn(self, kind: str) -> tuple[dict | None, str]:
        st = self.get_store()
        c = st.connection(kind)
        return c, (st.secret(kind) if c else "")

    def okta_ok(self, run: dict, cache: dict) -> bool:
        """Is the account still off? Asked again if the last answer is older than RECHECK. False stops the run."""
        if _ago(run["okta_checked_at"]) < RECHECK and run["okta_status"] in P.DISABLED:
            return True
        if "okta_user" not in cache:
            c, token = self.conn("okta")
            if not c:
                return self.stop(run, "Okta isn't connected (Settings → Connections), so the account can't be checked.")
            with self.make_client() as client:
                cache["okta_user"] = P.okta_user(client, c["settings"], token, run["email"])
        u = cache["okta_user"]
        status = (u or {}).get("status", "")
        with self.lock(), self.db() as db:
            db.execute("UPDATE retire_runs SET okta_status = ?, okta_checked_at = ?, okta_user_id = ? WHERE id = ?",
                       (status, now(), (u or {}).get("id", run["okta_user_id"]), run["id"]))
        run["okta_status"], run["okta_checked_at"] = status, now()
        if status in P.DISABLED:
            return True
        return self.stop(run, f"The Okta account is {status or 'not found'} again, so the run stopped before changing anything else.")

    def stop(self, run: dict, why: str) -> bool:
        first = run["steps"][0]
        with self.lock(), self.db() as db:
            self.set_step(db, first["id"], "stopped", why)
            db.execute("UPDATE retire_runs SET status = 'stopped' WHERE id = ?", (run["id"],))
            self.event(db, run["id"], why, "error")
        run["status"] = "stopped"
        self.jira(run, f"stopped:{first['id']}:{now()}", adf("Device retirement stopped", [why, "Nothing else was changed."]))
        return False

    def do_okta_account(self, run: dict, st: dict, cache: dict) -> None:
        c, token = self.conn("okta")
        if not c:
            self.stop(run, "Okta isn't connected (Settings → Connections), so the account can't be checked.")
            return
        try:
            with self.make_client() as client:
                u = P.okta_user(client, c["settings"], token, run["email"])
        except (SyncError, ValueError) as e:
            with self.lock(), self.db() as db:
                self.set_step(db, st["id"], "failed", str(e))
                self.event(db, run["id"], f"Okta: {e}", "error")
            return
        cache["okta_user"] = u
        if not u:
            why = f"{run['email']} isn't in Okta, so the run stopped. Nothing was wiped or deleted."
        elif u["status"] not in P.DISABLED:
            why = (f"The Okta account is still {u['status']}"
                   + (f" (last sign-in {u['lastLogin'][:16].replace('T', ' ')})" if u.get("lastLogin") else "")
                   + ". It must be suspended or deprovisioned first. Nothing was wiped or deleted.")
        else:
            why = ""
        with self.lock(), self.db() as db:
            db.execute("UPDATE retire_runs SET okta_user_id = ?, okta_status = ?, okta_checked_at = ? WHERE id = ?",
                       ((u or {}).get("id", ""), (u or {}).get("status", ""), now(), run["id"]))
            if why:
                self.set_step(db, st["id"], "stopped", why, data={"okta": u})
                db.execute("UPDATE retire_runs SET status = 'stopped' WHERE id = ?", (run["id"],))
                self.event(db, run["id"], why, "error")
            else:
                self.set_step(db, st["id"], "done", f"Okta account {u['status'].lower()}", data={"okta": u})
                self.event(db, run["id"], f"Okta: the account is {u['status']}.")
        run["okta_status"], run["okta_checked_at"] = (u or {}).get("status", ""), now()
        if why:
            self.jira(run, f"stopped:{st['id']}:{now()}", adf(f"Device retirement stopped ({run['ref']})", [why]))
        else:
            self.jira(run, "start", self.start_comment(run, u))

    def do(self, run: dict, dev: dict, st: dict, cache: dict) -> None:
        name = st["step"]
        if name in CHANGES and not run["dry"] and not self.okta_ok(run, cache):
            return
        with self.lock(), self.db() as db:
            self.set_step(db, st["id"], "running", "")
        try:
            status, detail, data = getattr(self, f"step_{name}")(run, dev, st, cache)
        except (SyncError, ValueError) as e:
            status, detail, data = "failed", str(e), None
        except httpx.HTTPError as e:
            status, detail, data = "failed", f"Couldn't reach it ({type(e).__name__}).", None
        except Exception as e:   # an answer we didn't expect: the step fails, for Retry or Skip, rather than hang
            log.exception(f"retire step {name}")
            status, detail, data = "failed", f"Something unexpected went wrong ({type(e).__name__}).", None
        with self.lock(), self.db() as db:
            self.set_step(db, st["id"], status, detail, data=data)
            who = f"{STEP_NAMES[name]}{' · ' + dev['name'] if dev.get('name') else ''}"
            self.event(db, run["id"], f"{who}: {detail}", "error" if status == "failed" else "info")
        if status == "failed":
            self.jira(run, f"failed:{st['id']}:{now()}", adf(f"{who} failed ({run['ref']})",
                      [detail, "The rest of this device's steps wait until someone retries or skips it in Device retirement."]))
        if status == "waiting_user":
            self.jira(run, f"orion:{dev.get('device_id')}", adf(f"{dev.get('name')}: waiting for Orion ({run['ref']})",
                      ["Remove the device in Orion, then mark it done in Device retirement."]))

    def _not_connected(self, kind: str) -> tuple:
        return "skipped", f"{P.KINDS[kind]} isn't connected (Settings → Connections), so this was skipped.", None

    def step_okta_device(self, run, dev, st, cache):
        c, token = self.conn("okta")
        if not c:
            return self._not_connected("okta")
        with self.make_client() as client:
            if "okta_devices" not in cache:
                cache["okta_devices"] = P.okta_user_devices(client, c["settings"], token, run["okta_user_id"]) if run["okta_user_id"] else []
            hits = P.okta_match(cache["okta_devices"], {"serial": dev["serial"], "name": dev["name"]})
            if not hits:
                return "done", "Not in Okta", None
            if run["dry"]:
                return "done", f"Would deactivate and delete {len(hits)} Okta device{'' if len(hits) == 1 else 's'}", None
            results = [P.okta_delete_device(client, c["settings"], token, h) for h in hits]
        n = results.count("done")
        return "done", (f"Deleted {n} Okta device{'' if n == 1 else 's'}" if n else "Already gone from Okta"), {"okta": [h["id"] for h in hits]}

    def _mdm(self, dev) -> tuple[str, str, dict | None, str]:
        plat = platform_of(dev["device_id"])
        kind = "intune_retire" if plat == "Intune" else "jamf_retire"
        c, secret = self.conn(kind)
        return plat, kind, c, secret

    def step_wipe(self, run, dev, st, cache):
        plat, kind, c, secret = self._mdm(dev)
        if not c:
            raise SyncError(f"{P.KINDS[kind]} isn't connected (Settings → Connections), so the device can't be wiped. "
                            "Connect it and retry, or skip to delete it without wiping.")
        native = dev["device_id"].split(":", 1)[1]
        if run["dry"]:
            return "done", f"Would send a wipe through {plat}", None
        with self.make_client() as client:
            if plat == "Intune":
                sent = P.intune_wipe(client, c["settings"], secret, native)
                data = {"sent_at": now()}
            else:
                base = P.jamf_erase_history(client, c["settings"], secret, native)
                if base.get("gone"):
                    return "done", "Not in Jamf any more", None
                pin = f"{secrets.randbelow(10 ** 6):06d}"
                sent = P.jamf_erase(client, c["settings"], secret, native, pin)
                data = {"sent_at": now(), "base": base, "pin": pin if native.startswith("c") else ""}
        if sent == "gone":
            return "done", f"Not in {plat} any more", None
        return "waiting_device", f"Wipe sent through {plat}. Waiting for the device to confirm it.", data

    def poll_wipe(self, run, dev, st, cache):
        plat, kind, c, secret = self._mdm(dev)
        data = dict(st["data"])
        data["polled_at"] = now()
        status, detail = "waiting_device", st["detail"]
        try:
            if not c:
                raise SyncError(f"{P.KINDS[kind]} isn't connected any more.")
            native = dev["device_id"].split(":", 1)[1]
            with self.make_client() as client:
                if plat == "Intune":
                    state = P.intune_wipe_state(client, c["settings"], secret, native)
                else:
                    h = P.jamf_erase_history(client, c["settings"], secret, native)
                    base = data.get("base") or {}
                    state = ("gone" if h.get("gone") else "done" if h.get("completed", 0) > base.get("completed", 0)
                             else "failed" if h.get("failed", 0) > base.get("failed", 0) else "pending")
            if state == "done":
                status, detail = "done", "Wipe confirmed"
            elif state == "gone":
                status, detail = "done", f"Wiped (gone from {plat})"
            elif state == "failed":
                status, detail = "failed", f"{plat} says the wipe failed. Retry to send it again, or skip to delete without wiping."
            data.pop("error", None)
        except (SyncError, ValueError, httpx.HTTPError) as e:
            data["error"] = str(e)[:300]   # keep waiting; the page shows it
        late = status == "waiting_device" and _ago(data.get("sent_at", "")) >= LATE_HOURS * 3600 and not data.get("late")
        if late:
            data["late"] = True
        with self.lock(), self.db() as db:
            self.set_step(db, st["id"], status, detail, data=data)
            if status != "waiting_device":
                self.event(db, run["id"], f"Wipe · {dev['name']}: {detail}", "error" if status == "failed" else "info")
            if late:
                self.event(db, run["id"], f"Wipe · {dev['name']}: not confirmed after {LATE_HOURS} hours. Still waiting.", "warn")
        if late:
            self.jira(run, f"late:{dev['device_id']}", adf(f"{dev['name']} hasn't confirmed its wipe ({run['ref']})",
                      [f"The wipe was sent {data['sent_at'][:16].replace('T', ' ')} UTC. The device hasn't checked in since, so "
                       "it isn't deleted yet. It carries on as soon as the device confirms, or someone chooses Delete without "
                       "wiping in Device retirement."]))
        if status == "failed":
            self.jira(run, f"failed:{st['id']}:{now()}", adf(f"Wipe · {dev['name']} failed ({run['ref']})", [detail]))

    def step_mdm_delete(self, run, dev, st, cache):
        plat, kind, c, secret = self._mdm(dev)
        if not c:
            raise SyncError(f"{P.KINDS[kind]} isn't connected (Settings → Connections).")
        if run["dry"]:
            return "done", f"Would delete it from {plat}", None
        native = dev["device_id"].split(":", 1)[1]
        with self.make_client() as client:
            r = (P.intune_delete if plat == "Intune" else P.jamf_delete)(client, c["settings"], secret, native)
        return "done", (f"Deleted in {plat}" if r == "done" else f"Already gone from {plat}"), None

    def step_crowdstrike(self, run, dev, st, cache):
        c, secret = self.conn("crowdstrike")
        if not c:
            return self._not_connected("crowdstrike")
        with self.make_client() as client:
            tok = cache.get("cs_token") or P.cs_token(client, c["settings"], secret)
            cache["cs_token"] = tok
            ids = P.cs_find(client, c["settings"], tok, {"serial": dev["serial"], "name": dev["name"]})
            if not ids:
                return "done", "Not in CrowdStrike", None
            if run["dry"]:
                return "done", f"Would hide {len(ids)} host{'' if len(ids) == 1 else 's'}", None
            P.cs_hide(client, c["settings"], tok, ids)
        return "done", f"Hidden ({', '.join(i[:8] + '…' for i in ids)})", {"hosts": ids}

    def step_pmp(self, run, dev, st, cache):
        c, secret = self.conn("pmp")
        if not c:
            return self._not_connected("pmp")
        try:
            secrets_ = json.loads(secret or "{}")
        except ValueError:
            secrets_ = {}
        with self.make_client() as client:
            if "pmp" not in cache:
                tok = P.pmp_token(client, c["settings"], secrets_)
                cache["pmp"] = (tok, P.pmp_computers(client, c["settings"], tok))
            tok, computers = cache["pmp"]
            ids = P.pmp_find(computers, {"name": dev["name"]})
            if not ids:
                return "done", "Not in Patch Manager Plus", None
            if run["dry"]:
                return "done", "Would remove it from Patch Manager Plus", None
            P.pmp_remove(client, c["settings"], tok, ids)
        return "done", f"Removed (resource {', '.join(ids)})", {"resources": ids}

    def step_orion(self, run, dev, st, cache):
        if run["dry"]:
            return "done", "Would wait for someone to remove it in Orion", None
        return "waiting_user", "Remove it in Orion, then mark it done here", None

    def step_okta_group(self, run, dev, st, cache):
        if not run["group_id"]:
            return "skipped", "No Okta group is set (Settings → Connections → Okta)", None
        c, token = self.conn("okta")
        if not c:
            return self._not_connected("okta")
        if run["dry"]:
            return "done", f"Would remove them from {run['group_name'] or 'the group'}", None
        with self.make_client() as client:
            r = P.okta_remove_from_group(client, c["settings"], token, run["group_id"], run["okta_user_id"])
        return "done", (f"Removed from {run['group_name'] or 'the group'}" if r == "done"
                        else f"Not in {run['group_name'] or 'the group'}"), None

    # ----- the run as a whole -----

    def settle(self, run: dict) -> None:
        """Works out the run's status, and posts to Jira as devices and the run finish."""
        steps = run["steps"]
        statuses = [s["status"] for s in steps]
        if run["status"] == "stopped" or statuses[0] == "stopped":
            status = "stopped"
        elif all(s in DONE for s in statuses):
            status = "done"
        elif "failed" in statuses:
            status = "attention"
        elif "pending" in statuses or "running" in statuses:
            status = "running"
        else:
            status = "waiting"
        for d in run["devices"]:
            mine = [s for s in steps if s["device_id"] == d["device_id"]]
            if all(s["status"] in DONE for s in mine):
                parts = [f"{STEP_NAMES[s['step']]}: {s['detail'] or s['status']}" for s in mine if s["status"] != "na"]
                self.jira(run, f"device:{d['device_id']}", adf(f"{d['name'] or d['serial']} retired ({run['ref']})", ["; ".join(parts) + "."]))
        if status != run["status"]:
            with self.lock(), self.db() as db:
                db.execute("UPDATE retire_runs SET status = ?, finished_at = ? WHERE id = ?",
                           (status, now() if status == "done" else "", run["id"]))
                if status == "done":
                    self.event(db, run["id"], "Retirement complete." if not run["dry"] else "Dry run complete: nothing was changed.")
            if status == "done":
                if not run["dry"]:
                    self.clear_primary(run["list"], run["email"], [d["device_id"] for d in run["devices"]], run["created_by"])
                fresh = self.run(run["id"])
                self.jira(fresh, "final", self.final_comment(fresh), attach=(f"{run['ref']}-full-log.csv", self.log_csv(fresh)))

    def jira(self, run: dict, key: str, doc: dict, attach: tuple | None = None) -> None:
        """Posts once for each key; a Jira problem is noted and the run carries on."""
        if not run.get("jira_key") or key in (run.get("posted") or []):
            return
        try:
            with self.make_client() as client:
                jira_comment(client, run["jira_key"], doc)
                if attach:
                    jira_attach(client, run["jira_key"], *attach)
            note = ""
        except JiraError as e:
            note = f"Couldn't post to {run['jira_key']}: {e}"
        with self.lock(), self.db() as db:
            r = db.execute("SELECT posted FROM retire_runs WHERE id = ?", (run["id"],)).fetchone()
            posted = json.loads(r[0] or "[]") + [key]
            db.execute("UPDATE retire_runs SET posted = ? WHERE id = ?", (json.dumps(posted[-200:]), run["id"]))
            self.event(db, run["id"], note or f"Jira: posted to {run['jira_key']}.", "warn" if note else "info")
        run.setdefault("posted", []).append(key)

    def start_comment(self, run: dict, u: dict) -> dict:
        rows = [["Device", "Serial", "Managed in", "Kind"]] + [[d["name"], d["serial"], d["platform"], d["kind"]] for d in run["devices"]]
        return adf(f"Device retirement {'dry run ' if run['dry'] else ''}started ({run['ref']})",
                   [f"Started by {run['created_by']} for {run['name'] or run['email']}.",
                    f"Okta account: {u.get('status')}." if u else "",
                    "Dry run: every lookup is done, and nothing is changed." if run["dry"] else ""], rows)

    def final_comment(self, run: dict) -> dict:
        names = ["okta_device", "wipe", "mdm_delete", "crowdstrike", "pmp", "orion"]
        rows = [["Device"] + [STEP_NAMES[n] for n in names]]
        for d in run["devices"]:
            by = {s["step"]: s for s in run["steps"] if s["device_id"] == d["device_id"]}
            rows.append([d["name"] or d["serial"]] + [("n/a" if by[n]["status"] == "na" else by[n]["detail"] or by[n]["status"]) for n in names])
        group = run["steps"][-1]
        done = sum(s["status"] in ("done", "skipped") for s in run["steps"])
        total = sum(s["status"] != "na" for s in run["steps"])
        return adf(f"Device retirement {'dry run ' if run['dry'] else ''}complete ({run['ref']}): "
                   f"{len(run['devices'])} device{'' if len(run['devices']) == 1 else 's'}, {done} of {total} steps",
                   [f"Okta group: {group['detail']}.", "Primary device cleared on Users." if not run["dry"] else "Nothing was changed.",
                    "The full log is attached."], rows)

    def log_csv(self, run: dict) -> bytes:
        buf = io.StringIO()
        w = csv.writer(buf)
        names = {d["device_id"]: d["name"] for d in run["devices"]}
        w.writerow(["Run", "Person", "Device", "Serial", "Step", "Status", "Detail", "Started", "Finished", "By"])
        serials = {d["device_id"]: d["serial"] for d in run["devices"]}
        for s in run["steps"]:
            w.writerow([run["ref"], run["email"], names.get(s["device_id"], ""), serials.get(s["device_id"], ""), STEP_NAMES[s["step"]],
                        s["status"], s["detail"], s["started_at"], s["finished_at"], s["by"]])
        w.writerow([])
        w.writerow(["Time", "Activity"])
        for e in reversed(run["events"]):
            w.writerow([e["at"], e["text"]])
        return ("﻿" + buf.getvalue()).encode()


# ---------- The page and its API ----------

class RunIn(BaseModel):
    email: str = Field(max_length=254)
    userList: str = Field("", max_length=20)   # which list they're on (users / users-ct), if they're on both
    deviceIds: list[str] = Field(min_length=1, max_length=50)
    jiraKey: str = Field("", max_length=32)
    dryRun: bool = False
    confirm: str = Field("", max_length=300)


class StepAct(BaseModel):
    reason: str = Field("", max_length=300)


class ConnIn(BaseModel):
    url: str = Field("", max_length=300)
    tenantId: str = Field("", max_length=200)
    clientId: str = Field("", max_length=300)
    cloud: str = Field("", max_length=20)
    dc: str = Field("", max_length=10)
    groupId: str = Field("", max_length=64)
    groupName: str = Field("", max_length=200)
    secret: str | None = Field(None, max_length=4000)          # the token / client secret; None or "" keeps it
    refreshToken: str | None = Field(None, max_length=4000)    # Patch Manager Plus only


CHECKS = {"okta": lambda cl, s, sec: P.okta_check(cl, s, sec), "crowdstrike": P.cs_check,
          "pmp": lambda cl, s, sec: P.pmp_check(cl, s, json.loads(sec or "{}")),
          "jamf_retire": P.jamf_check, "intune_retire": P.intune_check}


def make_app(engine: Engine, static_dir, static_app, http_error, value_error, page) -> FastAPI:
    app = FastAPI(title="Nscale Device retirement", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", static_app, name="static")
    app.add_exception_handler(HTTPException, http_error)
    app.add_exception_handler(ValueError, value_error)

    @app.get("/")
    def retire_page(request: Request):
        if not auth.current_user(request, RETIRE):
            return page(access.sign_in_message(), 403)
        return FileResponse(static_dir / "retire.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/me")
    def me(user: User = Depends(auth.retire_viewer)):
        st = engine.get_store()
        okta = (st.connection("okta") or {}).get("settings") or {}
        return {"email": user.email, "name": user.name, "level": user.level, "canEdit": user.can_edit, "admin": user.level == "admin",
                "connections": {k: bool(st.connection(k)) for k in P.KINDS}, "group": okta.get("group_name", "")}

    # ----- picking someone and their devices -----

    @app.get("/api/people")
    def people(q: str = "", user: User = Depends(auth.retire_viewer)):
        q = q.strip().lower()[:100]
        if len(q) < 2:
            return {"people": []}
        out = []
        for p in engine.people():
            hay = f"{p['email']} {p['name']} {p.get('title', '')} {p.get('department', '')}".lower()
            if all(w in hay for w in q.split()):
                out.append({k: p.get(k, "") for k in ("email", "name", "title", "department", "division", "manager", "managerName", "type",
                                                         "list", "listName")})
        return {"people": out[:20]}

    def person(email: str, list_key: str = "") -> dict:
        email = email.strip().lower()
        hits = [p for p in engine.people() if p["email"] == email and (not list_key or p["list"] == list_key)]
        if not hits:
            raise HTTPException(404, "They aren't on Users - FTE or Users - CT.")
        return hits[0]

    def devices_of(p: dict) -> list[dict]:
        pd = p.get("primaryDevice") or {}
        out = []
        if pd and not pd.get("missing"):
            out.append({**pd, "primary": True})
        out += [{**d, "primary": False} for d in p.get("otherDevices") or []]
        return [{k: d.get(k, "") for k in ("id", "name", "serial", "platform", "kind", "model", "os", "osVersion", "lastSeen", "primary")}
                for d in out]

    @app.get("/api/people/{email}")
    def one_person(email: str, userList: str = "", user: User = Depends(auth.retire_viewer)):
        p = person(email, userList)
        busy = [r["ref"] for r in engine.runs() if r["email"] == p["email"] and r["status"] not in ("done", "stopped")]
        return {"person": {k: p.get(k, "") for k in ("email", "name", "title", "department", "division", "managerName", "type", "list", "listName")},
                "devices": devices_of(p), "busy": busy}

    @app.get("/api/jira/{key}")
    def check_jira(key: str, user: User = Depends(auth.retire_viewer)):
        key = key.strip().upper()
        if not JIRA_KEY.match(key):
            raise HTTPException(422, "A Jira ticket key looks like ITSD-4821.")
        try:
            with engine.make_client() as client:
                return jira_issue(client, key)
        except JiraError as e:
            raise HTTPException(422, str(e))

    # ----- runs -----

    def view(run: dict) -> dict:
        steps = [{"id": s["id"], "deviceId": s["device_id"], "step": s["step"], "name": STEP_NAMES[s["step"]], "status": s["status"],
                  "detail": s["detail"], "startedAt": s["started_at"], "finishedAt": s["finished_at"], "updatedAt": s["updated_at"], "by": s["by"],
                  "sentAt": s["data"].get("sent_at", ""), "late": bool(s["data"].get("late")), "error": s["data"].get("error", ""),
                  "pin": s["data"].get("pin", "")} for s in run["steps"]]
        counted = [s for s in steps if s["status"] != "na"]
        return {"id": run["id"], "ref": run["ref"], "email": run["email"], "name": run["name"], "list": run["list"], "jiraKey": run["jira_key"],
                "dryRun": bool(run["dry"]), "status": run["status"], "createdAt": run["created_at"], "createdBy": run["created_by"],
                "finishedAt": run["finished_at"], "oktaStatus": run["okta_status"], "oktaCheckedAt": run["okta_checked_at"],
                "group": run["group_name"],
                "devices": [{"id": d["device_id"], "name": d["name"], "serial": d["serial"], "platform": d["platform"], "kind": d["kind"],
                             "model": d["model"], "os": d["os"], "primary": bool(d["primary_device"])} for d in run["devices"]],
                "steps": steps, "events": run["events"][:200],
                "progress": {"done": sum(s["status"] in ("done", "skipped") for s in counted), "total": len(counted)}}

    @app.get("/api/runs")
    def list_runs(user: User = Depends(auth.retire_viewer)):
        return {"runs": [{"id": r["id"], "ref": r["ref"], "email": r["email"], "name": r["name"], "jiraKey": r["jira_key"],
                          "dryRun": bool(r["dry"]), "status": r["status"], "createdAt": r["created_at"], "createdBy": r["created_by"],
                          "finishedAt": r["finished_at"], "devices": r["deviceCount"]} for r in engine.runs()]}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str, user: User = Depends(auth.retire_viewer)):
        run = engine.run(run_id)
        if not run:
            raise HTTPException(404, "No such run.")
        return view(run)

    @app.get("/api/runs/{run_id}/log.csv")
    def run_csv(run_id: str, user: User = Depends(auth.retire_viewer)):
        run = engine.run(run_id)
        if not run:
            raise HTTPException(404, "No such run.")
        return Response(engine.log_csv(run), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{run["ref"]}-full-log.csv"', "Cache-Control": "no-store"})

    @app.post("/api/runs")
    def start_run(body: RunIn, user: User = Depends(auth.retire_editor)):
        p = person(body.email, body.userList)
        mine = {d["id"]: d for d in devices_of(p)}
        ids = list(dict.fromkeys(body.deviceIds))
        if any(i not in mine for i in ids):
            raise HTTPException(422, "Pick from their devices.")
        st = engine.get_store()
        if not st.connection("okta"):
            raise HTTPException(422, "Connect Okta first (Settings → Connections): the account is checked before anything is changed.")
        for plat, kind in (("Intune", "intune_retire"), ("Jamf", "jamf_retire")):
            if any(mine[i]["platform"] == plat for i in ids) and not st.connection(kind) and not body.dryRun:
                raise HTTPException(422, f"Connect {P.KINDS[kind]} first (Settings → Connections): it wipes and deletes {plat} devices.")
        key = body.jiraKey.strip().upper()
        if key and not JIRA_KEY.match(key):
            raise HTTPException(422, "A Jira ticket key looks like ITSD-4821.")
        if not body.dryRun:
            said = re.sub(r"\s+", " ", body.confirm).strip().lower()
            if said not in {(p["name"] or "").strip().lower(), p["email"]} or not said:
                raise HTTPException(422, f"Type {p['name'] or p['email']} to confirm: their devices are wiped and deleted.")
        if any(r["email"] == p["email"] and r["status"] not in ("done", "stopped") and not r["dry"] for r in engine.runs()) and not body.dryRun:
            raise HTTPException(409, "There's already a run going for them. Finish or look at that one first.")
        rid = engine.create(p, [mine[i] for i in ids], key, body.dryRun, user.email)
        log.info(json.dumps({"severity": "NOTICE", "message": "device retirement started", "run": rid, "person": p["email"],
                             "devices": ids, "dryRun": body.dryRun, "by": user.email}))
        return view(engine.run(rid))

    @app.post("/api/runs/{run_id}/steps/{sid}/{action}")
    def step_action(run_id: str, sid: int, action: str, body: StepAct | None = None, user: User = Depends(auth.retire_editor)):
        if action not in ("retry", "skip", "done"):
            raise HTTPException(404, "Unknown action.")
        engine.act(run_id, sid, action, user.email, (body.reason if body else "").strip())
        log.info(json.dumps({"severity": "NOTICE", "message": f"device retirement step {action}", "run": run_id, "step": sid, "by": user.email}))
        return view(engine.run(run_id))

    @app.post("/api/runs/{run_id}/recheck")
    def recheck(run_id: str, user: User = Depends(auth.retire_editor)):
        """Check Okta again: a stopped run carries on if the account is off now."""
        run = engine.run(run_id)
        if not run:
            raise HTTPException(404, "No such run.")
        first = run["steps"][0]
        if run["status"] != "stopped":
            raise HTTPException(409, "This run hasn't stopped.")
        with engine.lock(), engine.db() as db:
            engine.set_step(db, first["id"], "pending", "")
            db.execute("UPDATE retire_runs SET status = 'running', okta_checked_at = '' WHERE id = ?", (run_id,))
            engine.event(db, run_id, f"{user.email} checked Okta again.")
        engine.advance(run_id)
        return view(engine.run(run_id))

    # ----- connections (Settings → Connections, Device retirement admins) -----

    def conns_view() -> list[dict]:
        st = engine.get_store()
        out = []
        for kind, name in P.KINDS.items():
            c = st.connection(kind)
            s = (c or {}).get("settings") or {}
            out.append({"kind": kind, "name": name, "connected": bool(c), "hasSecret": bool(c and c["has_secret"]),
                        "url": s.get("url", ""), "tenantId": s.get("tenant_id", ""), "clientId": s.get("client_id", ""),
                        "cloud": s.get("cloud", ""), "dc": s.get("dc", ""), "groupId": s.get("group_id", ""), "groupName": s.get("group_name", ""),
                        "lastCheck": c and c["last_sync"], "lastOk": c and c["last_ok"], "lastError": (c and c["last_error"]) or "",
                        "lastNote": (c and c["last_note"]) or "", "updatedAt": c and c["updated_at"], "updatedBy": (c or {}).get("updated_by", "")})
        return out

    def _kind(kind: str) -> str:
        if kind not in P.KINDS:
            raise HTTPException(404, "No such connection.")
        return kind

    def check(kind: str) -> dict:
        st = engine.get_store()
        c = st.connection(kind)
        if not c:
            raise HTTPException(400, "Save the connection first.")
        secret = st.secret(kind)
        try:
            if c["has_secret"] and not secret:
                raise SyncError("The saved secret can't be read any more (AUTH_SECRET changed). Enter it again.")
            with engine.make_client() as client:
                note = CHECKS[kind](client, c["settings"], secret)
            st.sync_result(kind, None, note=note)
            return {"ok": True, "note": note}
        except (SyncError, ValueError, httpx.HTTPError) as e:
            st.sync_result(kind, None, error=str(e))
            return {"ok": False, "error": str(e)}

    @app.get("/api/connections")
    def get_conns(user: User = Depends(auth.retire_admin)):
        return {"items": conns_view()}

    @app.put("/api/connections/{kind}")
    def put_conn(kind: str, body: ConnIn, user: User = Depends(auth.retire_admin)):
        _kind(kind)
        st = engine.get_store()
        settings = P.settings_for(kind, body.model_dump())
        if kind != "okta" and not settings.get("client_id"):
            raise ValueError("Enter the client ID.")
        old = st.connection(kind)
        new_secret = (body.secret or "").strip() or None
        if kind == "pmp":
            prev = json.loads(st.secret(kind) or "{}") if old else {}
            refresh = (body.refreshToken or "").strip()
            if new_secret or refresh:
                new_secret = json.dumps({"client_secret": new_secret or prev.get("client_secret", ""),
                                         "refresh_token": refresh or prev.get("refresh_token", "")})
            if not (json.loads(new_secret) if new_secret else prev).get("refresh_token"):
                raise ValueError("Enter the refresh token.")
        if new_secret is None and not (old and old["has_secret"]):
            raise ValueError("Enter the API token." if kind == "okta" else "Enter the client secret.")
        if kind == "okta" and old and not body.groupId:
            settings["group_id"], settings["group_name"] = "", ""
        st.save_connection(kind, settings, new_secret, True, user.email)
        log.info(json.dumps({"severity": "NOTICE", "message": f"{P.KINDS[kind]} connection saved", "by": user.email,
                             "secretChanged": new_secret is not None}))
        result = check(kind) if (new_secret is not None or not old) else {}
        return {**result, "items": conns_view()}

    @app.post("/api/connections/{kind}/test")
    def test_conn(kind: str, user: User = Depends(auth.retire_admin)):
        _kind(kind)
        return {**check(kind), "items": conns_view()}

    @app.delete("/api/connections/{kind}")
    def delete_conn(kind: str, user: User = Depends(auth.retire_admin)):
        _kind(kind)
        if not engine.get_store().delete_connection(kind):
            raise HTTPException(404, "Not connected.")
        log.info(json.dumps({"severity": "NOTICE", "message": f"{P.KINDS[kind]} disconnected", "by": user.email}))
        return {"items": conns_view()}

    @app.get("/api/okta/groups")
    def okta_groups(q: str = "", user: User = Depends(auth.retire_admin)):
        st = engine.get_store()
        c = st.connection("okta")
        if not c:
            raise HTTPException(400, "Connect Okta first.")
        if len(q.strip()) < 2:
            return {"groups": []}
        try:
            with engine.make_client() as client:
                return {"groups": P.okta_groups(client, c["settings"], st.secret("okta"), q.strip())}
        except SyncError as e:
            raise HTTPException(502, str(e))

    return app
