'use strict';
// Chief Arena client. No secrets here: session is an HttpOnly cookie, CSRF token lives in memory only.
const $ = (s) => document.querySelector(s);
const el = (tag, attrs = {}, ...kids) => { const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) { if (k === 'class') e.className = v; else if (k.startsWith('on')) e.addEventListener(k.slice(2), v); else if (v !== false && v != null) e.setAttribute(k, v === true ? '' : v); }
  for (const k of kids.flat()) e.append(k instanceof Node ? k : document.createTextNode(String(k ?? ''))); return e; };
let CSRF = null, ME = null; const PLAN = { pause: new Set(), replay: new Set(), rollback: new Set() };
async function api(path, opts = {}) {
  const r = await fetch(path, { credentials: 'same-origin', headers: { 'Content-Type': 'application/json', ...(CSRF ? { 'X-CSRF-Token': CSRF } : {}) }, ...opts });
  const j = await r.json().catch(() => ({})); if (!r.ok) throw Object.assign(new Error(j.error || r.status), { status: r.status }); return j; }
const repo = () => $('#repo').value;
async function login() {
  $('#login-err').textContent = '';
  try { const j = await api('/api/login', { method: 'POST', body: JSON.stringify({ user: $('#user').value, password: $('#password').value }) });
    CSRF = j.csrf; $('#password').value = ''; await boot(); } catch (e) { $('#login-err').textContent = e.message; } }
async function logout() { try { await api('/api/logout', { method: 'POST', body: '{}' }); } finally { location.reload(); } }
function badge(t, cls) { return el('span', { class: 'badge ' + (cls || t) }, t); }
async function boot() {
  ME = await api('/api/me');
  $('#login').hidden = true; $('#app').hidden = false; $('#logout-btn').hidden = false;
  $('#whoami').textContent = `${ME.user} · ${ME.role}`;
  const rs = await api('/api/repos'); const sel = $('#repo'); sel.replaceChildren();
  rs.repos.filter(r => r.enabled).forEach(r => sel.append(el('option', { value: r.slug }, `${r.chief || ''} ${r.slug}`)));
  $('#canvas').href = rs.canvas_url || '#'; await refresh(); }
async function refresh() {
  const q = '?repo=' + encodeURIComponent(repo());
  const [tl, pk, mx, lb, ev, ln, fd, dk] = await Promise.all(['/api/timeline' + q, '/api/packages' + q, '/api/matrix' + q, '/api/leaderboard', '/api/events' + q, '/api/lanes', '/api/findings', '/api/disk'].map(p => api(p).catch(e => ({ error: e.message }))));
  renderLeaderboard(lb); renderLanes(ln); renderTimeline(tl); renderPackages(pk); renderMatrix(mx); renderPlanner(tl); renderEvents(ev); renderFindings(fd); renderDisk(dk); }
