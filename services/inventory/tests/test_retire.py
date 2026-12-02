"""Device retirement: the Okta check that stops a run, the wipe that has to be confirmed before a delete, the steps
for each device, the Okta group last, what goes to Jira, and who may do what. Every platform is faked."""
import json
import os
import tempfile

os.environ.update(AUTH_MODE="local", AUTH_SECRET="s" * 40, SYNC_MINUTES="0", RETIRE_WORKER="0",
                  DATABASE_PATH=os.path.join(tempfile.mkdtemp(), "i.db"))
os.environ.pop("DEV_USER", None)

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import access, main, retire, store as store_mod  # noqa: E402

H = {"X-Requested-With": "nscale-admin"}


def who(tool: str, level: str = "admin", email: str = "james.brown@nscale.com") -> dict:
    return {**H, "X-CP-User": access.issue(email, "James Brown", tool, level == "admin", level=level)}


RA, RE, RV = who("retire"), who("retire", "edit"), who("retire", "view")
AMY = "amy.chen@nscale.com"


class Fake:
    def __init__(self):
        self.okta_status = "DEPROVISIONED"
        self.okta_devices = [{"device": {"id": "od1", "status": "ACTIVE", "profile": {"displayName": "LT-LON-042", "serialNumber": "5CG111"}}},
                             {"device": {"id": "od2", "status": "DEACTIVATED", "profile": {"displayName": "Amy's iPhone", "serialNumber": "F2LXX"}}}]
        self.intune_state = "pending"
        self.jamf_done = {"c1": 0, "m9": 0}     # erase commands completed so far
        self.cs_hosts = {"5CG111": ["aid-win"], "C02AAA": ["aid-mac"]}
        self.pmp = [{"resource_id": 5001, "resource_name": "LT-LON-042"}]
        self.calls, self.jira = [], []

    def changes(self):
        return [c for c in self.calls if c[0] in ("POST", "DELETE") and "token" not in c[1] and "portal" not in c[1]]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        u, m = req.url, req.method
        self.calls.append((m, str(u)))
        if u.host == "portal":
            assert access.verify(req.headers["x-cp-internal"], "internal:jira")
            if u.path.endswith("/comment"):
                self.jira.append(json.loads(req.content)["body"])
                return httpx.Response(201, json={"id": "1"})
            if u.path.endswith("/attachments"):
                self.jira.append({"attachment": True, "size": len(req.content)})
                return httpx.Response(200, json={"ok": True})
            if u.path == "/internal/jira/issue/ITSD-4821":
                return httpx.Response(200, json={"key": "ITSD-4821", "summary": "Leaver: Amy Chen", "status": "In progress"})
            return httpx.Response(404, json={"detail": "There's no ticket ITSD-1 that the Jira account can see."})
        if u.host == "nscale.okta.com":
            assert req.headers["authorization"] == "SSWS okta-token"
            if u.path == f"/api/v1/users/{AMY}":
                return httpx.Response(200, json={"id": "u1", "status": self.okta_status, "profile": {"login": AMY}, "lastLogin": "2026-12-02T08:41:00Z"})
            if u.path == "/api/v1/users/u1/devices":
                return httpx.Response(200, json=self.okta_devices)
            if u.path.startswith("/api/v1/devices/"):
                return httpx.Response(204)
            if u.path == "/api/v1/groups/g1/users/u1" and m == "DELETE":
                return httpx.Response(204)
            if u.path == "/api/v1/users/me":
                return httpx.Response(200, json={"profile": {"login": "svc@nscale.com"}})
        if u.host == "login.microsoftonline.com":
            return httpx.Response(200, json={"access_token": "mt"})
        if u.host == "graph.microsoft.com":
            if u.path.endswith("/w1/wipe"):
                return httpx.Response(204)
            if u.path.endswith("/w1") and m == "GET":
                return httpx.Response(200, json={"id": "w1", "deviceActionResults": [{"actionName": "wipe", "actionState": self.intune_state}]})
            if u.path.endswith("/w1") and m == "DELETE":
                return httpx.Response(204)
        if u.host == "nscale.jamfcloud.com":
            if u.path == "/api/oauth/token":
                return httpx.Response(200, json={"access_token": "jt"})
            if "computerhistory/id/1" in u.path:
                return httpx.Response(200, json={"computer_history": {"commands": {"completed": [{"name": "EraseDevice"}] * self.jamf_done["c1"],
                                                                                   "pending": [], "failed": []}}})
            if "mobiledevicehistory/id/9" in u.path:
                return httpx.Response(200, json={"mobile_device_history": {"management_commands": {
                    "completed": [{"name": "EraseDevice"}] * self.jamf_done["m9"], "pending": [], "failed": []}}})
            if u.path in ("/api/v1/computer-inventory/1/erase", "/api/v2/mobile-devices/9/erase"):
                return httpx.Response(200, json={})
            if u.path in ("/api/v1/computers-inventory/1", "/JSSResource/mobiledevices/id/9") and m == "DELETE":
                return httpx.Response(204)
        if u.host == "api.eu-1.crowdstrike.com":
            if u.path == "/oauth2/token":
                return httpx.Response(201, json={"access_token": "ct"})
            if u.path == "/devices/queries/devices/v1":
                f = u.params["filter"]
                key = f.split("'")[1]
                return httpx.Response(200, json={"resources": self.cs_hosts.get(key, []) if f.startswith("serial_number") else []})
            if u.path == "/devices/entities/devices-actions/v2":
                return httpx.Response(202, json={"resources": [{"id": i} for i in json.loads(req.content)["ids"]]})
        if u.host == "accounts.zoho.eu":
            return httpx.Response(200, json={"access_token": "zt"})
        if u.host == "patch.manageengine.eu":
            if u.path == "/api/1.4/som/computers":
                return httpx.Response(200, json={"message_response": {"computers": self.pmp}, "status": "success"})
            if u.path == "/api/1.4/som/computers/removecomputer":
                assert json.loads(req.content) == {"resourceids": [5001]}
                return httpx.Response(200, json={"status": "success"})
        return httpx.Response(599, json={"unexpected": str(u)})


