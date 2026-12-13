import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createContext, runInContext } from 'node:vm';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// The decluttered Approvals detail: one verdict line, the fix as the primary button while a blocker fails (Approve
// stays enabled), each disputed claim listed once, passed checks folded away, empty status tabs hidden.
const appSource = readFileSync('app/static/app.js', 'utf8').split('/* ───────────── boot ───────────── */')[0];
let ui, context, fetchMock, calls;

const row = (id, over = {}) => ({ id, title: `Engineer ${id}`, company: 'Logitech', location: 'Remote', url: '', source: 'manual',
  board: 'Manual', fit: 80, status: 'tailored', discovered_at: '2026-09-18T09:00:00', posted: '3d', starred: false,
  reviewer_score: 80, age: 'tailored 3d ago', waiting: true, to_decide: true, duplicate_key: `k${id}`, ...over });
const approval = id => ({ job: row(id), min_review_score: 70, notes: '', application_id: null, rejection_reasons: [],
  checklist: [{ label: 'No invented experience', detail: 'Cover letter: “x” isn\'t in …', state: 'warn', level: 'blocker', fix: { label: 'Fix in Tailor', screen: 'tailor' } },
              { label: 'Length', detail: '≈1 pages', state: 'ok', level: 'nudge' }],
  answers: { items: [], known: false }, role_gaps: [{ requirement: 'OAuth', level: 'required', status: 'partial', supported: 'JWT', unsupported: 'OIDC', fatal: false }],
  facts: { location: 'Dublin', work_mode: 'hybrid', work_mode_label: 'Hybrid', location_wanted: false, salary: { text: 'EUR 110K–135K/yr' }, route: { label: 'Greenhouse', auto_submit: false } },
  approve_effect: { kind: 'kit', label: 'Approve → apply kit', detail: 'Auto submit is off' },
  resume: { id: 9, markdown: '# Rohan', reviewer_score: 80, generated: '3d ago', edits: [], cover_letter: 'Dear team', cover_words: 2,
    review: [{ tone: 'bad', group: 'packet', text: 'Unsupported: S3 claim' }, { tone: 'warn', group: 'gap', text: 'OAuth not shown' }] } });

beforeEach(() => {
  document.body.innerHTML = '<script id="boot" type="application/json">{"user":{"email":"a@b.c"}}</script><div id="nav"></div><div id="side-foot"></div><div id="side-meta"></div><div id="brand-sub"></div><div id="top"></div><div id="view"></div><div id="overlays"></div><div id="toast"></div>';
  vi.stubGlobal('scrollTo', vi.fn());
  calls = [];
  const answer = (url, options) => {
    calls.push([url, options?.method || 'GET', options?.body ? JSON.parse(options.body) : null]);
    if (url.includes('/revision')) return { ok: true, status: 'pending_approval', retailor: { queued: [{ id: 1 }], skipped: [] } };
    if (url.includes('/api/tailor-tasks')) return [];
    if (url.includes('/workspace/summary')) return ui.D.summary;
    const one = url.match(/\/api\/approvals\/(\d+)/);
    if (one) return approval(Number(one[1]));
    if (url.includes('/api/approvals')) return { ...ui.D.approvalFacets, items: ui.D.approvals };
    return {};
  };
  fetchMock = vi.fn(async (url, options) => ({ ok: true, status: 200, text: async () => JSON.stringify(answer(url, options)) }));
  vi.stubGlobal('fetch', fetchMock);
  if (!ui) {
    context = createContext({ document, window, location, history, navigator, URLSearchParams, FormData, File, Intl, setTimeout, clearTimeout, setInterval, clearInterval, console });
    for (const file of ['monitoring.js', 'orchestration.js', 'workers.js', 'settings.js', 'resume_data.js', 'job_data.js', 'knowledge.js', 'inbox.js', 'guide.js', 'job_insights.js']) {
      runInContext(readFileSync(`app/static/${file}`, 'utf8'), context, { filename: resolve(`app/static/${file}`) });
    }
    runInContext(appSource, context, { filename: resolve('app/static/app.js') });
    ui = runInContext('({ S, D, A, render, pfDefaults })', context);
  }
  context.fetch = fetchMock;
  Object.assign(ui.S, { forms: {}, busy: {}, screen: 'approvals', approvalJob: 1, rejecting: null, overriding: null, revising: null,
    approvalPicked: new Set(), approvalLast: null, dupOpen: new Set(), bulkRejecting: false, apprKeys: false, apprFocus: false, apprQueueHidden: false, pfOpen: null });
  ui.S.pf.approvals = ui.pfDefaults('approvals');
  Object.assign(ui.D, {
    tasks: [], insights: {},
    approvals: [row(1), row(2, { duplicate_key: 'dup', reviewer_score: 60 }), row(3, { duplicate_key: 'dup', reviewer_score: 90 }), row(4)],
    approvalFacets: { total: 4, total_all: 4, boards: ['Manual'], status_counts: { all: 4, waiting: 4, sent_back: 0, approved: 0 } },
    approval: approval(1),
    summary: { profile: {}, counts: {}, application_mode: 'manual_approval', model: 'm', total_jobs: 4,
      auto_search: { schedule: 'manual', setups: 0, roles: 0, locations: 0, next_run: null, last_run: null } } });
  ui.render();
});

