/* AI Orchestration → Models & routing: which model each AI worker uses, the model catalog and tiers, failover, and the
   route / LiteLLM connection / version history. Loaded after settings.js and before app.js; orchestration.js shows it
   as its Models workspace. Every value comes from /api/settings/ai.
   Saving applies at once: a save writes the draft and applies it as a new version (validated), so every change can be rolled back from Settings → History. A refused save leaves the draft for Undo. */
'use strict';
// [id, label, symbol]
const AIM_TABS = [['workers', 'Workers', '⇢'], ['models', 'Models', '▤'], ['reliability', 'Reliability', '⟳'], ['settings', 'Settings', '⚙']];
// Older links (orchestration nodes, saved URLs) name tabs that were merged.
const AIM_TAB_ALIASES = { overview: 'workers', routing: 'models', litellm: 'settings', advanced: 'settings' };
const AIM_CONDITIONS = { LOW_CONFIDENCE: 'Confidence below threshold', SCHEMA_FAILURE: 'Structured-output validation failed' };
const AIM_CONN = { CONNECTED: ['Connected', 'good'], DISCONNECTED: ['Disconnected', 'muted'], AUTH_FAILED: ['Authentication failed', 'bad'], UNAVAILABLE: ['LiteLLM unavailable', 'bad'], UNKNOWN: ['Not tested', 'muted'] };
const AIM_ERRORS_SHOWN = 5;  // of a refused save, before "And 12 more"
const AIM_BACKUPS = 4;  // fallback model + up to three secondary models
const AIM = { tab: 'workers', data: undefined, loading: false, error: '', drawer: null, failed: null, versions: null, tests: {}, insights: undefined, insightOpen: {}, orOpen: false, or: null, orPicked: null };

const aimData = () => AIM.data || {};
const aimRev = () => aimData().connection?.draft_revision;
const aimModels = () => aimData().models || [];
const aimModel = name => aimModels().find(m => m.name === name);
const aimTokens = n => n == null ? 'unknown' : n >= 1000 ? `${Math.round(n / 1024 * 10) / 10}K`.replace('.0K', 'K') : String(n);
const aimYes = v => v === true ? 'yes' : v === false ? 'no' : 'unknown';
// `data` adds hints the searchable model picker (model_picker.js) shows: name, sub, host, meta.
const aimOpt = (value, label, selected, data = {}) => `<option value="${attr(value)}" ${String(value) === String(selected ?? '') ? 'selected' : ''}${Object.entries(data).filter(([, x]) => x).map(([k, x]) => ` data-${k}="${attr(x)}"`).join('')}>${esc(label)}</option>`;
// Where a model runs. The server leaves it empty when unknown, so no tag shows.
const AIM_HOSTING = { LOCAL: 'Local', CLOUD: 'Cloud' };
const aimHosting = name => AIM_HOSTING[aimModel(name)?.hosting] || '';
const aimHostName = name => aimHosting(name) ? `${name} · ${aimHosting(name)}` : name;  // options cannot hold a styled tag
const aimHostTag = name => { const h = aimHosting(name); return h ? `<em class="aim-host ${aimModel(name).hosting.toLowerCase()}">${h}</em>` : ''; };
// Chat pickers (tiers, backups) never offer an embedding model; the Embedder offers nothing else.
const aimFits = (m, capability = 'CHAT') => capability === 'EMBEDDING' ? m.model_type === 'EMBEDDING' : m.model_type !== 'EMBEDDING';
// One model as a picker option: its name, the provider model behind the alias, where it runs and its context.
function aimModelOpt(value, name, selected, meta) {
  const m = aimModel(name), sub = m?.underlying_model && m.underlying_model !== name ? m.underlying_model : '';
  return aimOpt(value, aimHostName(name), selected, { name, sub, host: m?.hosting ? m.hosting.toLowerCase() : '', meta: meta ?? (m?.context_window ? `${aimTokens(m.context_window)} ctx` : '') });
}
function aimModelOptions(selected, blank = 'Not set') {
  const names = aimModels().filter(m => m.enabled && aimFits(m)).map(m => m.name);
  if (selected && !names.includes(selected)) names.push(selected);
  return aimOpt('', blank, selected) + names.map(n => aimModelOpt(n, n, selected)).join('');
}
const aimPanel = (content, extra = '') => `<section class="card flush aim-panel ${extra}">${content}</section>`;

/* ── the route: each has its own models, assignments and history; the server sends only those of the one in use ── */
const aimDirectOpenRouter = d => !d.gateway_enabled && (d.gateway?.direct_provider || d.llm_provider) === 'openrouter';
// OpenAI, Anthropic, Gemini: no list of models to choose from, only the ones in Settings.
const aimNoCatalog = d => d.route_in_use === false;
const aimTabs = d => AIM_TABS.filter(([id]) => aimNoCatalog(d) ? id === 'settings' : id !== 'reliability' || !aimDirectOpenRouter(d));
const aimDefaultModel = d => `Default model${d.gateway?.direct_model ? ` · ${d.gateway.direct_model}` : ''}`;
// Everything on screen belonged to the route that was left.
function aimRouteChanged() {
  Object.assign(AIM, { drawer: null, versions: null, historyAll: false, tests: {}, more: {}, refs: {}, fbEdit: null, failed: null, orOpen: false, or: null, orPicked: null, insights: undefined, insightOpen: {} });
  for (const form of Object.keys(S.forms)) if (form.startsWith('aim-') || form.startsWith('aiw') || form.startsWith('fb-')) delete S.forms[form];
}

/* ── a worker's model: one choice instead of mode + model + tier ── */
// tier:NAME or model:NAME.
function aimTarget(c) {
  if (c?.mode === 'FIXED') return c.primary_model ? `model:${c.primary_model}` : '';
  return c?.tier ? `tier:${c.tier}` : '';
}
function aimTargetOptions(selected, capability = 'CHAT') {
  const d = aimData(), embedding = capability === 'EMBEDDING';
  const tiers = embedding ? [] : Object.entries(d.tiers || {});
  const models = aimModels().filter(m => m.enabled && aimFits(m, capability)).map(m => m.name);
  const [kind, name] = String(selected || '').split(/:(.*)/s);
  if (kind === 'model' && name && !models.includes(name)) models.push(name);
  if (embedding) return aimOpt('', 'Off (full-text retrieval only)', selected) + models.map(n => {
    const m = aimModel(n), size = m?.embedding_dimensions;
    return aimOpt(`model:${n}`, `${aimHostName(n)}${size ? ` · ${size} dims` : ' · size unknown'}`, selected, { name: n, host: m?.hosting ? m.hosting.toLowerCase() : '', meta: size ? `${size} dims` : 'size unknown' });
  }).join('');
  return aimOpt('', aimDirectOpenRouter(d) ? aimDefaultModel(d) : 'Choose a model', selected)
    + (tiers.length ? `<optgroup label="Tiers">${tiers.map(([t, x]) => aimOpt(`tier:${t}`, `${t}${x.model ? ` · ${aimHostName(x.model)}` : ''}`, selected, { name: t, sub: x.model ? `→ ${x.model}` : 'no model', host: aimModel(x.model)?.hosting?.toLowerCase() || '' })).join('')}</optgroup>` : '')
    + (models.length ? `<optgroup label="Models">${models.map(n => aimModelOpt(`model:${n}`, n, selected)).join('')}</optgroup>` : '');
}
// `c` is null for a worker added after the account's configuration was seeded (no row yet; saving creates it).
function aimTargetFields(target, c) {
  c = c || {};
  const [kind, name] = String(target || '').split(/:(.*)/s);
  if (kind === 'model') return { model_mode: 'FIXED', primary_model: name || null, tier_name: c.tier || null };
  if (!kind && aimDirectOpenRouter(aimData())) return { model_mode: 'FIXED', primary_model: null, tier_name: null };
  return { model_mode: 'TIER', primary_model: c.primary_model || null, tier_name: name || null };
}
// The model a choice resolves to now, so the drawer offers only what that model supports.
function aimTargetModel(target) {
  const d = aimData(), [kind, name] = String(target || '').split(/:(.*)/s);
  if (kind === 'model') return name;
  return d.tiers?.[name]?.model || '';
}
const aimBackups = c => [c?.fallback_model, ...(c?.secondary_models || [])].filter(Boolean);