@pytest.fixture
def fake(monkeypatch, tmp_path):
    f = Fake()
    st = store_mod.Store(str(tmp_path / "t.db"), "s" * 40)
    monkeypatch.setattr(main, "store", st)
    monkeypatch.setattr(main, "make_client", lambda: httpx.Client(transport=httpx.MockTransport(f)))
    monkeypatch.setattr(retire, "POLL", 0)
    monkeypatch.setattr(retire, "PORTAL_INTERNAL", "http://portal")
    st.replace_devices("Intune", [{"id": "intune:w1", "platform": "Intune", "kind": "computer", "name": "LT-LON-042", "os": "Windows",
                                   "serial": "5CG111", "user_email": AMY}])
    st.replace_devices("Jamf", [{"id": "jamf:c1", "platform": "Jamf", "kind": "computer", "name": "MBP-LON-017", "os": "macOS",
                                 "serial": "C02AAA", "user_email": AMY},
                                {"id": "jamf:m9", "platform": "Jamf", "kind": "mobile", "name": "Amy's iPhone", "os": "iOS",
                                 "serial": "F2LXX", "user_email": AMY}])
    st.save_users([{"email": AMY, "name": "Amy Chen", "primary_device": "intune:w1"}], "test")
    st.save_connection("okta", {"url": "https://nscale.okta.com", "group_id": "g1", "group_name": "Intune-Licence-E5"}, "okta-token", True, "t")
    st.save_connection("intune", {"tenant_id": "nscale.onmicrosoft.com", "client_id": "app"}, "ms", True, "t")   # Devices' own
    st.save_connection("jamf", {"url": "https://nscale.jamfcloud.com", "client_id": "jc"}, "js", True, "t")
    st.save_connection("crowdstrike", {"cloud": "eu-1", "client_id": "cs"}, "css", True, "t")
    st.save_connection("pmp", {"dc": "eu", "client_id": "1000.X"}, json.dumps({"client_secret": "zs", "refresh_token": "zr"}), True, "t")
    with TestClient(main.app) as client:
        f.client = client
        yield f


