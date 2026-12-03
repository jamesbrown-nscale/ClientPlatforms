"""Knowledge base: spaces, drafts and publishing, versions, pictures, cleaning, search, the tree, links,
comments and feedback, templates, the recycle bin, and importing Word, web pages and Confluence."""
import io
import zipfile

import pytest
from fastapi.testclient import TestClient

import tests.test_projects as base  # noqa: F401  (sets the test environment first)
from app import access, kb, kbhtml, main, store as store_mod

SECRET = base.SECRET
H = {"X-Requested-With": "nscale-admin"}


def _png() -> bytes:
    import struct
    import zlib
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))   # noqa: E731
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" + b"\xff\x00\x00" * 2 + b"\x00" + b"\x00\x00\xff" * 2)) + chunk(b"IEND", b""))


PNG = _png()


def who(email, level="edit"):
    return {**H, "x-cp-user": access.issue(email, access.display_name(email), "kb", level == "admin", secret=SECRET, level=level)}


ADMIN, AMY, VIC = who("boss@nscale.com", "admin"), who("amy.chen@nscale.com"), who("vic@nscale.com", "view")


@pytest.fixture
def c(tmp_path, monkeypatch):
    s = store_mod.Store(str(tmp_path / "t.db"))
    monkeypatch.setattr(main, "store", s)
    for m in (main.tasks, main.team, main.inbox, kb):
        m.setup(s, main.STATIC)
    with TestClient(main.app) as client:
        yield client


def space(c, name="Endpoints"):
    r = c.post("/kb/api/spaces", headers=ADMIN, json={"name": name, "description": "Macs and PCs", "icon": "laptop"})
    assert r.status_code == 200, r.text
    return r.json()["id"]


def article(c, sid, title="Enrol a Mac", body="<p>Open Self Service.</p>", publish=True, headers=AMY, **kw):
    aid = c.post("/kb/api/articles", headers=headers, json={"spaceId": sid, "title": title, **kw}).json()["id"]
    assert c.put(f"/kb/api/articles/{aid}/draft", headers=headers, json={"title": title, "body": body}).status_code == 200
    if publish:
        r = c.post(f"/kb/api/articles/{aid}/publish", headers=headers, json={"note": "First go"})
        assert r.status_code == 200, r.text
    return aid


