/* Recruiter outreach workspace and Settings → Outreach. Loaded before app.js; uses the shared UI helpers.
   Claude does every LinkedIn step; this screen shows what Job Hunt OS remembers and lets the person approve,
   skip, import and export. Actions use data-oact (handled here), so app.js needs no outreach actions. */
'use strict';
const OUTREACH_TABS = [['summary', 'Summary'], ['recruiters', 'Recruiters'], ['companies', 'Companies'], ['invites', 'Invite queue'], ['messages', 'Messages'], ['tracker', 'Import / export']];
const OUTREACH_STAGES = [['', 'All statuses'], ['not_contacted', 'Not contacted'], ['invited', 'Invited'], ['accepted', 'Accepted'], ['messaged', 'Messaged'], ['replied', 'Replied'], ['skip', 'Skip']];
const OUTREACH_STAGE_TONE = { not_contacted: 'muted', invited: 'brand', accepted: 'warn', messaged: 'warn', replied: 'good', skip: 'bad' };
const OUTREACH_BUDGETS = [['invites_day', 'Invites today'], ['invites_week', 'Invites this week'], ['notes_month', 'Notes this month'], ['searches_month', 'Searches this month'], ['messages_day', 'Follow-ups today']];
const OUTREACH_CAPS = [['invites_day', 'Invites per day'], ['invites_week', 'Invites per week'], ['notes_month', 'Invites with a note per month'], ['searches_month', 'People searches per month'], ['messages_day', 'Follow-up messages per day']];
const OUTREACH_NOTE_FIELDS = [['headline', 'Your one-line pitch', 'AI Engineer (11+ yrs): LLM agents, RAG & MCP on Python/Go, AWS/K8s'], ['roles', 'Roles you want', 'Senior/Staff/Lead backend, data & AI'], ['home', 'Where you are based', 'India'], ['sender', 'Sign-off name', 'Your first name']];

function outreachState() {
  return S.outreachUI ||= { tab: 'summary', stage: '', q: '', round: null, company: null, messageStatus: 'draft', drafts: {}, importResult: null, settings: null };
}
const outreachTab = value => OUTREACH_TABS.some(([id]) => id === value) ? value : 'summary';
const oBtn = (text, act, data = {}, cls = '', disabled = false) =>
  `<button type="button" class="btn ${cls}" data-oact="${act}" ${Object.entries(data).map(([k, v]) => `data-${k}="${attr(v)}"`).join(' ')} ${disabled ? 'disabled' : ''}>${text}</button>`;
const oStage = (stage, text) => pill(text || (OUTREACH_STAGES.find(([id]) => id === stage) || [, stage])[1], OUTREACH_STAGE_TONE[stage] || 'muted');
const oLink = (url, text) => url ? `<a href="${attr(url)}" target="_blank" rel="noopener noreferrer">${esc(text)}</a>` : esc(text);

async function loadOutreach() {
  const st = outreachState(), O = D.outreach ||= {};
  O.error = '';
  try {
    if (st.tab === 'summary') O.summary = await api('/api/outreach/summary');
    if (st.tab === 'recruiters') O.recruiters = await api('/api/outreach/recruiters?' + qs({ stage: st.stage, q: st.q, limit: 200 }));
    if (st.tab === 'companies') {
      O.companies = await api('/api/outreach/companies?' + qs({ q: st.q }));
      O.company = st.company ? await api(`/api/outreach/companies/${st.company}`).catch(() => null) : null;
    }
    if (st.tab === 'invites') {
      O.rounds = await api('/api/outreach/rounds');
      if (!st.round || !O.rounds.rounds.some(r => r.round_id === st.round)) st.round = O.rounds.rounds[0]?.round_id || null;
      O.invites = st.round ? await api(`/api/outreach/rounds/${st.round}/invites`) : null;
    }
    if (st.tab === 'messages') O.messages = await api('/api/outreach/messages?' + qs({ status: st.messageStatus }));
  } catch (error) { O.error = error.message || 'Could not load outreach.'; }
}

