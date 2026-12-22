/* Recruiter outreach workspace and Settings → Outreach. Loaded before app.js; uses the shared UI helpers.
   Claude does every LinkedIn step; this screen shows what Job Hunt OS remembers and lets the person approve,
   skip, import and export. Actions use data-oact (handled here), so app.js needs no outreach actions.
   How far a recruiter got is shown as one ink ramp (--st-* in app.css): the darker, the further along. */
'use strict';
const OUTREACH_TABS = [['summary', 'Overview'], ['invites', 'Invite queue'], ['messages', 'Messages'], ['recruiters', 'Recruiters'], ['companies', 'Companies'], ['tracker', 'Import / export']];
const OUTREACH_STAGES = [['not_contacted', 'Not contacted'], ['invited', 'Invited'], ['accepted', 'Accepted'], ['messaged', 'Messaged'], ['replied', 'Replied'], ['skip', 'Skipped']];
const OUTREACH_BUDGETS = [['invites_day', 'Invites today'], ['invites_week', 'Invites this week'], ['notes_month', 'Notes this month'], ['searches_month', 'Searches this month'], ['messages_day', 'Follow-ups today']];
const OUTREACH_CAPS = [['invites_day', 'Invites per day'], ['invites_week', 'Invites per week'], ['notes_month', 'Invites with a note per month'], ['searches_month', 'People searches per month'], ['messages_day', 'Follow-up messages per day']];
const OUTREACH_NOTE_FIELDS = [['headline', 'Your one-line pitch', 'AI Engineer (11+ yrs): LLM agents, RAG & MCP on Python/Go, AWS/K8s'], ['roles', 'Roles you want', 'Senior/Staff/Lead backend, data & AI'], ['home', 'Where you are based', 'India'], ['sender', 'Sign-off name', 'Your first name']];
const OUTREACH_INVITE = { queued: 'Queued', in_progress: 'Sending', sent: 'Sent', uncertain: 'Not sure it was sent', skipped_email_required: 'Skipped: needs an email', skipped_already_pending: 'Skipped: already invited', skipped_name_mismatch: 'Skipped: wrong person', failed: 'Failed', limit_hit: 'Stopped by a limit', cancelled: 'Cancelled' };
const OUTREACH_MESSAGE_TABS = [['draft', 'To review'], ['approved', 'Approved'], ['sent', 'Sent'], ['received', 'Replies'], ['', 'All']];
const OUTREACH_EVIDENCE = { register: 'Official register', job_listing: 'Job listing', curated_list: 'Curated list', careers_page: 'Careers page', other: 'Other source' };
const OUTREACH_ACTOR = { claude: 'Claude', user: 'You', scheduler: 'Job Hunt OS', import: 'Tracker import' };
const OUTREACH_PAGE = 50;

function outreachState() {
  return S.outreachUI ||= { tab: 'summary', stage: '', country: '', q: '', limit: OUTREACH_PAGE, open: null, history: {}, round: null, company: null, evidence: '', allCompanies: false, messageStatus: 'draft', drafts: {}, file: null, importResult: null, settings: null };
}
const outreachTab = value => OUTREACH_TABS.some(([id]) => id === value) ? value : 'summary';
const oData = data => Object.entries(data).map(([k, v]) => `data-${k}="${attr(v)}"`).join(' ');
const oBtn = (text, act, data = {}, cls = '', disabled = false, extra = '') =>
  `<button type="button" class="btn ${cls}" data-oact="${act}" ${oData(data)} ${disabled ? 'disabled' : ''} ${extra}>${text}</button>`;
const oPlural = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
const pct = v => v == null ? '—' : `${Math.round(v * 100)}%`;
const oStageName = stage => (OUTREACH_STAGES.find(([id]) => id === stage) || [, stage])[1];
const oStage = stage => `<span class="out-stage" data-stage="${attr(stage)}"><i></i>${esc(oStageName(stage))}</span>`;
const oAvatar = name => `<span class="out-avatar" aria-hidden="true">${esc(initials(name))}</span>`;
// Only a web address becomes a link: these URLs were read from pages and spreadsheets.
const oLink = (url, text) => /^https?:\/\//i.test(url || '') ? `<a href="${attr(url)}" target="_blank" rel="noopener noreferrer">${esc(text)}<span class="out-ext" aria-hidden="true">↗</span></a>` : esc(text);
const oRegion = code => { try { return new Intl.DisplayNames(['en'], { type: 'region' }).of(code) || code; } catch { return code; } };
const oCountry = code => (D.outreach?.summary?.countries || []).find(c => c.code === code)?.name || (code === '—' ? 'No company' : oRegion(code));
const oSearch = (st, placeholder) => `<label class="tr-search out-search"><span class="tr-search-icon" aria-hidden="true">⌕</span><span class="sr-only">Search</span><input class="input" type="search" data-ofilter="q" value="${attr(st.q)}" placeholder="${attr(placeholder)}"></label>`;
const oTabs = (items, current, key, name) => `<div class="pf-status out-filter" role="group" aria-label="${attr(name)}">${items.map(([id, t, n]) => `<button type="button" class="pf-tab ${current === id ? 'on' : ''}" aria-pressed="${current === id}" data-oact="filter" data-key="${key}" data-value="${attr(id)}">${esc(t)}${n == null ? '' : `<span class="pf-tab-count">${n}</span>`}</button>`).join('')}</div>`;
// The summary counts people by their status label; here they are read by stage.
const OUTREACH_LABEL_STAGE = { 'Not contacted': 'not_contacted', Invited: 'invited', Accepted: 'accepted', Messaged: 'messaged', Replied: 'replied', Skip: 'skip' };
const oCounts = byStatus => Object.fromEntries(Object.entries(byStatus || {}).map(([k, n]) => [OUTREACH_LABEL_STAGE[k] || k, n]));
function oStack(byStatus) {
  const counts = oCounts(byStatus), total = Object.values(counts).reduce((a, b) => a + b, 0) || 1;
  const parts = OUTREACH_STAGES.filter(([id]) => counts[id]).map(([id, t]) => [id, `${counts[id]} ${t.toLowerCase()}`]);
  return `<span class="out-stack" role="img" aria-label="${attr(parts.map(([, t]) => t).join(', '))}" title="${attr(parts.map(([, t]) => t).join(' · '))}">${parts.map(([id]) => `<i data-stage="${id}" style="flex-grow:${counts[id] / total}"></i>`).join('')}</span>`;
}

