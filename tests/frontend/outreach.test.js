import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createContext, runInContext } from 'node:vm';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const scripts = ['settings', 'resume_data', 'job_data', 'monitoring', 'orchestration', 'workers', 'knowledge', 'inbox', 'guide', 'job_insights', 'outreach', 'app'].map(name => ({ source: readFileSync(`app/static/${name}.js`, 'utf8').split('/* ───────────── boot ───────────── */')[0], filename: resolve(`app/static/${name}.js`) }));
const names = ['S', 'D', 'render', 'readHash', 'setHash', 'outreachState', 'loadOutreach', 'renderOutreachSettings'];
let ui, context, fetchMock;
const response = (data, status = 200) => ({ ok: status < 400, status, text: async () => JSON.stringify(data) });
const budget = (cap, used) => ({ cap, used, left: cap - used, resets_at: '2026-12-07T18:30:00Z' });
const budgets = paused => ({ budgets: { invites_day: budget(30, 5), invites_week: budget(90, 89), notes_month: budget(3, 3), searches_month: budget(60, 2), messages_day: budget(25, 0) }, timezone: 'Asia/Kolkata', paused });
const summary = (paused = null) => ({ recruiters: 3, by_status: { Invited: 2, Replied: 1 }, acceptance_rate: 0.5, reply_rate: 1, by_country: [{ country: 'NL', by_status: { Invited: 2 }, acceptance_rate: null, reply_rate: null }], by_company: [], budgets: budgets(paused), countries: [] });
const invites = () => ({ round_id: 7, name: 'NL & DE — 30 Nov', invites: [
  { invite_id: 1, position: 1, full_name: 'Femke Jansen', company: 'Coolblue', status: 'queued', approved: false, note: null, sent_at: null },
  { invite_id: 2, position: 2, full_name: 'Pieter Bakker', company: 'Backbase', status: 'uncertain', approved: true, note: 'Hi Pieter', sent_at: null }] });
function routes(url, opt = {}) {
  if (url === '/api/workspace/summary') return {};
  if (url.startsWith('/api/outreach/summary')) return summary();
  if (url === '/api/outreach/rounds') return { rounds: [{ round_id: 7, name: 'NL & DE — 30 Nov', invites: {} }] };
  if (url === '/api/outreach/rounds/7/invites') return invites();
  if (url === '/api/outreach/rounds/7/approve') return { round_id: 7, approved: 1 };
  if (url.startsWith('/api/outreach/recruiters')) return { total: 1, recruiters: [{ recruiter_id: 3, full_name: 'Femke Jansen', company: 'Coolblue', stage: 'skip', status: 'Skip', headline: '<img src=x onerror=alert(1)>', profile_url: 'https://www.linkedin.com/in/femke/' }] };
  if (url === '/api/outreach/settings') return opt.method === 'PUT' ? { ...settings(), caps: { ...settings().caps, ...JSON.parse(opt.body).caps } } : settings();
  return {};
}
const settings = () => ({ caps: { invites_day: 30, invites_week: 90, notes_month: 3, searches_month: 60, messages_day: 25 }, default_caps: { invites_day: 30, invites_week: 90, notes_month: 3, searches_month: 60, messages_day: 25 }, timezone: 'Asia/Kolkata', note_template: 'Hi {first}', note: {}, followup_chars: 1500, apify_search: false, apify_available: false, countries: [{ code: 'NL', name: 'Netherlands', visa_label: 'highly skilled migrant visa', visa_short: 'HSM visa sponsorship', linkedin_geo_urn: '102890719', register: 'ind_nl' }] });
const text = () => document.getElementById('view').textContent;
const flush = () => new Promise(r => setTimeout(r, 0));

beforeEach(async () => {
  document.body.innerHTML = '<script id="boot" type="application/json">{"user":{"email":"test@example.test"}}</script><div id="nav"></div><div id="side-foot"></div><div id="side-meta"></div><div id="brand-sub"></div><div id="top"></div><div id="view"></div><div id="overlays"></div><div id="toast" hidden></div>';
  history.replaceState(null, '', '#outreach/summary');
  fetchMock = vi.fn(async (url, opt) => response(routes(url, opt)));
  if (!ui) {
    context = createContext({ document, window, location, history, URLSearchParams, FormData, File, setTimeout, clearTimeout, setInterval, clearInterval, console });
    scripts.forEach(({ source, filename }) => runInContext(source, context, { filename }));
    ui = runInContext(`({${names.join(',')}})`, context);
  }
  context.fetch = fetchMock; context.confirm = () => true;
  window.scrollTo = vi.fn();
  Object.assign(ui.S, { screen: 'outreach', outreachUI: undefined, forms: {}, busy: {} });
  Object.assign(ui.D, { summary: { profile: {}, counts: {} }, outreach: undefined, outreachSettings: undefined });
  ui.readHash();
  await ui.loadOutreach(); ui.render();
});

describe('Outreach workspace', () => {
  it('reads its tab from the link and shows every budget with what is left', () => {
    expect(ui.S.screen).toBe('outreach');
    expect(text()).toContain('Invites this week');
    expect(text()).toContain('1 left of 90');
    expect(text()).toContain('Acceptance 50%');
    expect(document.querySelector('#nav').textContent).toContain('Outreach');
  });
  it('shows the pause banner when LinkedIn reported a limit', async () => {
    fetchMock.mockImplementation(async url => response(url.startsWith('/api/outreach/summary') ? summary({ until: '2026-12-07T18:30:00Z', reason: 'limit' }) : {}));
    await ui.loadOutreach(); ui.render();
    expect(text()).toContain('Every invite queue is paused');
  });
  it('asks for approval before anything is sent, and approves the round', async () => {
    document.querySelector('[data-oact="tab"][data-id="invites"]').click();
    await flush(); await flush();
    expect(location.hash).toBe('#outreach/invites');
    expect(text()).toContain('1 invite waits for your approval');
    expect(document.querySelector('[data-oact="resolve"]')).not.toBeNull();  // the uncertain one is settled by a person
    document.querySelector('[data-oact="approve-round"]').click();
    await flush(); await flush();
    expect(fetchMock).toHaveBeenCalledWith('/api/outreach/rounds/7/approve', expect.objectContaining({ method: 'POST' }));
  });
  it('escapes page text read from LinkedIn', async () => {
    ui.outreachState().tab = 'recruiters';
    await ui.loadOutreach(); ui.render();
    expect(document.querySelector('#view img')).toBeNull();
    expect(text()).toContain('<img src=x onerror=alert(1)>');
    expect(document.querySelector('[data-oact="skip"]').textContent).toBe('Unskip');
  });
  it('edits the outreach caps in Settings', async () => {
    Object.assign(ui.S, { screen: 'settings', settingsSection: 'outreach' });
    ui.D.outreachSettings = settings();
    const html = ui.renderOutreachSettings();
    expect(html).toContain('Invites per week');
    expect(html).toContain('highly skilled migrant visa');
    document.getElementById('view').innerHTML = html;
    const input = document.querySelector('[data-oset="caps.invites_day"]');
    input.value = '20'; input.dispatchEvent(new Event('input', { bubbles: true }));
    document.querySelector('[data-oact="settings-save"]').click();
    await flush(); await flush();
    const put = fetchMock.mock.calls.find(([url, opt]) => url === '/api/outreach/settings' && opt?.method === 'PUT');
    expect(JSON.parse(put[1].body).caps.invites_day).toBe(20);
    expect(ui.D.outreachSettings.caps.invites_day).toBe(20);
  });
});
