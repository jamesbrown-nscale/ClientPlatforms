/* Settings → Connections: what Device retirement signs in to (Okta, CrowdStrike, Patch Manager Plus, and the
 * Jamf and Intune clients that wipe and delete), and the Okta group leavers are taken out of.
 *
 * Served by the inventory service at /retire/static/retire-connections.js and shown in the portal's
 * Settings → Connections tab:  window.cpRetireConnections.mount(element)
 * Reads and saves /retire/api/connections (Device retirement admins only). Secrets go one way.
 */
(() => {
  const API = '/retire/api/connections';
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const when = s => s ? new Date(s).toLocaleString(undefined, { dateStyle: 'medium', timeStyle: 'short' }) : '';
  const ICON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg>';
  const SECRET = ['secret', 'Client secret'];
  const INFO = {
    okta: {
      title: 'Okta', does: 'Checks the leaver\'s account is suspended or deprovisioned, deletes their devices, and takes them out of a group',
      fields: [['url', 'Okta address', 'https://yourcompany.okta.com', 'text']], secret: ['secret', 'API token'],
      where: 'an Okta API token does what the admin who made it can: give that admin a custom role with these (Security → Administrators → Roles)',
      perms: [
        ['<code>View users and their details</code>', 'Checks the leaver\'s account is suspended or deprovisioned, before anything changes and again before each change', ['Device retirement']],
        ['<code>Manage devices</code>', 'Deactivates and deletes the leaver\'s Okta devices (Okta Verify)', ['Device retirement']],
        ['<code>View groups and their details</code>', 'Finds the group to pick below', ['Device retirement']],
        ['<code>Manage group membership</code>', 'Takes the leaver out of that group. Scope the role\'s resource set to just that group', ['Device retirement']],
      ],
      help: `<ol><li>In the Okta admin console, go to <b>Security → API → Tokens → Create token</b>, signed in as an admin who can
        read users, manage devices, and manage the members of the group below (a custom admin role with those, or Super Admin).</li>
        <li>Paste the address and the token here. Okta tokens act as the admin who made them, and stop working if that admin is deactivated.</li>
        <li>Once it's connected, pick the group leavers are taken out of (the Intune licence group). It must be one people are
        added to directly: Okta won't remove someone a group rule put there.</li></ol>`,
    },
    crowdstrike: {
      title: 'CrowdStrike Falcon', does: 'Hides the host',
      where: 'API scopes on the Falcon API client',
      perms: [
        ['<code>Hosts: Read</code>', 'Finds the host by serial number, or by name', ['Device retirement']],
        ['<code>Hosts: Write</code>', 'Hides the host', ['Device retirement']],
      ],
      fields: [['cloud', 'Cloud', '', 'select', [['', 'Pick one'], ['us-1', 'US-1'], ['us-2', 'US-2'], ['eu-1', 'EU-1'], ['us-gov-1', 'US-GOV-1']]],
               ['clientId', 'Client ID', '', 'text']], secret: SECRET,
      help: `<ol><li>In Falcon, <b>Support and resources → API clients and keys → Create API client</b>, with <b>Hosts: Read</b> and <b>Hosts: Write</b>.</li>
        <li>Pick the cloud your console is in (the address you sign in at says: falcon.eu-1… is EU-1), and paste the client ID and secret.</li></ol>`,
    },
    pmp: {
      title: 'Patch Manager Plus Cloud', does: 'Removes the computer',
      fields: [['dc', 'Data centre', '', 'select', [['', 'Pick one'], ['us', 'US (zoho.com)'], ['eu', 'EU (zoho.eu)'], ['uk', 'UK (zoho.uk)'], ['in', 'India (zoho.in)'],
               ['ca', 'Canada (zohoone.ca)'],
               ['au', 'Australia (zoho.com.au)'], ['jp', 'Japan (zoho.jp)']]], ['clientId', 'Client ID', '1000.XXXXXXXX', 'text']],
      secret: SECRET, extra: ['refreshToken', 'Refresh token'],
      where: 'scopes on the Zoho Self Client code the refresh token is made from (comma separated)',
      perms: [
        ['<code>PatchManagerPlusCloud.Common.READ</code>', 'Signs in and lists computers', ['Device retirement']],
        ['<code>PatchManagerPlusCloud.SOM.READ</code>', 'Finds the leaver\'s computer by name', ['Device retirement']],
        ['<code>PatchManagerPlusCloud.SOM.UPDATE</code>', 'Removes the computer from Patch Manager Plus', ['Device retirement']],
      ],
      help: `<ol><li>In the Zoho API Console for your data centre (api-console.zoho.uk, .eu, .com …: the one you sign in to Patch Manager Plus through), make a <b>Self Client</b>.</li>
        <li>Under <b>Generate Code</b>, use the scopes <b>PatchManagerPlusCloud.Common.READ,PatchManagerPlusCloud.SOM.READ,PatchManagerPlusCloud.SOM.UPDATE</b>, then swap the code
        for a refresh token (POST /oauth/v2/token with grant_type=authorization_code).</li>
        <li>Paste the client ID, client secret and refresh token here.</li></ol>`,
    },
  };
  const css = `
  .rx .card { background: #FDFFF8; border: 1px solid #E1EAF9; border-radius: 14px; padding: 22px 24px; margin-bottom: 20px; }
  .rx .top { display: flex; gap: 14px; align-items: flex-start; }
  .rx .logo { width: 40px; height: 40px; border-radius: 10px; background: #E1EAF9; color: #0F41F3; display: grid; place-items: center; flex-shrink: 0; }
  .rx .logo svg { width: 22px; height: 22px; }
  .rx h2 { font-size: 17px; font-weight: 600; margin: 0; display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .rx .sub { color: #3B404E; margin: 2px 0 0; }
  .rx .st { display: inline-block; font-size: 12px; font-weight: 600; padding: 2px 10px; border-radius: 11px; background: #ECEEF3; color: #3B404E; }
  .rx .st.ok { background: #D6FAEE; color: #006B4A; } .rx .st.err { background: #FDECEC; color: #B42318; }
  .rx .status { margin: 14px 0 0; padding: 10px 12px; border-radius: 8px; background: #F3F5FB; color: #3B404E; font-size: 13px; }
  .rx .status.err { background: #FDECEC; color: #B42318; }
  .rx .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; max-width: 760px; }
  .rx label.l { display: block; font-weight: 600; margin: 14px 0 6px; }
  .rx input, .rx select { width: 100%; height: 40px; background: #fff; border: 1px solid #C1CFF7; border-radius: 8px; padding: 0 12px; outline: none; font: inherit; box-sizing: border-box; }
  .rx input:focus, .rx select:focus { border-color: #0F41F3; box-shadow: 0 0 0 3px rgba(15,65,243,.12); }
  .rx .hint { color: #3B404E; font-size: 12.5px; margin-top: 4px; }
  .rx .row { display: flex; gap: 10px; align-items: center; margin-top: 18px; flex-wrap: wrap; } .rx .row .sp { flex: 1; }
  .rx details { margin-top: 16px; border-top: 1px solid #E1EAF9; padding-top: 12px; color: #3B404E; }
  .rx summary { cursor: pointer; font-weight: 600; color: #0F41F3; }
  .rx details ol { margin: 10px 0 0; padding-left: 20px; } .rx details li { margin: 4px 0; }
  .rx .note { border-radius: 8px; padding: 10px 12px; margin-top: 14px; } .rx .note.ok { background: #D6FAEE; color: #006B4A; } .rx .note.err { background: #FDECEC; color: #B42318; }
  .rx h3.cxh { font-size: 13px; font-weight: 700; letter-spacing: .06em; text-transform: uppercase; color: #3B404E; margin: 30px 0 10px; }
  .rx .intro { color: #3B404E; margin: -4px 0 18px; }
  .rx .group { margin-top: 16px; padding: 14px 16px; border: 1px solid #E1EAF9; border-radius: 10px; background: #F3F5FB; max-width: 760px; }
  .rx .gres { margin-top: 8px; display: flex; flex-direction: column; gap: 4px; }
  .rx .gres button { text-align: left; background: #fff; border: 1px solid #E1EAF9; border-radius: 8px; padding: 8px 12px; cursor: pointer; font: inherit; }
  .rx .gres button:hover { border-color: #0F41F3; }
  @media (max-width: 700px) { .rx .grid { grid-template-columns: 1fr; } }
  .rx .perms { margin: 16px 0 4px; border: 1px solid #E1EAF9; border-radius: 10px; overflow: hidden; max-width: 960px; }
  .rx .perms h4 { margin: 0; padding: 10px 14px; font-size: 13px; font-weight: 700; background: #F3F5FB; border-bottom: 1px solid #E1EAF9; }
  .rx .perms h4 span { font-weight: 400; color: #3B404E; }
  .rx .perms table { width: 100%; border-collapse: collapse; font-size: 13px; }
  .rx .perms th { text-align: left; font-size: 11.5px; text-transform: uppercase; letter-spacing: .05em; color: #3B404E; font-weight: 600; padding: 8px 14px; border-bottom: 1px solid #E1EAF9; }
  .rx .perms td { padding: 8px 14px; border-bottom: 1px solid #EEF2FA; vertical-align: top; }
  .rx .perms tr:last-child td { border-bottom: 0; }
  .rx .perms td:first-child { font-weight: 600; white-space: nowrap; }
  .rx .perms code { font: 12.5px ui-monospace, Menlo, Consolas, monospace; font-weight: 500; }
  .rx .perms .by { display: inline-block; font-size: 11.5px; font-weight: 600; padding: 1px 8px; border-radius: 10px; background: #E1EAF9; color: #0B34C8; white-space: nowrap; margin: 1px 4px 1px 0; }
  .rx .perms .by.r { background: #FDECEC; color: #B42318; }
  @media (max-width: 700px) { .rx .perms td:first-child { white-space: normal; } }`;

  // The permissions a connection needs, what each is for and which tool uses it: [[name, why, [tools]], …]
  function perms(list, where) {
    if (!list || !list.length) return '';
    const tag = t => `<span class="by${t === 'Device retirement' ? ' r' : ''}">${t}</span>`;
    return `<div class="perms"><h4>Permissions it needs <span>· ${where}</span></h4><table>
      <thead><tr><th>Permission</th><th>What it's for</th><th>Used by</th></tr></thead>
      <tbody>${list.map(([p, why, by]) => `<tr><td>${p}</td><td>${why}</td><td>${(by || []).map(tag).join('')}</td></tr>`).join('')}</tbody></table></div>`;
  }


  async function api(path, opts = {}) {
    const res = await fetch(path, { ...opts, cache: 'no-store', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'nscale-admin', ...(opts.headers || {}) } });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const d = data.detail;
      throw new Error(Array.isArray(d) ? d.map(x => (x.msg || '').replace(/^Value error, /, '')).join('; ') : (d || res.statusText));
    }
    return data;
  }

  let ROOT, ITEMS = [];
  const NOTE = {};

  const badge = c => !c.connected ? '<span class="st">Not connected</span>' : c.lastError ? '<span class="st err">Not working</span>'
    : c.lastOk ? '<span class="st ok">Connected</span>' : '<span class="st">Not checked yet</span>';

  function field(c, [k, label, ph, type, opts]) {
    const id = `rx-${c.kind}-${k}`;
    if (type === 'select') {
      return `<div><label class="l" for="${id}">${label}</label><select id="${id}" data-k="${k}">${opts.map(([v, t]) =>
        `<option value="${v}" ${c[k] === v ? 'selected' : ''}>${t}</option>`).join('')}</select></div>`;
    }
    return `<div><label class="l" for="${id}">${label}</label><input id="${id}" data-k="${k}" type="text" placeholder="${esc(ph)}" value="${esc(c[k] || '')}" autocomplete="off" spellcheck="false"></div>`;
  }

  function secretField(c, [k, label], saved) {
    return `<div><label class="l" for="rx-${c.kind}-${k}">${label}</label>
      <input id="rx-${c.kind}-${k}" data-k="${k}" type="password" autocomplete="new-password" placeholder="${saved ? 'Saved: leave blank to keep it' : ''}">
      <div class="hint">${saved ? 'Kept encrypted. Type a new one only to replace it.' : 'Kept encrypted, and never shown again.'}</div></div>`;
  }

  function card(c) {
    const info = INFO[c.kind];
    const group = c.kind === 'okta' && c.connected ? `<div class="group"><b>Take leavers out of this group</b>
        <div class="hint" style="margin-bottom:8px">The Intune licence group. It's the last step of every run, after every device is wiped and deleted.</div>
        <div>${c.groupName ? `Now: <b>${esc(c.groupName)}</b> <button class="btn small" type="button" data-act="nogroup">Clear</button>` : '<span class="hint">None set: runs skip this step.</span>'}</div>
        <input type="search" data-k="gq" placeholder="Search Okta groups" style="margin-top:10px" autocomplete="off"><div class="gres" data-gres></div></div>` : '';
    return `<section class="card" data-kind="${c.kind}">
      <div class="top"><span class="logo">${ICON}</span><div style="flex:1;min-width:0"><h2>${info.title} ${badge(c)}</h2><p class="sub">${info.does}.</p></div></div>
      ${perms(info.perms, info.where)}
      ${NOTE[c.kind] && !NOTE[c.kind].ok ? '' : c.connected && c.lastError ? `<div class="status err"><b>Last check ${esc(when(c.lastCheck))}:</b> ${esc(c.lastError)}</div>`
        : c.connected && c.lastOk ? `<div class="status">Checked ${esc(when(c.lastOk))}. ${esc(c.lastNote)}</div>` : ''}
      <form autocomplete="off"><div class="grid">${info.fields.map(f => field(c, f)).join('')}${secretField(c, info.secret, c.hasSecret)}
        ${info.extra ? secretField(c, info.extra, c.hasSecret) : ''}</div>
        <div class="row"><button class="btn primary" type="submit">${c.connected ? 'Save' : 'Connect'}</button>
          ${c.connected ? '<button class="btn" type="button" data-act="test">Check it</button>' : ''}<span class="sp"></span>
          ${c.connected ? '<button class="btn danger" type="button" data-act="remove">Disconnect</button>' : ''}</div>
        ${NOTE[c.kind] ? `<div class="note ${NOTE[c.kind].ok ? 'ok' : 'err'}" role="status">${esc(NOTE[c.kind].text)}</div>` : ''}</form>
      ${group}
      <details${c.connected ? '' : ' open'}><summary>How to set this up</summary>${info.help}</details></section>`;
  }

  function body(sec, c, extra = {}) {
    const b = { groupId: c.groupId || '', groupName: c.groupName || '', ...extra };
    sec.querySelectorAll('form [data-k]').forEach(i => { b[i.dataset.k] = i.value; });
    if (!b.secret) b.secret = null;
    if ('refreshToken' in b && !b.refreshToken) b.refreshToken = null;
    return b;
  }

  async function save(kind, b) {
    try {
      const r = await api(`${API}/${kind}`, { method: 'PUT', body: JSON.stringify(b) });
      ITEMS = r.items;
      NOTE[kind] = r.ok === false ? { ok: false, text: r.error } : { ok: true, text: r.note ? `Connected. ${r.note}` : 'Saved.' };
    } catch (err) { NOTE[kind] = { ok: false, text: err.message }; }
    draw();
  }

  function draw() {
    ROOT.innerHTML = `<div class="rx"><h3 class="cxh">Device retirement</h3><p class="intro">What Device retirement signs in to, to wipe a leaver's
      devices and take them off each platform. It wipes and deletes through the Jamf and Intune connections under Device sources.
      Orion has no public API: each run asks a person to remove the device there.</p>${ITEMS.map(card).join('')}</div>`;
    ROOT.querySelectorAll('section[data-kind]').forEach(sec => {
      const kind = sec.dataset.kind, c = ITEMS.find(x => x.kind === kind);
      sec.querySelector('form').onsubmit = e => { e.preventDefault(); save(kind, body(sec, c)); };
      sec.querySelector('[data-act=test]')?.addEventListener('click', async () => {
        NOTE[kind] = { ok: true, text: 'Checking…' }; draw();
        try {
          const r = await api(`${API}/${kind}/test`, { method: 'POST' });
          ITEMS = r.items; NOTE[kind] = r.ok ? { ok: true, text: r.note } : { ok: false, text: r.error };
        } catch (err) { NOTE[kind] = { ok: false, text: err.message }; }
        draw();
      });
      sec.querySelector('[data-act=remove]')?.addEventListener('click', async () => {
        const ok = await (window.cp?.confirm ? cp.confirm({ title: `Disconnect ${INFO[kind].title}?`, danger: true, confirm: 'Disconnect',
          message: 'Its saved details and secret are deleted. Runs skip this platform (or, for Okta, can\'t start) until it\'s connected again.' })
          : Promise.resolve(confirm('Disconnect?')));
        if (!ok) return;
        try { ITEMS = (await api(`${API}/${kind}`, { method: 'DELETE' })).items; NOTE[kind] = { ok: true, text: 'Disconnected.' }; }
        catch (err) { NOTE[kind] = { ok: false, text: err.message }; }
        draw();
      });
      sec.querySelector('[data-act=nogroup]')?.addEventListener('click', () => save(kind, body(sec, c, { groupId: '', groupName: '' })));
      const gq = sec.querySelector('[data-k=gq]');
      if (gq) {
        let t;
        gq.addEventListener('input', () => {
          clearTimeout(t);
          t = setTimeout(async () => {
            const out = sec.querySelector('[data-gres]');
            if (gq.value.trim().length < 2) { out.innerHTML = ''; return; }
            try {
              const { groups } = await api(`/retire/api/okta/groups?q=${encodeURIComponent(gq.value.trim())}`);
              out.innerHTML = groups.length ? groups.map((g, i) => `<button type="button" data-i="${i}"><b>${esc(g.name)}</b>
                <span class="hint">${g.type === 'OKTA_GROUP' ? 'Okta group' : esc(g.type)}</span></button>`).join('') : '<span class="hint">No groups match.</span>';
              out.querySelectorAll('button').forEach(b => b.onclick = () => {
                const g = groups[+b.dataset.i];
                save(kind, body(sec, c, { groupId: g.id, groupName: g.name }));
              });
            } catch (err) { out.innerHTML = `<span class="hint" style="color:#B42318">${esc(err.message)}</span>`; }
          }, 250);
        });
      }
    });
  }

  async function mount(el) {
    ROOT = el;
    if (!document.getElementById('rx-css')) {
      const st = document.createElement('style'); st.id = 'rx-css'; st.textContent = css; document.head.append(st);
    }
    el.innerHTML = '<div class="rx"><section class="card"><p class="sub">Loading…</p></section></div>';
    try { ITEMS = (await api(API)).items; draw(); }
    catch (err) { el.innerHTML = `<div class="rx"><section class="card"><h2>Device retirement</h2><p class="sub">${esc(err.message)}</p></section></div>`; }
  }

  window.cpRetireConnections = { mount, refresh: () => ROOT && mount(ROOT) };
})();
