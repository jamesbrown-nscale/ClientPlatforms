"""Jira (Cloud): the site's connection to Jira, under Settings → Connections → Integrations.

Signed in with an Atlassian account's email and an API token (id.atlassian.com → Security → API tokens),
as Basic auth, and checked with GET /rest/api/3/myself and, if a project key is set, GET
/rest/api/3/project/{key}. Kept in the portal's settings ("jira"), the token encrypted with a key made
from AUTH_SECRET; only people with the "Manage integrations" site ability can see or change it.
"""
import base64
import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from cryptography.fernet import Fernet, InvalidToken

TIMEOUT = 20
KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,19}$")
ISSUE = re.compile(r"^[A-Z][A-Z0-9_]{0,19}-[1-9][0-9]{0,9}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class JiraError(Exception):
    pass


def _fernet(secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"cp-portal-jira." + (secret or "dev-only").encode()).digest()))


def seal(token: str, secret: str) -> str:
    return _fernet(secret).encrypt(token.encode()).decode()


def unseal(sealed: str, secret: str) -> str:
    try:
        return _fernet(secret).decrypt(sealed.encode()).decode() if sealed else ""
    except InvalidToken:
        return ""   # AUTH_SECRET changed: the token has to be entered again


def site(v: str) -> str:
    v = (v or "").strip().rstrip("/")
    if v and "://" not in v:
        v = "https://" + v
    u = urlsplit(v)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment or u.path not in ("", "/"):
        raise ValueError("The Jira address must look like https://yourcompany.atlassian.net")
    return f"https://{u.netloc}"


def account(v: str) -> str:
    v = (v or "").strip().lower()
    if not EMAIL.match(v):
        raise ValueError("Enter the email address of the Atlassian account the API token belongs to.")
    return v


def project(v: str) -> str:
    v = (v or "").strip().upper()
    if v and not KEY.match(v):
        raise ValueError("A Jira project key is letters and numbers starting with a letter, e.g. CP.")
    return v


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check(client: httpx.Client, url: str, email: str, token: str, key: str = "") -> str:
    """Signs in; returns what to show ("Signed in as … Project CP: …"). Raises JiraError."""
    if not token:
        raise JiraError("There's no API token saved (or it can't be read any more): enter it again.")
    auth, headers = (email, token), {"Accept": "application/json"}
    try:
        r = client.get(f"{url}/rest/api/3/myself", auth=auth, headers=headers, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise JiraError(f"Couldn't reach Jira: {type(e).__name__}. Is the address right?")
    if r.status_code in (401, 403):
        raise JiraError(f"Jira turned down the sign-in ({r.status_code}). Check the email and the API token.")
    if r.status_code >= 400:
        raise JiraError(f"Jira answered {r.status_code} to the sign-in.")
    try:
        me = r.json()
    except ValueError:
        raise JiraError("Jira didn't answer with JSON. Is the address right?")
    who = str(me.get("displayName") or me.get("emailAddress") or email)
    note = f"Signed in as {who}."
    if key:
        try:
            r = client.get(f"{url}/rest/api/3/project/{key}", auth=auth, headers=headers, timeout=TIMEOUT)
        except httpx.HTTPError as e:
            raise JiraError(f"Couldn't reach Jira: {type(e).__name__}.")
        if r.status_code == 404:
            raise JiraError(f"Signed in as {who}, but there's no project {key} that this account can see.")
        if r.status_code >= 400:
            raise JiraError(f"Signed in as {who}, but Jira answered {r.status_code} when reading project {key}.")
        try:
            note += f" Project {key}: {r.json().get('name') or key}."
        except ValueError:
            note += f" Project {key}."
    return note


# ---------- For the other services (the portal's /internal/jira/*): one ticket ----------

def _send(client: httpx.Client, method: str, url: str, what: str, **kw) -> httpx.Response:
    try:
        return client.request(method, url, timeout=TIMEOUT, **kw)
    except httpx.HTTPError as e:
        raise JiraError(f"Couldn't reach Jira ({type(e).__name__}) for {what}.")


def _why(r: httpx.Response) -> str:
    try:
        j = r.json()
        msgs = (j.get("errorMessages") or []) + list((j.get("errors") or {}).values())
        return "; ".join(str(m) for m in msgs)[:300]
    except (ValueError, AttributeError):
        return ""


def issue(client: httpx.Client, url: str, email: str, token: str, key: str) -> dict:
    """{key, summary, status, url} for a ticket the account can see."""
    r = _send(client, "GET", f"{url}/rest/api/3/issue/{key}", "the ticket", params={"fields": "summary,status"},
              auth=(email, token), headers={"Accept": "application/json"})
    if r.status_code == 404:
        raise JiraError(f"There's no ticket {key} that the Jira account can see.")
    if r.status_code in (401, 403):
        raise JiraError(f"Jira turned down reading {key} ({r.status_code}).")
    if r.status_code >= 400:
        raise JiraError(f"Jira answered {r.status_code} reading {key}." + (f" {_why(r)}" if _why(r) else ""))
    f = (r.json() or {}).get("fields") or {}
    return {"key": key, "summary": str(f.get("summary") or ""), "status": str((f.get("status") or {}).get("name") or ""),
            "url": f"{url}/browse/{key}"}


def comment(client: httpx.Client, url: str, email: str, token: str, key: str, doc: dict) -> str:
    """Adds a comment (Atlassian document format) to the ticket; its id."""
    r = _send(client, "POST", f"{url}/rest/api/3/issue/{key}/comment", "the comment", json={"body": doc},
              auth=(email, token), headers={"Accept": "application/json"})
    if r.status_code == 404:
        raise JiraError(f"There's no ticket {key} that the Jira account can see.")
    if r.status_code >= 400:
        raise JiraError(f"Jira didn't take the comment on {key} ({r.status_code})." + (f" {_why(r)}" if _why(r) else ""))
    try:
        return str(r.json().get("id") or "")
    except ValueError:
        return ""


def attach(client: httpx.Client, url: str, email: str, token: str, key: str, name: str, data: bytes, kind: str) -> None:
    r = _send(client, "POST", f"{url}/rest/api/3/issue/{key}/attachments", "the attachment", files={"file": (name, data, kind)},
              auth=(email, token), headers={"Accept": "application/json", "X-Atlassian-Token": "no-check"})
    if r.status_code >= 400:
        raise JiraError(f"Jira didn't take the attachment on {key} ({r.status_code})." + (f" {_why(r)}" if _why(r) else ""))


def count(client: httpx.Client, url: str, email: str, token: str, jql: str) -> int:
    """How many tickets match (Jira Cloud's approximate count: exact for small numbers)."""
    r = _send(client, "POST", f"{url}/rest/api/3/search/approximate-count", "a count", json={"jql": jql},
              auth=(email, token), headers={"Accept": "application/json"})
    if r.status_code >= 400:
        raise JiraError(f"Jira answered {r.status_code} counting tickets." + (f" {_why(r)}" if _why(r) else ""))
    try:
        return int(r.json().get("count") or 0)
    except (ValueError, TypeError):
        raise JiraError("Jira didn't answer with a count.")