const gib = (b) => (b / 1073741824).toFixed(2) + ' GiB';
function renderDisk(d) {
  if (d.error) { $('#disk-gauge').replaceChildren(el('p', { class: 'muted' }, d.error)); return; }
  const h = d.host, pct = Math.round(100 * (1 - h.free_bytes / Math.max(1, h.total_bytes)));
  $('#disk-meta').textContent = `Artifact Steward ${d.version} · rules ${d.lifecycle_schema} · ${d.platform}`;
  $('#disk-gauge').replaceChildren(el('div', {}, el('b', {}, `Host free ${h.free_gib} GiB `), badge(h.status === 'ok' ? 'above threshold' : 'below threshold', h.status === 'ok' ? 'green' : 'red'),
    el('span', { class: 'muted' }, ` threshold ${h.threshold_gib} GiB · heavy jobs refused below ${h.refuse_heavy_gib} GiB`)),
    el('div', { class: 'xpbar', title: pct + '% used' }, el('i', { style: `width:${pct}%;background:${h.status === 'ok' ? 'var(--acc)' : 'var(--bad)'}` })),
    el('p', { class: 'muted' }, d.docker.error ? `Docker: ${d.docker.error}` : `Docker VM: images ${gib(d.docker.images_bytes)} · volumes ${gib(d.docker.volumes_bytes)} · build cache ${gib(d.docker.build_cache_bytes)}. ${d.docker_vm_disk.note}`));
  const st = Object.entries(d.per_stack || {}).sort((a, b) => b[1] - a[1]);
  $('#disk-stacks').replaceChildren(el('table', {}, el('tr', {}, el('th', {}, 'Stack / rule'), el('th', {}, 'Size')), st.slice(0, 15).map(([k, v]) => el('tr', {}, el('td', {}, k), el('td', {}, gib(v))))));
  $('#disk-weekly').textContent = `reclaimed in the last 7 days: ${gib(d.weekly_reclaimed_bytes || 0)} · audit chain ${d.audit_chain.ok ? 'ok' : 'BROKEN'}`;
  $('#disk-deletes').replaceChildren(d.recent_deletes.length ? el('table', {}, d.recent_deletes.map(r => el('tr', {}, el('td', {}, r.ts.slice(0, 19)), el('td', {}, r.module), el('td', {}, r.event), el('td', {}, r.artifact), el('td', {}, gib(r.size))))) : el('p', { class: 'muted' }, 'no deletes yet'));
  $('#disk-unknown').replaceChildren(d.unknown.length ? el('table', {}, d.unknown.map(u => el('tr', {}, el('td', {}, badge(u.type, 'built')), el('td', {}, u.path), el('td', {}, gib(u.bytes))))) : el('p', { class: 'muted' }, 'none'));
  $('#disk-approvals').replaceChildren(d.awaiting_approval.length ? el('table', {}, d.awaiting_approval.map(a => el('tr', {}, el('td', {}, a.module), el('td', {}, a.ref), el('td', {}, gib(a.size)),
    el('td', {}, el('button', { disabled: !ME.can_plan, onclick: () => stewardPost('/api/steward/approve', { approve: [a.ref] }, `Approve deleting ${a.ref}?`) }, 'Approve'))))) : el('p', { class: 'muted' }, 'nothing waiting'));
  $('#disk-reportonly').replaceChildren(el('table', {}, Object.entries(d.report_only || {}).flatMap(([m, ps]) => Object.entries(ps).map(([p, b]) => el('tr', {}, el('td', {}, m), el('td', {}, p), el('td', {}, gib(b)))))));
  $('#disk-dry').disabled = $('#disk-run').disabled = !ME.can_plan; }
async function stewardPost(path, body, question) {
  if (!confirm(question)) return;
  try { const j = await api(path, { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) }); $('#disk-out').textContent = JSON.stringify(j); } catch (e) { $('#disk-out').textContent = e.message; } }
$('#disk-dry').addEventListener('click', () => stewardPost('/api/steward/run', { dry_run: true }, 'Start a steward dry-run?'));
$('#disk-run').addEventListener('click', () => stewardPost('/api/steward/run', { dry_run: false }, 'Run the steward within policy (auto rules only)?'));
function renderLeaderboard(lb) {
  const max = Math.max(1, ...(lb.rows || []).map(r => r.xp)); $('#seed').textContent = lb.seed_as_of ? `seed ${lb.seed_as_of}` : '';
  $('#leaderboard').replaceChildren(el('table', {}, el('tr', {}, el('th', {}, '#'), el('th', {}, 'Chief'), el('th', {}, 'XP'), el('th', {}, 'release XP'), el('th', {}, '')),
    (lb.rows || []).map((r, i) => el('tr', {}, el('td', {}, i + 1), el('td', {}, r.name), el('td', {}, r.xp), el('td', {}, r.release_xp ? '+' + r.release_xp : '0'),
      el('td', { style: 'width:40%' }, el('div', { class: 'xpbar' }, el('i', { style: `width:${Math.round(100 * r.xp / max)}%` })))))));
  $('#badges').replaceChildren(...Object.entries(lb.repos || {}).map(([s, r]) => el('div', {}, el('b', {}, s + ': '),
    `${r.verified} verified · ${r.rejected} rejected · streak ${r.streak_days}d `, ...(r.badges.length ? r.badges.map(b => badge(b, 'verified')) : [badge('no badges yet', 'built')])))); }
