/* ───────────── model failover: its settings, models out of service, switch notifications ─────────────
   Loaded after app.js and settings.js. Models & routing → Reliability embeds foPanel(); the poller runs from boot.
   Failover is a runtime overlay (it never edits the AI configuration), so nothing here goes through draft/apply. */
const FO = { settings: null, routes: null, error: '', loading: false };
const FO_KEYS = { on: 'jobhunt.notify.failover', seen: 'jobhunt.failover.seen' };
const FO_POLL_MS = 20000;
let foTimer = null;

/* ── notifications: the same browser Notification API and fallbacks as the approval alerts (app.js) ── */
const foWanted = () => lsGet(FO_KEYS.on) !== 'off';
async function setNotifyFailover(on) {
  lsSet(FO_KEYS.on, on ? 'on' : 'off');
  if (on && notifySupported() && Notification.permission === 'default') await Notification.requestPermission();  // needs a click
  return notifyPermission();
}
// Each switch is announced once: the browser remembers the newest event id it has shown, a reload repeats none, and the
// first visit only sets the baseline, so history is never replayed.
function announceFailover(feed) {
  if (!feed) return false;
  const latest = Number(feed.latest_id || 0), seen = lsGet(FO_KEYS.seen);
  if (seen === null) { lsSet(FO_KEYS.seen, latest); return false; }
  const fresh = (feed.events || []).filter(e => e.id > Number(seen));
  if (!fresh.length) return false;
  lsSet(FO_KEYS.seen, Math.max(latest, ...fresh.map(e => e.id)));
  if (!feed.notify || !foWanted()) return false;
  const last = fresh[fresh.length - 1], recovered = fresh.every(e => e.cause === 'RECOVERED');
  const title = recovered ? 'Model recovered' : 'AI model switched';
  const body = fresh.length === 1 ? last.message : `${last.message} (and ${fresh.length - 1} more)`;
  if (notifySupported() && Notification.permission === 'granted') {
    const note = new Notification(title, { body, tag: 'jobhunt-failover' });
    note.onclick = () => { window.focus?.(); note.close?.(); };
  } else toast(`${title} · ${body}`, !recovered);
  return true;
}
async function refreshFailover() {
  try {
    const seen = lsGet(FO_KEYS.seen);
    const feed = await api(`/api/failover/events?since_id=${seen === null ? 0 : Number(seen)}`);
    const shown = announceFailover(feed);
    if (shown) api('/api/failover/events/ack', { method: 'POST', body: { up_to_id: feed.latest_id } }).catch(() => {});
    if (shown && S.screen === 'orchestration') { FO.routes = null; render(); }
    return shown;
  } catch { return false; }
}
// Slow and quiet, like the approval watcher: it never redraws the screen unless something changed.
function watchFailover() {
  clearInterval(foTimer);
  foTimer = setInterval(refreshFailover, FO_POLL_MS);
  refreshFailover();
}