let outreachSeq = 0;
async function loadOutreach() {
  const st = outreachState(), O = D.outreach ||= {}, seq = ++outreachSeq, got = {};
  const recruiterQuery = qs({ stage: st.stage, country: st.country, q: st.q, limit: st.limit });
  const summary = api('/api/outreach/summary').then(s => { got.summary = s; });
  summary.catch(() => {}); // reported below, once the tab's own data is in
  let error = '';
  try {
    if (st.tab === 'recruiters') got.recruiters = await api('/api/outreach/recruiters?' + recruiterQuery);
    if (st.tab === 'companies') {
      got.companies = await api('/api/outreach/companies?' + qs({ q: st.q }));
      got.company = st.company ? await api(`/api/outreach/companies/${st.company}`).catch(() => null) : null;
    }
    if (st.tab === 'invites') {
      got.rounds = await api('/api/outreach/rounds');
      const rounds = got.rounds.rounds || [];
      // Open the round that needs the person, not just the newest one.
      if (!rounds.some(r => r.round_id === st.round)) st.round = (rounds.find(r => r.to_approve || r.invites?.uncertain) || rounds[0])?.round_id || null;
      got.invites = st.round ? await api(`/api/outreach/rounds/${st.round}/invites`) : null;
    }
    if (st.tab === 'messages') got.messages = await api('/api/outreach/messages?' + qs({ status: st.messageStatus }));
    await summary;
  } catch (e) { error = e.message || 'Could not load outreach.'; await summary.catch(() => {}); }
  if (seq !== outreachSeq) return; // a newer filter or tab already asked again
  Object.assign(O, got, { error });
}

/* ───── overview ───── */
function outreachPause(paused) {
  if (!paused) return '';
  return `<div class="banner warn out-pause" role="alert"><span class="grow"><b>LinkedIn reported a limit.</b> Every invite queue is paused until ${esc(fmtDateTime(paused.until))}.</span>${oBtn(isBusy('o-pause') ? 'Resuming…' : 'Resume now', 'clear-pause', {}, 'sm', isBusy('o-pause'))}</div>`;
}
function outreachAttention(a = {}) {
  const items = [
    a.invites_to_approve && ['invites', { round: a.approve_round_id || '' }, a.invites_to_approve, `${a.invites_to_approve === 1 ? 'invite waits' : 'invites wait'} for your approval`, 'Claude sends nothing until you approve the queue.', 'Review queue'],
    a.uncertain_invites && ['invites', { round: a.uncertain_round_id || '' }, a.uncertain_invites, `${a.uncertain_invites === 1 ? 'invite' : 'invites'} may or may not have gone out`, 'Check your sent invitations on LinkedIn, then say which.', 'Settle'],
    a.drafts && ['messages', { status: 'draft' }, a.drafts, `follow-up ${a.drafts === 1 ? 'draft' : 'drafts'} to review`, 'Recruiters who accepted are waiting to hear from you.', 'Review drafts'],
  ].filter(Boolean);
  if (!items.length) return `<section class="card out-calm"><span class="out-tick" aria-hidden="true">✓</span><div><div class="b">Nothing needs you right now</div><div class="small muted">${a.approved_messages ? `${oPlural(a.approved_messages, 'approved follow-up')} ${a.approved_messages === 1 ? 'is' : 'are'} ready for Claude to send.` : 'New invites and drafts appear here when Claude prepares them.'}</div></div></section>`;
  return `<section class="card flush" aria-labelledby="out-needs"><div class="card-head"><h2 class="card-title" id="out-needs">Needs you</h2></div>${items.map(([tab, data, n, title, body, action], i) => `<div class="out-need"><span class="out-need-n">${n}</span><div class="grow"><div class="b">${title}</div><div class="small muted">${body}</div></div>${oBtn(action, 'tab', { id: tab, ...data }, i ? '' : 'primary')}</div>`).join('')}</section>`;
}
function outreachPipeline(s) {
  const counts = oCounts(s.by_status), top = Math.max(1, ...OUTREACH_STAGES.map(([id]) => counts[id] || 0));
  return `<section class="card" aria-labelledby="out-pipe"><div class="row between wrap mb16"><div><h2 class="card-title" id="out-pipe">Pipeline</h2><div class="card-sub">${oPlural(s.recruiters, 'recruiter')} by where they stand now</div></div>
      <div class="out-rates"><span><b>${pct(s.acceptance_rate)}</b> accepted</span><span><b>${pct(s.reply_rate)}</b> of those replied</span></div></div>
    <div class="out-pipe">${OUTREACH_STAGES.map(([id, t]) => `<button type="button" class="out-col" data-oact="tab" data-id="recruiters" data-stage="${id}" aria-label="${attr(`Show ${counts[id] || 0} ${t.toLowerCase()}`)}"><span class="out-col-track"><i data-stage="${id}" style="height:${Math.round(100 * (counts[id] || 0) / top)}%"></i></span><span class="out-col-n">${counts[id] || 0}</span><span class="out-col-t">${t}</span></button>`).join('')}</div></section>`;
}
function outreachBudgets(budgets) {
  return `<section class="card" aria-labelledby="out-limits"><div class="row between"><h2 class="card-title" id="out-limits">LinkedIn limits</h2><a class="small" href="#settings/outreach">Change</a></div><div class="card-sub mb14">Claude stops at each cap to protect your account.</div>
    <div class="out-limits">${OUTREACH_BUDGETS.map(([key, title]) => {
    const b = budgets.budgets[key], share = b.cap ? Math.min(100, Math.round(100 * b.used / b.cap)) : 100;
    return `<div class="out-limit ${b.left ? '' : 'full'}"><div class="row between"><span>${title}</span><span class="small"><b>${b.left} left</b> of ${b.cap}</span></div>${bar(share + '%', 'var(--ink)')}<div class="tiny muted">${b.left ? 'Resets' : 'Used up. Resets'} ${esc(fmtDateTime(b.resets_at))}</div></div>`;
  }).join('')}</div></section>`;
}
const oLegend = () => `<div class="out-legend" aria-hidden="true">${OUTREACH_STAGES.map(([id, t]) => `<span><i data-stage="${id}"></i>${t}</span>`).join('')}</div>`;
function outreachBreakdown(title, items, name, action, { foot = '', legend = true } = {}) {
  if (!items.length) return '';
  const total = r => Object.values(r.by_status || {}).reduce((a, b) => a + b, 0);
  return `<section class="card flush"><div class="card-head row between wrap"><h2 class="card-title">${title}</h2>${legend ? oLegend() : ''}</div>
    <div class="out-break out-break-head" aria-hidden="true"><span></span><span></span><span>People</span><span>Accepted</span><span>Replied</span></div>
    ${items.map(r => `<div class="out-break"><button type="button" class="textbtn out-name" ${action(r)}>${esc(name(r))}</button>${oStack(r.by_status)}<span class="mono" data-label="People">${total(r)}</span><span class="mono" data-label="Accepted">${pct(r.acceptance_rate)}</span><span class="mono" data-label="Replied">${pct(r.reply_rate)}</span></div>`).join('')}${foot}</section>`;
}
function outreachStart() {
  const steps = [['Bring your history', 'Import your tracker, so nobody is invited twice. Skip this if you are starting fresh.', oBtn('Import a tracker', 'tab', { id: 'tracker' }, 'primary')],
    ['Say who you are', 'Your pitch and target roles go into invite notes. Nothing is invented for you.', '<a class="btn" href="#settings/outreach">Open settings</a>'],
    ['Ask Claude for a round', 'In Claude, run the outreach_round prompt. Its invites come back here for your approval.', oBtn('Copy a starter request', 'copy-start')]];
  return `<section class="card out-start"><h2>Meet recruiters without losing track</h2><p class="muted">Claude finds recruiters at companies that sponsor visas and works LinkedIn for you. You approve every invite queue and every follow-up.</p>
    <ol>${steps.map(([t, body, action]) => `<li><div class="b">${t}</div><p class="small muted">${body}</p>${action}</li>`).join('')}</ol></section>`;
}
function renderOutreachSummary(O, st) {
  const s = O.summary;
  if (!s) return loading();
  if (!s.recruiters && !s.companies) return outreachStart() + outreachBudgets(s.budgets);
  const companies = st.allCompanies ? s.by_company : s.by_company.slice(0, 8);
  const more = s.by_company.length > 8 ? `<button type="button" class="linkbtn" data-oact="all-companies">${st.allCompanies ? 'Show fewer' : `Show all ${s.by_company.length} companies`}</button>` : '';
  return `<div class="out-over"><div class="stack">${outreachAttention(s.attention)}${outreachPipeline(s)}</div>${outreachBudgets(s.budgets)}</div>
    ${outreachBreakdown('By country', s.by_country, r => oCountry(r.country), r => r.country === '—' ? 'disabled' : `data-oact="tab" data-id="recruiters" data-country="${attr(r.country)}"`)}
    ${outreachBreakdown('By company', companies, r => r.company === '—' ? 'No company' : r.company, r => r.company_id ? `data-oact="tab" data-id="companies" data-company="${attr(r.company_id)}"` : 'disabled', { foot: more, legend: !s.by_country.length })}`;
}

