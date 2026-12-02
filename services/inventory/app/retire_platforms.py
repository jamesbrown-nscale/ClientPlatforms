"""Device retirement: what it asks of each platform. Everything here changes something, except the lookups.

Each connection is kept with the others (store.connections; Settings → Connections, Device retirement admins):

    okta            Okta: the org address and an API token (Security → API → Tokens), made by an admin who can
                    read users, manage devices and manage the group's members. Reads the account's status,
                    deactivates and deletes the user's devices, and takes them out of one group.
    crowdstrike     CrowdStrike Falcon: an API client with Hosts: Read and Write, and its cloud. Hides the host.
    pmp             Patch Manager Plus Cloud: a Zoho OAuth self client (client ID, secret and a refresh token
                    with PatchManagerPlusCloud.Common.READ and PatchManagerPlusCloud.SOM.UPDATE), and its data
                    centre. Removes the computer.
    jamf_retire     Jamf Pro: an API client of its own, not the read-only one Devices syncs with, whose role can
                    send remote wipe commands, read computer and mobile device history, and delete computers and
                    mobile devices. Erases, then deletes.
    intune_retire   Intune: an Entra app of its own with DeviceManagementManagedDevices.ReadWrite.All and
                    DeviceManagementManagedDevices.PrivilegedOperations.All (admin consent). Wipes, then deletes.

Every call answers with what happened, or raises SyncError with a message for the page. A device that's
already gone from a platform is "gone", which the run counts as done.
"""
import re
from urllib.parse import quote, urlsplit

import httpx

from .connectors import GRAPH, SyncError, _call, _fail, _json, _s, intune_token, jamf_token, jamf_url, tenant_id

KINDS = {"okta": "Okta", "crowdstrike": "CrowdStrike", "pmp": "Patch Manager Plus", "jamf_retire": "Jamf Pro (retirement)",
         "intune_retire": "Intune (retirement)"}

CS_CLOUDS = {"us-1": "https://api.crowdstrike.com", "us-2": "https://api.us-2.crowdstrike.com",
             "eu-1": "https://api.eu-1.crowdstrike.com", "us-gov-1": "https://api.laggar.gcw.crowdstrike.com"}
# Patch Manager Plus Cloud data centres: (Zoho accounts, the Patch Manager Plus API)
PMP_DCS = {"us": ("https://accounts.zoho.com", "https://patch.manageengine.com"),
           "eu": ("https://accounts.zoho.eu", "https://patch.manageengine.eu"),
           "in": ("https://accounts.zoho.in", "https://patch.manageengine.in"),
           "au": ("https://accounts.zoho.com.au", "https://patch.manageengine.com.au"),
           "jp": ("https://accounts.zoho.jp", "https://patch.manageengine.jp")}
PMP_PAGE = 500
PMP_MAX_PAGES = 100
SAFE = re.compile(r"^[A-Za-z0-9 ._-]{1,100}$")   # what we'll put inside a CrowdStrike filter


def _ok(r: httpx.Response, who: str, what: str, gone: bool = True) -> bool:
    """False if the thing wasn't there (404) and that's allowed; raises for anything else that went wrong."""
    if gone and r.status_code == 404:
        return False
    _fail(r, who, what)
    return True


# ---------- Okta ----------

def okta_url(v: str) -> str:
    v = (v or "").strip().rstrip("/")
    if v and "://" not in v:
        v = "https://" + v
    u = urlsplit(v)
    if u.scheme != "https" or not u.hostname or "." not in u.hostname or u.username or u.password or u.query or u.fragment \
            or u.path not in ("", "/"):
        raise ValueError("The Okta address must look like https://yourcompany.okta.com")
    return f"https://{u.netloc}"


def _okta(client, settings: dict, token: str, method: str, path: str, **kw) -> httpx.Response:
    if not token:
        raise SyncError("Okta needs an API token.")
    base = okta_url(settings.get("url", ""))
    return _call(client, "Okta", method, f"{base}{path}",
                 headers={"Authorization": f"SSWS {token}", "Accept": "application/json"}, **kw)


def okta_check(client, settings: dict, token: str) -> str:
    r = _okta(client, settings, token, "GET", "/api/v1/users/me")
    _fail(r, "Okta", "the API token")
    me = _json(r, "Okta") or {}
    return f"Signed in as {_s((me.get('profile') or {}).get('login')) or 'the token owner'}."