/* ── the failover card in Reliability ── */
async function foLoad() {
  FO.loading = true; FO.error = '';
  try {
    const [settings, routes] = await Promise.all([api('/api/failover/settings'), api('/api/failover/routes')]);
    FO.settings = settings; FO.routes = routes;
  } catch (err) { FO.error = err.message; FO.settings = FO.settings || { values: {}, fields: [] }; FO.routes = FO.routes || { routes: [] }; }
  finally { FO.loading = false; render(); }
}
// Routes are dropped after a switch, so the list is read again the next time the screen shows.
function foEnsure() { if ((!FO.settings || !FO.routes) && !FO.loading) { FO.loading = true; foLoad(); } }
const foWhen = iso => iso ? fmtDateTime(iso) : '—';
// A unit written into a label ("Rest after a rate limit (minutes, 0 = cooldown)") is shown beside the input instead.
const FO_UNITS = [[/minutes?/i, 'min'], [/seconds?/i, 'sec'], [/hours?/i, 'h'], [/%/, '%'], [/\bms\b/i, 'ms']];
function foLabel(label) {
  const note = /\s*\(([^)]*)\)\s*$/.exec(label || ''), parts = note ? note[1].split(',').map(x => x.trim()) : [];
  const unit = parts.length ? (FO_UNITS.find(([re]) => re.test(parts[0])) || [])[1] : '';
  return unit ? { text: label.slice(0, note.index), unit, hint: parts.slice(1).join(', ') } : { text: label || '', unit: '', hint: '' };
}
// Notifications are one switch: the account's setting and this browser's permission together.
const foNotifying = () => !!FO.settings.values?.notify && foWanted();
function foField(f, values) {
  const id = `fo-${f.name}`, value = fv('fo', f.name, values[f.name]);
  if (f.type === 'bool') return `<label class="aim-switch fo-switch" for="${id}"><input type="checkbox" id="${id}" data-form="fo" data-field="${attr(f.name)}" ${fv('fo', f.name, f.name === 'notify' ? foNotifying() : !!values[f.name]) ? 'checked' : ''}><i aria-hidden="true"></i><span><b>${esc(f.label)}</b><small>${esc(f.help)}</small></span></label>`;
  const { text, unit, hint } = foLabel(f.label);
  return `<label class="field fo-field" for="${id}"><span>${esc(text)}</span><span class="fo-num">${inputF('fo', f.name, values[f.name], `type="number" inputmode="numeric" min="${f.min}" max="${f.max}" step="1"`)}${unit ? `<em>${unit}${hint ? `<i>${esc(hint)}</i>` : ''}</em>` : ''}</span><span class="settings-help">${esc(f.help)}</span></label>`;
}
const foState = r => !r.resting ? ['Recovering', 'warn'] : r.state === 'COOLING' ? ['Rate limited', 'bad'] : ['Resting', 'bad'];
// What this model falls back to (its own fallbacks, set on its card in Models), when Models & routing is loaded.
function foFallbacks(model) {
  const list = (typeof aimModel === 'function' && aimModel(model)?.fallback_models) || [];
  return list.length ? `<div class="fo-route-note">Falls back to ${list.map(n => `<span class="mono">${esc(n)}</span>`).join(' → ')}</div>` : '';
}
function foRoute(r) {
  const [label, tone] = foState(r);
  // A provider-wide rest: every model that provider serves (and the aliases seen using it), for every worker.
  const name = r.provider ? `${esc(r.provider)} — whole provider${r.free_only ? ' (free models)' : ''}` : esc(r.model);
  const scope = r.worker_type ? esc(r.worker_type.replace(/_/g, ' ').toLowerCase()) : 'all workers';
  return `<li class="fo-route ${tone}" data-route="${attr(r.model)}">
    <div class="fo-route-main"><div class="fo-route-name"><span class="fo-dot" aria-hidden="true"></span><b class="mono">${name}</b><span class="fo-scope">${scope}</span></div>
      ${r.reason ? `<div class="fo-route-reason">${esc(r.reason)}</div>` : ''}${r.resting && r.cooling_until ? `<div class="fo-route-note">Back at ${esc(foWhen(r.cooling_until))}</div>` : ''}${r.provider && r.members?.length ? `<div class="fo-route-note">Includes ${r.members.map(m => `<span class="mono">${esc(m)}</span>`).join(', ')}</div>` : ''}${foFallbacks(r.model)}</div>
    <div class="fo-route-act">${pill(label, tone)}${btn('Put back in service', 'fo-reset', { model: r.model, worker: r.worker_type || '' }, 'sm', isBusy('fo-reset'))}</div></li>`;
}
function foPanel() {
  if (!FO.settings || !FO.routes) { foEnsure(); return settingsGroup('Automatic failover', '', loading()); }
  const values = FO.settings.values || {}, all = FO.settings.fields || [], routes = FO.routes.routes || [];
  const switches = all.filter(f => f.type === 'bool'), inputs = all.filter(f => f.type !== 'bool');
  return settingsGroup('Automatic failover', 'When a worker’s model is rate limited or keeps failing, its backups answer until it recovers.',
    `${FO.error ? `<p class="settings-error" role="alert">${esc(FO.error)}</p>` : ''}
    ${routes.length ? `<section class="fo-block"><div class="fo-block-head"><h4>Out of service</h4></div><ul class="fo-routes">${routes.map(foRoute).join('')}</ul></section>` : ''}
    <section class="fo-block">
      <div class="fo-switches">${switches.map(f => foField(f, values)).join('')}</div>
      <div class="fo-fields">${inputs.map(f => foField(f, values)).join('')}</div>
      <div class="fo-foot">${btn(isBusy('fo-save') ? 'Saving…' : 'Save', 'fo-save', {}, 'primary sm', isBusy('fo-save'))}</div></section>`);
}

const FAILOVER_ACTIONS = {
  'fo-save': () => busy('fo-save', async () => {
    const form = S.forms.fo || {}, values = {};
    for (const f of FO.settings.fields) if (f.name in form) values[f.name] = f.type === 'bool' ? !!form[f.name] : Number(form[f.name]);
    if (!Object.keys(values).length) { toast('Nothing to save'); return; }
    if ('notify' in values) await setNotifyFailover(values.notify);
    FO.settings = await api('/api/failover/settings', { method: 'PUT', body: { values } });
    delete S.forms.fo; render();
  }, 'Failover settings saved'),
  'fo-reset': el => busy('fo-reset', async () => {
    await api('/api/failover/routes/reset', { method: 'POST', body: { model: el.dataset.model, worker_type: el.dataset.worker || '' } });
    FO.routes = await api('/api/failover/routes'); render();
  }, 'Model put back in service'),
};
Object.assign(SETTINGS_ACTIONS, FAILOVER_ACTIONS);