function renderLanes(ln) {
  if (ln.error) { $('#lanes').replaceChildren(el('p', { class: 'muted' }, ln.error)); return; }
  $('#lanes').replaceChildren(...Object.entries(ln).map(([s, ws]) => el('div', {}, el('b', {}, s), ws.length ? el('table', {}, ws.slice(0, 8).map(w => el('tr', {}, el('td', {}, w.id), el('td', {}, badge(w.status || '?', w.status === 'COMPLETED' ? 'green' : w.status === 'FAILED' ? 'red' : 'built'))))) : el('p', { class: 'muted' }, 'no release workflows yet')))); }
function renderTimeline(tl) {
  $('#timeline').replaceChildren(...Object.entries(tl.features || {}).map(([id, f]) => el('div', { class: 'feature' },
    el('span', {}, el('b', {}, id), ' ', f.paused ? badge('paused', 'built') : '', f.pinned ? badge('pinned v' + f.version, 'na') : '', f.status === 'removed' ? badge('removed', 'red') : ''),
    el('span', {}, f.history.map(h => el('span', { class: 'ver', title: `PR #${h.pr} ${h.commit}` }, `v${h.version} ${h.mvp || ''}`)))))); }
function renderPackages(pk) {
  $('#packages').replaceChildren(...(pk.packages || []).map(p => el('div', { class: 'pkg' },
    el('div', {}, el('b', {}, p.package_id), ' ', badge(p.badge), ' ', p.evidence ? el('span', { class: 'badge ' + (p.evidence === 're-executed' ? 'green' : 'na'), title: p.evidence_label }, p.evidence === 're-executed' ? 're-executed' : 'pre-check') : ''), el('div', { class: 'muted' }, `${p.mvp} · ${String(p.source_sha).slice(0, 10)} · ${p.tests} tests`),
    el('div', {}, p.features.map(f => el('span', { class: 'ver' }, `${f.id} v${f.version}${f.pinned ? '📌' : ''}`))),
    p.against ? el('div', {}, `vs ${p.against}: `, ...(p.records || []).map(r => el('span', {}, `${r.feature} ${r.byte_equal ? 'byte-equal' : r.expected_matched + ' expected diffs'} `))) : el('div', { class: 'muted' }, p.badge === 'built' ? 'not verified yet' : 'baseline'),
    p.rolled_back.length ? el('div', {}, badge('rollback ' + p.rolled_back.map(r => `${r.id} v${r.from_version}→v${r.to_version}`).join(', '), 'na')) : '',
    p.report ? el('a', { href: p.report, target: '_blank' }, 'diff / verification report') : '')));
  if (!(pk.packages || []).length) $('#packages').append(el('p', { class: 'muted' }, 'veri yok: no packages built yet')); }
