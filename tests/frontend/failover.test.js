import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createContext, runInContext } from 'node:vm';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const appSource = readFileSync('app/static/app.js', 'utf8').split('/* ───────────── boot ───────────── */')[0];
const names = ['S', 'FO', 'FO_KEYS', 'foPanel', 'announceFailover', 'refreshFailover', 'setNotifyFailover', 'SETTINGS_ACTIONS'];
let ui, context, store, shown, permission, fetchMock, routes;

class FakeNotification {
  constructor(title, options) { this.title = title; this.options = options; shown.push(this); }
  close() {}
  static get permission() { return permission; }
  static async requestPermission() { permission = 'granted'; return permission; }
}
const response = data => ({ ok: true, status: 200, text: async () => JSON.stringify(data) });
const flush = () => new Promise(r => setTimeout(r, 0));
const event = (id, cause = 'RATE_LIMIT', message = `model-${id} is resting`) => ({ id, cause, message, worker_type: null, from_model: 'm', to_model: null });
const feed = (events, latest = events.at(-1)?.id ?? 0, notify = true) => ({ events, latest_id: latest, notify });
const settings = () => ({
  values: { enabled: true, notify: true, rate_limit_rest_minutes: 0 },
  fields: [
    { name: 'enabled', label: 'Automatic failover', help: 'on/off', type: 'bool', min: 0, max: 0, default: true },
    { name: 'notify', label: 'Notify me when a model switches', help: 'on every switch', type: 'bool', min: 0, max: 0, default: true },
    { name: 'rate_limit_rest_minutes', label: 'Rest after a rate limit (minutes)', help: 'not used for this long', type: 'int', min: 0, max: 1440, default: 0 },
  ],
});
const route = (extra = {}) => ({ worker_type: 'RANKER', model: 'big-model', state: 'COOLING', resting: true, cooling_until: '2026-10-10T12:00:00Z', reason: '3 rate limits in the last 60 minutes', ...extra });

beforeEach(() => {
  document.body.innerHTML = '<script id="boot" type="application/json">{"user":{"email":"a@b.c"}}</script><div id="nav"></div><div id="side-foot"></div><div id="side-meta"></div><div id="brand-sub"></div><div id="top"></div><div id="view"></div><div id="overlays"></div><div id="toast" hidden></div>';
  store = new Map(); shown = []; permission = 'granted';
  routes = {};
  fetchMock = vi.fn(async (url, opt = {}) => response((routes[`${opt.method || 'GET'} ${url.split('?')[0]}`] || (() => ({})))(opt.body ? JSON.parse(opt.body) : undefined)));
  const localStorage = { getItem: k => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)) };
  context = createContext({ document, window, location, history, navigator, URLSearchParams, FormData, File, Intl, setTimeout, clearTimeout, setInterval, clearInterval, console, localStorage, Notification: FakeNotification, fetch: fetchMock, confirm: vi.fn(() => true) });
  for (const file of ['monitoring.js', 'orchestration.js', 'workers.js', 'settings.js', 'ai_models.js', 'failover.js', 'resume_data.js', 'job_data.js', 'knowledge.js', 'inbox.js', 'guide.js', 'job_insights.js']) {
    runInContext(readFileSync(`app/static/${file}`, 'utf8'), context, { filename: resolve(`app/static/${file}`) });
  }
  runInContext(appSource, context, { filename: resolve('app/static/app.js') });
  ui = runInContext(`({${names.join(',')}})`, context);
  ui.S.forms = {}; ui.S.busy = {};
});