def test_permissions_and_drafts(c):
    assert c.post("/kb/api/spaces", headers=AMY, json={"name": "X"}).status_code == 403          # spaces are for admins
    sid = space(c)
    assert c.post("/kb/api/articles", headers=VIC, json={"spaceId": sid, "title": "No"}).status_code == 403   # readers can't write
    aid = article(c, sid, publish=False)
    assert c.get(f"/kb/api/articles/{aid}", headers=VIC).status_code == 404                     # a draft is for editors
    assert c.get("/kb/api/tree", headers=VIC, params={"space": sid}).json()["articles"] == []
    assert c.get("/kb/api/spaces", headers=VIC).json()["spaces"][0]["articles"] == 0
    a = c.get(f"/kb/api/articles/{aid}", headers=AMY).json()
    assert not a["published"] and a["draft"]["body"] == "<p>Open Self Service.</p>"

    c.post(f"/kb/api/articles/{aid}/publish", headers=AMY, json={})
    a = c.get(f"/kb/api/articles/{aid}", headers=VIC, params={"view": True}).json()
    assert a["published"] and a["version"] == 1 and "draft" not in a and a["reviewBy"]          # reviewed in 6 months
    # Editing makes a draft; readers keep seeing what was published until it's published again.
    c.put(f"/kb/api/articles/{aid}/draft", headers=AMY, json={"title": "Enrol a Mac in Jamf", "body": "<p>New steps.</p>"})
    assert c.get(f"/kb/api/articles/{aid}", headers=VIC).json()["body"] == "<p>Open Self Service.</p>"
    assert c.get(f"/kb/api/articles/{aid}", headers=AMY).json()["draft"]["title"] == "Enrol a Mac in Jamf"
    # Someone else's newer draft isn't overwritten.
    base_at = c.get(f"/kb/api/articles/{aid}", headers=AMY).json()["draft"]["at"]
    assert c.put(f"/kb/api/articles/{aid}/draft", headers=ADMIN, json={"title": "T", "body": "<p>x</p>", "base": "2000-01-01T00:00:00Z"}).status_code == 409
    assert c.put(f"/kb/api/articles/{aid}/draft", headers=ADMIN, json={"title": "Enrol a Mac in Jamf", "body": "<p>New steps.</p>", "base": base_at}).status_code == 200
    a = c.post(f"/kb/api/articles/{aid}/publish", headers=ADMIN, json={"note": "Jamf steps"}).json()
    assert a["title"] == "Enrol a Mac in Jamf" and a["version"] == 2 and a["body"] == "<p>New steps.</p>"
    assert c.post(f"/kb/api/articles/{aid}/publish", headers=ADMIN, json={}).status_code == 409   # nothing new

    vs = c.get(f"/kb/api/articles/{aid}/versions", headers=VIC).json()["versions"]
    assert [(v["n"], v["note"]) for v in vs] == [(2, "Jamf steps"), (1, "")]
    assert c.get(f"/kb/api/articles/{aid}/versions/1", headers=VIC).json()["body"] == "<p>Open Self Service.</p>"
    assert c.post(f"/kb/api/articles/{aid}/versions/1/restore", headers=AMY).json()["draft"]["body"] == "<p>Open Self Service.</p>"
    assert c.delete(f"/kb/api/articles/{aid}/draft", headers=AMY).status_code == 200
    assert "draft" not in c.get(f"/kb/api/articles/{aid}", headers=AMY).json()


def test_cleaning():
    dirty = ('<p onclick="x()">Hi <script>alert(1)</script><a href="javascript:alert(1)">bad</a> <a href="https://ok.example">ok</a>'
             '<a href="/kb/#/a/abc">inside</a></p><img src="https://evil.example/x.png"><img src="data:image/png;base64,AA">'
             '<figure class="kb-img evil" data-width="50" style="width: 50%; position: fixed"><img src="/kb/api/files/' + "a" * 32 + '/x.png"><figcaption>Cap</figcaption></figure>'
             '<div class="kb-callout" data-kind="warning"><p>Careful</p></div><span style="color: #B42318; background: url(x)">red</span>'
             '<ul data-type="taskList"><li data-type="taskItem" data-checked="true"><label><input type="checkbox" checked></label><div><p>Done</p></div></li></ul>'
             '<pre><code class="language-bash">sudo jamf policy</code></pre><iframe src="https://x"></iframe><style>body{}</style>')
    out = kbhtml.clean(dirty)
    for bad in ("onclick", "script", "javascript:", "evil", "data:image", "position", "iframe", "url(", "<style"):
        assert bad not in out, bad
    for good in ('href="https://ok.example"', 'href="/kb/#/a/abc"', 'class="kb-img"', 'style="width: 50%"', 'data-kind="warning"',
                 'style="color: #B42318"', 'data-checked="true"', 'class="language-bash"', "<figcaption>Cap</figcaption>"):
        assert good in out, good
    assert kbhtml.text_of(out).startswith("Hi")