def okta_user(client, settings: dict, token: str, login: str) -> dict | None:
    """{id, login, status, lastLogin, created} or None if Okta has nobody with that login."""
    r = _okta(client, settings, token, "GET", f"/api/v1/users/{quote(login, safe='@')}")
    if not _ok(r, "Okta", "looking up the user"):
        return None
    u = _json(r, "Okta") or {}
    return {"id": _s(u.get("id")), "login": _s((u.get("profile") or {}).get("login")), "status": _s(u.get("status")).upper(),
            "lastLogin": _s(u.get("lastLogin")), "created": _s(u.get("created"))}


DISABLED = ("SUSPENDED", "DEPROVISIONED")


def okta_user_devices(client, settings: dict, token: str, user_id: str) -> list[dict]:
    r = _okta(client, settings, token, "GET", f"/api/v1/users/{quote(user_id)}/devices")
    if not _ok(r, "Okta", "listing the user's devices"):
        return []
    out = []
    for item in _json(r, "Okta") or []:
        d = (item or {}).get("device") or item or {}
        p = d.get("profile") or {}
        if d.get("id"):
            out.append({"id": _s(d["id"]), "status": _s(d.get("status")).upper(), "name": _s(p.get("displayName")),
                        "serial": _s(p.get("serialNumber")), "platform": _s(p.get("platform"))})
    return out


def okta_match(okta_devices: list[dict], device: dict) -> list[dict]:
    """The user's Okta devices that are this device: the same serial, or (with no serial) the same name."""
    serial, name = (device.get("serial") or "").strip().lower(), (device.get("name") or "").strip().lower()
    hits = [d for d in okta_devices if serial and d["serial"].strip().lower() == serial]
    if not hits and name:
        hits = [d for d in okta_devices if not d["serial"] and d["name"].strip().lower() == name]
    return hits


def okta_delete_device(client, settings: dict, token: str, device: dict) -> str:
    """Okta deletes only a deactivated device: deactivate first (unless it is), then delete. 'done' or 'gone'."""
    did = quote(device["id"])
    if device.get("status") != "DEACTIVATED":
        r = _okta(client, settings, token, "POST", f"/api/v1/devices/{did}/lifecycle/deactivate")
        if not _ok(r, "Okta", "deactivating the device"):
            return "gone"
    r = _okta(client, settings, token, "DELETE", f"/api/v1/devices/{did}")
    return "done" if _ok(r, "Okta", "deleting the device") else "gone"


def okta_groups(client, settings: dict, token: str, q: str) -> list[dict]:
    r = _okta(client, settings, token, "GET", "/api/v1/groups", params={"q": q[:100], "limit": 20})
    _fail(r, "Okta", "searching groups")
    return [{"id": _s(g.get("id")), "name": _s((g.get("profile") or {}).get("name")), "type": _s(g.get("type"))}
            for g in _json(r, "Okta") or [] if g.get("id")]


def okta_group(client, settings: dict, token: str, group_id: str) -> dict | None:
    r = _okta(client, settings, token, "GET", f"/api/v1/groups/{quote(group_id)}")
    if not _ok(r, "Okta", "reading the group"):
        return None
    g = _json(r, "Okta") or {}
    return {"id": _s(g.get("id")), "name": _s((g.get("profile") or {}).get("name")), "type": _s(g.get("type"))}


def okta_remove_from_group(client, settings: dict, token: str, group_id: str, user_id: str) -> str:
    r = _okta(client, settings, token, "DELETE", f"/api/v1/groups/{quote(group_id)}/users/{quote(user_id)}")
    if r.status_code == 400:
        raise SyncError("Okta wouldn't take them out of the group. If a group rule puts people in it, the rule has to "
                        "leave them out instead (Okta → Groups → Rules).")
    return "done" if _ok(r, "Okta", "removing the user from the group") else "gone"


# ---------- CrowdStrike ----------

def cs_base(settings: dict) -> str:
    cloud = settings.get("cloud", "")
    if cloud not in CS_CLOUDS:
        raise ValueError("Pick the CrowdStrike cloud your Falcon console is in (US-1, US-2, EU-1 or US-GOV-1).")
    return CS_CLOUDS[cloud]


