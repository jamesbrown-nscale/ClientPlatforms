"""The portal: sign-in, the front-door check for each tool, people and settings."""
import os
import tempfile
from pathlib import Path

SECRET = "s" * 40
os.environ.update(AUTH_MODE="local", AUTH_SECRET=SECRET, DEV_USER="", ADMIN_EMAIL="james.brown@nscale.com",
                  ADMIN_PASSWORD="first-admin-password", DATABASE_PATH=os.path.join(tempfile.mkdtemp(), "p.db"))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as db_mod, access, main  # noqa: E402

H = {"X-Requested-With": "nscale-admin"}
HTML = {"accept": "text/html,application/xhtml+xml"}


@pytest.fixture
def c():
    main._failures.clear()
    with TestClient(main.app) as client:
        yield client


def sign_in(c, email="james.brown@nscale.com", password="first-admin-password"):
    c.cookies.clear()
    return c.post("/login", data={"email": email, "password": password, "next": "/"}, follow_redirects=False)


def check(c, uri, method="GET", headers=None):
    return c.get("/auth/check", headers={"x-forwarded-uri": uri, "x-forwarded-method": method, **(headers or {})},
                 follow_redirects=False)


def role_for(c, tools, level="edit"):
    """A role giving `level` on these tools (made once per combination)."""
    if not tools:
        return []
    name = f"{level}: {', '.join(sorted(tools))}"
    for r in c.get("/api/roles").json()["roles"]:
        if r["name"] == name:
            return [r["id"]]
    r = c.post("/api/roles", headers=H, json={"name": name, "levels": {t: level for t in tools}})
    assert r.status_code == 200, r.text
    return [r.json()["id"]]


def add(c, email, tools=(), admin=False, password="a-good-password", level="edit"):
    roles = ["administrator"] if admin else role_for(c, list(tools), level) if all(t in TOOLS for t in tools) else ["nope"]
    return c.post("/api/users", headers=H, json={"email": email, "password": password, "roles": roles})


TOOLS = ["devices", "notifications", "elevation", "changes", "restart", "retire", "packaging", "projects", "tasks", "all-users", "users", "users-ct", "org", "departments", "team", "kb"]


def test_first_admin_and_sign_in(c):
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    assert "Sign in" in c.get("/login").text
    bad = sign_in(c, password="wrong-password")
    assert bad.status_code == 401 and "match an account" in bad.text
    r = sign_in(c)
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
    home = c.get("/")
    assert "Hi James" in home.text and 'href="/settings"' in home.text and "Dashboard" in home.text
    assert 'class="tile"' not in home.text   # the dashboard has no tool tiles: the tools are in the sidebar
    tools = {t["id"] for t in c.get("/api/me").json()["tools"]}
    assert {"notifications", "elevation", "restart"} <= tools
    assert c.get("/static/nscale-wordmark.svg").status_code == 200
    assert c.get("/static/dialog.js").headers["cache-control"] == "no-cache"   # updates reach everyone at once
    out = c.get("/logout", follow_redirects=False)
    assert out.headers["location"] == "/login"
    assert c.get("/api/me").status_code == 401


def test_next_is_only_ever_this_site(c):
    for evil in ("//evil.com/x", "https://evil.com", "/\\evil.com"):
        r = c.post("/login", data={"email": "james.brown@nscale.com", "password": "first-admin-password", "next": evil},
                   follow_redirects=False)
        assert r.headers["location"] == "/"


def test_front_door_check(c):
    c.cookies.clear()
    # Not signed in: pages go to sign-in, API calls get 401.
    r = check(c, "/elevation/?days=7", headers=HTML)
    assert r.status_code == 307 and r.headers["location"] == "/login?next=/elevation/%3Fdays%3D7"
    assert check(c, "/elevation/api/elevations").status_code == 401
    sign_in(c)
    r = check(c, "/elevation/api/elevations")
    assert r.status_code == 200
    claims = access.verify(r.headers["x-cp-user"], "elevation", SECRET)
    assert claims["email"] == "james.brown@nscale.com" and claims["admin"] is True
    # A token for one tool is no good for another, and a tampered one is no good at all.
    assert access.verify(r.headers["x-cp-user"], "notifications", SECRET) is None
    assert access.verify(r.headers["x-cp-user"][:-2] + "xx", "elevation", SECRET) is None
    assert access.verify(r.headers["x-cp-user"], "elevation", "t" * 40) is None
    assert check(c, "/somewhere-else/").status_code == 403
    # Everyone has their own notifications, whatever tools they've been given.
    add(c, "nobody@nscale.com", tools=[])
    sign_in(c, "nobody@nscale.com", "a-good-password")
    r = check(c, "/inbox/api/count")
    assert r.status_code == 200 and access.verify(r.headers["x-cp-user"], "inbox", SECRET)["email"] == "nobody@nscale.com"
    assert check(c, "/tasks/").status_code == 403