def start(f, **kw):
    body = {"email": AMY, "deviceIds": ["intune:w1", "jamf:c1", "jamf:m9"], "jiraKey": "ITSD-4821", "confirm": "Amy Chen"} | kw
    r = f.client.post("/retire/api/runs", headers=RE, json=body)
    assert r.status_code == 200, r.text
    return r.json()


def run(f, rid):
    return f.client.get(f"/retire/api/runs/{rid}", headers=RV).json()


def cells(r):
    names = {d["id"]: d["name"] for d in r["devices"]}
    return {(names.get(s["deviceId"], ""), s["step"]): s["status"] for s in r["steps"]}


def ticks(n=3):
    for _ in range(n):
        main.retirement.tick()


def test_finds_the_person_and_their_devices(fake):
    c = fake.client
    assert c.get("/retire/api/people?q=amy", headers=RV).json()["people"][0]["email"] == AMY
    p = c.get(f"/retire/api/people/{AMY}", headers=RV).json()
    assert [(d["id"], d["primary"]) for d in p["devices"]][0] == ("intune:w1", True)
    assert {d["id"] for d in p["devices"]} == {"intune:w1", "jamf:c1", "jamf:m9"}
    assert c.get("/retire/api/jira/ITSD-4821", headers=RV).json()["summary"] == "Leaver: Amy Chen"
    assert c.get("/retire/api/jira/ITSD-1", headers=RV).status_code == 422
    assert c.get("/retire/api/jira/not-a-key", headers=RV).status_code == 422


def test_who_can_do_what(fake):
    c = fake.client
    body = {"email": AMY, "deviceIds": ["intune:w1"], "confirm": "Amy Chen"}
    assert c.post("/retire/api/runs", headers=RV, json=body).status_code == 403
    assert c.get("/retire/api/connections", headers=RE).status_code == 403
    assert c.get("/retire/api/connections", headers=RA).status_code == 200
    assert c.get("/retire/api/runs", headers={}).status_code == 401
    assert c.get("/retire/api/runs", headers=who("devices")).status_code == 401   # a Devices token isn't one for this tool


def test_has_to_be_confirmed_with_their_name(fake):
    c = fake.client
    body = {"email": AMY, "deviceIds": ["intune:w1"], "confirm": "amy"}
    r = c.post("/retire/api/runs", headers=RE, json=body)
    assert r.status_code == 422 and "Amy Chen" in r.json()["detail"]
    assert c.post("/retire/api/runs", headers=RE, json={**body, "deviceIds": ["intune:other"], "confirm": "Amy Chen"}).status_code == 422
    assert c.post("/retire/api/runs", headers=RE, json={**body, "confirm": " amy  CHEN "}).status_code == 200


def test_an_active_okta_account_stops_it_before_anything_changes(fake):
    fake.okta_status = "ACTIVE"
    rid = start(fake)["id"]
    ticks()
    r = run(fake, rid)
    assert r["status"] == "stopped"
    assert r["steps"][0]["status"] == "stopped" and "still ACTIVE" in r["steps"][0]["detail"]
    assert fake.changes() == []
    assert any("stopped" in json.dumps(j) for j in fake.jira)
    # Suspended now: Check Okta again carries on.
    fake.okta_status = "SUSPENDED"
    r = fake.client.post(f"/retire/api/runs/{rid}/recheck", headers=RE).json()
    assert r["steps"][0]["status"] == "done" and r["status"] in ("running", "waiting")