function outreachBudgets(budgets) {
  return `<div class="row gap10 wrap">${OUTREACH_BUDGETS.map(([key, title]) => {
    const b = budgets.budgets[key], pct = b.cap ? Math.min(100, Math.round(100 * b.used / b.cap)) : 100;
    return `<div class="box" style="flex:1 1 170px"><div class="xs muted">${title}</div><div class="mono big">${b.left}<span class="small muted"> left of ${b.cap}</span></div>${bar(pct + '%', pct >= 100 ? 'var(--bad)' : 'var(--brand)')}<div class="tiny faint mt6">Resets ${esc(fmtDateTime(b.resets_at))}</div></div>`;
  }).join('')}</div>`;
}
function outreachPause(paused) {
  if (!paused) return '';
  return `<div class="banner mb12" role="alert"><span class="grow">LinkedIn reported a limit. Every invite queue is paused until ${esc(fmtDateTime(paused.until))}.</span>${oBtn('Resume now', 'clear-pause', {}, 'sm', isBusy('o-pause'))}</div>`;
}
function outreachCounts(byStatus) {
  return Object.entries(byStatus || {}).map(([k, n]) => `<span class="mr8">${esc(k)} <b class="mono">${n}</b></span>`).join('') || '<span class="muted">Nothing yet</span>';
}
const pct = v => v == null ? '—' : `${Math.round(v * 100)}%`;
function renderOutreachSummary(O) {
  const s = O.summary;
  if (!s) return loading();
  const rows = (items, key) => items.map(r => `<tr><td>${esc(r[key])}</td><td>${outreachCounts(r.by_status)}</td><td class="mono">${pct(r.acceptance_rate)}</td><td class="mono">${pct(r.reply_rate)}</td></tr>`).join('');
  return `${outreachPause(s.budgets.paused)}${outreachBudgets(s.budgets)}
    <section class="card pad18 mt12"><div class="card-title mb4">${s.recruiters} recruiters</div><div class="small">${outreachCounts(s.by_status)}</div>
      <div class="small muted mt6">Acceptance ${pct(s.acceptance_rate)} · replies ${pct(s.reply_rate)} of accepted</div></section>
    <section class="card pad18 mt12"><div class="card-title mb4">By country</div><table class="mon-table"><thead><tr><th>Country</th><th>Status</th><th>Accepted</th><th>Replied</th></tr></thead><tbody>${rows(s.by_country, 'country')}</tbody></table></section>
    <section class="card pad18 mt12"><div class="card-title mb4">By company</div><table class="mon-table"><thead><tr><th>Company</th><th>Status</th><th>Accepted</th><th>Replied</th></tr></thead><tbody>${rows(s.by_company.slice(0, 50), 'company')}</tbody></table></section>`;
}
function renderOutreachRecruiters(O, st) {
  const list = O.recruiters;
  const filters = `<div class="row gap8 wrap mb12"><label class="small">Status <select class="select" data-ofilter="stage">${OUTREACH_STAGES.map(([id, t]) => `<option value="${id}" ${st.stage === id ? 'selected' : ''}>${t}</option>`).join('')}</select></label>
    <label class="small grow">Search <input class="input" type="search" data-ofilter="q" value="${attr(st.q)}" placeholder="Name or company…"></label></div>`;
  if (!list) return filters + loading();
  const rows = list.recruiters.map(r => `<tr><td>${oLink(r.profile_url, r.full_name)}${r.needs_slug ? ` ${pill('No profile link', 'warn')}` : ''}<div class="xs muted">${esc(r.headline || '')}</div></td>
    <td>${esc(r.company || '—')}</td><td>${oStage(r.stage, r.status)}</td><td class="mono">${r.relevance_score ?? '—'}</td><td>${esc(r.connection_degree || '')}</td>
    <td class="row gap6">${r.stage === 'skip' ? oBtn('Unskip', 'skip', { id: r.recruiter_id, skip: '' }, 'sm') : oBtn('Skip', 'skip', { id: r.recruiter_id, skip: '1' }, 'sm ghost')}
      ${r.stage === 'not_contacted' ? oBtn(r.selected ? 'Selected ✓' : 'Select', 'select', { id: r.recruiter_id, selected: r.selected ? '' : '1' }, 'sm') : ''}</td></tr>`).join('');
  return `${filters}<p class="small muted mb8">${list.total} recruiter${list.total === 1 ? '' : 's'}${list.total > list.recruiters.length ? ` · showing ${list.recruiters.length}` : ''}</p>
    <table class="mon-table"><thead><tr><th>Recruiter</th><th>Company</th><th>Status</th><th>Score</th><th>Degree</th><th></th></tr></thead><tbody>${rows || '<tr><td colspan="6" class="muted">No recruiters match.</td></tr>'}</tbody></table>`;
}
function renderOutreachCompanies(O, st) {
  const search = `<label class="small row gap8 mb12">Search <input class="input" type="search" data-ofilter="q" value="${attr(st.q)}" placeholder="Company…"></label>`;
  if (!O.companies) return search + loading();
  const detail = O.company ? `<section class="card pad18 mb12"><div class="row gap8"><div class="card-title grow">${esc(O.company.name)} · ${esc(O.company.country)}</div>${oBtn('Close', 'company', { id: '' }, 'sm ghost')}</div>
    <div class="card-sub mb8">Visa-sponsor evidence (data from the source, not advice)</div>
    ${O.company.evidence.map(e => `<div class="small mb6">${pill(e.confidence, e.confidence === 'high' ? 'good' : e.confidence === 'medium' ? 'warn' : 'muted')} ${esc(e.kind.replace(/_/g, ' '))} · ${oLink(e.source_url, e.registered_name || 'source')} <span class="muted">${esc(e.untrusted_detail || '')}</span></div>`).join('') || '<p class="small muted">No evidence with a source yet.</p>'}
    <div class="small mt8">${O.company.recruiters.map(r => `${esc(r.full_name)} ${oStage(r.stage, r.status)}`).join(' · ')}</div></section>` : '';
  const rows = O.companies.companies.map(c => `<tr><td><button type="button" class="linkbtn" data-oact="company" data-id="${c.company_id}">${esc(c.name)}</button></td><td>${esc(c.country)}</td><td>${esc(c.city || '')}</td>
    <td>${c.confidence ? pill(c.confidence, c.confidence === 'high' ? 'good' : c.confidence === 'medium' ? 'warn' : 'muted') : '<span class="muted">none</span>'}</td><td class="mono">${c.recruiters}</td><td>${esc(c.status)}</td></tr>`).join('');
  return `${search}${detail}<table class="mon-table"><thead><tr><th>Company</th><th>Country</th><th>City</th><th>Sponsor evidence</th><th>Recruiters</th><th>Status</th></tr></thead><tbody>${rows || '<tr><td colspan="6" class="muted">No companies yet.</td></tr>'}</tbody></table>`;
}
function renderOutreachInvites(O, st) {
  if (!O.rounds) return loading();
  if (!O.rounds.rounds.length) return empty('No rounds yet', 'Ask Claude to run an outreach round (the outreach_round prompt); its queue appears here for your approval.');
  const picker = `<label class="small mb12 row gap8">Round <select class="select" data-ofilter="round">${O.rounds.rounds.map(r => `<option value="${r.round_id}" ${st.round === r.round_id ? 'selected' : ''}>${esc(r.name)}</option>`).join('')}</select></label>`;
  const inv = O.invites?.invites || [];
  const waiting = inv.filter(i => i.status === 'queued' && !i.approved).length;
  const head = waiting ? `<div class="banner mb12"><span class="grow">${waiting} invite${waiting === 1 ? ' waits' : 's wait'} for your approval. Nothing is sent before you approve.</span>${oBtn(isBusy('o-approve') ? 'Approving…' : 'Approve this queue', 'approve-round', { id: st.round }, 'primary sm', isBusy('o-approve'))}</div>` : '';
  const rows = inv.map(i => `<tr><td class="mono">${i.position}</td><td>${esc(i.full_name)}<div class="xs muted">${esc(i.company || '')}</div></td><td>${pill(i.status.replace(/_/g, ' '), i.status === 'sent' ? 'good' : i.status === 'uncertain' || i.status.startsWith('skipped') ? 'warn' : 'muted')}${i.approved ? '' : ' ' + pill('not approved', 'warn')}</td>
    <td class="small">${i.note ? esc(i.note) : '<span class="muted">No note</span>'}</td><td class="small">${esc(fmtDay(i.sent_at))}</td>
    <td class="row gap6">${i.status === 'queued' ? oBtn('Cancel', 'cancel-invite', { id: i.invite_id }, 'sm ghost') : ''}${i.status === 'uncertain' ? oBtn('It was sent', 'resolve', { id: i.invite_id, sent: '1' }, 'sm') + oBtn('Not sent', 'resolve', { id: i.invite_id, sent: '' }, 'sm ghost') : ''}</td></tr>`).join('');
  return `${picker}${head}<table class="mon-table"><thead><tr><th>#</th><th>Recruiter</th><th>Status</th><th>Note</th><th>Sent</th><th></th></tr></thead><tbody>${rows || '<tr><td colspan="6" class="muted">This round has no invites.</td></tr>'}</tbody></table>`;
}
function renderOutreachMessages(O, st) {
  const picker = `<label class="small mb12 row gap8">Show <select class="select" data-ofilter="messageStatus">${[['draft', 'Drafts'], ['approved', 'Approved, not sent'], ['sent', 'Sent'], ['received', 'Replies'], ['', 'All']].map(([id, t]) => `<option value="${id}" ${st.messageStatus === id ? 'selected' : ''}>${t}</option>`).join('')}</select></label>`;
  if (!O.messages) return picker + loading();
  const items = O.messages.messages.map(m => {
    const draft = st.drafts[m.message_id] ?? m.body;
    const editable = m.status === 'draft' || m.status === 'approved';
    return `<article class="card pad18 mb12"><div class="row gap8 mb8"><b class="grow">${esc(m.full_name)} · ${esc(m.company || '')}</b>${pill(m.kind === 'reply_in' ? 'reply' : m.status, m.status === 'sent' ? 'good' : m.status === 'approved' ? 'brand' : 'muted')}</div>
      ${editable ? `<textarea class="input" rows="5" data-odraft="${m.message_id}" aria-label="Message to ${attr(m.full_name)}">${esc(draft)}</textarea><div class="xs muted mt6">${draft.length} characters</div>
        <div class="row gap8 mt8">${draft !== m.body ? oBtn('Save edit', 'save-message', { id: m.message_id }, 'sm') : ''}${m.status === 'draft' ? oBtn('Approve', 'approve-message', { id: m.message_id }, 'primary sm', draft !== m.body) : '<span class="small muted grow">Approved: Claude may send it on LinkedIn.</span>'}${oBtn('Skip', 'skip-message', { id: m.message_id }, 'sm ghost')}</div>`
        : `<p class="small" style="white-space:pre-wrap">${esc(m.body)}</p><div class="xs muted">${esc(fmtDateTime(m.sent_at))}</div>`}</article>`;
  }).join('');
  return picker + (items || empty('Nothing here', 'Follow-up drafts appear once recruiters accept your invites.'));
}
function renderOutreachTracker(st) {
  const r = st.importResult;
  const result = r ? `<section class="card pad18 mt12"><div class="card-title mb4">${r.dry_run ? 'Dry run: nothing saved' : 'Imported'}</div>
    <p class="small">${r.rows} rows read (${Object.entries(r.tabs).map(([t, n]) => `${esc(t)} ${n}`).join(', ')}).</p>
    <p class="small">${Object.entries(r.would_create || r.created).map(([k, n]) => `${n} ${esc(k)}`).join(' · ')} ${r.dry_run ? 'would be created' : 'created'}; ${r.merged_people} people merged across tabs; ${r.needs_slug} without a profile link.</p>
    ${r.evidence_without_url ? `<p class="small muted">${r.evidence_without_url} visa-evidence notes had no source URL, so they are kept as notes, not evidence.</p>` : ''}
    ${r.conflicts.length ? `<p class="small">${r.conflicts.length} conflict(s): ${esc(r.conflicts.slice(0, 5).map(c => c.code).join(', '))}</p>` : ''}</section>` : '';
  return `<section class="card pad18"><div class="card-title mb4">Import your tracker</div><p class="small muted mb8">Recruiter_Outreach_Tracker.xlsx: everyone in it joins the skip list. Run a dry run first; importing twice changes nothing.</p>
    <input type="file" id="outreach-file" accept=".xlsx" class="mb8">
    <div class="row gap8">${oBtn(isBusy('o-import') ? 'Reading…' : 'Dry run', 'import', { dry: '1' }, '', isBusy('o-import'))}${oBtn('Import', 'import', { dry: '' }, 'primary', isBusy('o-import') || !r?.dry_run)}</div></section>${result}
    <section class="card pad18 mt12"><div class="card-title mb4">Export</div><p class="small muted mb8">The same layout as your tracker, with dropdowns and a Summary of COUNTIF formulas, plus a tab per round.</p><a class="btn" href="/api/outreach/export" download>Download .xlsx</a></section>`;
}
function renderOutreach() {
  const st = outreachState(), O = D.outreach || {};
  const tabs = `<div class="tabs under mb12" role="tablist">${OUTREACH_TABS.map(([id, t]) => `<button type="button" role="tab" aria-selected="${st.tab === id}" class="${st.tab === id ? 'on' : ''}" data-oact="tab" data-id="${id}">${t}</button>`).join('')}</div>`;
  if (O.error) return tabs + `<div class="settings-error" role="alert">${esc(O.error)}</div>`;
  const body = { summary: () => renderOutreachSummary(O), recruiters: () => renderOutreachRecruiters(O, st), companies: () => renderOutreachCompanies(O, st), invites: () => renderOutreachInvites(O, st), messages: () => renderOutreachMessages(O, st), tracker: () => renderOutreachTracker(st) }[st.tab]();
  return `<div class="outreach">${tabs}${body}</div>`;
}