def test_pictures_and_files(c):
    sid = space(c)
    aid = article(c, sid, publish=False)
    r = c.post(f"/kb/api/articles/{aid}/files", headers={**AMY, "Content-Type": "image/png", "X-File-Name": "screen%20shot.png"}, content=PNG)
    assert r.status_code == 200, r.text
    f = r.json()
    assert f["type"] == "image/png" and f["url"].startswith(f"/kb/api/files/{f['id']}/screen")
    # A "picture" that isn't one (an SVG could carry script) is kept as a download, never shown inline.
    svg = c.post(f"/kb/api/articles/{aid}/files", headers={**AMY, "Content-Type": "image/svg+xml", "X-File-Name": "x.svg"}, content=b"<svg onload=alert(1)>").json()
    assert svg["type"] == "application/octet-stream"
    g = c.get(svg["url"], headers=AMY)
    assert g.headers["content-type"] == "application/octet-stream" and g.headers["content-disposition"].startswith("attachment")
    # Files in an unpublished article are for editors.
    assert c.get(f["url"], headers=VIC).status_code == 404
    body = f'<figure class="kb-img" data-width="60"><img src="{f["url"]}"><figcaption>Self Service</figcaption></figure>'
    c.put(f"/kb/api/articles/{aid}/draft", headers=AMY, json={"title": "Enrol", "body": body})
    c.post(f"/kb/api/articles/{aid}/publish", headers=AMY, json={})
    g = c.get(f["url"], headers=VIC)
    assert g.status_code == 200 and g.content == PNG and g.headers["content-type"] == "image/png" and "sandbox" in g.headers["content-security-policy"]
    assert c.post(f"/kb/api/articles/{aid}/files", headers=VIC, content=PNG).status_code == 403


def test_search_tree_move_and_bin(c):
    s1, s2 = space(c), space(c, "Security")
    a = article(c, s1, "FileVault key recovery", "<p>Find the personal recovery key in Jamf Pro.</p>")
    b = article(c, s1, "Escrow keys", "<p>Keys are escrowed on enrolment.</p>")
    d = article(c, s1, "Draft only", "<p>recovery secrets</p>", publish=False)
    c.patch(f"/kb/api/articles/{b}", headers=AMY, json={"tags": ["FileVault", "macOS", "filevault"]})
    hits = c.get("/kb/api/search", headers=VIC, params={"q": "recover"}).json()["results"]
    assert [h["id"] for h in hits] == [a] and "[[recovery]]" in hits[0]["snippet"]           # prefix match, readers don't see drafts
    assert {h["id"] for h in c.get("/kb/api/search", headers=AMY, params={"q": "draft"}).json()["results"]} == {d}   # editors find drafts by title
    assert c.get("/kb/api/search", headers=VIC, params={"q": "macos"}).json()["results"][0]["tags"] == ["FileVault", "macOS"]

    # b under a, then a (and b with it) into Security.
    assert c.post(f"/kb/api/articles/{a}/move", headers=AMY, json={"spaceId": s1, "parentId": b}).status_code == 200
    assert c.post(f"/kb/api/articles/{b}/move", headers=AMY, json={"spaceId": s1, "parentId": a}).status_code == 422   # not under itself
    c.post(f"/kb/api/articles/{b}/move", headers=AMY, json={"spaceId": s2})
    assert {x["id"] for x in c.get("/kb/api/tree", headers=AMY, params={"space": s2}).json()["articles"]} == {a, b}
    assert c.get(f"/kb/api/articles/{a}", headers=AMY).json()["crumbs"] == [{"id": b, "title": "Escrow keys", "folder": False}]

    # Deleting b takes a with it, into the bin; restoring puts both back, searchable again.
    assert c.delete(f"/kb/api/articles/{b}", headers=VIC).status_code == 403
    assert c.delete(f"/kb/api/articles/{b}", headers=AMY).json() == {"deleted": 2}
    assert c.get(f"/kb/api/articles/{a}", headers=AMY).status_code == 404
    assert c.get("/kb/api/search", headers=AMY, params={"q": "recovery key"}).json()["results"] == []
    assert c.get("/kb/api/bin", headers=AMY).status_code == 403
    items = c.get("/kb/api/bin", headers=ADMIN).json()["items"]
    assert [i["label"] for i in items] == ["Escrow keys"] and "with 1 under it" in items[0]["context"]
    assert c.post(f"/kb/api/bin/{items[0]['id']}/restore", headers=ADMIN).status_code == 200
    assert [h["id"] for h in c.get("/kb/api/search", headers=VIC, params={"q": "personal recovery"}).json()["results"]] == [a]