def test_a_full_run(fake):
    rid = start(fake)["id"]
    ticks()
    r = run(fake, rid)
    assert r["steps"][0]["status"] == "done"
    s = cells(r)
    # Okta devices gone; wipes sent and waiting for the devices; nothing deleted yet.
    assert s[("LT-LON-042", "okta_device")] == "done" and s[("LT-LON-042", "wipe")] == "waiting_device"
    assert s[("MBP-LON-017", "wipe")] == "waiting_device" and s[("Amy's iPhone", "wipe")] == "waiting_device"
    assert s[("LT-LON-042", "mdm_delete")] == "pending"
    assert ("DELETE", "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices/w1") not in fake.calls
    assert s[("Amy's iPhone", "crowdstrike")] == "na"
    assert ("POST", "https://nscale.okta.com/api/v1/devices/od1/lifecycle/deactivate") in fake.calls
    assert ("POST", "https://nscale.okta.com/api/v1/devices/od2/lifecycle/deactivate") not in fake.calls   # already deactivated
    # The PC and the phone confirm their wipes; the Mac is still off.
    fake.intune_state, fake.jamf_done["m9"] = "done", 1
    ticks(6)
    s = cells(run(fake, rid))
    assert s[("LT-LON-042", "mdm_delete")] == "done" and s[("LT-LON-042", "crowdstrike")] == "done"
    assert s[("LT-LON-042", "pmp")] == "done" and s[("LT-LON-042", "orion")] == "waiting_user"
    assert s[("Amy's iPhone", "mdm_delete")] == "done"
    assert s[("MBP-LON-017", "wipe")] == "waiting_device" and s[("", "okta_group")] == "pending"   # waits for the Mac
    # The Mac confirms; Orion is done by hand for both computers; the group goes last.
    fake.jamf_done["c1"] = 1
    ticks(6)
    r = run(fake, rid)
    for st in r["steps"]:
        if st["step"] == "orion" and st["status"] == "waiting_user":
            fake.client.post(f"/retire/api/runs/{rid}/steps/{st['id']}/done", headers=RE)
    ticks(3)
    r = run(fake, rid)
    assert r["status"] == "done", cells(r)
    assert r["progress"] == {"done": 17, "total": 17}
    assert ("DELETE", "https://nscale.okta.com/api/v1/groups/g1/users/u1") in fake.calls
    assert cells(r)[("MBP-LON-017", "pmp")] == "done" and "Not in Patch Manager Plus" in next(
        s["detail"] for s in r["steps"] if s["step"] == "pmp" and s["deviceId"] == "jamf:c1")
    # The group came after every delete.
    order = [c for c in fake.calls if c[0] == "DELETE"]
    assert order[-1] == ("DELETE", "https://nscale.okta.com/api/v1/groups/g1/users/u1")
    # Primary device cleared; Jira told at the start, as each device finished, and at the end with the log.
    assert main.store.user(AMY)["primary_device"] == ""
    text = json.dumps(fake.jira)
    assert "started" in text and "LT-LON-042 retired" in text and "complete" in text and "waiting for Orion" in text
    assert fake.jira[-1].get("attachment")
    log = fake.client.get(f"/retire/api/runs/{rid}/log.csv", headers=RV).text
    assert "Wipe confirmed" in log and "RT-0001" in log


def test_dry_run_changes_nothing(fake):
    rid = start(fake, dryRun=True, confirm="")["id"]
    ticks(4)
    r = run(fake, rid)
    assert r["status"] == "done", cells(r)
    assert fake.changes() == []
    assert any(s["detail"].startswith("Would") for s in r["steps"])
    assert main.store.user(AMY)["primary_device"] == "intune:w1"


