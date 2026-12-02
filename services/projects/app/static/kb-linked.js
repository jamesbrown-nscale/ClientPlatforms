/* Knowledge base articles linked to a plan or a project, shown on its page (Team Planning, Projects).
 *
 *   kbLinked('plan' | 'project', id, element)
 *
 * Only for people who can use the knowledge base: anyone else gets a 403 and the element stays empty.
 * Answers are kept for the page's life, so redrawing doesn't flicker. */
(function () {
  const cache = new Map();
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const draw = (el, list) => {
    el.innerHTML = list && list.length ? `<div style="margin-top:16px;border-top:1px solid #E4E8F2;padding-top:12px">
      <div style="font-weight:600;font-size:13px;margin-bottom:6px">Knowledge base</div>
      ${list.map(a => `<div style="padding:3px 0;font-size:13px"><a href="${esc(a.url)}" target="_blank" rel="noopener" style="font-weight:600;text-decoration:none">${esc(a.title)}</a> <span style="color:#3B404E;font-size:12px">${esc(a.spaceName)}</span></div>`).join('')}</div>` : '';
  };
  window.kbLinked = async (kind, id, el) => {
    if (!el || !id) return;
    const key = kind + ':' + id;
    if (cache.has(key)) return draw(el, cache.get(key));
    try {
      const r = await fetch(`/kb/api/linked?${kind}=${encodeURIComponent(id)}`, { cache: 'no-store' });
      const list = r.ok ? (await r.json()).articles : [];
      cache.set(key, list);
      if (el.isConnected) draw(el, list);
    } catch { cache.set(key, []); }
  };
})();