/* ── loading and saving ── */
// Loading from the screen loader: render once at the end like every other loader.
async function aimLoadQuiet() {
  AIM.loading = true;
  try { AIM.data = await api('/api/settings/ai'); AIM.error = ''; }
  catch (err) { AIM.error = err.message; }
  finally { AIM.loading = false; }
}
async function aimLoad() {
  AIM.loading = true; AIM.error = '';
  try { AIM.data = await api('/api/settings/ai'); }
  catch (err) { AIM.error = err.message; }
  finally { AIM.loading = false; render(); }
}
// Worker insights (best models, suggestions) load after the tab paints: undefined = not asked yet,
// null = could not be read. A failure only leaves the extras out, and keeps figures already shown.
async function aimLoadInsights() {
  if (AIM.insightsLoading) return;
  AIM.insightsLoading = true; AIM.insightsStale = false;
  try { AIM.insights = await api('/api/settings/ai/insights'); }
  catch { AIM.insights = AIM.insights || null; }
  finally { AIM.insightsLoading = false; render(); }
}
// A change that does not touch the versioned configuration (connection, tests, discovery).
async function aimRun(key, fn, ok) {
  return busy(key, async () => {
    try { const out = await fn(); await aimLoad(); return out; }
    catch (err) { if (err.status === 409) await aimLoad(); throw err; }
  }, ok);
}
// A validation issue as one line, naming what it is about ("Ranker: …") unless the message already does; repeats once.
const aimIssueText = i => !i.subject || i.message.startsWith(i.subject) ? i.message : `${i.subject}: ${i.message}`;
const aimIssues = list => { const seen = new Set(); return (list || []).map(i => ({ ...i, text: aimIssueText(i) })).filter(i => !seen.has(i.text) && seen.add(i.text)); };
// Where an issue's path is fixed: the tab, the worker drawer or the details to open, and the field to focus.
// Model paths end in a known field; the name before it may itself contain dots ("gpt-4.1").
const AIM_WORKER_FIELDS = { fallback_model: 'backup_0', escalation: 'esc_target', primary_model: 'target', tier: 'target', mode: 'target' };
const aimAttrSel = value => String(value).replace(/["\\]/g, '\\$&');
function aimFixTarget(path = '') {
  const [head, name, field, index] = path.split('.');
  if (head === 'workers' && name) {
    const id = field === 'secondary_models' ? `backup_${Number(index) + 1}` : AIM_WORKER_FIELDS[field] || field || 'target';
    const details = field === 'escalation' ? 'aim-escalation' : ['temperature', 'max_output_tokens', 'context_window', 'reasoning_effort', 'timeout_seconds', 'retry_count', 'max_concurrency'].includes(field) ? 'aim-generation' : null;
    return { tab: 'workers', worker: name, details, focus: `#aiw-${id}` };
  }
  if (head === 'models' && name) {
    const model = path.slice(7).replace(/\.(fallback_models\.\d+|rest_seconds|model_type)$/, '');
    return { tab: 'models', model, fallbacks: /\.fallback_models\.\d+$/.test(path), focus: `[data-model="${aimAttrSel(model)}"]` };
  }
  if (head === 'tiers' && name) return { tab: 'models', focus: `select[data-tier="${aimAttrSel(name)}"]` };
  if (head === 'connection') return { tab: 'settings', focus: '#aim-conn-base_url' };
  return null;
}
const aimFixLink = (i, text = 'Fix') => aimFixTarget(i.path) ? `<button type="button" class="aim-fix" data-act="aim-fix" data-path="${attr(i.path)}"${text === 'Fix' && i.subject ? ` aria-label="Fix ${attr(i.subject)}"` : ''}>${esc(text)}</button>` : '';
// Warnings with the same message once, naming each worker it is about, each a link to fix it.
function aimWarningLines(warnings) {
  const groups = new Map();
  for (const w of warnings) { const key = w.subject && !w.message.startsWith(w.subject) ? w.message : w.text; groups.set(key, [...(groups.get(key) || []), w]); }
  return [...groups].map(([message, list]) => list.length === 1 ? `<p class="settings-help">${esc(list[0].text)} ${aimFixLink(list[0])}</p>`
    : `<p class="settings-help">${esc(message)} — ${list.map(w => aimFixLink(w, w.subject) || esc(w.subject)).join(', ')}</p>`).join('');
}
// Apply whatever the draft holds now, as a new version. A refusal is kept on screen with Undo.
async function aimApplyNow() {
  await aimLoad();
  try {
    const out = await api('/api/settings/ai/apply', { method: 'POST', body: { revision: aimRev(), base_version: aimData().active_version } });
    AIM.failed = null; AIM.versions = null; AIM.insightsStale = true; await aimLoad();
    return out;
  } catch (err) {
    if (err.status === 409) { await aimLoad(); throw err; }
    AIM.failed = { errors: aimIssues(err.detail?.validation?.errors), warnings: aimIssues(err.detail?.validation?.warnings), message: err.message };
    if (!AIM.failed.errors.length) AIM.failed.errors = [{ message: err.message, text: err.message }];
    await aimLoad();
    throw new Error(`Not saved: ${AIM.failed.errors[0].text}`);
  }
}
const aimSaved = (ok, out) => out?.status === 'UNCHANGED' ? `${ok} · nothing changed` : `${ok} · v${out?.version}`;
// What disabling or deleting a model took it out of ("Ranker (backup 1)" → "Ranker"), for the toast.
const aimDropped = dropped => dropped?.length ? ` · no longer a backup for ${[...new Set(dropped.map(d => d.replace(/ \(backup \d+\)$/, '')))].join(', ')}` : '';
// A change to the configuration: write it, then apply it at once.
async function aimSave(key, write, ok = 'Saved') {
  return busy(key, async () => {
    try { await write(); }
    catch (err) { if (err.status === 409) await aimLoad(); throw err; }
    return aimApplyNow();
  }, out => aimSaved(typeof ok === 'function' ? ok(out) : ok, out));
}

/* ───────────── shell ───────────── */
function renderAIModels() {
  if (AIM.data === undefined && !AIM.loading && !AIM.error) { aimLoad(); return loading(); }
  if (AIM.error && !AIM.data) return `<section class="card"><div class="settings-error" role="alert">AI model settings could not be loaded: ${esc(AIM.error)}</div>${btn('Try again', 'aim-reload', {}, 'mt16')}</section>`;
  if (!AIM.data) return loading();
  if (typeof foEnsure === 'function') foEnsure();
  const d = aimData(), wanted = AIM_TAB_ALIASES[AIM.tab] || (AIM_TABS.some(([id]) => id === AIM.tab) ? AIM.tab : 'workers'), tabs = aimTabs(d);
  const tab = tabs.some(([id]) => id === wanted) ? wanted : tabs[0][0];
  AIM.tab = tab;
  const body = { workers: aimWorkers, models: aimModelsTab, reliability: aimReliability, settings: aimSettings }[tab]();
  const resting = aimOut().filter(x => x.resting).length;
  const counts = { workers: (d.workers || []).length, models: aimModels().filter(m => m.enabled).length, reliability: resting ? `${resting} resting` : null, settings: `v${d.active_version ?? 0}` };
  const nav = tabs.map(([id, name, sym]) => `<button type="button" role="tab" aria-selected="${id === tab}" class="${id === tab ? 'on' : ''}" data-act="aim-tab" data-tab="${id}">
      <span class="aim-nav-sym" aria-hidden="true">${sym}</span><span class="grow"><b>${name}</b></span>${counts[id] != null ? `<span class="aim-nav-count">${esc(String(counts[id]))}</span>` : ''}</button>`).join('');
  return `<div class="aim-ws">${aimStrip()}
    <div class="aim-ws-layout"><nav class="card aim-ws-nav" role="tablist" aria-label="Models and routing">${nav}</nav>
      <div class="aim-ws-main" role="tabpanel">${body}</div></div>${AIM.drawer ? aimDrawer() : ''}</div>`;
}
// One line of status: the route, LiteLLM, the active version, resting models; and what to do when a save was refused.
function aimStrip() {
  const d = aimData(), conn = d.connection || {}, [connLabel, connTone] = AIM_CONN[conn.status] || AIM_CONN.UNKNOWN;
  const pending = (d.pending_changes || []).length, resting = aimOut().filter(x => x.resting).length;
  const f = AIM.failed;
  const notice = f ? `<div class="settings-error aim-failed" role="alert"><strong>Not saved.</strong>${f.errors.slice(0, AIM_ERRORS_SHOWN).map(e => `<p>${esc(e.text)} ${aimFixLink(e)}</p>`).join('')}${f.errors.length > AIM_ERRORS_SHOWN ? `<p>And ${f.errors.length - AIM_ERRORS_SHOWN} more.</p>` : aimWarningLines(f.warnings || [])}<div class="row gap8 mt8">${btn(isBusy('aim-discard') ? 'Undoing…' : 'Undo changes', 'aim-discard', {}, 'sm', isBusy('aim-discard'))}${btn('Try again', 'aim-apply', {}, 'sm', isBusy('aim-apply'))}</div></div>`
    : pending ? `<div class="settings-notice aim-failed" role="status">${pending} change${pending === 1 ? ' is' : 's are'} saved but not applied yet.<div class="row gap8 mt8">${btn(isBusy('aim-apply') ? 'Applying…' : 'Apply now', 'aim-apply', {}, 'primary sm', isBusy('aim-apply'))}${btn('Undo', 'aim-discard', {}, 'sm', isBusy('aim-discard'))}</div></div>` : '';
  return `<section class="card aim-hero"><div class="row between wrap gap10">
      <div class="aim-hero-title">Models &amp; routing</div>
      <div class="row gap6 wrap">${pill(d.gateway_enabled ? 'LiteLLM' : `Direct · ${d.gateway?.direct_label || d.llm_provider || 'provider'}`, d.gateway_enabled ? 'good' : 'muted')}${d.gateway_enabled ? pill(connLabel, connTone) : ''}${aimNoCatalog(d) ? '' : pill(`Active v${d.active_version ?? 0}`, 'brand')}${resting && d.gateway_enabled ? `<button type="button" class="pill bad" data-act="aim-tab" data-tab="reliability">${resting} model${resting === 1 ? '' : 's'} resting</button>` : ''}</div></div>
    ${d.gateway ? gatewayMissing({ ...d.gateway, [d.gateway_enabled ? 'direct_ready' : 'litellm_ready']: true }) : ''}${notice}</section>`;
}

/* ───────────── workers ───────────── */
// Health of the model a worker uses, from the failover overlay: resting, probing, or fine.
const aimOut = () => (typeof FO !== 'undefined' && FO.routes?.routes) || [];
function aimHealthState(w) {
  if (w.config?.enabled === false) return ['Off', 'muted', ''];
  const model = w.resolved?.model;
  const out = aimOut().filter(r => (!r.worker_type || r.worker_type === w.worker_type) && (r.model === model || (r.members || []).includes(model)));
  const resting = out.find(r => r.resting);
  if (resting) return ['Resting', 'bad', resting.reason || ''];
  return out.length ? ['Recovering', 'warn', out[0].reason || ''] : ['Healthy', 'good', ''];
}
function aimHealth(w) {
  const [label, tone, title] = aimHealthState(w);
  return `<span class="aim-health ${tone}"${title ? ` title="${attr(title)}"` : ''}><i aria-hidden="true"></i>${label}</span>`;
}
// A backup chain in the order it is tried: 1 → 2 → 3, each in its model's own colour.
// `shown` keeps a table row to one line: the first few, then "+2" naming the rest in its tooltip.
function aimBackupChain(backups, none = 'No backup', noun = 'Backup', shown = backups.length) {
  if (!backups.length) return `<span class="aim-wk-none">${esc(none)}</span>`;
  const rest = backups.slice(shown);
  return `<ol class="aim-chain">${backups.slice(0, shown).map((b, i) => `<li style="--h:${aimHue(b)}" title="${attr(`${noun} ${i + 1}: ${aimHostName(b)}`)}"><b>${i + 1}</b><span class="mono">${esc(b)}</span>${aimHostTag(b)}</li>`).join('')}${rest.length ? `<li class="aim-chain-more" title="${attr(rest.map((b, i) => `${noun} ${shown + i + 1}: ${aimHostName(b)}`).join('\n'))}">+${rest.length}</li>` : ''}</ol>`;
}
/* ── what a worker's own requests say: its best models and models worth trying (worker_insights) ── */
const aimInsight = type => AIM.insights?.workers?.[type] || null;
const aimMs = ms => ms == null ? null : ms < 1000 ? `${ms} ms` : `${Math.round(ms / 100) / 10} s`;
const AIM_BASIS = { OTHER_WORKERS: ['Your other workers', 'brand'], PLATFORM: ['Across accounts', 'good'], CATALOG: ['Catalog', 'muted'] };
// What stood in for a fact nobody reported: proof from the model's own answers, never an assumption.
const AIM_FLAGS = { CAPACITY_PROVEN: 'window not reported, but it has answered requests this large', JSON_PROVEN: 'JSON support not reported, but its answers were valid JSON' };
const aimStatsLine = st => [st.success_pct != null ? `${st.success_pct}% ok` : '', st.schema_valid_pct != null ? `JSON ${st.schema_valid_pct}%` : '', aimMs(st.p50_ms ?? st.avg_ms) ? `${aimMs(st.p50_ms ?? st.avg_ms)} typical` : '', st.samples ? `${st.samples} requests` : ''].filter(Boolean).join(' · ');
function aimSwitchButton(w, kind, index, item) {
  if (!item.apply) return '';
  const key = `aim-insight-${w.worker_type}`, chain = [item.apply.fallback_model, ...(item.apply.secondary_models || [])].filter(Boolean);
  const tier = w.config?.mode && w.config.mode !== 'FIXED' ? ` ${w.label} then uses this model directly instead of tier ${w.config.tier}.` : '';
  return `<div class="aim-ins-act"><button type="button" class="btn primary sm" data-act="aim-insight-apply" data-worker="${attr(w.worker_type)}" data-kind="${kind}" data-index="${index}" title="${attr(`Use ${item.model} for ${w.label} and update its backups, as one saved version.${tier}`)}" ${isBusy(key) ? 'disabled' : ''}>${isBusy(key) ? 'Switching…' : 'Switch'}</button><small>${chain.length ? `then ${chain.map(esc).join(' → ')}` : 'no backups'}</small></div>`;
}
function aimSuggestionWhy(sg) {
  const st = sg.stats || {};
  if (sg.basis === 'OTHER_WORKERS') return `On requests this size in ${esc((sg.workers || []).join(', '))}: ${esc(aimStatsLine(st))}`;
  if (sg.basis === 'PLATFORM') return `Across accounts on this server: ${esc(aimStatsLine(st))}`;
  return `Catalog score ${sg.catalog_score}${sg.current_catalog_score != null ? ` vs ${sg.current_catalog_score} for the current model` : ''} on price, speed and quality — not measured here yet`;
}
function aimInsightPanel(w, ins) {
  const best = (ins.best || []).map((b, i) => `<li><span class="aim-ins-rank" aria-hidden="true">${i + 1}</span><div class="aim-ins-body"><div class="aim-ins-name"><span class="mono b">${esc(b.model)}</span>${aimHostTag(b.model)}${b.is_current ? '<span class="pill brand">In use</span>' : ''}</div><small>${esc(aimStatsLine(b))}</small></div>${aimSwitchButton(w, 'best', i, b)}</li>`).join('');
  const tries = (ins.suggestions || []).map((sg, i) => { const [label, tone] = AIM_BASIS[sg.basis] || [sg.basis, 'muted']; const flags = (sg.flags || []).map(f => AIM_FLAGS[f]).filter(Boolean); return `<li><div class="aim-ins-body"><div class="aim-ins-name"><span class="mono b">${esc(sg.model)}</span>${aimHostTag(sg.model)}<span class="pill ${tone}">${label}</span></div><small>${aimSuggestionWhy(sg)}${flags.length ? `<span class="aim-ins-proof">${esc(flags.join(' · '))}</span>` : ''}</small></div>${aimSwitchButton(w, 'suggestions', i, sg)}</li>`; }).join('');
  return `<div class="aim-ins" id="aim-ins-${attr(w.worker_type)}">
    ${best ? `<section><h4>Best so far</h4><ol class="aim-ins-list">${best}</ol></section>` : ''}
    ${tries ? `<section><h4>Worth trying</h4><ul class="aim-ins-list">${tries}</ul></section>` : ''}</div>`;
}
// Suggestions backed by real requests (yours or across accounts). Catalog-only ideas stay inside the panel: they
// exist for nearly every worker, so flagging them on the row would flag every row.
const aimMeasured = ins => (ins?.suggestions || []).filter(x => x.basis !== 'CATALOG').length;
const aimSwitchable = ins => [...(ins?.best || []), ...(ins?.suggestions || [])].some(x => x.apply);  // nothing to switch to: no button
function aimWorkers() {
  // Embeddings go through LiteLLM only, so the Embedder has nothing to choose on the OpenRouter route.
  const d = aimData(), all = (d.workers || []).filter(w => w.capability !== 'EMBEDDING' || !aimDirectOpenRouter(d));
  // Stale after an applied change: the old figures stay on screen while the new ones load.
  if ((AIM.insights === undefined || AIM.insightsStale) && !AIM.insightsLoading) aimLoadInsights();
  const rows = all.map(w => {
    const c = w.config || {}, test = AIM.tests[`worker:${w.worker_type}`], m = aimModel(w.resolved?.model), ins = aimInsight(w.worker_type);
    const short = m && m.context_window && m.context_window < w.min_context_tokens;
    const open = aimSwitchable(ins) && !!AIM.insightOpen?.[w.worker_type], count = aimMeasured(ins);
    const toggle = aimSwitchable(ins) ? `<button type="button" class="aim-ins-toggle ${count ? 'has' : ''} ${open ? 'on' : ''}" data-act="aim-insight-toggle" data-worker="${attr(w.worker_type)}" aria-expanded="${open}" aria-controls="aim-ins-${attr(w.worker_type)}" title="${attr(count ? `${count} model${count === 1 ? '' : 's'} did better elsewhere — see why` : 'Best models and models worth trying')}" aria-label="${attr(`Insights for ${w.label}${count ? `, ${count} suggestion${count === 1 ? '' : 's'}` : ''}`)}">${count ? `<i aria-hidden="true">✦</i><span>${count}</span>` : '<span>Insights</span>'}<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 6l4 4 4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>` : '';
    return `<tr class="${c.enabled === false ? 'off' : ''} ${open ? 'open' : ''}" data-worker-row="${attr(w.worker_type)}">
      <td><div class="aim-wk" style="--h:${aimHue(w.worker_type)}"><span class="aim-wk-mono" aria-hidden="true">${esc(aimMonogram(w.label))}</span><div class="aim-wk-name"><b>${esc(w.label)}</b><small title="${attr(w.description || '')}">${esc(w.description || '')}</small>${short ? `<small class="aim-wk-warn">▲ ${esc(m.name)} has less context than it needs</small>` : ''}</div></div></td>
      <td><select class="select aim-inline" aria-label="Model for ${attr(w.label)}" data-picker data-act-change="aim-worker-target" data-worker="${attr(w.worker_type)}">${aimTargetOptions(aimTarget(c?.enabled === false ? {} : c), w.capability)}</select></td>
      <td>${aimBackupChain(aimBackups(c), 'No backup', 'Backup', 2)}</td>
      <td>${aimHealth(w)}</td>
      <td class="aim-wk-act"><div>${toggle}${btn('Edit', 'aim-worker', { worker: w.worker_type }, 'sm ghost')}</div></td></tr>${open ? `<tr class="aim-wk-ins"><td colspan="5">${aimInsightPanel(w, ins)}</td></tr>` : ''}${test ? `<tr class="aim-wk-test"><td colspan="5">${aimTestResult(test)}</td></tr>` : ''}`;
  }).join('');
  const table = `<div class="aim-wk-wrap"><table class="aim-workers"><colgroup><col class="c-worker"><col class="c-model"><col class="c-backups"><col class="c-status"><col class="c-act"></colgroup><thead><tr><th>Worker</th><th>Model</th><th>Backups</th><th>Health</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>${rows}</tbody></table></div>`;
  return aimRequestSize() + aimPanel(settingsGroup('Workers', '', table));
}
// Requests a provider refused as larger than its per-minute limit (README: Model failover). Waiting never helps them,
// so this shows the one fix that fits: a cap on answers, or a model with more room. Nothing changes on its own.
function aimSizeVerdict(g) {
  const cap = g.output_cap, box = (tone, head, why, act = '') => `<div class="aim-size-verdict ${tone}"><div><b>${head}</b><p>${why}</p></div>${act}</div>`;
  if (cap) return box('brand', `Cap answers at ${esc(aimTokens(cap.value))} tokens`, `These requests then fit. ${cap.known_safe ? `This worker's answers are about ${esc(aimTokens(cap.typical_output))}, so they are not cut short.` : 'This worker has no answers on record yet, so check that a cap this size does not cut them short.'}`,
    btn(isBusy('aim-size') ? 'Saving…' : `Cap answers at ${aimTokens(cap.value)}`, 'aim-size-cap', { worker: g.worker_type, value: cap.value }, 'primary sm', isBusy('aim-size')));
  return box('warn', 'Switch to a model with more room', g.input_over ? `The prompt alone${g.typical_input != null ? ` (~${esc(aimTokens(g.typical_input))})` : ''} is over ${esc(g.model)}'s limit, so capping answers cannot help.`
    : `Prompt and answer together are more than ${esc(g.model)} accepts in a minute, and a smaller answer cap would cut this worker's answers short.`);
}
function aimSizeModels(g, backups) {
  if (!g.models.length) return `<div class="aim-size-none"><span>No model in your catalog is known to have room for these requests.</span>${btn('Add one in Models', 'aim-tab', { tab: 'models' }, 'ghost sm')}</div>`;
  const busy = isBusy('aim-size'), primary = g.output_cap && !g.output_cap.applied ? '' : 'primary';
  const row = (m, i) => {
    const use = `Use ${m.name} instead of ${g.model} for ${g.label}`;
    const tags = [aimHostTag(m.name), m.proven ? '<span class="pill good">Proven for this worker</span>' : '',
      `<span class="xs muted">${m.context_window ? `${esc(aimTokens(m.context_window))} context` : 'context unknown'}</span>`].join('');
    const backup = m.in_chain ? '<span class="pill muted" title="Already in this worker\'s backups">Backup</span>'
      : backups.length < AIM_BACKUPS ? btn('Add as backup', 'aim-size-backup', { worker: g.worker_type, model: m.name }, 'ghost sm', busy) : '';
    return `<li class="aim-size-model"><div class="aim-size-model-name"><span class="aim-size-dot" style="--h:${aimHue(m.name)}" aria-hidden="true"></span><span class="mono" title="${attr(m.name)}">${esc(m.name)}</span>${tags}</div>
      <div class="aim-size-model-act">${backup}<button class="btn sm ${i === 0 ? primary : ''}" data-act="aim-size-use" data-worker="${attr(g.worker_type)}" data-model="${attr(m.name)}" data-replace="${attr(g.model)}" data-role="${attr(g.role || 'primary')}" aria-label="${attr(use)}" title="${attr(use)}" ${busy ? 'disabled' : ''}>Switch</button></div></li>`;
  };
  return `<ul class="aim-size-models">${row(g.models[0], 0)}</ul>`;
}
function aimRequestSize() {
  const groups = (aimData().request_size || []).filter(g => !g.output_cap?.applied);  // capped: these requests now fit
  if (!groups.length) return '';
  const card = g => {
    const backups = aimBackups(aimWorkerByType(g.worker_type)?.config || {});
    const role = g.role && g.role !== 'primary' ? ` <span class="pill muted">its ${esc(g.role === 'backup' ? 'backup' : 'escalation model')}</span>` : '';
    return `<article class="aim-size" style="--h:${aimHue(g.worker_type)}"><header class="aim-size-head"><span class="aim-wk-mono" aria-hidden="true">${esc(aimMonogram(g.label))}</span>
        <div class="aim-size-title"><b>${esc(g.label)}</b> <span aria-hidden="true">→</span><span class="sr-only">sends to</span> <span class="mono">${esc(g.model)}</span>${role}</div>
        <div class="aim-size-when"><span class="pill bad">${g.count} request${g.count === 1 ? '' : 's'} refused as too large</span></div></header>
      ${aimSizeVerdict(g)}${g.output_cap ? '' : aimSizeModels(g, backups)}</article>`;
  };
  return aimPanel(settingsGroup('Requests too big for their model', '', `<div class="aim-size-list">${groups.map(card).join('')}</div>`), 'aim-size-panel');
}
function aimTestResult(t) {
  if (t.error && !t.success) return `<div class="settings-error aim-test">${esc(t.error)}</div>`;
  const r = t.routing || {};
  const bits = [`model ${t.answered_by || t.underlying_model || t.model || '?'}`, r.model_group ? `group ${r.model_group}` : '', r.routing_tier ? `tier ${r.routing_tier}` : '', t.latency_ms != null ? `${t.latency_ms} ms` : '', t.input_tokens != null ? `${t.input_tokens}+${t.output_tokens ?? 0} tokens` : '', t.schema_ok === true || t.structured_output === true ? 'schema ✓' : t.schema_ok === false || t.structured_output === false ? 'schema ✗' : '', r.escalated ? `escalated (${r.escalation_reason})` : ''].filter(Boolean);
  return `<div class="settings-help aim-test" role="status">${t.success ? '✓' : '✗'} ${esc(bits.join(' · '))}</div>`;
}

// A provider error's short name for a tight spot: litellm.PaymentRequiredError → "Payment required".
function aimErrorHeadline(error) {
  const m = String(error || '').match(/\b([A-Z][A-Za-z]*?)(?:Error|Exception)\b/);
  if (!m || m[1].length < 3) return 'Test failed';
  const words = m[1].replace(/([A-Z]+)([A-Z][a-z])/g, '$1 $2').replace(/([a-z])([A-Z])/g, '$1 $2');
  return words.charAt(0) + words.slice(1).replace(/\b([A-Z][a-z]+)/g, w => w.toLowerCase());
}
// A model card's test result in one line: a failure's full text is a tooltip, not a block that stretches the card.
function aimModelTestLine(t) {
  if (!(t.error && !t.success)) return aimTestResult(t);
  const head = aimErrorHeadline(t.error);
  return `<button type="button" class="aim-mcard-err" data-tip="${attr(t.error)}" aria-label="${attr(`Test failed: ${t.error}`)}"><i aria-hidden="true">✗</i><span>Test failed</span><b>${esc(head === 'Test failed' ? 'hover for details' : head)}</b><em aria-hidden="true">ⓘ</em></button>`;
}

/* ── the worker drawer: model, backups, on/off; generation and escalation folded away ── */
function aimWorkerBaseline(w) {
  const c = w.config || {}, e = c.escalation || {}, backups = aimBackups(c);
  // An embedding worker is on exactly while it has a model: switched off, it shows Off whatever model it last had.
  const target = w.capability === 'EMBEDDING' && c.enabled === false ? '' : aimTarget(c);
  return { target, ...Object.fromEntries(Array.from({ length: AIM_BACKUPS }, (_, i) => [`backup_${i}`, backups[i] || ''])), temperature: c.temperature ?? '', max_output_tokens: c.max_output_tokens ?? '', context_window: c.context_window ?? '', prompt_token_budget: c.prompt_token_budget ?? '', reasoning_effort: c.reasoning_effort || '', timeout_seconds: c.timeout_seconds ?? '', retry_count: c.retry_count ?? '', max_concurrency: c.max_concurrency ?? '', use_structured_output: c.use_structured_output !== false, enabled: c.enabled !== false, esc_target: e.model ? `model:${e.model}` : e.tier ? `tier:${e.tier}` : '', esc_threshold: e.confidence_threshold ?? '', ...Object.fromEntries(Object.keys(AIM_CONDITIONS).map(k => [`esc_${k}`, (e.conditions || []).includes(k)])) };
}
function aimDrawerValues(w) { const base = aimWorkerBaseline(w); return Object.fromEntries(Object.keys(base).map(k => [k, fv('aiw', k, base[k])])); }
const aimDrawerBackups = v => Array.from({ length: AIM_BACKUPS }, (_, i) => v[`backup_${i}`]).filter(Boolean);
function aimWarnings(w, v) {
  const m = aimModel(aimTargetModel(v.target)), out = [];
  if (!m) return out;
  if (w.structured_output_required && m.supports_structured_output === false) out.push(`${m.name} cannot return structured output, which ${w.label} requires.`);
  else if (w.structured_output_required && m.supports_structured_output == null) out.push(`Structured Output Required: it is unknown whether ${m.name} returns JSON reliably.`);
  if (m.context_window && m.context_window < w.min_context_tokens) out.push(`This model may not satisfy ${w.label} requirements (${aimTokens(m.context_window)} context; ${aimTokens(w.min_context_tokens)} recommended).`);
  if (v.context_window && m.context_window && Number(v.context_window) > m.context_window) out.push(`Context ${aimTokens(Number(v.context_window))} exceeds the ${aimTokens(m.context_window)} ${m.name} runs with.`);
  const windowSize = Number(v.context_window) || m.context_window;
  if (w.trims_prompt && v.prompt_token_budget && windowSize && Number(v.prompt_token_budget) >= windowSize) out.push(`A ${aimTokens(Number(v.prompt_token_budget))} prompt budget is no smaller than the ${aimTokens(windowSize)} context, so it never trims.`);
  if (aimDrawerBackups(v).includes(m.name)) out.push('A backup cannot be the model itself.');
  return out;
}
// The worker editor's frame: who it is, what it needs, and a footer that stays in reach while the body scrolls.
function aimEditorHead(w, tags = '') {
  const [health, tone] = aimHealthState(w);
  return `<header class="aim-ed-head"><span class="aim-wk-mono" style="--h:${aimHue(w.worker_type)}" aria-hidden="true">${esc(aimMonogram(w.label))}</span>
      <div class="aim-ed-title"><h3 id="aim-drawer-title">${esc(w.label)}</h3><p>${esc(w.description || '')}</p></div>
      <button type="button" class="aim-ed-close" data-act="aim-drawer-close" aria-label="Close" title="Close"><svg viewBox="0 0 16 16" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/></svg></button></header>
    <div class="aim-ed-tags"><span class="aim-health ${tone}"><i aria-hidden="true"></i>${health}</span>${tags}</div>`;
}
function aimEditorFoot(w) {
  const test = AIM.tests[`worker:${w.worker_type}`];
  return `<footer class="aim-ed-foot">${test ? aimTestResult(test) : ''}<div class="aim-ed-actions">${btn(isBusy(`aim-wtest-${w.worker_type}`) ? 'Testing…' : 'Test', 'aim-worker-test', { worker: w.worker_type }, '', isBusy(`aim-wtest-${w.worker_type}`))}${btn(isBusy('aim-worker-save') ? 'Saving…' : 'Save', 'aim-worker-save', { worker: w.worker_type }, 'primary', isBusy('aim-worker-save'))}</div></footer>`;
}
const aimEditorSection = (title, hint, body, extra = '') => `<section class="aim-ed-sec ${extra}"><div class="aim-ed-sec-head"><h4>${title}</h4>${hint ? `<span>${hint}</span>` : ''}</div>${body}</section>`;
function aimDrawer() {
  const w = (aimData().workers || []).find(x => x.worker_type === AIM.drawer);
  if (!w) return '';
  if (w.capability === 'EMBEDDING') return aimEmbedderDrawer(w);
  const v = aimDrawerValues(w), model = aimModel(aimTargetModel(v.target)), d = aimData(), warnings = aimWarnings(w, v);
  const f = (key, label, extra = '') => `<label class="field" for="aiw-${key}"><span>${label}</span>${inputF('aiw', key, v[key], extra)}</label>`;
  // Filled backups plus one empty slot, so the list grows as you fill it.
  const shown = Math.min(AIM_BACKUPS, aimDrawerBackups(v).length + 1);
  const filled = aimDrawerBackups(v).length;
  const backups = Array.from({ length: shown }, (_, i) => `<li class="${v[`backup_${i}`] ? '' : 'slot'}"><b aria-hidden="true">${v[`backup_${i}`] ? i + 1 : '+'}</b><label class="field" for="aiw-backup_${i}"><span class="sr-only">Backup ${i + 1}</span><select class="select" id="aiw-backup_${i}" data-form="aiw" data-field="backup_${i}" data-live="1" data-picker>${aimModelOptions(v[`backup_${i}`], v[`backup_${i}`] ? 'None (remove)' : filled ? 'Add another backup' : 'Add a backup')}</select></label></li>`).join('');
  const reasoning = model?.supports_reasoning === true ? `<label class="field" for="aiw-reasoning_effort"><span>Reasoning effort</span><select class="select" id="aiw-reasoning_effort" data-form="aiw" data-field="reasoning_effort">${aimOpt('', 'Model default', v.reasoning_effort)}${['low', 'medium', 'high'].map(x => aimOpt(x, x.toUpperCase(), v.reasoning_effort)).join('')}</select></label>` : '';
  const conditions = Object.entries(AIM_CONDITIONS).map(([k, label]) => checkF('aiw', `esc_${k}`, v[`esc_${k}`], label)).join('');
  const escTargets = aimOpt('', 'No escalation', v.esc_target) + Object.entries(d.tiers || {}).map(([t, x]) => aimOpt(`tier:${t}`, `Tier ${t}`, v.esc_target, { name: `Tier ${t}`, sub: x.model ? `→ ${x.model}` : '' })).join('') + aimModels().filter(m => m.enabled).map(m => aimModelOpt(`model:${m.name}`, m.name, v.esc_target)).join('');
  const tags = `${w.structured_output_required ? '<span class="pill brand" title="Its answers are parsed as typed JSON, so the model must return JSON reliably">Structured Output Required</span>' : ''}<span class="pill plain" title="The smallest context window a model should give this worker">needs ${esc(aimTokens(w.min_context_tokens))} context</span>`;
  const enabled = `<label class="aim-switch" for="aiw-enabled"><input type="checkbox" id="aiw-enabled" data-form="aiw" data-field="enabled" ${v.enabled ? 'checked' : ''}><i aria-hidden="true"></i><span><b>Worker enabled</b><small>Off: ${esc(w.label)} sends nothing to any model.</small></span></label>`;
  return `<aside class="aim-drawer aim-ed" role="dialog" aria-modal="false" aria-labelledby="aim-drawer-title">${aimEditorHead(w, tags)}
    <div class="aim-ed-body">
    ${warnings.length ? `<div class="settings-notice" role="status">${warnings.map(x => `<p>${esc(x)}</p>`).join('')}</div>` : ''}
    ${aimEditorSection('Model', '', `<label class="field" for="aiw-target"><span class="sr-only">Model</span><select class="select" id="aiw-target" data-form="aiw" data-field="target" data-live="1" data-picker>${aimTargetOptions(v.target)}</select></label>`)}
    ${aimEditorSection('Backups', 'Tried in this order', `<ol class="aim-ed-chain">${backups}</ol>`)}
    ${enabled}
    ${aimDirectOpenRouter(d) ? '' : `${settingsDetails('aim-generation', 'Generation settings', `<div class="settings-grid">${f('temperature', 'Temperature', 'type="number" min="0" max="2" step="0.1" placeholder="Model default"')}${f('max_output_tokens', 'Max output tokens', `type="number" min="1" max="${model?.max_output_tokens || 200000}" placeholder="Model default"`)}${f('context_window', 'Context window (tokens)', `type="number" min="512" placeholder="${attr(model?.context_window ? `Model: ${model.context_window}` : 'Model default')}" data-live="1"`)}${w.trims_prompt ? f('prompt_token_budget', 'Prompt token budget', 'type="number" min="256" placeholder="No trimming" data-live="1"') : ''}${reasoning}${f('timeout_seconds', 'Timeout (seconds)', 'type="number" min="1" max="3600" placeholder="Server default"')}${f('retry_count', 'Retries', 'type="number" min="0" max="10" placeholder="Server default"')}${f('max_concurrency', 'Maximum concurrency', 'type="number" min="1" max="100" placeholder="No limit"')}</div><div class="settings-checks">${checkF('aiw', 'use_structured_output', v.use_structured_output, 'Structured output (JSON mode)')}</div>${w.trims_prompt ? '<p class="settings-help">Over the prompt token budget, the least relevant details are left out. Required requirements never are.</p>' : ''}`)}
    ${settingsDetails('aim-escalation', 'Quality escalation', `<p class="settings-help">When an answer is not good enough, ask a stronger model once.</p><div class="settings-grid"><label class="field" for="aiw-esc_target"><span>Escalate to</span><select class="select" id="aiw-esc_target" data-form="aiw" data-field="esc_target" data-picker>${escTargets}</select></label>${f('esc_threshold', 'Confidence threshold', 'type="number" min="0" max="1" step="0.05" placeholder="e.g. 0.85"')}</div><div class="settings-checks">${conditions}</div>`)}`}
    </div>${aimEditorFoot(w)}</aside>`;
}
// An embedding worker (the Embedder): one fixed EMBEDDING model or Off. No tiers, backups, generation settings or
// escalation — vectors of another model cannot be compared, and Apply refuses them anyway.
function aimEmbedderDrawer(w) {
  const v = aimDrawerValues(w), m = aimModel(aimTargetModel(v.target));
  const available = aimModels().some(x => x.enabled && aimFits(x, 'EMBEDDING'));
  const size = m ? (m.embedding_dimensions ? `${m.embedding_dimensions} dimensions` : 'unknown — press Test on the model in Models, or set its vector size there') : '';
  return `<aside class="aim-drawer aim-ed" role="dialog" aria-modal="false" aria-labelledby="aim-drawer-title">${aimEditorHead(w, '<span class="pill plain">Embedding model only</span>')}
    <div class="aim-ed-body">
    ${available ? '' : '<div class="settings-notice" role="status"><p>No embedding models yet. Sync from LiteLLM in Models, and mark a model as an embedding model if discovery did not.</p></div>'}
    ${aimEditorSection('Model', 'One fixed model, or Off', `<label class="field" for="aiw-target"><span class="sr-only">Model</span><select class="select" id="aiw-target" data-form="aiw" data-field="target" data-live="1" data-picker>${aimTargetOptions(v.target, 'EMBEDDING')}</select></label>${m ? `<p class="settings-help">Vector size: ${esc(size)}</p>` : ''}`)}
    </div>${aimEditorFoot(w)}</aside>`;
}
function aimWorkerPayload(w) {
  if (w.capability === 'EMBEDDING') {
    const [kind, name] = String(aimDrawerValues(w).target || '').split(/:(.*)/s), model = kind === 'model' ? name : null;
    return { revision: aimRev(), model_mode: 'FIXED', primary_model: model, tier_name: null, fallback_model: null, secondary_models: [], escalation: null, enabled: !!model };
  }
  const v = aimDrawerValues(w), num = x => x === '' || x == null ? null : Number(x);
  const [kind, name] = String(v.esc_target || '').split(/:(.*)/s);
  const conditions = Object.keys(AIM_CONDITIONS).filter(k => v[`esc_${k}`]);
  const backups = [...new Set(aimDrawerBackups(v))];
  return { revision: aimRev(), ...aimTargetFields(v.target, w.config), fallback_model: backups[0] || null, secondary_models: backups.slice(1), temperature: num(v.temperature), max_output_tokens: num(v.max_output_tokens), context_window: num(v.context_window), prompt_token_budget: num(v.prompt_token_budget), reasoning_effort: v.reasoning_effort || null, timeout_seconds: num(v.timeout_seconds), retry_count: num(v.retry_count), max_concurrency: num(v.max_concurrency), use_structured_output: !!v.use_structured_output, enabled: !!v.enabled,
    escalation: kind && conditions.length ? { model: kind === 'model' ? name : null, tier: kind === 'tier' ? name : null, conditions, confidence_threshold: num(v.esc_threshold) } : null };
}

/* ───────────── models: catalog and tiers ───────────── */
const AIM_SEARCH_FROM = 9;  // a shorter list is read faster than it is searched
function aimModelMatches(m, q, labels) {
  const hay = [m.name, m.provider, m.underlying_model, ...(m.used_by || []).map(u => labels[u] || u)].filter(Boolean).join(' ').toLowerCase();
  return String(q || '').toLowerCase().split(/\s+/).filter(Boolean).every(w => hay.includes(w));
}
function aimModelSearch(all, q) {
  return `<div class="aim-mf" role="search"><div class="aim-mf-top"><label class="aim-mf-search"><svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="7" cy="7" r="4.5" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.5 10.5L14 14" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg><input type="search" id="aim-mf-q" data-form="aim-mf" data-field="q" data-live="1" value="${attr(q)}" placeholder="Search ${all.length} models by name, provider or worker" aria-label="Search models" autocomplete="off" spellcheck="false"></label></div></div>`;
}
function aimModelsTab() {
  const d = aimData(), labels = Object.fromEntries((d.workers || []).map(w => [w.worker_type, w.label]));
  const all = aimModels(), long = all.length >= AIM_SEARCH_FROM, q = long ? fv('aim-mf', 'q', '') : '';
  const list = all.filter(m => aimModelMatches(m, q, labels));
  const cards = list.map(m => aimModelCard(m, labels, d)).join('');
  const none = all.length && !list.length ? `<section class="card aim-mf-none"><div class="settings-empty"><strong>No models match</strong>${btn('Clear', 'aim-mf-clear', {}, 'sm')}</div></section>` : '';
  const direct = aimDirectOpenRouter(d);
  const litellm = btn(isBusy('aim-sync') ? 'Syncing…' : 'Sync from LiteLLM', 'aim-sync', {}, 'primary sm', isBusy('aim-sync'));
  const openrouter = btn(AIM.orOpen ? 'Close OpenRouter' : 'Add from OpenRouter', 'aim-or-toggle', {}, 'primary sm');
  return `<div class="aim-section-head row between wrap gap10"><div class="card-title">Models</div>
      <div class="row gap8 wrap">${direct ? openrouter : litellm}</div></div>
    ${direct && AIM.orOpen ? aimPanel(aimOpenRouterPanel()) : ''}${long ? aimModelSearch(all, q) : ''}${none}${cards ? `<div class="aim-grid">${cards}</div>` : none ? '' : `<section class="card"><div class="settings-empty"><strong>No models yet</strong><p>${direct ? 'Add the OpenRouter models your workers may use.' : 'Connect LiteLLM in Settings, then sync to list what it serves.'}</p></div></section>`}
    ${aimRemoved()}${aimTiers()}`;
}
/* ── a model card: who it is, how it is doing, what it can do, who uses it ── */
// A model's full name, never cut: the provider path ("groq/qwen/") dimmed before the model itself, with break points
// after "/", ":" and "-" so a long name wraps at a sensible place.
function aimModelName(name) {
  const text = String(name || ''), cut = text.lastIndexOf('/') + 1;
  const soft = part => esc(part).replace(/([/:\-])/g, '$1<wbr>');
  return `${cut ? `<span class="aim-mcard-path">${soft(text.slice(0, cut))}</span>` : ''}${soft(text.slice(cut))}`;
}
// A stable colour per model, so the same model looks the same everywhere it appears.
function aimHue(name) { let h = 0; for (const ch of String(name)) h = (h * 31 + ch.charCodeAt(0)) % 360; return h; }
function aimMonogram(name) {
  const parts = String(name).replace(/^[^/]*\//, '').split(/[-_:.\s/]+/).filter(Boolean);
  const next = parts.slice(1).find(x => /^[a-z]/i.test(x));
  return ((parts[0]?.[0] || '?') + (next?.[0] || parts[0]?.[1] || '')).toUpperCase();
}
const AIM_HEALTH = { HEALTHY: ['Healthy', 'good'], UNHEALTHY: ['Unhealthy', 'bad'] };
const AIM_CAPS = [['JSON', 'supports_structured_output', '{ }'], ['reasoning', 'supports_reasoning', '◇']];  // the ones a worker's settings depend on
function aimModelCard(m, labels, d) {
  const test = AIM.tests[`model:${m.name}`], open = AIM.more?.[m.name], [healthLabel, tone] = AIM_HEALTH[m.health_status] || ['Not tested', 'muted'];
  const users = m.used_by || [], shown = users.slice(0, 3), hidden = users.length - shown.length;
  const sub = [m.provider || 'provider unknown', m.underlying_model && m.underlying_model !== m.name ? m.underlying_model : ''].filter(Boolean).join(' · ');
  const caps = AIM_CAPS.map(([n, key, icon]) => { const v = m[key]; return `<span class="aim-cap ${v === true ? 'yes' : v === false ? 'no' : 'unk'}" title="${attr(`${n}: ${aimYes(v)}`)}"><i aria-hidden="true">${icon}</i>${n}<b aria-hidden="true">${v === true ? '✓' : v === false ? '✗' : '?'}</b></span>`; }).join('');
  const stat = (k, v) => `<div><dt>${k}</dt><dd>${v}</dd></div>`;
  const tags = [aimHostTag(m.name), aimDirectOpenRouter(d) || m.present_in_litellm || m.connection_id ? '' : pill('Not in LiteLLM', 'warn'), m.enabled ? '' : pill('Disabled', 'muted'), m.model_type === 'EMBEDDING' ? pill('embedding', 'plain') : ''].join('');
  const more = open ? `<div class="aim-mcard-more">${aimDirectOpenRouter(d) ? '' : `<label class="aim-switch" for="aim-emb-${attr(m.name)}"><input type="checkbox" id="aim-emb-${attr(m.name)}" data-act-change="aim-model-embedding" data-name="${attr(m.name)}" ${m.model_type === 'EMBEDDING' ? 'checked' : ''}><i aria-hidden="true"></i><span><b>Embedding model</b></span></label>`}${m.model_type === 'EMBEDDING' ? `<label class="field" for="aim-dims-${attr(m.name)}"><span>Vector size (dimensions)</span><input class="input" type="number" min="1" max="65536" id="aim-dims-${attr(m.name)}" value="${attr(m.embedding_dimensions ?? '')}" placeholder="${attr(m.discovered?.embedding_dimensions ? `Discovered: ${m.discovered.embedding_dimensions}` : 'Unknown — run Test')}" data-act-change="aim-model-dims" data-name="${attr(m.name)}"></label>` : ''}${btn(isBusy('aim-model-remove') ? 'Deleting…' : 'Delete model', 'aim-model-remove', { name: m.name }, 'sm danger', isBusy('aim-model-remove'))}</div>` : '';
  const refs = AIM.refs?.[m.name];
  return `<article class="card aim-mcard ${m.enabled ? '' : 'off'}" style="--h:${aimHue(m.name)}" data-model="${attr(m.name)}" tabindex="-1">
    <header class="aim-mcard-head"><span class="aim-mcard-mono" aria-hidden="true">${esc(aimMonogram(m.name))}</span>
      <div class="aim-mcard-title"><div class="aim-mcard-name mono b" title="${attr(m.name)}">${aimModelName(m.name)}</div><div class="xs muted ellipsis" title="${attr(sub)}">${esc(sub)}</div></div>
      <span class="aim-health ${tone}"><i aria-hidden="true"></i>${healthLabel}</span></header>
    ${tags ? `<div class="aim-mcard-tags">${tags}</div>` : ''}
    <dl class="aim-mcard-stats">${stat('Context', esc(aimTokens(m.context_window)))}${stat('Latency', aimLatency(m.health_latency_ms))}</dl>
    <div class="aim-mcard-caps">${caps}</div>
    <div class="aim-mcard-users" title="${attr(users.map(u => labels[u] || u).join(', '))}">${users.length ? `<span class="xs muted">Used by</span>${shown.map(u => `<span class="aim-user">${esc(labels[u] || u)}</span>`).join('')}${hidden ? `<span class="aim-user more">+${hidden} more</span>` : ''}` : '<span class="xs faint">Not used by any worker</span>'}</div>
    ${aimFallbacks(m)}
    ${refs ? `<div class="settings-error small" role="alert"><strong>Not deleted.</strong> Still used by: ${refs.map(esc).join(', ')}. Change those first.</div>` : ''}
    ${more}
    <footer class="aim-mcard-foot">${btn(isBusy(`aim-mtest-${m.name}`) ? 'Testing…' : 'Test', 'aim-model-test', { name: m.name }, 'sm', isBusy(`aim-mtest-${m.name}`))}${btn(m.enabled ? 'Disable' : 'Enable', 'aim-model-toggle', { name: m.name, on: m.enabled ? '' : '1' }, 'sm')}
      <button type="button" class="btn sm aim-mcard-dots ${open ? 'on' : ''}" data-act="aim-model-more" data-name="${attr(m.name)}" aria-expanded="${open ? 'true' : 'false'}" aria-label="More for ${attr(m.name)}" title="More">⋯</button></footer>
    ${test ? aimModelTestLine(test) : ''}</article>`;
}
// Latency from the model's health check: milliseconds while short, seconds once it is long.
const aimLatency = ms => ms == null ? '—' : ms < 10000 ? `${ms}<small>ms</small>` : `${Math.round(ms / 100) / 10}<small>s</small>`;
// How long a failing model rests before it is tried again: the model's own choice, or the Reliability setting.
const AIM_REST = [['', 'Reliability setting'], [60, '1 minute'], [300, '5 minutes'], [900, '15 minutes'], [1800, '30 minutes'],
  [3600, '1 hour'], [21600, '6 hours'], [86400, '24 hours']];
const aimRestLabel = s => s ? (AIM_REST.find(([v]) => v === s)?.[1] || (s < 3600 ? `${Math.round(s / 60)} minutes` : `${Math.round(s / 3600)} hours`)) : null;
// A model's own failover: the models every worker on it falls back to, in order, and how long it rests.
function aimFallbacks(m) {
  const editing = AIM.fbEdit === m.name, list = m.fallback_models || [], rest = aimRestLabel(m.rest_seconds);
  const set = list.length || rest, open = AIM.more?.[m.name];
  const edit = btn(editing ? 'Cancel' : 'Fallbacks', 'aim-fb-edit', { name: m.name }, 'sm aim-fb-btn');
  const view = set || open ? `<div class="aim-mcard-fb"><div class="row between gap6"><span class="xs muted">Falls back to</span>${edit}</div>
    ${aimBackupChain(list, 'No fallback', 'Fallback')}${rest ? `<span class="xs muted">Rests ${esc(rest)} after a failure</span>` : ''}</div>` : '';
  if (!editing) return view;
  const key = `fb-${m.name}`, values = Array.from({ length: 4 }, (_, i) => fv(key, `m${i}`, list[i] || ''));
  const shown = Math.min(4, values.filter(Boolean).length + 1);
  const others = aimModels().filter(x => x.enabled && x.name !== m.name).map(x => x.name);
  const options = selected => aimOpt('', 'None', selected) + [...new Set([...others, ...(selected ? [selected] : [])])].map(n => aimModelOpt(n, n, selected)).join('');
  const selects = Array.from({ length: shown }, (_, i) => `<label class="field" for="${attr(key)}-m${i}"><span>Fallback ${i + 1}</span><select class="select" id="${attr(key)}-m${i}" data-form="${attr(key)}" data-field="m${i}" data-live="1" data-picker>${options(values[i])}</select></label>`).join('');
  const restValue = fv(key, 'rest', m.rest_seconds ?? '');
  return `<div class="aim-mcard-fb editing">${selects}
    ${aimDirectOpenRouter(aimData()) ? '' : `<label class="field" for="${attr(key)}-rest"><span>Rest after a failure</span><select class="select" id="${attr(key)}-rest" data-form="${attr(key)}" data-field="rest">${AIM_REST.map(([v, t]) => aimOpt(v, t, restValue)).join('')}</select></label>`}
    ${btn(isBusy('aim-fb') ? 'Saving…' : 'Save fallbacks', 'aim-fb-save', { name: m.name }, 'primary sm', isBusy('aim-fb'))}</div>`;
}
// Models a person removed: out of every picker and the configuration, and left removed by a sync, until restored.
function aimRemoved() {
  const list = aimData().removed_models || [];
  if (!list.length) return '';
  const rows = list.map(r => `<div class="row between gap10" style="padding:6px 0"><span><span class="mono">${esc(r.name)}</span> <span class="xs muted">removed ${esc(fmtDateTime(r.removed_at))}</span></span>${btn(isBusy('aim-model-restore') ? 'Restoring…' : 'Restore', 'aim-model-restore', { name: r.name }, 'sm', isBusy('aim-model-restore'))}</div>`).join('');
  return aimPanel(settingsDetails('aim-removed', `Removed models (${list.length})`, `${rows}`));
}
/* ── Add from OpenRouter: rank its list, tick the ones to add ── */
const AIM_OR_RANKS = { cheapest: 'Cheapest', context: 'Largest context', newest: 'Newest', quality: 'Quality (benchmarks)' };
const AIM_OR_NEEDS = [['free', 'Free only'], ['structured', 'JSON output']];
const aimOrForm = () => ({ rank: 'cheapest', structured: true, ...(S.forms['aim-or'] || {}) });
const aimPrice = n => n == null ? 'unknown' : n === 0 ? 'free' : `$${n < 1 ? n.toFixed(2) : n.toFixed(n < 10 ? 1 : 0)}`;
function aimOpenRouterPanel() {
  const f = aimOrForm(), r = AIM.or, ranks = r?.ranks || ['cheapest', 'context', 'newest'];
  const rank = `<label class="field" for="aim-or-rank"><span>Rank by</span><select class="select" id="aim-or-rank" data-form="aim-or" data-field="rank">${ranks.map(k => aimOpt(k, AIM_OR_RANKS[k] || k, f.rank)).join('')}</select></label>`;
  const needs = `<div class="row gap12 wrap" role="group" aria-label="Must have">${AIM_OR_NEEDS.map(([key, text]) => checkF('aim-or', key, f[key], text)).join('')}</div>`;
  const loadingNow = isBusy('aim-or-preview');
  const actions = btn(loadingNow ? 'Finding…' : 'Find models', 'aim-or-preview', {}, 'primary sm', loadingNow);
  return `<div class="settings-group aim-or"><div class="row gap12 wrap aim-or-bar">${rank}${needs}${actions}</div>${r ? aimOrResults(r) : ''}</div>`;
}
function aimOrResults(r) {
  if (!r.models.length) return `<div class="settings-empty"><strong>No OpenRouter model fits</strong><p>None of the ${r.listed} models OpenRouter lists fit, or you already have them.</p></div>`;
  const picked = AIM.orPicked || new Set();
  const rows = r.models.map(m => {
    const id = m.model_id;
    return `<tr data-or-model="${attr(id)}"><td><input type="checkbox" data-act-change="aim-or-pick" data-id="${attr(id)}" ${picked.has(id) ? 'checked' : ''} aria-label="Add ${attr(m.name || id)}"></td>
      <td><div class="b">${esc(m.name || id)}</div><div class="xs muted mono">${esc(id)}</div></td>
      <td class="nowrap">${esc(aimPrice(m.input_per_million))} / ${esc(aimPrice(m.output_per_million))}</td>
      <td class="nowrap">${esc(aimTokens(m.context_window))}</td>
      <td><div class="row gap4 wrap">${m.free ? pill('Free', 'good') : ''}${m.structured_output ? pill('JSON', 'plain') : ''}</div></td></tr>`;
  }).join('');
  const n = r.models.filter(m => picked.has(m.model_id)).length;
  return `<p class="small muted mt10" role="status">Top ${r.models.length} of ${r.matching}</p>
    <div class="aim-wk-wrap"><table class="aim-or-table"><thead><tr><th><span class="sr-only">Add</span></th><th>Model</th><th>Price in / out (1M)</th><th>Context</th><th>Has</th></tr></thead><tbody>${rows}</tbody></table></div>
    <div class="row gap8 wrap mt10">${btn(isBusy('aim-or-add') ? 'Adding…' : `Add ${n} model${n === 1 ? '' : 's'}`, 'aim-or-add', {}, 'primary sm', !n || isBusy('aim-or-add'))}</div>`;
}
function aimTiers() {
  const d = aimData(), tiers = d.tiers || {};
  const tierRows = Object.entries(tiers).map(([name, t]) => `<tr><td class="mono">${esc(name)}<div class="settings-help">${esc(t.description || '')}</div></td><td><select class="select aim-inline" aria-label="Model for tier ${attr(name)}" data-picker data-act-change="aim-tier-model" data-tier="${attr(name)}">${aimModelOptions(t.enabled === false ? '' : t.model)}</select></td></tr>`).join('');
  return aimPanel(settingsGroup('Tiers', 'Change the model behind a tier and every worker on it follows.', `<div class="mon-table-wrap"><table class="mon-table"><thead><tr><th>Tier</th><th>Model</th></tr></thead><tbody>${tierRows}</tbody></table></div>`));
}
/* ───────────── reliability ───────────── */
function aimReliability() {
  return aimPanel(typeof foPanel === 'function' ? foPanel() : settingsGroup('Automatic failover', '', '<p class="settings-help">Unavailable.</p>'));
}

/* ───────────── settings: route, connection, history ───────────── */
// The route as two cards: which one is in use, what each means, and why one cannot be chosen yet.
function aimRouteCards(g) {
  const card = (on, lite, ready, why, title, desc) => `<button type="button" class="aim-route ${on ? 'on' : ''}" data-act="${on ? '' : 'set-gateway'}" data-on="${lite ? '1' : ''}" aria-pressed="${on}"
    ${!on && (!ready || isBusy('gateway')) ? `disabled title="${attr(ready ? 'Switching…' : why)}"` : ''}><span class="aim-route-sym" aria-hidden="true">${lite ? '⇄' : '→'}</span><span class="aim-route-text"><b>${esc(title)}</b><small>${esc(!on && !ready ? why : desc)}</small></span><em>${on ? 'In use' : !ready ? 'Not ready' : isBusy('gateway') ? 'Switching…' : 'Switch'}</em></button>`;
  return `<div class="aim-routes" role="group" aria-label="AI gateway">${card(g.gateway_enabled, true, g.litellm_ready, 'Save a LiteLLM base URL below first', 'LiteLLM gateway', 'Only LiteLLM’s models, with backups, failover and health.')}${card(!g.gateway_enabled, false, g.direct_ready, `Save an API key for ${g.direct_label} in Settings → API keys first`, `${g.direct_label} (direct)`, g.direct_provider === 'openrouter' ? 'Only your OpenRouter models, with OpenRouter backups.' : 'Every worker calls this provider with the models below.')}</div>`;
}
function aimSettings() {
  const d = aimData(), label = d.gateway?.direct_label || 'the direct provider';
  const route = d.gateway ? aimPanel(settingsGroup('Route', esc(gatewayNow(d.gateway)), aimRouteCards(d.gateway)), 'aim-set') : '';
  const direct = D.settings?.ai ? `<form id="settings-editor" data-form="ai" class="aim-direct-form" novalidate><fieldset ${isBusy('settings-ai') ? 'disabled' : ''}><div id="settings-error" class="settings-error" role="alert" ${SETTING_ERRORS.ai ? '' : 'hidden'}>${esc(SETTING_ERRORS.ai || '')}</div>${renderAISettings()}</fieldset></form>` : '';
  const directGroup = direct ? (d.gateway_enabled ? settingsDetails('aim-direct', `Direct provider · ${esc(label)} (used when the route is direct)`, direct) : settingsGroup(`Direct provider · ${esc(label)}`, '', direct)) : '';
  const litellm = aimConnection();
  return route + aimPanel(d.gateway_enabled ? litellm + directGroup : `<div class="aim-direct-models" data-route="direct">${directGroup}</div>` + settingsDetails('aim-litellm', 'LiteLLM connection (for when you switch the route)', litellm), 'aim-set') + (aimNoCatalog(d) ? '' : aimPanel(aimHistoryGroup(), 'aim-set'));
}
function aimConnection() {
  const c = aimData().connection || {}, [label, tone] = AIM_CONN[c.status] || AIM_CONN.UNKNOWN, t = AIM.tests.connection;
  const error = t ? t.error : c.last_error;
  return settingsGroup('LiteLLM', pill(label, tone), `${c.secret_storage === false ? '<div class="settings-notice">Key storage is unavailable until the server has a SECRET_KEY.</div>' : ''}<div class="settings-grid aim-conn-grid"><label class="field" for="aim-conn-base_url"><span>LiteLLM base URL</span>${inputF('aim-conn', 'base_url', c.base_url_saved || '', `type="url" placeholder="${attr(c.base_url_env || 'http://localhost:4000')}"`)}<span class="settings-help">${c.base_url_env && !c.base_url_saved ? `Using the server default ${esc(c.base_url_env)}.` : ''}</span></label><label class="field" for="aim-conn-api_key"><span>LiteLLM API key</span>${inputF('aim-conn', 'api_key', '', `type="password" autocomplete="off" spellcheck="false" placeholder="${attr(c.api_key_configured ? `Saved ${c.api_key_hint || ''}` : 'sk-…')}"`)}<span class="settings-help">Leave blank to keep the saved key.</span></label></div><div class="aim-conn-foot">${btn(isBusy('aim-conn') ? 'Saving…' : 'Save', 'aim-conn-save', {}, 'primary sm', isBusy('aim-conn'))}${btn(isBusy('aim-conn-test') ? 'Testing…' : 'Test Connection', 'aim-conn-test', {}, 'sm', isBusy('aim-conn-test'))}${c.api_key_configured ? btn('Remove saved key', 'aim-conn-key-remove', {}, 'sm ghost') : ''}</div>${error ? `<p class="settings-error" role="alert">${esc(error)}</p>` : ''}`);
}
const AIM_HISTORY_SHOWN = 6;  // versions listed before "Show all"
function aimHistoryGroup() {
  if (AIM.versions === null && !isBusy('aim-history')) aimHistory();
  const all = AIM.versions || [], list = AIM.historyAll ? all : all.slice(0, AIM_HISTORY_SHOWN);
  const versions = list.map((v, i) => `<li class="${i === 0 ? 'on' : ''}"><span class="aim-hist-v mono">v${v.version}</span>
    <div class="aim-hist-main"><b>${esc(v.summary || 'No summary')}</b><small>${esc(v.changed_by)} · ${esc(String(v.source || '').toLowerCase())} · ${esc(fmtDateTime(v.created_at))}${v.restored_from_version ? ` · (from v${v.restored_from_version})` : ''}</small></div>
    ${i === 0 ? pill('Active', 'good') : btn('Roll back', 'aim-restore', { id: v.id, version: v.version }, 'sm ghost', isBusy('aim-restore'))}</li>`).join('');
  const more = all.length > AIM_HISTORY_SHOWN ? `<button type="button" class="aim-hist-more" data-act="aim-history-all" aria-expanded="${!!AIM.historyAll}">${AIM.historyAll ? 'Show fewer' : `Show all ${all.length} versions`}</button>` : '';
  return settingsGroup('History', '', `${versions ? `<ol class="aim-hist">${versions}</ol>${more}` : AIM.versions ? '<div class="fo-empty"><b>No versions yet</b><span>The first saved change appears here.</span></div>' : loading()}`);
}
async function aimHistory() {
  S.busy['aim-history'] = true;
  try { AIM.versions = (await api('/api/settings/ai/versions')).versions || []; }
  catch (err) { AIM.versions = []; toast(err.message, true); }
  finally { delete S.busy['aim-history']; render(); }
}

const aimWorkerByType = type => (aimData().workers || []).find(x => x.worker_type === type);
const AI_MODELS_ACTIONS = {
  'aim-reload': () => { AIM.error = ''; AIM.data = undefined; render(); },
  'aim-tab': el => { AIM.tab = el.dataset.tab; AIM.drawer = null; render(); },
  'aim-worker': el => { AIM.drawer = el.dataset.worker; delete S.forms.aiw; AIM.tab = 'workers'; render(); document.getElementById('aiw-target')?.focus(); },
  'aim-fix': el => {
    const t = aimFixTarget(el.dataset.path);
    if (!t) return;
    AIM.tab = t.tab; AIM.drawer = t.worker || null;
    if (t.worker) delete S.forms.aiw;
    if (t.details) SETTING_DETAILS.add(t.details);
    if (t.fallbacks) { delete S.forms[`fb-${t.model}`]; AIM.fbEdit = t.model; }
    render();
    const target = document.querySelector(t.focus) || (t.worker && document.getElementById('aiw-target'));
    target?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
    target?.focus?.({ preventScroll: true });
  },
  'aim-size-cap': el => {
    const w = aimWorkerByType(el.dataset.worker), value = Number(el.dataset.value);
    return aimSave('aim-size', () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: { revision: aimRev(), max_output_tokens: value } }), `${w.label}: answers capped at ${aimTokens(value)} tokens`);
  },
  'aim-size-backup': el => {
    const w = aimWorkerByType(el.dataset.worker), list = [...new Set([...aimBackups(w.config), el.dataset.model])].slice(0, AIM_BACKUPS);
    return aimSave('aim-size', () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: { revision: aimRev(), fallback_model: list[0], secondary_models: list.slice(1) } }), `${el.dataset.model} is now a backup for ${w.label}`);
  },
  // Replaces the refusing model in the role it has for this worker: its model, one of its backups, or its escalation.
  'aim-size-use': el => {
    const w = aimWorkerByType(el.dataset.worker), c = w.config || {}, { model: name, replace: old, role } = el.dataset;
    let change;
    if (role === 'backup') {
      const list = [...new Set(aimBackups(c).map(m => m === old ? name : m))];
      change = { fallback_model: list[0] || null, secondary_models: list.slice(1) };
    } else if (role === 'escalation') {
      change = { escalation: { ...(c.escalation || {}), model: name, tier: null } };
    } else {
      // The new primary leaves the backups, where it would only be tried after itself.
      const list = aimBackups(c).filter(m => m !== name);
      change = { ...aimTargetFields(`model:${name}`, c), fallback_model: list[0] || null, secondary_models: list.slice(1) };
    }
    const where = role === 'backup' ? ' as a backup' : role === 'escalation' ? ' for escalation' : '';
    return aimSave('aim-size', () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: { revision: aimRev(), ...change } }), `${w.label} now uses ${name}${where} instead of ${old}`);
  },
  'aim-insight-toggle': el => { const t = el.dataset.worker; AIM.insightOpen = { ...(AIM.insightOpen || {}), [t]: !AIM.insightOpen?.[t] }; render(); },
  // One tap: the model and its backups go in one PUT, so the switch is one version (and one rollback).
  'aim-insight-apply': el => {
    const w = aimWorkerByType(el.dataset.worker), item = aimInsight(w.worker_type)?.[el.dataset.kind]?.[Number(el.dataset.index)];
    if (!item?.apply) return;
    const chain = [item.apply.fallback_model, ...(item.apply.secondary_models || [])].filter(Boolean);
    return aimSave(`aim-insight-${w.worker_type}`, () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: { revision: aimRev(), ...item.apply } }), `${w.label} now uses ${item.model}${chain.length ? `, then ${chain.join(' → ')}` : ''}`);
  },
  'aim-drawer-close': () => { AIM.drawer = null; delete S.forms.aiw; render(); },
  'aim-worker-save': async el => {
    const w = aimWorkerByType(el.dataset.worker);
    // The drawer closes only once the change is applied; a refused save keeps what was typed.
    const out = await aimSave('aim-worker-save', () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: aimWorkerPayload(w) }), `${w.label} saved`);
    if (out) { delete S.forms.aiw; AIM.drawer = null; render(); }
    return out;
  },
  'aim-worker-target': el => {
    const w = aimWorkerByType(el.dataset.worker);
    // An embedding worker is on exactly while it has a model (it is seeded off and never borrows a chat tier).
    const extra = w.capability === 'EMBEDDING' ? { enabled: !!el.value, model_mode: 'FIXED' } : {};
    return aimSave('aim-worker-target', () => api(`/api/settings/ai/workers/${encodeURIComponent(w.worker_type)}`, { method: 'PUT', body: { revision: aimRev(), ...aimTargetFields(el.value, w.config), ...extra } }), `${w.label} now uses ${el.value.replace(/^(model|tier):/, '') || (w.capability === 'EMBEDDING' ? 'nothing (off)' : 'its default')}`);
  },
  'aim-worker-test': el => { const w = el.dataset.worker; return busy(`aim-wtest-${w}`, async () => { AIM.tests[`worker:${w}`] = await api(`/api/settings/ai/workers/${encodeURIComponent(w)}/test`, { method: 'POST', body: { configuration: 'draft' } }); }); },
  'aim-model-test': el => {
    const n = el.dataset.name;
    return busy(`aim-mtest-${n}`, async () => {
      const t = AIM.tests[`model:${n}`] = await api(`/api/settings/ai/models/${encodeURIComponent(n)}/test`, { method: 'POST' });
      await aimLoad();
      if (t?.error && !t.success) toast(t.error, true, { title: `${n} · ${aimErrorHeadline(t.error)}`, top: true, ms: 10000 });
    });
  },
  'aim-model-toggle': el => {
    let dropped = [];
    return aimSave('aim-model', async () => { dropped = (await api(`/api/settings/ai/models/${encodeURIComponent(el.dataset.name)}`, { method: 'PUT', body: { revision: aimRev(), enabled: !!el.dataset.on } }))?.dropped || []; }, () => `${el.dataset.name} ${el.dataset.on ? 'enabled' : 'disabled'}${aimDropped(dropped)}`);
  },
  'aim-model-dims': el => {
    const m = aimModel(el.dataset.name) || {}, size = el.value === '' ? null : Number(el.value);
    return aimSave('aim-model', () => api(`/api/settings/ai/models/${encodeURIComponent(el.dataset.name)}`, { method: 'PUT', body: { revision: aimRev(), overrides: { ...(m.overrides || {}), embedding_dimensions: size } } }), 'Vector size saved');
  },
  'aim-model-embedding': el => aimSave('aim-model', () => api(`/api/settings/ai/models/${encodeURIComponent(el.dataset.name)}`, { method: 'PUT', body: { revision: aimRev(), model_type: el.checked ? 'EMBEDDING' : 'CUSTOM' } }), 'Model type saved'),
  'aim-sync': () => aimSave('aim-sync', async () => { AIM.tests.sync = await api('/api/settings/ai/models/sync', { method: 'POST' }); }, () => { const s = AIM.tests.sync || {}; return `${s.models ?? 0} models discovered${s.added?.length ? `, ${s.added.length} new` : ''}`; }),
  'aim-fb-edit': el => { const n = el.dataset.name; delete S.forms[`fb-${n}`]; AIM.fbEdit = AIM.fbEdit === n ? null : n; render(); },
  'aim-fb-save': async el => {
    const n = el.dataset.name, f = S.forms[`fb-${n}`] || {}, m = aimModel(n) || {};
    const list = Array.from({ length: 4 }, (_, i) => (`m${i}` in f ? f[`m${i}`] : (m.fallback_models || [])[i]) || '').filter(Boolean);
    const rest = 'rest' in f ? f.rest : m.rest_seconds ?? '';
    const out = await aimSave('aim-fb', () => api(`/api/settings/ai/models/${encodeURIComponent(n)}`, { method: 'PUT', body: { revision: aimRev(), fallback_models: [...new Set(list)], rest_seconds: rest === '' || rest == null ? null : Number(rest) } }), `Fallbacks for ${n} saved`);
    if (out) { AIM.fbEdit = null; delete S.forms[`fb-${n}`]; render(); }
    return out;
  },
  'aim-model-remove': el => {
    const n = el.dataset.name;
    if (!confirm(`Delete ${n} from Job Hunt OS? Its provider keeps it; you can restore it from Removed models.`)) return;
    AIM.refs = { ...(AIM.refs || {}) }; delete AIM.refs[n];
    let dropped = [];
    return aimSave('aim-model-remove', async () => {
      try { dropped = (await api(`/api/settings/ai/models/${encodeURIComponent(n)}/remove`, { method: 'POST', body: { revision: aimRev() } }))?.dropped || []; }
      catch (err) { if (err.status === 409 && err.detail?.references) { AIM.refs[n] = err.detail.references; render(); } throw err; }
      AIM.more = { ...(AIM.more || {}), [n]: false };
    }, () => `${n} deleted${aimDropped(dropped)}`);
  },
  'aim-model-restore': el => aimSave('aim-model-restore', () => api(`/api/settings/ai/models/${encodeURIComponent(el.dataset.name)}/restore`, { method: 'POST', body: { revision: aimRev() } }), `${el.dataset.name} restored`),
  'aim-mf-clear': () => { setF('aim-mf', 'q', ''); render(); },
  'aim-model-more': el => { AIM.more = { ...(AIM.more || {}), [el.dataset.name]: !AIM.more?.[el.dataset.name] }; render(); },
  'aim-or-toggle': () => {
    AIM.orOpen = !AIM.orOpen;
    if (!AIM.orOpen) { render(); return; }
    render();
    if (!AIM.or) return AI_MODELS_ACTIONS['aim-or-preview']();
  },
  'aim-or-preview': () => busy('aim-or-preview', async () => {
    const f = aimOrForm(), query = new URLSearchParams({ rank: f.rank });
    for (const [key] of AIM_OR_NEEDS) if (f[key]) query.set(key, 'true');
    AIM.or = await api(`/api/settings/ai/openrouter/models?${query}`);
    AIM.orPicked = new Set();
  }),
  'aim-or-pick': el => {
    const picked = AIM.orPicked || new Set();
    if (el.checked) picked.add(el.dataset.id); else picked.delete(el.dataset.id);
    AIM.orPicked = picked; render();
  },
  'aim-or-add': () => {
    const ids = (AIM.or?.models || []).map(m => m.model_id).filter(id => AIM.orPicked?.has(id));
    if (!ids.length) return;
    return aimSave('aim-or-add', async () => {
      AIM.tests.orSync = await api('/api/settings/ai/models/sync-openrouter', { method: 'POST', body: { ids } });
      AIM.orOpen = false; AIM.or = null; AIM.orPicked = null;
    }, () => { const s = AIM.tests.orSync || {}; const n = s.added?.length || 0; return `${n} OpenRouter model${n === 1 ? '' : 's'} added${s.facts_changed ? ', details refreshed' : ''}`; });
  },
  'aim-tier-model': el => aimSave('aim-tier', () => api(`/api/settings/ai/tiers/${encodeURIComponent(el.dataset.tier)}`, { method: 'PUT', body: { revision: aimRev(), litellm_model_name: el.value || null, enabled: true } }), `Tier ${el.dataset.tier} saved`),
  'aim-conn-save': () => {
    const f = S.forms['aim-conn'] || {}, body = {};
    if ('base_url' in f) body.base_url = f.base_url; if (f.api_key) body.api_key = f.api_key;
    return aimRun('aim-conn', async () => { await api('/api/settings/ai/connection', { method: 'PUT', body }); delete S.forms['aim-conn']; }, 'LiteLLM connection saved');
  },
  'aim-conn-key-remove': () => { if (!confirm('Remove the saved LiteLLM key?')) return; return aimRun('aim-conn', () => api('/api/settings/ai/connection', { method: 'PUT', body: { api_key: '' } }), 'Key removed'); },
  'aim-conn-test': () => busy('aim-conn-test', async () => { AIM.tests.connection = await api('/api/settings/ai/test-connection', { method: 'POST' }); await aimLoad(); }, () => AIM.tests.connection?.label),
  'aim-history-all': () => { AIM.historyAll = !AIM.historyAll; render(); },
  'aim-apply': () => busy('aim-apply', aimApplyNow, out => aimSaved('Applied', out)),
  'aim-discard': () => busy('aim-discard', async () => { await api('/api/settings/ai/discard', { method: 'POST' }); AIM.failed = null; delete S.forms.aiw; await aimLoad(); }, 'Changes undone'),
  'aim-restore': el => {
    if (!confirm(`Roll back to v${el.dataset.version}? It is applied as a new version; history is kept.`)) return;
    return busy('aim-restore', async () => { const out = await api(`/api/settings/ai/versions/${el.dataset.id}/restore`, { method: 'POST', body: { base_version: aimData().active_version } }); AIM.versions = null; await aimLoad(); return out; }, out => `Restored as v${out.version}`);
  },
};
Object.assign(SETTINGS_ACTIONS, AI_MODELS_ACTIONS);