def test_delete_without_wiping_and_a_failed_step(fake):
    fake.pmp = [{"resource_id": 5001, "resource_name": "LT-LON-042"}]
    rid = start(fake, deviceIds=["intune:w1"])["id"]
    ticks()
    r = run(fake, rid)
    wipe = next(s for s in r["steps"] if s["step"] == "wipe")
    assert wipe["status"] == "waiting_device"
    r = fake.client.post(f"/retire/api/runs/{rid}/steps/{wipe['id']}/skip", headers=RE, json={"reason": "Lost laptop"}).json()
    assert next(s for s in r["steps"] if s["step"] == "wipe")["detail"].startswith("Not wiped")
    # CrowdStrike breaks: the device's later steps wait for Retry or Skip.
    fake.cs_hosts = None
    ticks(3)
    r = run(fake, rid)
    s = cells(r)
    assert s[("LT-LON-042", "mdm_delete")] == "done" and s[("LT-LON-042", "crowdstrike")] == "failed"
    assert s[("LT-LON-042", "pmp")] == "pending" and r["status"] == "attention"
    fake.cs_hosts = {}
    cs = next(x for x in r["steps"] if x["step"] == "crowdstrike")
    fake.client.post(f"/retire/api/runs/{rid}/steps/{cs['id']}/retry", headers=RE)
    ticks(3)
    s = cells(run(fake, rid))
    assert s[("LT-LON-042", "crowdstrike")] == "done" and s[("LT-LON-042", "pmp")] == "done"


def test_an_account_switched_back_on_stops_it(fake, monkeypatch):
    monkeypatch.setattr(retire, "RECHECK", 0)
    rid = start(fake, deviceIds=["intune:w1"])["id"]
    ticks(1)
    fake.okta_status = "ACTIVE"
    fake.intune_state = "done"
    ticks(3)
    r = run(fake, rid)
    assert r["status"] == "stopped" and "ACTIVE again" in r["steps"][0]["detail"]
    assert ("DELETE", "https://graph.microsoft.com/v1.0/deviceManagement/managedDevices/w1") not in fake.calls


def test_connections(fake):
    c = fake.client
    items = c.get("/retire/api/connections", headers=RA).json()["items"]
    assert {i["kind"]: i["connected"] for i in items} == {k: True for k in ("okta", "crowdstrike", "pmp")}
    # Jamf and Intune are Devices' connections: Device retirement uses them, and can't change them.
    assert c.put("/retire/api/connections/jamf", headers=RA, json={"url": "x", "clientId": "y"}).status_code == 404
    assert c.get("/retire/api/me", headers=RV).json()["connections"] == {"okta": True, "crowdstrike": True, "pmp": True, "intune": True, "jamf": True}
    assert not any("okta-token" in json.dumps(i) for i in items)
    r = c.put("/retire/api/connections/okta", headers=RA, json={"url": "nscale.okta.com", "groupId": "g1", "groupName": "Intune-Licence-E5"})
    assert r.status_code == 200
    assert main.store.connection("okta")["settings"]["group_name"] == "Intune-Licence-E5"
    assert c.post("/retire/api/connections/okta/test", headers=RA).json()["ok"]
    assert c.post("/retire/api/connections/pmp/test", headers=RA).json()["note"].startswith("Signed in: 1 computer")
    # Patch Manager Plus: a new client secret keeps the refresh token.
    c.put("/retire/api/connections/pmp", headers=RA, json={"dc": "eu", "clientId": "1000.X", "secret": "new"})
    assert json.loads(main.store.secret("pmp")) == {"client_secret": "new", "refresh_token": "zr"}
    assert c.put("/retire/api/connections/crowdstrike", headers=RA, json={"cloud": "mars", "clientId": "x"}).status_code == 422
    assert c.delete("/retire/api/connections/crowdstrike", headers=RA).status_code == 200
    # With CrowdStrike gone, a run skips that step and says why.
    rid = start(fake, deviceIds=["intune:w1"])["id"]
    fake.intune_state = "done"
    ticks(4)
    st = next(s for s in run(fake, rid)["steps"] if s["step"] == "crowdstrike")
    assert st["status"] == "skipped" and "isn't connected" in st["detail"]