def cs_token(client, settings: dict, secret: str) -> str:
    if not settings.get("client_id") or not secret:
        raise SyncError("CrowdStrike needs a client ID and a secret.")
    r = _call(client, "CrowdStrike", "POST", f"{cs_base(settings)}/oauth2/token",
              data={"client_id": settings["client_id"], "client_secret": secret})
    _fail(r, "CrowdStrike", "the client ID and secret")
    tok = (_json(r, "CrowdStrike") or {}).get("access_token")
    if not tok:
        raise SyncError("CrowdStrike didn't give a token back.")
    return tok


def _cs_query(client, settings, tok, fql: str) -> list[str]:
    r = _call(client, "CrowdStrike", "GET", f"{cs_base(settings)}/devices/queries/devices/v1",
              params={"filter": fql, "limit": 20}, headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"})
    _fail(r, "CrowdStrike", "finding the host")
    return [_s(x) for x in (_json(r, "CrowdStrike") or {}).get("resources") or [] if x]


def cs_find(client, settings: dict, tok: str, device: dict) -> list[str]:
    """Host IDs for this device: by serial, or by name if there's no serial."""
    serial, name = (device.get("serial") or "").strip(), (device.get("name") or "").strip()
    if serial and SAFE.match(serial):
        ids = _cs_query(client, settings, tok, f"serial_number:'{serial}'")
        if ids:
            return ids
    if name and SAFE.match(name):
        return _cs_query(client, settings, tok, f"hostname:'{name}'")
    return []


def cs_hide(client, settings: dict, tok: str, ids: list[str]) -> None:
    r = _call(client, "CrowdStrike", "POST", f"{cs_base(settings)}/devices/entities/devices-actions/v2",
              params={"action_name": "hide_host"}, json={"ids": ids},
              headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"})
    _fail(r, "CrowdStrike", "hiding the host")


def cs_check(client, settings: dict, secret: str) -> str:
    tok = cs_token(client, settings, secret)
    _cs_query(client, settings, tok, "hostname:'cp-connection-check'")
    return "Signed in, and hosts can be read."


# ---------- Patch Manager Plus Cloud ----------

def pmp_dc(settings: dict) -> tuple[str, str]:
    dc = settings.get("dc", "")
    if dc not in PMP_DCS:
        raise ValueError("Pick the data centre your Patch Manager Plus Cloud account is in.")
    return PMP_DCS[dc]


def pmp_token(client, settings: dict, secrets: dict) -> str:
    accounts, _ = pmp_dc(settings)
    if not settings.get("client_id") or not secrets.get("client_secret") or not secrets.get("refresh_token"):
        raise SyncError("Patch Manager Plus needs a client ID, a client secret and a refresh token.")
    r = _call(client, "Zoho", "POST", f"{accounts}/oauth/v2/token",
              params={"refresh_token": secrets["refresh_token"], "client_id": settings["client_id"],
                      "client_secret": secrets["client_secret"], "grant_type": "refresh_token"})
    _fail(r, "Zoho", "the client and refresh token")
    data = _json(r, "Zoho") or {}
    if not data.get("access_token"):   # Zoho answers 200 with {"error": "invalid_code"} for a bad token
        raise SyncError(f"Zoho turned down the client or refresh token ({_s(data.get('error')) or 'no token'}).")
    return data["access_token"]


def pmp_computers(client, settings: dict, tok: str) -> list[dict]:
    """Every computer Patch Manager Plus manages: [{id, name}]."""
    _, api = pmp_dc(settings)
    out = []
    for page in range(1, PMP_MAX_PAGES + 1):
        r = _call(client, "Patch Manager Plus", "GET", f"{api}/api/1.4/som/computers", params={"page": page, "pagelimit": PMP_PAGE},
                  headers={"Authorization": f"Zoho-oauthtoken {tok}", "Accept": "application/json"})
        _fail(r, "Patch Manager Plus", "listing computers")
        resp = (_json(r, "Patch Manager Plus") or {}).get("message_response") or {}
        rows = resp.get("computers") if isinstance(resp.get("computers"), list) else []
        for c in rows:
            cid = c.get("resource_id") or c.get("resourceid") or c.get("computer_id")
            name = _s(c.get("resource_name") or c.get("computer_name") or c.get("full_name") or c.get("name"))
            if cid:
                out.append({"id": _s(cid), "name": name})
        total = resp.get("total")
        if len(rows) < PMP_PAGE or (isinstance(total, int) and len(out) >= total):
            break
    return out


def pmp_find(computers: list[dict], device: dict) -> list[str]:
    name = (device.get("name") or "").strip().lower()
    if not name:
        return []
    return [c["id"] for c in computers if c["name"].strip().lower().split(".")[0] == name.split(".")[0]]


def pmp_remove(client, settings: dict, tok: str, ids: list[str]) -> None:
    _, api = pmp_dc(settings)
    r = _call(client, "Patch Manager Plus", "POST", f"{api}/api/1.4/som/computers/removecomputer",
              json={"resourceids": [int(i) if i.isdigit() else i for i in ids]},
              headers={"Authorization": f"Zoho-oauthtoken {tok}", "Accept": "application/json"})
    _fail(r, "Patch Manager Plus", "removing the computer")
    data = _json(r, "Patch Manager Plus") or {}
    if _s(data.get("status")).lower() not in ("", "success"):
        raise SyncError(f"Patch Manager Plus didn't remove it: {_s(data.get('error_description') or data.get('status'))[:200]}")


def pmp_check(client, settings: dict, secrets: dict) -> str:
    tok = pmp_token(client, settings, secrets)
    n = len(pmp_computers(client, settings, tok))
    return f"Signed in: {n} computer{'' if n == 1 else 's'} in Patch Manager Plus."


# ---------- Intune: wipe, then delete ----------

def _graph(client, tok: str, method: str, path: str, **kw) -> httpx.Response:
    return _call(client, "Microsoft Graph", method, f"{GRAPH}/v1.0/deviceManagement/managedDevices/{path}",
                 headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"}, **kw)


def intune_wipe(client, settings: dict, secret: str, managed_id: str) -> str:
    tok = intune_token(client, settings, secret)
    r = _graph(client, tok, "POST", f"{quote(managed_id)}/wipe", json={"keepEnrollmentData": False, "keepUserData": False})
    if r.status_code == 403:
        raise SyncError("Microsoft Graph turned down the wipe (403). The retirement app needs "
                        "DeviceManagementManagedDevices.PrivilegedOperations.All, with admin consent.")
    return "sent" if _ok(r, "Microsoft Graph", "the wipe") else "gone"


def intune_wipe_state(client, settings: dict, secret: str, managed_id: str) -> str:
    """'done', 'failed', 'pending', or 'gone' (Intune no longer has it)."""
    tok = intune_token(client, settings, secret)
    r = _graph(client, tok, "GET", quote(managed_id), params={"$select": "id,deviceActionResults"})
    if not _ok(r, "Microsoft Graph", "reading the wipe's progress"):
        return "gone"
    for a in (_json(r, "Microsoft Graph") or {}).get("deviceActionResults") or []:
        if _s(a.get("actionName")).lower() == "wipe":
            state = _s(a.get("actionState")).lower()
            if state == "done":
                return "done"
            if state in ("failed", "notsupported", "canceled"):
                return "failed"
    return "pending"


def intune_delete(client, settings: dict, secret: str, managed_id: str) -> str:
    tok = intune_token(client, settings, secret)
    r = _graph(client, tok, "DELETE", quote(managed_id))
    return "done" if _ok(r, "Microsoft Graph", "deleting the device") else "gone"


def intune_check(client, settings: dict, secret: str) -> str:
    tok = intune_token(client, settings, secret)
    r = _call(client, "Microsoft Graph", "GET", f"{GRAPH}/v1.0/deviceManagement/managedDevices", params={"$top": 1, "$select": "id"},
              headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"})
    _fail(r, "Microsoft Graph", "reading devices")
    return "Signed in, and devices can be read."


# ---------- Jamf Pro: erase, then delete ----------
# A device id here is what Devices keeps after "jamf:": "c<id>" for a computer, "m<id>" for a phone or tablet.

def _jamf(client, base: str, tok: str, method: str, path: str, **kw) -> httpx.Response:
    return _call(client, "Jamf", method, f"{base}{path}", headers={"Authorization": f"Bearer {tok}", "Accept": "application/json"}, **kw)


def _jamf_id(jid: str) -> tuple[str, str]:
    kind, num = jid[:1], jid[1:]
    if kind not in ("c", "m") or not num.isdigit():
        raise SyncError(f"That isn't a Jamf device ID ({jid}).")
    return kind, num


def jamf_erase_history(client, settings: dict, secret: str, jid: str) -> dict:
    """How many erase commands the device has completed and failed so far: {completed, failed, pending}."""
    base, tok = jamf_url(settings.get("url", "")), jamf_token(client, settings, secret)
    kind, num = _jamf_id(jid)
    path = (f"/JSSResource/computerhistory/id/{num}/subset/Commands" if kind == "c"
            else f"/JSSResource/mobiledevicehistory/id/{num}/subset/ManagementCommands")
    r = _jamf(client, base, tok, "GET", path)
    if not _ok(r, "Jamf", "reading the device's commands"):
        return {"gone": True}
    data = _json(r, "Jamf") or {}
    hist = data.get("computer_history") or data.get("mobile_device_history") or {}
    cmds = hist.get("commands") or hist.get("management_commands") or {}

    def erases(key):
        rows = cmds.get(key) or []
        if isinstance(rows, dict):
            rows = rows.get("command") or []
        if isinstance(rows, dict):
            rows = [rows]
        return sum(bool(re.search(r"erase|wipe", _s((x or {}).get("name")), re.I)) for x in rows if isinstance(x, dict))

    return {"completed": erases("completed"), "failed": erases("failed"), "pending": erases("pending")}


def jamf_erase(client, settings: dict, secret: str, jid: str, pin: str) -> str:
    base, tok = jamf_url(settings.get("url", "")), jamf_token(client, settings, secret)
    kind, num = _jamf_id(jid)
    if kind == "c":
        r = _jamf(client, base, tok, "POST", f"/api/v1/computer-inventory/{num}/erase", json={"pin": pin})
    else:
        r = _jamf(client, base, tok, "POST", f"/api/v2/mobile-devices/{num}/erase", json={"clearActivationLock": True})
    if r.status_code == 403:
        raise SyncError("Jamf turned down the erase (403). The retirement API role needs \"Send Computer Remote Wipe Command\" "
                        "and \"Send Mobile Device Remote Wipe Command\".")
    return "sent" if _ok(r, "Jamf", "the erase") else "gone"


def jamf_delete(client, settings: dict, secret: str, jid: str) -> str:
    base, tok = jamf_url(settings.get("url", "")), jamf_token(client, settings, secret)
    kind, num = _jamf_id(jid)
    path = f"/api/v1/computers-inventory/{num}" if kind == "c" else f"/JSSResource/mobiledevices/id/{num}"
    r = _jamf(client, base, tok, "DELETE", path)
    return "done" if _ok(r, "Jamf", "deleting the device") else "gone"


def jamf_check(client, settings: dict, secret: str) -> str:
    base, tok = jamf_url(settings.get("url", "")), jamf_token(client, settings, secret)
    r = _jamf(client, base, tok, "GET", "/api/v1/computers-inventory", params={"page": 0, "page-size": 1, "section": "GENERAL"})
    _fail(r, "Jamf", "reading computers")
    return "Signed in, and computers can be read."


def settings_for(kind: str, body: dict) -> dict:
    """What's saved for a connection (not the secret), checked."""
    cid = _s(body.get("clientId"))
    if kind == "okta":
        return {"url": okta_url(body.get("url", "")), "group_id": _s(body.get("groupId"))[:64], "group_name": _s(body.get("groupName"))[:200]}
    if kind == "crowdstrike":
        cs_base({"cloud": body.get("cloud", "")})
        return {"cloud": body["cloud"], "client_id": cid}
    if kind == "pmp":
        pmp_dc({"dc": body.get("dc", "")})
        return {"dc": body["dc"], "client_id": cid}
    if kind == "jamf_retire":
        return {"url": jamf_url(body.get("url", "")), "client_id": cid}
    if kind == "intune_retire":
        return {"tenant_id": tenant_id(body.get("tenantId", "")), "client_id": cid}
    raise ValueError("No such connection.")