def test_links_comments_feedback_templates_home(c):
    sid = space(c)
    a = article(c, sid, "FileVault key recovery")
    assert c.post(f"/kb/api/articles/{a}/links", headers=AMY, json={"kind": "platform", "ref": "mac"}).status_code == 200
    c.post(f"/kb/api/articles/{a}/links", headers=AMY, json={"kind": "user", "ref": "Jane.Doe@nscale.com"})
    c.post(f"/kb/api/articles/{a}/links", headers=AMY, json={"kind": "device", "ref": "mbp-jdoe"})
    assert c.post(f"/kb/api/articles/{a}/links", headers=AMY, json={"kind": "user", "ref": "nope"}).status_code == 422
    assert c.post(f"/kb/api/articles/{a}/links", headers=VIC, json={"kind": "platform", "ref": "Mac"}).status_code == 403
    got = c.get("/kb/api/linked", headers=VIC, params={"user": "jane.doe@nscale.com", "device": "MBP-JDOE", "platform": "Mac"}).json()["articles"]
    assert len(got) == 1 and got[0]["id"] == a and len(got[0]["why"]) == 3 and got[0]["url"] == f"/kb/#/a/{a}"
    assert c.get("/kb/api/linked", headers=VIC, params={"platform": "Windows"}).json()["articles"] == []

    c.post(f"/kb/api/articles/{a}/comments", headers=VIC, json={"body": "Does this work on Sonoma?"})
    x = c.post(f"/kb/api/articles/{a}/feedback", headers=VIC, json={"helpful": False, "note": "Needs a screenshot"}).json()
    assert x["feedback"]["no"] == 1 and x["feedback"]["mine"] is False and x["feedback"]["notes"] == []   # readers don't see the notes
    amy = c.get(f"/kb/api/articles/{a}", headers=AMY).json()
    assert amy["feedback"]["notes"][0]["note"] == "Needs a screenshot" and amy["comments"][0]["body"] == "Does this work on Sonoma?"
    cid = amy["comments"][0]["id"]
    assert c.delete(f"/kb/api/comments/{cid}", headers=AMY).status_code == 403                   # not hers
    assert c.delete(f"/kb/api/comments/{cid}", headers=VIC).status_code == 200
    # The owner (Amy, who wrote it) is told about comments and feedback.
    inbox = c.get("/inbox/api/notifications", headers={**H, "x-cp-user": access.issue("amy.chen@nscale.com", "Amy", "inbox", secret=SECRET)}).json()
    assert {n["kind"] for n in inbox["notifications"]} >= {"kb_comment", "kb_feedback"}

    tpls = c.get("/kb/api/templates", headers=VIC).json()["templates"]
    assert [t["name"] for t in tpls][:4] == ["How-to", "Troubleshooting", "Runbook", "New starter guide"]
    b = c.post("/kb/api/articles", headers=AMY, json={"spaceId": sid, "title": "Rotate keys", "templateId": tpls[2]["id"]}).json()["id"]
    assert "Roll back" in c.get(f"/kb/api/articles/{b}", headers=AMY).json()["draft"]["body"]
    assert c.post("/kb/api/templates", headers=AMY, json={"name": "Key recovery", "fromArticle": a}).status_code == 200
    assert c.delete(f"/kb/api/templates/{tpls[0]['id']}", headers=AMY).status_code == 403

    c.patch(f"/kb/api/articles/{a}", headers=AMY, json={"reviewBy": "2020-01-01"})
    h = c.get("/kb/api/home", headers=AMY).json()
    assert h["total"] == 1 and h["review"][0]["stale"] and h["unhelpful"][0]["id"] == a and h["drafts"][0]["id"] == b
    assert c.post(f"/kb/api/articles/{a}/reviewed", headers=AMY).json()["stale"] is False
    assert "review" not in c.get("/kb/api/home", headers=VIC).json() or c.get("/kb/api/home", headers=VIC).json()["review"] == []