def test_each_person_only_gets_their_tools(c):
    sign_in(c)
    assert add(c, "amy.chen@nscale.com", tools=["elevation"]).status_code == 200
    sign_in(c, "amy.chen@nscale.com", "a-good-password")
    home = c.get("/").text
    assert '>Settings</a>' not in home and "No tools have been given" not in home
    tools = {t["id"] for t in c.get("/api/me").json()["tools"]}
    assert "elevation" in tools and "notifications" not in tools
    assert check(c, "/elevation/").status_code == 200
    denied = check(c, "/notifications/", headers=HTML)
    assert denied.status_code == 403 and "IT Notifications" in denied.text
    assert c.get("/api/users").status_code == 403
    assert c.get("/api/settings").status_code == 403
    assert c.get("/settings").status_code == 200   # their own account


def test_org_chart_and_departments_have_their_own_access(c):
    sign_in(c)
    assert {"org", "departments"} <= {t["id"] for t in c.get("/api/roles").json()["tools"]}
    add(c, "orgview@nscale.com", tools=["org"], level="view")
    sign_in(c, "orgview@nscale.com", "a-good-password")
    me = {t["id"]: t for t in c.get("/api/me").json()["tools"]}
    assert me["org"]["url"] == "/org/" and me["org"]["level"] == "view" and "departments" not in me and "users" not in me
    assert check(c, "/org/api/users").status_code == 200 and check(c, "/departments/").status_code == 403
    assert check(c, "/users/").status_code == 403