/* ───── recruiters ───── */
function outreachHistory(h) {
  if (!h) return '<div class="small muted">Loading history…</div>';
  if (h.error) return `<div class="small muted">${esc(h.error)}</div>`;
  const what = { recruiter: to => oStageName(to), invite: to => `Invite: ${(OUTREACH_INVITE[to] || to).toLowerCase()}`, message: to => to === 'received' ? 'Reply received' : `Follow-up: ${to}` };
  return h.events.length ? `<ol class="out-history">${[...h.events].reverse().map(e => `<li><span class="b">${esc((what[e.entity] || String)(e.to))}</span><span class="muted">${esc(OUTREACH_ACTOR[e.actor] || e.actor)} · ${esc(fmtDateTime(e.at))}</span></li>`).join('')}</ol>` : '<div class="small muted">No history yet.</div>';
}
function outreachPerson(r, st) {
  const open = st.open === r.recruiter_id, id = r.recruiter_id;
  const actions = r.stage === 'skip' ? oBtn('Unskip', 'skip', { id, skip: '' }, 'sm')
    : `${r.stage === 'not_contacted' ? oBtn(r.selected ? '✓ Selected' : 'Select', 'select', { id, selected: r.selected ? '' : '1' }, `sm ${r.selected ? 'soft' : ''}`, false, `aria-pressed="${!!r.selected}"`) : ''}${oBtn('Skip', 'skip', { id, skip: '1' }, 'sm ghost')}`;
  const facts = [['Location', r.location], ['Connection', r.connection_degree], ['Now', r.current_line], ['Why skipped', r.stage === 'skip' ? r.skip_reason : ''], ['Outcome', (r.outcome || '').replace(/_/g, ' ')]].filter(([, v]) => v);
  return `<article class="out-person ${open ? 'open' : ''}"><div class="out-row">${oAvatar(r.full_name)}
      <div class="out-who"><div class="out-title">${oLink(r.profile_url, r.full_name)}${r.needs_slug ? pill('No profile link', 'warn') : ''}</div><div class="small muted ellipsis" title="${attr(r.headline || '')}"><span class="out-co-in">${esc(r.company || 'No company')} · </span>${esc(r.headline || 'No headline saved')}</div></div>
      <div class="out-co small">${esc(r.company || 'No company')}</div>${oStage(r.stage)}
      <div class="out-score" title="How well this recruiter fits your search, 0 to 100">${r.relevance_score == null ? '<span>No score</span>' : `<b>${r.relevance_score}</b><span>fit</span>`}</div>
      <div class="out-acts">${actions}<button type="button" class="out-more" data-oact="person" data-id="${id}" aria-expanded="${open}" aria-label="${attr(`Details for ${r.full_name}`)}"><svg width="12" height="8" viewBox="0 0 12 8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1.5 1.5 6 6l4.5-4.5"/></svg></button></div></div>
    ${open ? `<div class="out-detail"><div><h3 class="caps-sm">ABOUT</h3>${facts.length ? `<dl>${facts.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join('')}</dl>` : '<div class="small muted">Nothing more saved.</div>'}</div>
      <div><h3 class="caps-sm">WHY THIS SCORE</h3>${r.relevance_reasons?.length ? `<ul>${r.relevance_reasons.map(x => `<li>${esc(x)}</li>`).join('')}</ul>` : '<div class="small muted">Not scored yet.</div>'}</div>
      <div><h3 class="caps-sm">HISTORY</h3>${outreachHistory(st.history[id])}</div></div>` : ''}</article>`;
}
function renderOutreachRecruiters(O, st) {
  const list = O.recruiters, filtered = st.q || st.country, counts = oCounts(O.summary?.by_status);
  const tabs = [['', 'All', filtered ? null : O.summary?.recruiters], ...OUTREACH_STAGES.map(([id, t]) => [id, t, filtered ? null : counts[id] || 0])];
  const countries = (O.summary?.countries || []).map(c => `<option value="${attr(c.code)}" ${st.country === c.code ? 'selected' : ''}>${esc(c.name)}</option>`).join('');
  const bars = `<div class="toolbar">${oSearch(st, 'Search by name or company')}<label><span class="sr-only">Country</span><select class="select" data-ofilter="country"><option value="">All countries</option>${countries}</select></label>${list ? `<span class="small muted out-total" role="status">${oPlural(list.total, 'recruiter')}</span>` : ''}</div>${oTabs(tabs, st.stage, 'stage', 'Status')}`;
  const rows = !list ? loading() : list.recruiters.map(r => outreachPerson(r, st)).join('')
    || empty('No recruiters match', st.stage || filtered ? 'Try another status or clear the filters.' : 'Recruiters appear once Claude searches for them or you import a tracker.', st.stage || filtered ? oBtn('Clear filters', 'clear-filters') : '');
  const more = list && list.total > list.recruiters.length && st.limit < 500 ? `<button type="button" class="linkbtn" data-oact="more">Show more (${list.recruiters.length} of ${list.total})</button>` : '';
  return `<section class="card flush">${bars}${rows}${more}</section>`;
}