def test_import_word_html_confluence(c):
    import docx
    sid = space(c)
    d = docx.Document()
    d.add_heading("Laptop refresh", 0)
    d.add_heading("Before you start", 1)
    p = d.add_paragraph("You need ")
    p.add_run("admin rights").bold = True
    d.add_paragraph("Back up", style="List Bullet")
    d.add_paragraph("Wipe", style="List Number")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text, t.cell(1, 0).text, t.cell(1, 1).text = "Model", "Years", "MacBook Pro", "4"
    d.add_picture(io.BytesIO(PNG))
    buf = io.BytesIO()
    d.save(buf)
    r = c.post(f"/kb/api/import?space={sid}", headers={**AMY, "X-File-Name": "refresh.docx"}, content=buf.getvalue())
    assert r.status_code == 200, r.text
    made = r.json()["articles"]
    assert made[0]["title"] == "Laptop refresh"
    body = c.get(f"/kb/api/articles/{made[0]['id']}", headers=AMY).json()["draft"]["body"]
    for bit in ("<h1>Before you start</h1>", "<strong>admin rights</strong>", "<ul><li><p>Back up</p></li></ul>", "<ol><li><p>Wipe</p></li></ol>",
                "<th><p>Model</p></th>", 'class="kb-img"', 'src="/kb/api/files/'):
        assert bit in body, bit

    page = (b'<html><head><title>IT : VPN setup</title></head><body><div id="main-content"><p>Install the client.</p>'
            b'<div class="confluence-information-macro confluence-information-macro-warning"><div class="confluence-information-macro-body"><p>Not on guest wifi</p></div></div>'
            b'<pre class="syntaxhighlighter-pre" data-syntaxhighlighter-params="brush: bash">sudo vpn up</pre><script>x</script></div></body></html>')
    r = c.post(f"/kb/api/import?space={sid}", headers={**AMY, "X-File-Name": "vpn.html"}, content=page).json()["articles"][0]
    assert r["title"] == "VPN setup"
    body = c.get(f"/kb/api/articles/{r['id']}", headers=AMY).json()["draft"]["body"]
    assert 'data-kind="danger"' in body and '<code class="language-bash">sudo vpn up</code>' in body and "script" not in body

    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("IT/index.html", '<ul><li><a href="Home_1.html">Home</a><ul><li><a href="Child_2.html">Child</a></li></ul></li></ul>')
        zf.writestr("IT/Home_1.html", '<title>IT : Home</title><div id="main-content"><p>Welcome</p><img src="attachments/1/shot.png"></div>')
        zf.writestr("IT/Child_2.html", '<title>IT : Child</title><div id="main-content"><p>See <a href="attachments/2/guide.pdf">the guide</a></p></div>')
        zf.writestr("IT/attachments/1/shot.png", PNG)
        zf.writestr("IT/attachments/2/guide.pdf", b"%PDF-1.4 test")
    r = c.post(f"/kb/api/import?space={sid}", headers={**AMY, "X-File-Name": "IT.zip"}, content=z.getvalue()).json()["articles"]
    assert [x["title"] for x in r] == ["Home", "Child"]
    home, child = (c.get(f"/kb/api/articles/{x['id']}", headers=AMY).json() for x in r)
    assert child["parentId"] == home["id"]
    assert 'src="/kb/api/files/' in home["draft"]["body"] and 'class="kb-file"' in child["draft"]["body"]
    assert c.post(f"/kb/api/import?space={sid}", headers={**AMY, "X-File-Name": "x.exe"}, content=b"MZ").status_code == 422