describe('browser notification when a model switches', () => {
  it('stays quiet on the first visit, then announces each new event once', () => {
    expect(ui.announceFailover(feed([event(4)]))).toBe(false);  // history is not news
    expect(shown).toHaveLength(0);
    expect(ui.announceFailover(feed([event(4)]))).toBe(false);
    expect(ui.announceFailover(feed([event(5)]))).toBe(true);
    expect(shown).toHaveLength(1);
    expect(shown[0].title).toBe('AI model switched');
    expect(shown[0].options.body).toBe('model-5 is resting');
    expect(ui.announceFailover(feed([event(5)]))).toBe(false);  // a reload repeats nothing
    expect(shown).toHaveLength(1);
  });

  it('folds several events into one notification and says when the model recovered', () => {
    ui.announceFailover(feed([], 0));
    expect(ui.announceFailover(feed([event(1), event(2)]))).toBe(true);
    expect(shown).toHaveLength(1);
    expect(shown[0].options.body).toContain('and 1 more');
    expect(ui.announceFailover(feed([event(3, 'RECOVERED', 'big-model is healthy again')]))).toBe(true);
    expect(shown[1].title).toBe('Model recovered');
  });

  it('respects the account setting, the device switch and the browser permission', () => {
    ui.announceFailover(feed([], 0));
    expect(ui.announceFailover(feed([event(1)], 1, false))).toBe(false);  // notifications off in the settings
    store.set(ui.FO_KEYS.on, 'off');
    expect(ui.announceFailover(feed([event(2)]))).toBe(false);  // off on this device
    expect(store.get(ui.FO_KEYS.seen)).toBe('2');  // switching it back on does not replay it
    store.set(ui.FO_KEYS.on, 'on'); permission = 'denied';
    expect(ui.announceFailover(feed([event(3)]))).toBe(true);  // falls back to a message in the app
    expect(shown).toHaveLength(0);
    expect(document.getElementById('toast').textContent).toContain('AI model switched');
  });

  it('asks for permission only when the person turns alerts on', async () => {
    permission = 'default';
    expect(await ui.setNotifyFailover(true)).toBe('granted');
    expect(store.get(ui.FO_KEYS.on)).toBe('on');
    await ui.setNotifyFailover(false);
    expect(store.get(ui.FO_KEYS.on)).toBe('off');
  });

  it('polls the events feed from the newest id it has seen and acknowledges what it showed', async () => {
    store.set(ui.FO_KEYS.seen, '7');
    routes['GET /api/failover/events'] = () => feed([event(8)]);
    expect(await ui.refreshFailover()).toBe(true);
    expect(fetchMock.mock.calls.find(([u]) => u.startsWith('/api/failover/events'))[0]).toBe('/api/failover/events?since_id=7');
    expect(fetchMock.mock.calls.some(([u, o]) => u === '/api/failover/events/ack' && JSON.parse(o.body).up_to_id === 8)).toBe(true);
    routes['GET /api/failover/events'] = () => { throw new Error('offline'); };
    expect(await ui.refreshFailover()).toBe(false);  // a failed poll is silent
  });
});

describe('failover in Models & routing → Reliability', () => {
  const show = (routes = []) => { ui.FO.settings = settings(); ui.FO.routes = { routes }; document.getElementById('view').innerHTML = ui.foPanel(); return document.getElementById('view'); };
  const sent = () => JSON.parse(fetchMock.mock.calls.findLast(([u, o]) => u === '/api/failover/settings' && o.method === 'PUT')[1].body).values;

  it('lists only models out of service, with why and a way back', () => {
    const view = show([route(), route({ model: 'provider:openrouter', provider: 'openrouter', worker_type: null, free_only: true, resting: false, members: ['Openrouter B4'], reason: null })]);
    const [one, whole] = view.querySelectorAll('.fo-route');
    expect(one.textContent).toContain('big-model'); expect(one.textContent).toContain('3 rate limits in the last 60 minutes');
    expect(one.textContent).toContain('Back at'); expect(one.textContent).toContain('Rate limited');
    expect(whole.textContent).toContain('openrouter — whole provider (free models)'); expect(whole.textContent).toContain('Includes Openrouter B4');
    expect(whole.textContent).toContain('Recovering'); expect(whole.textContent).toContain('all workers');
    expect(whole.querySelector('[data-act="fo-reset"]').dataset.model).toBe('provider:openrouter');
    expect(show().querySelector('.fo-route')).toBeNull();
  });

  it('saves only the changed settings and shows the saved values, with the unit beside a number', async () => {
    const view = show();
    expect(view.querySelector('label.aim-switch #fo-enabled').checked).toBe(true);
    expect(view.querySelector('label[for="fo-rate_limit_rest_minutes"] .fo-num em').textContent).toBe('min');
    routes['PUT /api/failover/settings'] = ({ values }) => ({ ...settings(), values: { ...settings().values, ...values } });
    ui.S.forms.fo = { rate_limit_rest_minutes: '15', enabled: true };
    await ui.SETTINGS_ACTIONS['fo-save']();
    expect(sent()).toEqual({ rate_limit_rest_minutes: 15, enabled: true });
    expect(ui.FO.settings.values.rate_limit_rest_minutes).toBe(15); expect(ui.S.forms.fo).toBeUndefined();
  });

  it('has one notification switch, for the account and this browser together', async () => {
    permission = 'default';
    store.set(ui.FO_KEYS.on, 'off');
    expect(show().querySelector('#fo-notify').checked).toBe(false);  // on for the account, off in this browser
    routes['PUT /api/failover/settings'] = () => settings();
    ui.S.forms.fo = { notify: true };
    await ui.SETTINGS_ACTIONS['fo-save']();
    expect(sent()).toEqual({ notify: true }); expect(permission).toBe('granted'); expect(store.get(ui.FO_KEYS.on)).toBe('on');
    expect(show().querySelector('#fo-notify').checked).toBe(true);
  });

  it('puts a route back in service and reloads the list', async () => {
    show([route()]);
    routes['POST /api/failover/routes/reset'] = () => ({ ok: true });
    routes['GET /api/failover/routes'] = () => ({ routes: [] });
    await ui.SETTINGS_ACTIONS['fo-reset']({ dataset: { model: 'big-model', worker: 'RANKER' } });
    const post = fetchMock.mock.calls.find(([u]) => u === '/api/failover/routes/reset');
    expect(JSON.parse(post[1].body)).toEqual({ model: 'big-model', worker_type: 'RANKER' });
    expect(ui.FO.routes.routes).toHaveLength(0);
  });
});