const view = () => document.getElementById('view');

const CLAIMS = { label: 'Claims backed by evidence', detail: 'Every edit cites evidence, but the reviewer disputes 1 claim', state: 'warn', level: 'blocker', fix: { label: 'Fix in Tailor', screen: 'tailor' } };
const passing = () => ({ ...approval(1), checklist: [{ label: 'Length', detail: '≈1 pages', state: 'ok', level: 'nudge' },
  { label: 'Claims backed by evidence', detail: 'none disputed', state: 'ok', level: 'blocker' }],
  resume: { ...approval(1).resume, review: [{ tone: 'good', group: 'strength', text: 'Strong Python' }] } });
const show = a => { ui.D.approval = a; ui.render(); return view(); };

describe('verdict and primary action', () => {
  it('makes the fix the primary button while a blocker fails, and keeps Approve enabled', () => {
    const head = view().querySelector('.appr-head');
    const fix = head.querySelector('[data-appr-fix]');
    expect(fix.textContent).toBe('Fix in Tailor');
    expect(fix.classList.contains('primary')).toBe(true);
    const approve = head.querySelector('[data-act="approve"]');
    expect(approve.classList.contains('good')).toBe(false);
    expect(approve.disabled).toBe(false);
    expect(view().querySelector('.appr-verdict').textContent).toContain('Fix 1 thing before sending');
  });

  it('says ready, with Approve as the green primary, when every check passes', () => {
    const v = show(passing());
    expect(v.querySelector('.appr-verdict').textContent).toContain('Ready to send');
    expect(v.querySelector('.appr-verdict').textContent).toContain('all 2 checks pass');
    expect(v.querySelector('[data-appr-fix]')).toBeNull();
    expect(v.querySelector('.appr-head [data-act="approve"]').classList.contains('good')).toBe(true);
    expect(v.querySelector('.checks-passed')).toBeNull();
  });

  it('A still approves while a blocker fails: the checks never gate the decision', () => {
    document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'a', bubbles: true }));
    expect(ui.S.pendingApprove?.id).toBe(1);
    clearTimeout(ui.S.pendingApprove.timer); ui.S.pendingApprove = null;
  });
});

describe('no repeats', () => {
  it('lists each disputed claim once, under its check, and folds passed checks away', () => {
    const v = show({ ...approval(1), checklist: [CLAIMS, { label: 'Length', detail: '≈1 pages', state: 'ok', level: 'nudge' }] });
    const text = v.textContent;
    expect(text.split('Unsupported: S3 claim').length - 1).toBe(1);
    expect(v.querySelector('[data-check="Claims backed by evidence"] .check-items').textContent).toContain('Unsupported: S3 claim');
    expect(v.querySelector('#approval-review').textContent).not.toContain('Unsupported: S3 claim');
    expect(v.querySelector('.checks-passed summary').textContent).toContain('1 check passed');
  });

  it('labels the two scores in words and uses the queue\'s word for the status', () => {
    const head = view().querySelector('.appr-head').textContent;
    expect(head).toContain('Job fit 80');
    expect(head).toContain('Resume review 80');
    expect(head).toContain('new');
  });
});

describe('filters', () => {
  it('hides a status tab with nothing in it and the job count while nothing is filtered', () => {
    const tabs = [...view().querySelectorAll('.pf-tab')].map(t => t.dataset.status);
    expect(tabs).toContain('all');
    expect(tabs).toContain('waiting');
    expect(tabs).not.toContain('sent_back');
    expect(view().querySelector('.pf-shown')).toBeNull();
    ui.D.approvalFacets = { ...ui.D.approvalFacets, total: 2 };
    ui.render();
    expect(view().querySelector('.pf-shown').textContent).toBe('2 of 4 jobs');
  });
});