def test_keep_a_page_with_its_design(c):
    sid = space(c)
    page = (b'<!doctype html><html><head><title>Mac Migration Routes</title><style>.card > h2 { color: #2D6A4F; }</style>'
            b'<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans"><link rel="stylesheet" href="https://evil.example/x.css">'
            b'<meta http-equiv="refresh" content="0;url=https://evil.example"><script>alert(1)</script></head>'
            b'<body><div class="card" onclick="steal()"><h2>Legacy A</h2><p>JumpCloud installed manually</p>'
            b'<a href="javascript:alert(1)">x</a><a href="https://apple.com">ABM</a><iframe src="https://evil.example"></iframe></div></body></html>')
    r = c.post(f"/kb/api/import?space={sid}&keep=true", headers={**AMY, "X-File-Name": "routes.html"}, content=page)
    assert r.status_code == 200, r.text
    a = r.json()["articles"][0]
    assert a["title"] == "Mac Migration Routes"
    body = c.get(f"/kb/api/articles/{a['id']}", headers=AMY).json()["draft"]["body"]
    assert body.startswith('<div class="kb-embed" data-src="/kb/api/embed/') and 'data-title="Mac Migration Routes"' in body
    src = body.split('data-src="')[1].split('"')[0]
    g = c.get(src, headers=AMY)
    html = g.text
    assert g.headers["content-type"].startswith("text/html") and "default-src 'none'" in g.headers["content-security-policy"]
    assert ".card > h2 { color: #2D6A4F; }" in html and "fonts.googleapis.com" in html          # its design stays
    for bad in ("<script", "onclick", "javascript:", "<iframe", "evil.example", "http-equiv"):
        assert bad not in html, bad
    assert 'target="_blank"' in html
    assert c.get(src, headers=VIC).status_code == 404                                           # a draft's page is for editors
    c.post(f"/kb/api/articles/{a['id']}/publish", headers=AMY, json={})
    assert c.get(src, headers=VIC).status_code == 200
    assert [x["id"] for x in c.get("/kb/api/search", headers=VIC, params={"q": "jumpcloud manually"}).json()["results"]] == [a["id"]]
    # Pasted into an article from the editor, too; only our own pages can be framed.
    up = c.post(f"/kb/api/articles/{a['id']}/embed", headers={**AMY, "X-File-Name": "x.html"}, content=b"<p>Hello</p>").json()
    assert up["url"].startswith("/kb/api/embed/")
    assert "data-src" not in kbhtml.clean('<div class="kb-embed" data-src="https://evil.example/x"></div>')