def test_users_roles_get_the_new_pages_once(tmp_path):
    import json as j, sqlite3
    path = str(tmp_path / "p.db")
    d = db_mod.DB(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO roles (id, name, levels, perms, system) VALUES ('u', 'Users editor', ?, '[]', 0)", (j.dumps({"users": "edit"}),))
    con.execute("DELETE FROM settings WHERE key = 'migrated:pages-from-users'")
    con.commit()
    db_mod.DB(path)
    levels = {r["id"]: r["levels"] for r in d.roles()}["u"]
    assert levels == {"users": "edit", "org": "edit", "departments": "edit"}
    con.execute("UPDATE roles SET levels = ? WHERE id = 'u'", (j.dumps({"users": "edit"}),))   # someone takes them away
    con.commit()
    db_mod.DB(path)
    assert {r["id"]: r["levels"] for r in d.roles()}["u"] == {"users": "edit"}   # not given back


def test_people_admin(c):
    sign_in(c)
    assert add(c, "not-an-email").status_code == 422
    assert add(c, "bob@nscale.com", password="short").status_code == 422
    assert add(c, "bob@nscale.com", tools=["nope"]).status_code == 422
    assert add(c, "Bob@Nscale.com", tools=["restart"]).json()["email"] == "bob@nscale.com"
    assert add(c, "bob@nscale.com").status_code == 409
    assert c.post("/api/users", json={"email": "x@nscale.com", "password": "a-good-password"}).status_code == 403  # no header
    users = c.get("/api/users").json()["users"]
    assert {u["email"] for u in users} >= {"james.brown@nscale.com", "bob@nscale.com"}
    assert all("_password" not in u and "password" not in u for u in users)

    # Bob signs in; turning him off or resetting his password signs him out.
    bob = TestClient(main.app)
    sign_in(bob, "bob@nscale.com", "a-good-password")
    assert bob.get("/api/me").status_code == 200
    assert c.patch("/api/users/bob@nscale.com", headers=H, json={"disabled": True}).json()["disabled"] is True
    assert bob.get("/api/me").status_code == 401
    assert sign_in(bob, "bob@nscale.com", "a-good-password").status_code == 401
    c.patch("/api/users/bob@nscale.com", headers=H, json={"disabled": False, "roles": role_for(c, ["restart", "elevation"])})
    sign_in(bob, "bob@nscale.com", "a-good-password")
    assert c.post("/api/users/bob@nscale.com/password", headers=H, json={"password": "another-password"}).status_code == 200
    assert bob.get("/api/me").status_code == 401
    assert sign_in(bob, "bob@nscale.com", "another-password").status_code == 303

    # There is always an admin, and you can't lock yourself out.
    me = "/api/users/james.brown@nscale.com"
    assert c.patch(me, headers=H, json={"roles": []}).status_code == 400
    assert c.patch(me, headers=H, json={"disabled": True}).status_code == 400
    assert c.delete(me, headers=H).status_code == 400
    assert c.delete("/api/users/bob@nscale.com", headers=H).status_code == 200
    assert bob.get("/api/me").status_code == 401


def test_change_own_password(c):
    add_admin = sign_in(c)
    assert add_admin.status_code == 303
    add(c, "pat@nscale.com", tools=["restart"], password="pats-password-1")
    sign_in(c, "pat@nscale.com", "pats-password-1")
    assert c.post("/api/me/password", headers=H, json={"current": "wrong", "new": "pats-password-2"}).status_code == 400
    assert c.post("/api/me/password", headers=H, json={"current": "pats-password-1", "new": "pats-password-2"}).status_code == 200
    assert c.get("/api/me").status_code == 200   # still signed in here
    assert sign_in(c, "pat@nscale.com", "pats-password-2").status_code == 303


def test_settings(c):
    sign_in(c)
    s = c.get("/api/settings").json()
    assert [t["id"] for t in s["tools"]] == TOOLS
    assert s["devices"]["elevation"] == "http://testserver/elevation"
    body = {"publicUrl": "https://cp.example.com/", "deviceUrl": "", "tools": [
        {"id": "notifications", "url": "https://notify.example.com/", "enabled": True},
        {"id": "elevation", "url": "/elevation/", "enabled": False},
        {"id": "restart", "url": "", "enabled": True}]}
    s = c.put("/api/settings", headers=H, json=body).json()
    assert s["publicUrl"] == "https://cp.example.com"
    assert s["devices"]["notifications"] == "https://cp.example.com/notifications"
    side = {t["id"]: t for t in c.get("/api/me").json()["tools"]}
    assert "elevation" in side and side["elevation"]["enabled"] is False   # off the home page, still in the sidebar
    assert side["notifications"]["url"] == "https://notify.example.com/" and side["restart"]["url"] == "/restart/"
    c.put("/api/settings", headers=H, json={**body, "tools": body["tools"] + [{"id": "org", "url": "/users/org", "enabled": True}]})
    assert next(t for t in c.get("/api/settings").json()["tools"] if t["id"] == "org")["url"] == "/org/"   # its old address
    body["deviceUrl"] = "http://10.0.0.5:8080"
    c.put("/api/settings", headers=H, json=body)
    c.cookies.clear()
    assert c.get("/api/device-config").json()["restart"] == "http://10.0.0.5:8080/restart"   # public
    sign_in(c)
    for bad in ({"publicUrl": "javascript:alert(1)"}, {"deviceUrl": "ftp://x"},
                {"tools": [{"id": "restart", "url": "javascript:alert(1)"}]},
                {"tools": [{"id": "restart", "url": "//evil.com"}]}):
        assert c.put("/api/settings", headers=H, json={**body, **bad}).status_code == 422
    c.put("/api/settings", headers=H, json={"publicUrl": "", "deviceUrl": "", "tools": []})


def test_too_many_wrong_passwords(c):
    for _ in range(main.MAX_PER_EMAIL):
        sign_in(c, password="wrong-password")
    r = sign_in(c)
    assert r.status_code == 429


def test_access_module_is_the_same_everywhere():
    here = Path(__file__).resolve().parents[1] / "app" / "access.py"
    others = list(here.parents[2].glob("*/app/access.py"))
    if len(others) < 2:
        pytest.skip("only this service is here (Docker build)")
    for other in others:
        assert other.read_text() == here.read_text(), f"{other} differs from {here}"


def test_devicekeys_module_is_the_same_everywhere():
    """The device key code (notifications, elevation, restart) is one file, copied."""
    copies = list((Path(__file__).resolve().parents[2]).glob("*/app/devicekeys.py"))
    if not copies:
        pytest.skip("the device apps aren't here (Docker build)")
    assert len(copies) == 3
    assert len({c.read_text() for c in copies}) == 1


def test_keyguard_module_is_the_same_everywhere():
    """The device apps' wrong-key limiter (elevation, restart, notifications) is one file, copied."""
    copies = list((Path(__file__).resolve().parents[2]).glob("*/app/keyguard.py"))
    if len(copies) < 2:
        pytest.skip("the device apps aren't here (Docker build)")
    for other in copies[1:]:
        assert other.read_text() == copies[0].read_text(), f"{other} differs from {copies[0]}"


def test_people_list_for_assigning(c):
    sign_in(c)
    add(c, "ann@nscale.com", tools=["tasks"])
    add(c, "ben@nscale.com", tools=["restart"])
    add(c, "off@nscale.com", tools=["tasks"])
    c.patch("/api/users/off@nscale.com", headers=H, json={"disabled": True})
    emails = [p["email"] for p in c.get("/api/people?tool=tasks").json()["people"]]
    assert "ann@nscale.com" in emails and "james.brown@nscale.com" in emails   # admins can use every tool
    assert "ben@nscale.com" not in emails and "off@nscale.com" not in emails
    assert "ben@nscale.com" in [p["email"] for p in c.get("/api/people").json()["people"]]
    assert set(c.get("/api/people").json()["people"][0]) == {"email", "name"}   # nothing else about them
    assert c.get("/api/people?tool=nope").status_code == 404
    c.cookies.clear()
    assert c.get("/api/people").status_code == 401


def test_roles_and_levels(c):
    sign_in(c)
    roles = c.get("/api/roles").json()
    assert roles["roles"][0]["id"] == "administrator" and roles["roles"][0]["system"]
    assert roles["levels"] == ["none", "view", "edit", "admin"] and {p["id"] for p in roles["sitePerms"]} == {"people", "settings", "integrations"}
    # The Administrator role can't be changed or deleted.
    assert c.put("/api/roles/administrator", headers=H, json={"name": "x"}).status_code == 400
    assert c.delete("/api/roles/administrator", headers=H).status_code == 400
    assert c.post("/api/roles", headers=H, json={"name": "Bad", "levels": {"restart": "god"}}).status_code == 422
    assert c.post("/api/roles", headers=H, json={"name": "Bad", "perms": ["root"]}).status_code == 422
    r = c.post("/api/roles", headers=H, json={"name": "Service desk", "description": "Looks after devices",
               "levels": {"restart": "view", "tasks": "edit", "changes": "admin", "team": "none"}}).json()
    assert r["levels"] == {"restart": "view", "tasks": "edit", "changes": "admin"}
    assert c.post("/api/roles", headers=H, json={"name": "service desk"}).status_code == 409
    add(c, "sam@nscale.com", tools=[])
    c.patch("/api/users/sam@nscale.com", headers=H, json={"roles": [r["id"]]})
    sign_in(c, "sam@nscale.com", "a-good-password")
    me = c.get("/api/me").json()
    assert {t["id"]: t["level"] for t in me["tools"]} == {"restart": "view", "tasks": "edit", "changes": "admin"}
    assert me["perms"] == [] and ">Settings</a>" not in c.get("/").text
    # View: pages and reads go through; any change is refused at the front door.
    assert check(c, "/restart/api/devices").status_code == 200
    v = check(c, "/restart/api/devices/x", method="DELETE")
    assert v.status_code == 403 and "view" in v.json()["detail"].lower()
    assert access.verify(check(c, "/restart/").headers["x-cp-user"], "restart", SECRET)["level"] == "view"
    # Edit and admin: the token says which, and admin sets the tool's admin flag.
    t = access.verify(check(c, "/tasks/api/tasks", method="POST").headers["x-cp-user"], "tasks", SECRET)
    assert t["level"] == "edit" and t["admin"] is False
    a = access.verify(check(c, "/changes/api/settings", method="PUT").headers["x-cp-user"], "changes", SECRET)
    assert a["level"] == "admin" and a["admin"] is True
    assert check(c, "/team/").status_code == 403
    assert c.get("/api/users").status_code == 403 and c.get("/api/settings").status_code == 403


def test_site_abilities_are_separate(c):
    sign_in(c)
    s = c.post("/api/roles", headers=H, json={"name": "Site editor", "perms": ["settings"]}).json()
    p = c.post("/api/roles", headers=H, json={"name": "People manager", "perms": ["people"]}).json()
    add(c, "sue@nscale.com"); c.patch("/api/users/sue@nscale.com", headers=H, json={"roles": [s["id"]]})
    add(c, "pip@nscale.com"); c.patch("/api/users/pip@nscale.com", headers=H, json={"roles": [p["id"]]})
    sign_in(c, "sue@nscale.com", "a-good-password")
    assert c.get("/api/settings").status_code == 200 and c.get("/api/users").status_code == 403 and c.get("/api/roles").status_code == 403
    sign_in(c, "pip@nscale.com", "a-good-password")
    assert c.get("/api/users").status_code == 200 and c.get("/api/settings").status_code == 403
    # Pip can manage people, but there must always be someone who can.
    assert c.patch("/api/users/pip@nscale.com", headers=H, json={"roles": []}).status_code == 400   # not yourself
    assert c.patch("/api/users/james.brown@nscale.com", headers=H, json={"roles": []}).status_code == 200
    assert c.put(f"/api/roles/{p['id']}", headers=H, json={"name": "People manager", "perms": []}).status_code == 400
    assert c.delete(f"/api/roles/{p['id']}", headers=H).status_code == 400
    assert c.patch("/api/users/james.brown@nscale.com", headers=H, json={"roles": ["administrator"]}).status_code == 200
    assert c.delete(f"/api/roles/{s['id']}", headers=H).status_code == 200
    assert {u["email"]: u["roles"] for u in c.get("/api/users").json()["users"]}["sue@nscale.com"] == []   # the deleted role is gone


def test_existing_accounts_move_to_roles(tmp_path):
    import sqlite3
    from app.db import DB
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.executescript("""CREATE TABLE users (email TEXT PRIMARY KEY, name TEXT NOT NULL, password TEXT NOT NULL,
        admin INTEGER NOT NULL DEFAULT 0, tools TEXT NOT NULL DEFAULT '[]', disabled INTEGER NOT NULL DEFAULT 0,
        created_at TEXT, updated_at TEXT, last_sign_in TEXT);
        INSERT INTO users (email, name, password, admin, tools) VALUES ('boss@x.com', 'Boss', 'p', 1, '[]'),
        ('amy@x.com', 'Amy', 'p', 0, '["tasks","restart"]'), ('bob@x.com', 'Bob', 'p', 0, '["tasks"]');""")
    db.commit(); db.close()
    d = DB(path)
    users = {u["email"]: u for u in d.list_users()}
    assert users["boss@x.com"]["admin"] and users["boss@x.com"]["levels"]["team"] == "admin"
    assert users["amy@x.com"]["levels"] == {"tasks": "edit", "restart": "edit"} and users["amy@x.com"]["perms"] == []
    assert users["bob@x.com"]["roles"] == ["tasks-editor"]
    assert {r["name"] for r in d.roles()} == {"Administrator", "Team Planning editor", "Restart reminder editor"}
    DB(path)   # running again changes nothing
    assert len(d.roles()) == 3


def test_version_is_shown(monkeypatch, c):
    """The VM passes the site's version in CP_VERSION; /api/me and /healthz carry it for the sidebar."""
    monkeypatch.setattr(main, "VERSION", "0.12")
    assert c.get("/healthz").json() == {"ok": True, "version": "0.12"}
    sign_in(c)
    assert c.get("/api/me").json()["version"] == "0.12"


def test_deleted_people_go_to_the_recycle_bin(c):
    sign_in(c)
    assert add(c, "dora@nscale.com", tools=["restart", "projects"]).status_code == 200
    roles = next(u for u in c.get("/api/users").json()["users"] if u["email"] == "dora@nscale.com")["roles"]
    dora = TestClient(main.app)
    sign_in(dora, "dora@nscale.com", "a-good-password")
    assert c.delete("/api/users/dora@nscale.com", headers=H).status_code == 200
    assert dora.get("/api/me").status_code == 401   # signed out at once

    items = c.get("/api/bin").json()["items"]
    item = next(i for i in items if i["context"] == "dora@nscale.com")
    assert item["kind"] == "Person" and item["deletedBy"] == os.environ["ADMIN_EMAIL"]
    assert c.post(f"/api/bin/{item['id']}/restore").status_code == 403   # needs the page's header
    assert c.post(f"/api/bin/{item['id']}/restore", headers=H).status_code == 200
    back = next(u for u in c.get("/api/users").json()["users"] if u["email"] == "dora@nscale.com")
    assert back["roles"] == roles   # with her roles
    sign_in(dora, "dora@nscale.com", "a-good-password")   # and her password
    assert dora.get("/api/me").status_code == 200

    # Only people who manage people and roles see the bin.
    add(c, "eve@nscale.com", tools=["restart"])
    eve = TestClient(main.app)
    sign_in(eve, "eve@nscale.com", "a-good-password")
    assert eve.get("/api/bin").status_code == 403


def test_recycle_module_is_the_same_everywhere():
    copies = list((Path(__file__).resolve().parents[2]).glob("*/app/recycle.py"))
    if len(copies) < 2:
        pytest.skip("the other services aren't here (Docker build)")
    assert len({c.read_text() for c in copies}) == 1


def test_team_members_get_a_sign_in(c):
    sign_in(c)
    rid = role_for(c, ["team", "tasks"])[0]
    assert c.get("/api/people/team-role").json() == {"role": ""}
    assert c.put("/api/people/team-role", headers=H, json={"role": "nope"}).status_code == 422
    assert c.put("/api/people/team-role", headers=H, json={"role": rid}).json() == {"role": rid}

    send = lambda token, email="val.de.lame@nscale.com": c.post(  # noqa: E731
        "/api/people/from-team", headers={"x-cp-service": token}, json={"email": email, "name": "Val De Lame"})
    assert send("").status_code == 401
    assert send(access.issue("boss@nscale.com", "Boss", "team", secret=SECRET)).status_code == 401   # a person's own token: no
    assert send(access.issue("boss@nscale.com", "Boss", "team-adds-person", secret="x" * 40)).status_code == 401   # wrong secret
    ok = access.issue("boss@nscale.com", "Boss", "team-adds-person", secret=SECRET)
    assert send(ok).json() == {"email": "val.de.lame@nscale.com", "status": "added", "roles": [rid]}
    assert send(ok).json()["status"] == "exists"   # nothing changes for someone already here
    val = next(u for u in c.get("/api/users").json()["users"] if u["email"] == "val.de.lame@nscale.com")
    assert val["roles"] == [rid] and val["name"] == "Val De Lame"

    # Team members from before: added from Settings → People.
    r = c.post("/api/people/from-team-list", headers=H, json={"people": [{"email": "zhao.li@nscale.com", "name": "Zhao Li"},
                                                                        {"email": "val.de.lame@nscale.com", "name": "Val"}]})
    assert [x["status"] for x in r.json()["results"]] == ["added", "exists"]
    add(c, "fay@nscale.com", tools=["restart"])
    fay = TestClient(main.app)
    sign_in(fay, "fay@nscale.com", "a-good-password")
    assert fay.post("/api/people/from-team-list", headers=H, json={"people": []}).status_code == 403


def test_users_ct_gets_users_levels_once(tmp_path):
    """Users - CT began as a clone of Users: roles with Users get the same level on it, once."""
    import json as j, sqlite3
    path = str(tmp_path / "p.db")
    d = db_mod.DB(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO roles (id, name, levels, perms, system) VALUES ('u', 'Users viewer', ?, '[]', 0)", (j.dumps({"users": "view"}),))
    con.execute("DELETE FROM settings WHERE key = 'migrated:users-ct-from-users'")
    con.commit()
    db_mod.DB(path)
    assert {r["id"]: r["levels"] for r in d.roles()}["u"]["users-ct"] == "view"


def test_jira_integration(c, monkeypatch):
    """Settings → Connections → Jira: only for people with Manage integrations; the token is kept sealed."""
    import base64
    import httpx
    from app import main

    def jira(req: httpx.Request):
        good = req.headers.get("authorization") == "Basic " + base64.b64encode(b"it@nscale.com:good-token").decode()
        if req.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"displayName": "IT Bot"}) if good else httpx.Response(401, json={})
        if req.url.path == "/rest/api/3/project/CP":
            return httpx.Response(200, json={"name": "Client Platform"})
        return httpx.Response(404, json={})
    monkeypatch.setattr(main, "jira_client", lambda: httpx.Client(transport=httpx.MockTransport(jira)))
    sign_in(c)
    J = "/api/integrations"
    assert c.get(J).json()["jira"]["connected"] is False   # the first admin has every ability
    body = {"url": "nscale.atlassian.net", "email": "IT@nscale.com", "project": "cp"}
    assert c.put(f"{J}/jira", headers=H, json=body).status_code == 422   # no token yet
    r = c.put(f"{J}/jira", headers=H, json={**body, "token": "good-token"}).json()
    assert r["ok"] and "IT Bot" in r["note"] and "Client Platform" in r["note"]
    assert (r["jira"]["url"], r["jira"]["email"], r["jira"]["project"], r["jira"]["hasToken"]) == ("https://nscale.atlassian.net", "it@nscale.com", "CP", True)
    assert "good-token" not in str(main.db.setting("jira"))   # sealed
    assert c.post(f"{J}/jira/test", headers=H).json()["ok"]
    bad = c.put(f"{J}/jira", headers=H, json={**body, "token": "bad"}).json()
    assert not bad["ok"] and "API token" in bad["error"] and bad["jira"]["lastError"]
    # Someone who manages settings but not integrations can't see it.
    rid = c.post("/api/roles", headers=H, json={"name": "Site", "levels": {}, "perms": ["settings"]}).json()["id"]
    r = c.post("/api/users", headers=H, json={"email": "site.only@nscale.com", "password": "a-good-password", "roles": [rid]}); assert r.status_code == 200, r.text
    sign_in(c, "site.only@nscale.com", "a-good-password")
    assert c.get(J).status_code == 403 and c.delete(f"{J}/jira", headers=H).status_code == 403
    sign_in(c)
    assert c.delete(f"{J}/jira", headers=H).json()["jira"]["connected"] is False