/* ───── companies ───── */
const oSponsor = c => `<span class="out-sponsor ${c ? '' : 'none'}">${c ? `<span class="out-dots" data-level="${attr(c)}" aria-hidden="true"><i></i><i></i><i></i></span>${esc(c[0].toUpperCase() + c.slice(1))}` : 'No evidence'}</span>`;
function outreachCompany(c) {
  if (!c) return `<section class="card out-panel out-panel-empty"><div class="empty">${'<div class="empty-title">Pick a company</div><div class="muted small">See its visa-sponsor evidence and the recruiters you know there.</div>'}</div></section>`;
  const links = [oLink(c.careers_url, 'Careers'), oLink(c.linkedin_company_url, 'LinkedIn')].filter(x => x.startsWith('<a'));
  return `<section class="card out-panel" id="out-company" aria-labelledby="out-company-name"><div class="row top-align between"><div><h2 class="out-panel-name" id="out-company-name" tabindex="-1">${esc(c.name)}</h2><div class="small muted">${esc([c.city, oCountry(c.country)].filter(Boolean).join(', '))}</div></div><button type="button" class="out-more" data-oact="company" data-id="" aria-label="Close company"><span aria-hidden="true">×</span></button></div>
    ${links.length ? `<div class="row gap14 small mt8">${links.join('')}</div>` : ''}${c.status === 'dropped' ? `<div class="banner warn mt12">Dropped${c.drop_reason ? `: ${esc(c.drop_reason)}` : ''}</div>` : ''}
    <h3 class="caps-sm">VISA SPONSORSHIP</h3>${c.evidence.map(e => `<div class="out-evidence"><div class="row between"><span class="b">${esc(OUTREACH_EVIDENCE[e.kind] || e.kind)}</span>${oSponsor(e.confidence)}</div><div class="small">${oLink(e.source_url, e.registered_name || 'Open source')}</div>${e.untrusted_detail ? `<div class="small muted">${esc(e.untrusted_detail)}</div>` : ''}${e.checked_at ? `<div class="tiny muted">Checked ${esc(fmtDay(e.checked_at))}</div>` : ''}</div>`).join('') || '<p class="small muted">No evidence with a source yet. Ask Claude to verify this sponsor.</p>'}
    <h3 class="caps-sm">RECRUITERS</h3>${c.recruiters.map(r => `<div class="out-mini">${oAvatar(r.full_name)}<span class="grow ellipsis">${oLink(r.profile_url, r.full_name)}</span>${oStage(r.stage)}</div>`).join('') || '<p class="small muted">Nobody saved here yet.</p>'}</section>`;
}
function renderOutreachCompanies(O, st) {
  const all = O.companies?.companies, inCountry = (all || []).filter(c => !st.country || c.country === st.country);
  const list = inCountry.filter(c => !st.evidence || (st.evidence === 'yes') === !!c.confidence).sort((a, b) => a.name.localeCompare(b.name));
  const codes = [...new Set((all || []).map(c => c.country))].sort();
  const bars = `<div class="toolbar">${oSearch(st, 'Search companies')}<label><span class="sr-only">Country</span><select class="select" data-ofilter="country"><option value="">All countries</option>${codes.map(c => `<option value="${attr(c)}" ${st.country === c ? 'selected' : ''}>${esc(oCountry(c))}</option>`).join('')}</select></label></div>${oTabs([['', 'All', inCountry.length], ['yes', 'Sponsor evidence', inCountry.filter(c => c.confidence).length], ['no', 'No evidence', inCountry.filter(c => !c.confidence).length]], st.evidence, 'evidence', 'Sponsor evidence')}`;
  const rows = list.map(c => `<button type="button" class="out-corow ${st.company === c.company_id ? 'on' : ''}" data-oact="company" data-id="${c.company_id}" aria-pressed="${st.company === c.company_id}"><span class="grow"><span class="b">${esc(c.name)}</span><span class="small muted">${esc([c.city, oCountry(c.country)].filter(Boolean).join(', '))}${c.status === 'dropped' ? ' · dropped' : ''}</span></span>${oSponsor(c.confidence)}<span class="small muted out-people">${oPlural(c.recruiters, 'recruiter')}</span></button>`).join('');
  return `<div class="out-split ${O.company ? 'has-open' : ''}"><section class="card flush">${bars}${!all ? loading() : rows || empty('No companies match', 'Companies appear as Claude checks sponsors or you import a tracker.', st.q || st.country || st.evidence ? oBtn('Clear filters', 'clear-filters') : '')}</section>${outreachCompany(O.company)}</div>`;
}

