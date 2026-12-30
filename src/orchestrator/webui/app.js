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
  const [tl, pk, mx, lb, ev, ln, fd, ch, bs] = await Promise.all(['/api/timeline' + q, '/api/packages' + q, '/api/matrix' + q, '/api/leaderboard', '/api/events' + q, '/api/lanes', '/api/findings', '/api/chiefs', '/api/bosses'].map(p => api(p).catch(e => ({ error: e.message }))));
  renderLeaderboard(lb); renderChiefs(ch); renderBosses(bs); renderLanes(ln); renderTimeline(tl); renderPackages(pk); renderMatrix(mx); renderPlanner(tl); renderEvents(ev); renderFindings(fd); }
function renderLeaderboard(lb) {
  const max = Math.max(1, ...(lb.rows || []).map(r => r.xp)); $('#seed').textContent = lb.live_only ? `live data · ${lb.as_of || ''}` : (lb.seed_as_of ? `seed ${lb.seed_as_of}` : '');
  $('#leaderboard').replaceChildren(el('table', {}, el('tr', {}, el('th', {}, '#'), el('th', {}, 'Chief'), el('th', {}, 'XP'), el('th', {}, 'Streak'), el('th', {}, 'Badges'), el('th', {}, '')),
    (lb.rows || []).map((r, i) => el('tr', {}, el('td', {}, i + 1), el('td', {}, r.name), el('td', {}, r.xp), el('td', {}, (r.streak_days || 0) + 'd'),
      el('td', {}, (r.badges || []).map(b => badge(b, 'verified'))),
      el('td', { style: 'width:35%' }, el('div', { class: 'xpbar' }, el('i', { style: `width:${Math.round(100 * r.xp / max)}%` })))))));
  $('#badges').replaceChildren(...Object.entries(lb.repos || {}).map(([s, r]) => el('div', {}, el('b', {}, s + ': '),
    `${r.verified} verified · ${r.rejected} rejected · streak ${r.streak_days}d `, ...(r.badges.length ? r.badges.map(b => badge(b, 'verified')) : [badge('no badges yet', 'built')])))); }
function renderChiefs(ch) {
  if (ch.error) { $('#chiefs').replaceChildren(el('p', { class: 'muted' }, ch.error)); return; }
  const rows = Object.values(ch.chiefs || {});
  if (!rows.length) { $('#chiefs').replaceChildren(el('p', { class: 'muted' }, 'no chief activity recorded')); return; }
  $('#chiefs').replaceChildren(el('table', {}, el('tr', {}, ['Chief', 'Repo', 'Mode', 'Current work', 'Last activity', 'Merged / CI / Done'].map(h => el('th', {}, h))),
    rows.map(c => el('tr', {}, el('td', {}, el('b', {}, c.chief)), el('td', {}, c.repo || c.slug),
      el('td', {}, badge(c.live ? 'live' : 'dry-run', c.live ? 'green' : 'na')),
      el('td', {}, c.current_work || 'idle'),
      el('td', { class: 'muted' }, `${c.last_activity_summary || ''} ${c.last_activity_ts || ''}`),
      el('td', {}, `${c.merged_prs || 0} PR · ${c.green_runs || 0} CI · ${c.closed_cards || 0} cards`))))); }
function renderBosses(bs) {
  if (bs.error) { $('#bosses').replaceChildren(el('p', { class: 'muted' }, bs.error)); return; }
  const items = bs.bosses || []; $('#boss-total').textContent = `${items.length} active`;
  if (!items.length) { $('#bosses').replaceChildren(el('p', { class: 'muted' }, 'no blockers active')); return; }
  $('#bosses').replaceChildren(el('table', {}, el('tr', {}, ['Boss', 'Severity', 'Chief', 'Target', 'Detail'].map(h => el('th', {}, h))),
    items.map(b => el('tr', {}, el('td', {}, badge(b.kind, b.severity === 'critical' ? 'red' : 'na')), el('td', {}, b.severity),
      el('td', {}, b.chief || ''), el('td', {}, b.title), el('td', { class: 'muted' }, b.detail || ''))))); }
function renderLanes(ln) {
  if (ln.error) { $('#lanes').replaceChildren(el('p', { class: 'muted' }, ln.error)); return; }
  $('#lanes').replaceChildren(...Object.entries(ln).map(([s, ws]) => el('div', {}, el('b', {}, s), ws.length ? el('table', {}, ws.slice(0, 8).map(w => {
    const st = w.reconciled_status || w.status || '?';
    return el('tr', {}, el('td', {}, w.id), el('td', {}, badge(st, st === 'COMPLETED' ? 'green' : st === 'FAILED' ? 'red' : st === 'STALE_CLEARED' ? 'na' : 'built')));
  })) : el('p', { class: 'muted' }, 'no release workflows yet')))); }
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
// ---- intake chat (draft only; submit needs an explicit confirm and the intake.submit role on the server)
let INTAKE_SESSION = null;
function renderIntake(j) {
  INTAKE_SESSION = j.session; const log = $('#intake-log');
  log.append(el('p', { class: 'bot' }, j.reply));
  $('#intake-draft').textContent = JSON.stringify(j.draft || {}, null, 1) + (j.missing && j.missing.length ? `\nmissing: ${j.missing.join(', ')}` : '\ncomplete');
  $('#intake-confirm').disabled = !j.complete || !!j.submitted; }
async function intakeSend() {
  $('#intake-err').textContent = ''; const m = $('#intake-msg').value; if (!m.trim()) return;
  $('#intake-log').append(el('p', { class: 'me' }, m));
  try { renderIntake(await api('/api/intake/chat', { method: 'POST', body: JSON.stringify({ session: INTAKE_SESSION, message: m }) })); $('#intake-msg').value = ''; }
  catch (e) { $('#intake-err').textContent = e.message; } }
async function intakeConfirm() {
  if (!confirm('Submit this work item?')) return;
  try { renderIntake(await api('/api/intake/confirm', { method: 'POST', body: JSON.stringify({ session: INTAKE_SESSION, confirm: true }) })); }
  catch (e) { $('#intake-err').textContent = e.message; } }
$('#intake-send').addEventListener('click', intakeSend);
$('#intake-confirm').addEventListener('click', intakeConfirm);