/* ───── Settings → Outreach ───── */
async function loadOutreachSettings() {
  const st = outreachState();
  try { D.outreachSettings = await api('/api/outreach/settings'); st.settings = null; }
  catch (error) { D.outreachSettings = { error: error.message }; }
  render();
}
function outreachSettingsDraft() {
  const st = outreachState(), s = D.outreachSettings;
  return st.settings ||= { caps: { ...s.caps }, timezone: s.timezone, note_template: s.note_template, note: { ...s.note }, followup_chars: s.followup_chars, apify_search: s.apify_search };
}
function renderOutreachSettings() {
  const s = D.outreachSettings;
  if (!s) { loadOutreachSettings(); return loading(); }
  if (s.error) return `<div class="settings-error" role="alert">${esc(s.error)}</div>`;
  const d = outreachSettingsDraft();
  const caps = OUTREACH_CAPS.map(([key, title]) => `<label class="small">${title}<input class="input" type="number" min="0" data-oset="caps.${key}" value="${attr(d.caps[key])}"><span class="xs muted">Default ${s.default_caps[key]}</span></label>`).join('');
  const note = OUTREACH_NOTE_FIELDS.map(([key, title, hint]) => `<label class="small">${title}<input class="input" data-oset="note.${key}" value="${attr(d.note[key] || '')}" placeholder="${attr(hint)}"></label>`).join('');
  const countryRows = s.countries.map(c => `<tr><td class="mono">${esc(c.code)}</td><td>${esc(c.name)}</td><td>${esc(c.visa_label)}</td><td>${esc(c.visa_short)}</td><td class="mono">${esc(c.linkedin_geo_urn || '')}</td><td>${esc(c.register || 'research')}</td></tr>`).join('');
  return `${settingsGroup('Limits', 'They protect your LinkedIn account; the defaults fit a free account. Claude stops at each cap.', `<div class="grid2 gap10">${caps}<label class="small">Time zone for resets<input class="input" data-oset="timezone" value="${attr(d.timezone)}"></label></div>`)}
    ${settingsGroup('Invite note', 'Used while the month’s note allowance lasts; never over 200 characters. Nothing about you is invented: leave a field empty and no note is drafted.', `<div class="grid2 gap10">${note}</div><label class="small mt8">Template<input class="input" data-oset="note_template" value="${attr(d.note_template)}"><span class="xs muted">Placeholders: {first} {company} {visa_short} {headline} {roles} {home} {sender}</span></label>`)}
    ${settingsGroup('Countries', 'Each target market and its visa wording. NL uses the IND public register; DE has none, so evidence comes from research.', `<table class="mon-table"><thead><tr><th>Code</th><th>Name</th><th>Visa</th><th>Short form</th><th>LinkedIn geo</th><th>Register</th></tr></thead><tbody>${countryRows}</tbody></table>`)}
    ${settingsGroup('Apify people search', s.apify_available ? 'Lets Claude run the people search through Apify instead of the browser.' : 'Not available: the server has not enabled an Apify people-search actor.', `<label class="small row gap8"><input type="checkbox" data-oset="apify_search" ${d.apify_search ? 'checked' : ''} ${s.apify_available ? '' : 'disabled'}> Use Apify for recruiter searches</label>`)}
    <footer class="settings-footer"><span role="status">${isBusy('o-settings') ? 'Saving…' : ''}</span><div class="row gap8">${oBtn('Discard', 'settings-discard')}${oBtn('Save outreach settings', 'settings-save', {}, 'primary', isBusy('o-settings'))}</div></footer>`;
}