def test_all_users_and_users_fte(tmp_path):
    import json as j, sqlite3
    names = {t["id"]: t["name"] for t in db_mod.TOOLS}
    assert names["users"] == "Users - FTE" and names["all-users"] == "All Users"
    ids = [t["id"] for t in db_mod.TOOLS]
    assert ids.index("all-users") == ids.index("users") - 1 and ids.index("users-ct") == ids.index("users") + 1
    path = str(tmp_path / "p.db")
    d = db_mod.DB(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO roles (id, name, levels, perms, system) VALUES ('u', 'Users viewer', ?, '[]', 0)", (j.dumps({"users": "view"}),))
    con.execute("DELETE FROM settings WHERE key = 'migrated:all-users-from-users'")
    con.commit()
    db_mod.DB(path)
    assert {r["id"]: r["levels"] for r in d.roles()}["u"]["all-users"] == "view"


def test_jira_for_other_services(c, monkeypatch):
    """/internal/jira/*: Device retirement (inventory) reads a ticket and posts to it through the portal's Jira
    connection. Only with a token signed for internal:jira; never a person's, and never without Jira connected."""
    import base64
    import json as j
    import httpx
    from app import main

    seen = []

    def jira(req: httpx.Request):
        assert req.headers.get("authorization") == "Basic " + base64.b64encode(b"it@nscale.com:good-token").decode()
        seen.append((req.method, req.url.path, req.headers.get("x-atlassian-token"), req.content))
        if req.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"displayName": "IT Bot"})
        if req.url.path == "/rest/api/3/issue/ITSD-4821":
            return httpx.Response(200, json={"fields": {
                "summary": "Leaver: Amy Chen", "status": {"name": "In progress", "statusCategory": {"key": "indeterminate"}},
                "issuetype": {"name": "Service request"}, "priority": {"name": "High"}, "assignee": {"displayName": "James Brown"},
                "reporter": {"displayName": "HR Bot"}, "created": "2026-12-01T09:00:00.000+0000", "updated": "2026-12-02T10:00:00.000+0000",
                "duedate": "2026-12-05", "labels": ["leaver"],
                "description": {"type": "doc", "version": 1, "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "Last day "}, {"type": "text", "text": "Friday.", "marks": [{"type": "strong"}]}]},
                    {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "MacBook Pro"}]}]}]}]}}})
        if req.url.path == "/rest/api/3/issue/ITSD-4821/comment":
            return httpx.Response(201, json={"id": "10001"})
        if req.url.path == "/rest/api/3/issue/ITSD-4821/attachments":
            return httpx.Response(200, json=[{"id": "1"}])
        return httpx.Response(404, json={"errorMessages": ["Issue does not exist or you do not have permission to see it."]})
    monkeypatch.setattr(main, "jira_client", lambda: httpx.Client(transport=httpx.MockTransport(jira)))
    svc = {"X-CP-Internal": access.issue("inventory@internal", "Inventory", "internal:jira")}
    person = {"X-CP-User": access.issue("james.brown@nscale.com", "James", "retire", True)}
    c.cookies.clear()
    assert c.get("/internal/jira/issue/ITSD-4821", headers=svc).status_code == 422   # not connected yet
    sign_in(c)
    c.put("/api/integrations/jira", headers=H, json={"url": "nscale.atlassian.net", "email": "it@nscale.com", "token": "good-token"})
    c.cookies.clear()
    assert c.get("/internal/jira/issue/ITSD-4821").status_code == 403
    assert c.get("/internal/jira/issue/ITSD-4821", headers=person).status_code == 403
    wrong = {"X-CP-Internal": access.issue("inventory@internal", "Inventory", "retire")}
    assert c.get("/internal/jira/issue/ITSD-4821", headers=wrong).status_code == 403
    r = c.get("/internal/jira/issue/itsd-4821", headers=svc)
    assert r.json() == {"key": "ITSD-4821", "summary": "Leaver: Amy Chen", "status": "In progress", "url": "https://nscale.atlassian.net/browse/ITSD-4821",
                        "statusCategory": "indeterminate", "type": "Service request", "priority": "High", "assignee": "James Brown",
                        "reporter": "HR Bot", "created": "2026-12-01T09:00:00.000+0000", "updated": "2026-12-02T10:00:00.000+0000",
                        "due": "2026-12-05", "labels": ["leaver"], "description": "Last day Friday.\nMacBook Pro"}
    assert "no ticket ITSD-9" in c.get("/internal/jira/issue/ITSD-9", headers=svc).json()["detail"]
    assert c.get("/internal/jira/issue/not-a-key", headers=svc).status_code == 422
    doc = {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Retired"}]}]}
    assert c.post("/internal/jira/issue/ITSD-4821/comment", headers=svc, json={"body": doc}).json() == {"id": "10001"}
    assert j.loads(seen[-1][3]) == {"body": doc}
    r = c.post("/internal/jira/issue/ITSD-4821/attachments", headers={**svc, "Content-Type": "text/csv", "X-File-Name": "RT-0001 log.csv"},
               content=b"a,b\n1,2\n")
    assert r.json() == {"ok": True}
    assert seen[-1][2] == "no-check" and b'filename="RT-0001-log.csv"' in seen[-1][3] and b"a,b" in seen[-1][3]


def test_dashboard_numbers(c, monkeypatch):
    """The dashboard: Jamf and Intune devices and licences (from the inventory service, for people with Devices), and
    the Jira queue's open, new and closed this week (for everyone)."""
    import json as j
    import httpx
    from app import main

    main._CACHE.clear()
    asked = []

    def stack(req: httpx.Request):
        if req.url.host == "inventory":
            return httpx.Response(200, json={"jamf": {"connected": True, "devices": 214, "computers": 180, "mobiles": 34,
                                                      "licences": {"mac": 250, "mobile": 60}},
                                             "intune": {"connected": True, "devices": 388, "computers": 312, "mobiles": 76,
                                                        "licences": {"total": 200, "used": 152}}})
        if req.url.path == "/rest/api/3/myself":
            return httpx.Response(200, json={"displayName": "IT Bot"})
        if req.url.path == "/rest/api/3/project/CP":
            return httpx.Response(200, json={"name": "Client Platform"})
        if req.url.path == "/rest/api/3/search/approximate-count":
            jql = j.loads(req.content)["jql"]
            asked.append(jql)
            return httpx.Response(200, json={"count": 41 if "!= Done" in jql else 12 if "created" in jql else 9})
        return httpx.Response(404, json={})
    monkeypatch.setattr(main, "jira_client", lambda: httpx.Client(transport=httpx.MockTransport(stack)))
    monkeypatch.setattr(main, "inventory_client", lambda: httpx.Client(transport=httpx.MockTransport(stack)))
    sign_in(c)
    c.delete("/api/integrations/jira", headers=H)   # an earlier test may have left it connected
    d = c.get("/api/dashboard").json()
    assert d["devices"]["jamf"]["devices"] == 214 and d["devices"]["intune"]["licences"]["used"] == 152
    assert d["jira"] == {"connected": False}
    c.put("/api/integrations/jira", headers=H, json={"url": "nscale.atlassian.net", "email": "it@nscale.com", "project": "CP", "token": "t"})
    d = c.get("/api/dashboard").json()["jira"]
    assert (d["open"]["count"], d["new"]["count"], d["closed"]["count"]) == (41, 12, 9)
    assert d["since"] == main.week_start() and f'created >= "{d["since"]}"' in asked[1]
    assert d["open"]["link"].startswith("https://nscale.atlassian.net/issues/?jql=project%20%3D")
    c.get("/api/dashboard")
    assert len(asked) == 3   # kept for a few minutes
    # Someone without Devices sees the queue but not the devices.
    add(c, "dash.pat@nscale.com", ["projects"])
    sign_in(c, "dash.pat@nscale.com", "a-good-password")
    d = c.get("/api/dashboard").json()
    assert "devices" not in d and d["jira"]["open"]["count"] == 41
    c.cookies.clear()
    assert c.get("/api/dashboard").status_code == 401


def test_guide_for_everyone_signed_in(c):
    """Using this App: under Knowledge in the sidebar, for everyone signed in, whatever their roles."""
    c.cookies.clear()
    assert c.get("/guide", follow_redirects=False).headers["location"] == "/login?next=/guide"
    sign_in(c)
    assert add(c, "no.tools@nscale.com", tools=()).status_code == 200
    sign_in(c, "no.tools@nscale.com", "a-good-password")
    for path in ("/guide", "/guide/"):
        r = c.get(path)
        assert r.status_code == 200 and "<title>Using this App" in r.text
    nav = c.get("/static/nav.js").text
    assert "'/guide'" in nav and "'Using this App'" in nav and "'Knowledge'" in nav