def test_folders(c):
    sid = space(c)
    assert c.post("/kb/api/folders", headers=VIC, json={"spaceId": sid, "name": "Macs"}).status_code == 403
    assert c.post("/kb/api/folders", headers=AMY, json={"spaceId": sid, "name": " "}).status_code == 422
    macs = c.post("/kb/api/folders", headers=AMY, json={"spaceId": sid, "name": "Macs"}).json()["id"]
    assert c.post("/kb/api/folders", headers=AMY, json={"spaceId": sid, "name": "macs"}).status_code == 409   # same name, same place
    jamf = c.post("/kb/api/folders", headers=AMY, json={"spaceId": sid, "parentId": macs, "name": "Jamf"}).json()["id"]
    empty = c.post("/kb/api/folders", headers=AMY, json={"spaceId": sid, "name": "Later"}).json()["id"]
    a1 = article(c, sid, "Enrol a Mac", parentId=jamf)
    a2 = article(c, sid, "Draft only", parentId=jamf, publish=False)

    # A folder has no text: it can't be drafted, published, commented on or linked.
    assert c.put(f"/kb/api/articles/{macs}/draft", headers=AMY, json={"title": "x", "body": "<p>x</p>"}).status_code == 422
    assert c.post(f"/kb/api/articles/{macs}/comments", headers=AMY, json={"body": "hi"}).status_code == 422

    # Editors see every folder; readers see only folders that hold something published.
    t = {a["id"]: a for a in c.get(f"/kb/api/tree?space={sid}", headers=AMY).json()["articles"]}
    assert t[macs]["folder"] and t[jamf]["parentId"] == macs and t[a1]["parentId"] == jamf and empty in t and a2 in t
    t = {a["id"]: a for a in c.get(f"/kb/api/tree?space={sid}", headers=VIC).json()["articles"]}
    assert set(t) == {macs, jamf, a1} and t[a1]["parentId"] == jamf
    f = c.get(f"/kb/api/articles/{jamf}", headers=VIC).json()
    assert f["folder"] and [x["id"] for x in f["children"]] == [a1] and f["crumbs"] == [{"id": macs, "title": "Macs", "folder": True}]
    assert c.get(f"/kb/api/articles/{a1}", headers=VIC).json()["crumbs"][-1]["title"] == "Jamf"

    # Folders don't count as articles, and aren't in search, titles or home.
    sp = next(s for s in c.get("/kb/api/spaces", headers=AMY).json()["spaces"] if s["id"] == sid)
    assert sp["articles"] == 2
    assert c.get("/kb/api/spaces", headers=VIC).json()["spaces"][0]["articles"] == 1
    assert not c.get("/kb/api/search?q=jamf", headers=AMY).json()["results"]
    assert not c.get("/kb/api/titles?q=macs", headers=AMY).json()["articles"]
    assert c.get("/kb/api/home", headers=AMY).json()["total"] == 1

    # Rename, move a folder into another, and import into one.
    assert c.patch(f"/kb/api/folders/{jamf}", headers=AMY, json={"name": "Jamf Pro"}).json()["title"] == "Jamf Pro"
    assert c.patch(f"/kb/api/folders/{a1}", headers=AMY, json={"name": "x"}).status_code == 422
    assert c.post(f"/kb/api/articles/{macs}/move", headers=AMY, json={"spaceId": sid, "parentId": jamf}).status_code == 422   # not into itself
    c.post(f"/kb/api/articles/{empty}/move", headers=AMY, json={"spaceId": sid, "parentId": macs})
    r = c.post(f"/kb/api/import?space={sid}&parent={empty}", headers={**AMY, "X-File-Name": "page.html"},
               content=b"<html><title>Wi-Fi</title><body><h1>Wi-Fi</h1><p>Join it.</p></body></html>")
    assert r.status_code == 200, r.text
    assert c.get(f"/kb/api/articles/{r.json()['articles'][0]['id']}", headers=AMY).json()["parentId"] == empty

    # Deleting a folder takes everything in it to the recycle bin.
    assert c.delete(f"/kb/api/articles/{macs}", headers=AMY).json()["deleted"] == 6
    assert c.get(f"/kb/api/tree?space={sid}", headers=AMY).json()["articles"] == []


def test_github_links(c):
    sid = space(c)
    aid = article(c, sid)
    add = lambda ref: c.post(f"/kb/api/articles/{aid}/links", headers=AMY, json={"kind": "github", "ref": ref})   # noqa: E731
    assert add("not a repo").status_code == 422
    assert add("https://gitlab.com/a/b").status_code == 422
    for ref in ("jamesbrown-nscale/ClientPlatforms", "https://github.com/nscale/mac-scripts.git/", "github.com/nscale/mac-scripts/pull/42",
                "https://github.com/nscale/mac-scripts/blob/main/enrol.sh#L10", "https://github.com/nscale/mac-scripts/issues/7?x=1"):
        assert add(ref).status_code == 200, ref
    links = {x["ref"]: x["label"] for x in c.get(f"/kb/api/articles/{aid}", headers=VIC).json()["links"] if x["kind"] == "github"}
    assert links == {
        "https://github.com/jamesbrown-nscale/ClientPlatforms": "jamesbrown-nscale/ClientPlatforms",
        "https://github.com/nscale/mac-scripts": "nscale/mac-scripts",
        "https://github.com/nscale/mac-scripts/pull/42": "nscale/mac-scripts PR #42",
        "https://github.com/nscale/mac-scripts/blob/main/enrol.sh#L10": "nscale/mac-scripts · enrol.sh",
        "https://github.com/nscale/mac-scripts/issues/7": "nscale/mac-scripts#7"}
    r = c.delete(f"/kb/api/articles/{aid}/links", headers=AMY, params={"kind": "github", "ref": "https://github.com/nscale/mac-scripts"})
    assert len([x for x in r.json()["links"] if x["kind"] == "github"]) == 4