/* ───── invites ───── */
function outreachInvite(i) {
  const unsure = i.status === 'uncertain', state = i.status === 'queued' || i.status === 'sent' ? '' : OUTREACH_INVITE[i.status] || i.status.replace(/_/g, ' ');
  return `<article class="out-invite ${unsure ? 'unsure' : ''}"><div class="out-row">${oAvatar(i.full_name)}<div class="out-who"><div class="out-title">${oLink(i.linkedin_slug ? `https://www.linkedin.com/in/${encodeURIComponent(i.linkedin_slug)}/` : '', i.full_name || 'Unknown')}</div><div class="small muted ellipsis">${esc(i.company || 'No company')}</div></div>
      <div class="out-state small">${unsure ? '<b>Did this one go out?</b>' : esc(state)}${i.sent_at ? `<span class="muted">${esc(fmtDay(i.sent_at))}</span>` : ''}</div>
      <div class="out-acts">${i.status === 'queued' ? oBtn('Remove', 'cancel-invite', { id: i.invite_id }, 'sm ghost', isBusy('o-row'), `aria-label="${attr(`Remove ${i.full_name} from the queue`)}"`) : ''}${unsure ? oBtn('It was sent', 'resolve', { id: i.invite_id, sent: '1' }, 'sm', isBusy('o-row')) + oBtn('Not sent', 'resolve', { id: i.invite_id, sent: '' }, 'sm', isBusy('o-row')) : ''}</div></div>
    ${i.note ? `<blockquote class="out-note">${esc(i.note)}<span class="tiny muted">${[...i.note].length} / 200</span></blockquote>` : ''}${i.error ? `<div class="out-note small">${esc(i.error)}</div>` : ''}</article>`;
}
function renderOutreachInvites(O, st) {
  if (!O.rounds) return loading();
  // Rounds that need the person come first; the rest stay newest first.
  const needs = r => (r.to_approve || 0) + (r.invites?.uncertain || 0);
  const rounds = [...O.rounds.rounds].sort((a, b) => !!needs(b) - !!needs(a));
  if (!rounds.length) return `<section class="card">${empty('No outreach rounds yet', 'Ask Claude to run the outreach_round prompt. The invites it prepares appear here for your approval.', oBtn('Copy a starter request', 'copy-start', {}, 'primary'))}</section>`;
  const round = rounds.find(r => r.round_id === st.round) || rounds[0];
  const inv = O.invites?.round_id === st.round ? O.invites.invites : null;
  const list = `<nav class="card flush out-rounds" aria-label="Outreach rounds">${rounds.map(r => {
    const n = Object.values(r.invites || {}).reduce((a, b) => a + b, 0), need = needs(r);
    return `<button type="button" class="out-corow ${r.round_id === st.round ? 'on' : ''}" data-oact="round" data-id="${r.round_id}" aria-current="${r.round_id === st.round}"><span class="grow"><span class="b">${esc(r.name)}</span><span class="small muted">${r.invites?.sent || 0} of ${n} sent</span></span>${need ? `<span class="out-badge" title="Needs you">${need}</span>` : ''}</button>`;
  }).join('')}</nav>`;
  if (!inv) return `<div class="out-split rounds">${list}<section class="card">${loading()}</section></div>`;
  const groups = [['Check these', i => i.status === 'uncertain'], ['Waiting for your approval', i => i.status === 'queued' && !i.approved], ['Approved, Claude can send', i => (i.status === 'queued' && i.approved) || i.status === 'in_progress'], ['Sent', i => i.status === 'sent'], ['Not sent', i => !['uncertain', 'queued', 'in_progress', 'sent'].includes(i.status)]]
    .map(([t, test]) => [t, inv.filter(test)]).filter(([, rows]) => rows.length);
  const waiting = inv.filter(i => i.status === 'queued' && !i.approved).length, noted = inv.filter(i => i.status === 'queued' && !i.approved && i.note).length;
  const approve = waiting ? `<div class="out-approve"><div class="grow"><b>${waiting} invite${waiting === 1 ? ' waits' : 's wait'} for your approval</b><div class="small">${noted ? `${noted} with a note. ` : ''}Remove anyone you don’t want first. Claude then sends them within your limits.</div></div>${oBtn(isBusy('o-approve') ? 'Approving…' : `Approve ${waiting}`, 'approve-round', { id: st.round }, 'out-onink', isBusy('o-approve'))}</div>` : '';
  return `<div class="out-split rounds">${list}<section class="card flush"><div class="card-head"><h2 class="card-title">${esc(round.name)}</h2><div class="card-sub">${esc([(round.countries || []).map(oCountry).join(' and '), round.role_focus].filter(Boolean).join(' · ') || 'Connection invites')}</div></div>
    ${approve}${groups.map(([t, rows]) => `<h3 class="out-group">${t}<span>${rows.length}</span></h3>${rows.map(outreachInvite).join('')}`).join('') || empty('This round has no invites', 'Claude adds invites after it picks recruiters.')}</section></div>`;
}

/* ───── messages ───── */
function outreachMessage(m, st, max) {
  const draft = st.drafts[m.message_id] ?? m.body, dirty = draft !== m.body, id = m.message_id;
  const editable = m.kind === 'followup' && (m.status === 'draft' || m.status === 'approved'), reply = m.kind === 'reply_in';
  const head = `<div class="out-row">${oAvatar(m.full_name)}<div class="out-who"><div class="out-title">${esc(m.full_name)}</div><div class="small muted">${esc(m.company || 'No company')}</div></div><div class="out-state small">${reply ? 'Reply' : esc(m.status[0].toUpperCase() + m.status.slice(1))}${m.sent_at ? `<span class="muted"> · ${esc(fmtDateTime(m.sent_at))}</span>` : ''}</div></div>`;
  if (!editable) return `<article class="card out-message">${head}<p class="out-body ${reply ? 'reply' : ''}">${esc(m.body)}</p></article>`;
  return `<article class="card out-message" data-omessage="${id}">${head}
    <textarea class="textarea" rows="3" data-odraft="${id}" data-scroll-key="odraft-${id}" aria-label="Message to ${attr(m.full_name)}">${esc(draft)}</textarea>
    <div class="out-message-foot"><span class="small muted" data-ocount>${oDraftNote(draft, m, max)}</span><div class="row gap8 wrap">${oBtn('Don’t send', 'skip-message', { id }, 'sm ghost', isBusy('o-msg'))}
      ${oBtn('Save', 'save-message', { id }, 'sm', !dirty || isBusy('o-msg'))}${oBtn(dirty ? 'Save and approve' : 'Approve', 'approve-message', { id }, `primary sm ${m.status === 'approved' && !dirty ? 'out-hide' : ''}`, isBusy('o-msg'))}</div></div></article>`;
}
function oDraftNote(draft, m, max) {
  const n = [...draft].length, over = max && n > max;
  const state = draft !== m.body ? (m.status === 'approved' ? ' · edited, needs approval again' : ' · not saved') : m.status === 'approved' ? ' · approved, Claude can send it' : '';
  return `${over ? '<b>' : ''}${n}${max ? ` / ${max}` : ''} characters${over ? ', too long</b>' : ''}${state}`;
}
function renderOutreachMessages(O, st) {
  const a = O.summary?.attention || {}, n = { draft: a.drafts, approved: a.approved_messages };
  const tabs = `<section class="card flush out-message-tabs">${oTabs(OUTREACH_MESSAGE_TABS.map(([id, t]) => [id, t, n[id] ?? null]), st.messageStatus, 'messageStatus', 'Messages')}</section>`;
  if (!O.messages) return tabs + loading();
  const none = { draft: ['No drafts to review', 'Claude drafts a follow-up when a recruiter accepts your invite.'], approved: ['Nothing is waiting to be sent', 'Follow-ups you approve wait here until Claude sends them.'], sent: ['No follow-ups sent yet', 'Sent messages are kept here.'], received: ['No replies yet', 'Claude records replies here when it checks LinkedIn.'], '': ['No messages yet', 'Claude drafts a follow-up when a recruiter accepts your invite.'] }[st.messageStatus];
  return `${tabs}<div class="out-messages">${O.messages.messages.map(m => outreachMessage(m, st, O.summary?.followup_chars)).join('') || `<section class="card">${empty(...none)}</section>`}</div>`;
}

/* ───── import / export ───── */
function outreachImportResult(r) {
  if (!r) return '';
  const made = Object.entries(r.would_create || r.created || {}).filter(([, n]) => n);
  return `<div class="out-result" role="status"><div class="b">${r.dry_run ? 'Preview: nothing is saved yet' : 'Imported'}</div>
    <div class="out-tiles">${made.map(([k, n]) => `<div><b>${n}</b><span>${esc(k.replace(/_/g, ' '))}</span></div>`).join('') || '<p class="small muted">Nothing new: everything in this file is already here.</p>'}</div>
    <ul class="small muted"><li>${oPlural(r.rows, 'row')} read: ${Object.entries(r.tabs).map(([t, n]) => `${esc(t)} ${n}`).join(', ')}</li>
      ${r.merged_people ? `<li>${oPlural(r.merged_people, 'person', 'people')} listed on more than one tab, merged</li>` : ''}${r.needs_slug ? `<li>${r.needs_slug} without a profile link</li>` : ''}
      ${r.evidence_without_url ? `<li>${oPlural(r.evidence_without_url, 'visa note')} had no source link, so kept as notes</li>` : ''}${r.conflicts.length ? `<li>${oPlural(r.conflicts.length, 'conflict')}: ${esc([...new Set(r.conflicts.map(c => c.code))].slice(0, 5).map(c => c.replace(/_/g, ' ').toLowerCase()).join(', '))}</li>` : ''}</ul></div>`;
}
function renderOutreachTracker(st) {
  const r = st.importResult, working = isBusy('o-import'), ready = st.file && r?.dry_run;
  return `<div class="out-io"><section class="card"><h2 class="card-title">Import your tracker</h2><p class="card-sub mb14">Everyone in the workbook joins the list, so nobody is invited twice. Importing the same file again changes nothing.</p>
      <label class="out-drop ${st.file ? 'has' : ''}" data-odrop><input type="file" id="outreach-file" accept=".xlsx" class="sr-only"><b>${st.file ? esc(st.file.name) : 'Choose an .xlsx file'}</b><span class="small muted">${st.file ? `${Math.max(1, Math.round(st.file.size / 1024))} KB · click to change` : 'or drop it here'}</span></label>
      ${outreachImportResult(r)}
      <div class="row gap8 mt14">${oBtn(working && !ready ? 'Reading…' : r ? 'Preview again' : 'Preview import', 'import', { dry: '1' }, ready || !st.file ? '' : 'primary', working || !st.file)}${ready ? oBtn(working ? 'Importing…' : 'Import', 'import', { dry: '' }, 'primary', working) : ''}</div></section>
    <section class="card"><h2 class="card-title">Export</h2><p class="card-sub mb14">An .xlsx in the same layout as your tracker, with status dropdowns, summary formulas and one tab per round.</p><a class="btn" href="/api/outreach/export" download>Download .xlsx</a></section></div>`;
}
function renderOutreach() {
  const st = outreachState(), O = D.outreach || {}, a = O.summary?.attention || {};
  const badge = { invites: (a.invites_to_approve || 0) + (a.uncertain_invites || 0), messages: a.drafts };
  const tabs = `<div class="out-tabs" role="tablist" aria-label="Outreach">${OUTREACH_TABS.map(([id, t]) => `<button type="button" role="tab" aria-selected="${st.tab === id}" class="${st.tab === id ? 'on' : ''}" data-oact="tab" data-id="${id}">${t}${badge[id] ? `<span class="out-badge" title="Needs you">${badge[id]}</span>` : ''}</button>`).join('')}</div>`;
  const failed = O.error ? `<div class="banner bad" role="alert"><span class="grow">${esc(O.error)}</span>${oBtn('Try again', 'reload', {}, 'sm')}</div>` : '';
  const body = { summary: () => renderOutreachSummary(O, st), recruiters: () => renderOutreachRecruiters(O, st), companies: () => renderOutreachCompanies(O, st), invites: () => renderOutreachInvites(O, st), messages: () => renderOutreachMessages(O, st), tracker: () => renderOutreachTracker(st) }[st.tab];
  const has = { summary: O.summary, recruiters: O.recruiters, companies: O.companies, invites: O.rounds, messages: O.messages, tracker: true }[st.tab];
  return `<div class="stack out">${tabs}${outreachPause(O.summary?.budgets?.paused)}${failed}${O.error && !has ? '' : body()}</div>`;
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
  const caps = OUTREACH_CAPS.map(([key, title]) => `<label class="field"><span>${title}</span><input class="input" type="number" min="0" data-oset="caps.${key}" value="${attr(d.caps[key])}"><span class="settings-help">Default ${s.default_caps[key]}</span></label>`).join('');
  const note = OUTREACH_NOTE_FIELDS.map(([key, title, hint]) => `<label class="field"><span>${title}</span><input class="input" data-oset="note.${key}" value="${attr(d.note[key] || '')}" placeholder="${attr(hint)}"></label>`).join('');
  const countryRows = s.countries.map(c => `<tr><td class="mono">${esc(c.code)}</td><td>${esc(c.name)}</td><td>${esc(c.visa_label)}</td><td>${esc(c.visa_short)}</td><td class="mono">${esc(c.linkedin_geo_urn || '')}</td><td>${esc(c.register || 'research')}</td></tr>`).join('');
  return `${settingsGroup('Limits', 'They protect your LinkedIn account; the defaults fit a free account. Claude stops at each cap.', `<div class="settings-grid">${caps}<label class="field"><span>Time zone for resets</span><input class="input" data-oset="timezone" value="${attr(d.timezone)}"></label></div>`)}
    ${settingsGroup('Invite note', 'Used while the month’s note allowance lasts; never over 200 characters. Nothing about you is invented: leave a field empty and no note is drafted.', `<div class="settings-grid">${note}</div><label class="field mt16"><span>Template</span><input class="input" data-oset="note_template" value="${attr(d.note_template)}"><span class="settings-help">Placeholders: {first} {company} {visa_short} {headline} {roles} {home} {sender}</span></label>`)}
    ${settingsGroup('Countries', 'Each target market and its visa wording. NL uses the IND public register; DE has none, so evidence comes from research.', `<div class="mon-table-wrap"><table class="mon-table"><thead><tr><th>Code</th><th>Name</th><th>Visa</th><th>Short form</th><th>LinkedIn geo</th><th>Register</th></tr></thead><tbody>${countryRows}</tbody></table></div>`)}
    ${settingsGroup('Apify people search', s.apify_available ? 'Lets Claude run the people search through Apify instead of the browser.' : 'Not available: the server has not enabled an Apify people-search actor.', `<label class="check"><input type="checkbox" data-oset="apify_search" ${d.apify_search ? 'checked' : ''} ${s.apify_available ? '' : 'disabled'}> Use Apify for recruiter searches</label>`)}
    <footer class="settings-footer"><span role="status">${isBusy('o-settings') ? 'Saving…' : ''}</span><div class="row gap8">${oBtn('Discard', 'settings-discard')}${oBtn('Save outreach settings', 'settings-save', {}, 'primary', isBusy('o-settings'))}</div></footer>`;
}

/* ───── events ───── */
async function outreachReload() { await loadOutreach(); render(); }
const OUTREACH_START = 'Run the outreach_round prompt from Job Hunt OS: find companies that sponsor visas for my roles, pick their best recruiters, and queue the invites for my approval.';
const outreachRow = (fn, done) => busy('o-row', () => fn().then(outreachReload), done);
// The server names each rule a draft breaks; say them instead of a bare "Unprocessable".
async function saveOutreachDraft(id) {
  const st = outreachState(), m = D.outreach.messages.messages.find(x => x.message_id === id) || {};
  if ((st.drafts[id] ?? m.body) === m.body) return;
  try { await api(`/api/outreach/messages/${id}`, { method: 'PUT', body: { body: st.drafts[id], job_ids: m.job_ids || [] } }); }
  catch (e) { throw e.detail?.errors?.length ? new Error(e.detail.errors.map(x => x.message).join('. ')) : e; }
  delete st.drafts[id];
}
const OUTREACH_ACTIONS = {
  tab: el => {
    const st = outreachState(), d = el.dataset;
    Object.assign(st, { tab: outreachTab(d.id), q: '', stage: d.stage || '', country: d.country || '', evidence: '', limit: OUTREACH_PAGE, open: null, company: d.company ? Number(d.company) : null });
    if (d.round) st.round = Number(d.round);
    if (d.status) st.messageStatus = d.status;
    setHash(); render(); outreachReload();
    document.querySelector('.out-tabs .on')?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' }); // the tabs scroll sideways on a phone
  },
  filter: el => { const st = outreachState(); st[el.dataset.key] = el.dataset.value; st.limit = OUTREACH_PAGE; render(); if (el.dataset.key !== 'evidence') outreachReload(); },
  'clear-filters': () => { Object.assign(outreachState(), { q: '', stage: '', country: '', evidence: '', limit: OUTREACH_PAGE }); outreachReload(); },
  more: () => { outreachState().limit = Math.min(500, outreachState().limit + 100); outreachReload(); },
  reload: () => outreachReload(),
  'all-companies': () => { outreachState().allCompanies = !outreachState().allCompanies; render(); },
  'copy-start': () => copyText(OUTREACH_START),
  round: el => { outreachState().round = Number(el.dataset.id); render(); outreachReload(); },
  person: async el => {
    const st = outreachState(), id = Number(el.dataset.id);
    st.open = st.open === id ? null : id;
    render();
    if (st.open !== id) return;
    st.history[id] = await api(`/api/outreach/recruiters/${id}/history`).catch(e => ({ error: e.message, events: [] }));
    render();
  },
  company: async el => {
    outreachState().company = el.dataset.id ? Number(el.dataset.id) : null;
    await outreachReload();
    // On a narrow screen the details open above the list, so bring them into view.
    if (el.dataset.id && window.matchMedia?.('(max-width: 1000px)').matches) document.getElementById('out-company')?.scrollIntoView({ block: 'start' });
  },
  'clear-pause': () => busy('o-pause', () => api('/api/outreach/pause/clear', { method: 'POST' }).then(outreachReload), 'Invites resumed'),
  skip: el => outreachRow(() => api(`/api/outreach/recruiters/${el.dataset.id}`, { method: 'PATCH', body: { skip: !!el.dataset.skip } }), el.dataset.skip ? 'Skipped. Claude won’t contact them.' : 'Back on the list'),
  select: el => outreachRow(() => api(`/api/outreach/recruiters/${el.dataset.id}`, { method: 'PATCH', body: { selected: !!el.dataset.selected } })),
  'approve-round': el => busy('o-approve', async () => { const out = await api(`/api/outreach/rounds/${el.dataset.id}/approve`, { method: 'POST' }); await outreachReload(); return out; }, out => `Approved ${oPlural(out.approved, 'invite')}. Claude can send them now.`),
  'cancel-invite': el => outreachRow(() => api('/api/outreach/invites/cancel', { method: 'POST', body: { ids: [Number(el.dataset.id)] } }), 'Removed from the queue'),
  resolve: el => outreachRow(() => api(`/api/outreach/invites/${el.dataset.id}/resolve`, { method: 'POST', body: { was_sent: !!el.dataset.sent } }), el.dataset.sent ? 'Marked as sent' : 'Marked as not sent'),
  'save-message': el => busy('o-msg', async () => { await saveOutreachDraft(Number(el.dataset.id)); await outreachReload(); }, 'Draft saved'),
  'approve-message': el => busy('o-msg', async () => {
    const id = Number(el.dataset.id);
    await saveOutreachDraft(id);
    await api('/api/outreach/messages/approve', { method: 'POST', body: { ids: [id] } }).finally(outreachReload);
  }, 'Approved. Claude can send it now.'),
  'skip-message': el => busy('o-msg', async () => { await api(`/api/outreach/messages/${el.dataset.id}/skip`, { method: 'POST' }); delete outreachState().drafts[el.dataset.id]; await outreachReload(); }, 'This follow-up won’t be sent'),
  import: el => {
    const st = outreachState();
    if (!st.file) { toast('Choose the .xlsx file first', true); return; }
    const form = new FormData(); form.append('file', st.file); form.append('dry_run', el.dataset.dry ? 'true' : 'false');
    return busy('o-import', async () => { st.importResult = await api('/api/outreach/import', { method: 'POST', form }); if (!st.importResult.dry_run) { st.file = null; await outreachReload(); } }, () => st.importResult.dry_run ? 'Preview ready' : 'Tracker imported');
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
// The chosen file is kept here: re-rendering replaces the file input, which would forget it before Import.
function chooseOutreachFile(file) {
  if (!file) return;
  if (!/\.xlsx$/i.test(file.name)) { toast('Choose an .xlsx file', true); return; }
  Object.assign(outreachState(), { file, importResult: null }); render();
}
for (const type of ['dragover', 'dragleave', 'drop']) document.addEventListener(type, e => {
  const zone = e.target.closest?.('[data-odrop]');
  if (!zone) return;
  e.preventDefault(); zone.classList.toggle('over', type === 'dragover');
  if (type === 'drop') chooseOutreachFile(e.dataTransfer?.files?.[0]);
});
let outreachTimer;
function outreachInput(e) {
  const el = e.target, st = outreachState();
  if (el.id === 'outreach-file') { if (e.type === 'change') chooseOutreachFile(el.files?.[0]); return true; }
  if (el.dataset.ofilter) {
    const key = el.dataset.ofilter;
    if (st[key] === el.value) return true; // a search box fires both input and change
    st[key] = el.value; st.limit = OUTREACH_PAGE;
    clearTimeout(outreachTimer); outreachTimer = setTimeout(outreachReload, key === 'q' ? 250 : 0);
    return true;
  }
  if (el.dataset.odraft) {
    // Updated in place: a re-render while the person moves from the text to a button would swallow the click.
    const id = Number(el.dataset.odraft), box = el.closest('[data-omessage]'), m = D.outreach?.messages?.messages.find(x => x.message_id === id);
    st.drafts[id] = el.value;
    if (!box || !m) return true;
    const dirty = el.value !== m.body, approve = box.querySelector('[data-oact="approve-message"]');
    box.querySelector('[data-ocount]').innerHTML = oDraftNote(el.value, m, D.outreach.summary?.followup_chars);
    box.querySelector('[data-oact="save-message"]').disabled = !dirty;
    approve.textContent = dirty ? 'Save and approve' : 'Approve';
    approve.classList.toggle('out-hide', m.status === 'approved' && !dirty);
    return true;
  }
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