function renderFindings(fd) {
  if (fd.error) { $('#findings').replaceChildren(el('p', { class: 'muted' }, fd.error)); return; }
  const rows = fd.prs || [];
  if (!rows.length) { $('#findings').replaceChildren(el('p', { class: 'muted' }, 'veri yok: no sweep findings recorded yet')); return; }
  $('#findings-note').textContent = `critical blocks · high is recorded · totals: ${fd.totals.critical} critical, ${fd.totals.high} high`;
  $('#findings').replaceChildren(el('table', {}, el('tr', {}, ['PR', 'Card', 'Critical (blocks)', 'High (recorded)', 'Status', 'Examples'].map(h => el('th', {}, h))),
    rows.map(r => el('tr', {}, el('td', {}, '#' + r.pr), el('td', {}, r.card || ''), el('td', {}, r.critical), el('td', {}, r.high),
      el('td', {}, badge(r.status, r.status === 'blocking' ? 'red' : r.status === 'recorded' ? 'na' : 'green')),
      el('td', { class: 'muted' }, (r.details || []).slice(0, 3).map(d => `${d.id} ${d.where}`).join(' · '))))));
}
function renderMatrix(mx) {
  const rows = mx.rows || []; if (!rows.length) { $('#matrix').replaceChildren(el('p', { class: 'muted' }, 'veri yok')); return; }
  $('#matrix').replaceChildren(el('table', {}, rows.flatMap(r => Object.entries(r.cells).map(([old, cells]) => el('tr', {}, el('td', {}, `${r.package} ← ${old}`),
    el('td', {}, Object.entries(cells).map(([f, s]) => badge(`${f}: ${s}`, s.startsWith('n/a') ? 'na' : s)))))))); }
function renderPlanner(tl) {
  const can = !!(ME && ME.can_plan && CSRF);
  const tog = (kind, id) => el('button', { class: 'act' + (PLAN[kind].has(id) ? ' on' : ''), disabled: !can, 'aria-pressed': PLAN[kind].has(id), onclick: () => { PLAN[kind].has(id) ? PLAN[kind].delete(id) : PLAN[kind].add(id); renderPlanner(tl); } }, (PLAN[kind].has(id) ? '✓ ' : '') + kind);
  $('#planner').replaceChildren(can ? '' : el('p', { class: 'muted' }, ME && ME.can_plan ? 'Sign in again on this page to enable planning (CSRF token is kept in memory only).' : 'Read-only: the planner needs the release-manager role.'),
    ...Object.entries(tl.features || {}).map(([id, f]) => el('div', { class: 'row' }, el('b', {}, `${id} v${f.version}`), tog('replay', id), tog('pause', id), tog('rollback', id))));
  $('#plan-submit').disabled = !can; }
async function submitPlan() {
  const body = { repo: repo(), mvp: $('#plan-mvp').value || null, pause: [...PLAN.pause], replay: [...PLAN.replay], rollback: Object.fromEntries([...PLAN.rollback].map(f => [f, null])) };
  if (!confirm(`Plan next package for ${body.repo}?\npause: ${body.pause}\nreplay: ${body.replay}\nrollback: ${Object.keys(body.rollback)}\nThis emits events and an audit record.`)) return;
  try { const j = await api('/api/plan', { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) }); $('#plan-out').textContent = JSON.stringify(j.plan, null, 1); PLAN.pause.clear(); PLAN.replay.clear(); PLAN.rollback.clear(); await refresh(); }
  catch (e) { $('#plan-out').textContent = 'Refused: ' + e.message; } }
function renderEvents(ev) {
  $('#chain').textContent = ev.chain ? (ev.chain.ok ? `hash chain OK · ${ev.chain.count} events` : `CHAIN BROKEN at ${ev.chain.broken_at}`) : '';
  $('#events').replaceChildren(el('table', {}, (ev.events || []).slice(-25).reverse().map(e => el('tr', {}, el('td', {}, e.seq), el('td', {}, e.type), el('td', {}, e.feature || (e.data && (e.data.package_id || e.data.plan_id)) || ''), el('td', {}, e.version || ''), el('td', {}, e.actor), el('td', { class: 'muted' }, e.ts))))); }
$('#login-btn').addEventListener('click', login);
$('#password').addEventListener('keydown', (e) => { if (e.key === 'Enter') login(); });
$('#logout-btn').addEventListener('click', logout);
$('#repo').addEventListener('change', refresh);
$('#plan-submit').addEventListener('click', submitPlan);
api('/api/me').then(boot).catch(() => {});  // resume an existing session (read-only until re-login)