/* ───── events ───── */
async function outreachReload() { await loadOutreach(); render(); }
const OUTREACH_ACTIONS = {
  tab: el => { const st = outreachState(); st.tab = outreachTab(el.dataset.id); st.q = ''; setHash(); render(); outreachReload(); },
  company: el => { outreachState().company = el.dataset.id ? Number(el.dataset.id) : null; outreachReload(); },
  'clear-pause': () => busy('o-pause', () => api('/api/outreach/pause/clear', { method: 'POST' }).then(outreachReload), 'Invites resumed'),
  skip: el => busy('o-row', () => api(`/api/outreach/recruiters/${el.dataset.id}`, { method: 'PATCH', body: el.dataset.skip ? { skip: true } : { skip: false } }).then(outreachReload)),
  select: el => busy('o-row', () => api(`/api/outreach/recruiters/${el.dataset.id}`, { method: 'PATCH', body: { selected: !!el.dataset.selected } }).then(outreachReload)),
  'approve-round': el => busy('o-approve', () => api(`/api/outreach/rounds/${el.dataset.id}/approve`, { method: 'POST' }).then(outreachReload), out => `Approved ${out.approved} invite${out.approved === 1 ? '' : 's'}`),
  'cancel-invite': el => busy('o-row', () => api('/api/outreach/invites/cancel', { method: 'POST', body: { ids: [Number(el.dataset.id)] } }).then(outreachReload)),
  resolve: el => busy('o-row', () => api(`/api/outreach/invites/${el.dataset.id}/resolve`, { method: 'POST', body: { was_sent: !!el.dataset.sent } }).then(outreachReload)),
  'save-message': el => {
    const id = Number(el.dataset.id), st = outreachState();
    return busy('o-msg', async () => {
      await api(`/api/outreach/messages/${id}`, { method: 'PUT', body: { body: st.drafts[id], job_ids: (D.outreach.messages.messages.find(m => m.message_id === id) || {}).job_ids || [] } });
      delete st.drafts[id]; await outreachReload();
    }, 'Draft saved');
  },
  'approve-message': el => busy('o-msg', () => api('/api/outreach/messages/approve', { method: 'POST', body: { ids: [Number(el.dataset.id)] } }).then(outreachReload), 'Approved'),
  'skip-message': el => busy('o-msg', () => api(`/api/outreach/messages/${el.dataset.id}/skip`, { method: 'POST' }).then(outreachReload)),
  import: el => {
    const file = document.getElementById('outreach-file')?.files?.[0], st = outreachState();
    if (!file) { toast('Choose the .xlsx file first', true); return; }
    const form = new FormData(); form.append('file', file); form.append('dry_run', el.dataset.dry ? 'true' : 'false');
    return busy('o-import', async () => { st.importResult = await api('/api/outreach/import', { method: 'POST', form }); }, () => st.importResult.dry_run ? 'Dry run finished' : 'Tracker imported');
  },
  'settings-discard': () => { outreachState().settings = null; render(); },
  'settings-save': () => busy('o-settings', async () => {
    const d = outreachSettingsDraft();
    D.outreachSettings = await api('/api/outreach/settings', { method: 'PUT', body: { caps: d.caps, timezone: d.timezone, note_template: d.note_template, note: d.note, apify_search: !!d.apify_search } });
    outreachState().settings = null;
  }, 'Outreach settings saved'),
};
document.addEventListener('click', e => {
  const el = e.target.closest('[data-oact]');
  if (!el || el.disabled) return;
  const fn = OUTREACH_ACTIONS[el.dataset.oact];
  if (fn) { e.preventDefault(); fn(el, e); }
});
let outreachTimer;
function outreachInput(e) {
  const el = e.target, st = outreachState();
  if (el.dataset.ofilter) {
    const key = el.dataset.ofilter;
    st[key] = key === 'round' ? Number(el.value) : el.value;
    clearTimeout(outreachTimer); outreachTimer = setTimeout(outreachReload, key === 'q' ? 250 : 0);
    return true;
  }
  if (el.dataset.odraft) { st.drafts[el.dataset.odraft] = el.value; if (e.type === 'change') render(); return true; }
  if (el.dataset.oset) {
    const d = outreachSettingsDraft(), [group, key] = el.dataset.oset.split('.');
    const value = el.type === 'checkbox' ? el.checked : el.type === 'number' ? Number(el.value) : el.value;
    if (key) d[group][key] = value; else d[group] = value;
    return true;
  }
  return false;
}
document.addEventListener('input', outreachInput);
document.addEventListener('change', outreachInput);
