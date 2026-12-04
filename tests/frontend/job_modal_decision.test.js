import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { createContext, runInContext } from 'node:vm';
import { beforeEach, describe, expect, it, vi } from 'vitest';

// The job modal tells one story: a job the ranking archived offers its way back first (not "Tailor"), the stepper
// says it is on hold, the domain check sits in the Fit card, and risks that are not skill gaps are named.
const appSource = readFileSync('app/static/app.js', 'utf8').split('/* ───────────── boot ───────────── */')[0];
const names = ['S', 'D', 'renderJobModal', 'jdSummary', 'setHash', 'readHash'];
let ui, context;

const ARCHIVED = { state: 'ARCHIVED', previous_state: 'RANKING', since: '2026-12-03T10:00:00', stage: 'ranking',
  title: 'Archived by ranking', action: 'rank', action_label: 'Rank again', approval_blocked: false,
  message: 'The ranking policy archived it.', reason: 'Fit score 66 is below your minimum of 72' };
const WIZARD = [{ label: 'Discovered', done: true, meta: '1d ago' }, { label: 'Ranked', done: true, meta: 'fit 66' },
  { label: 'Tailored', done: false, meta: 'not yet' }, { label: 'Approved', done: false, meta: 'not yet' },
  { label: 'Applied', done: false, meta: 'not yet' }];
const job = (over = {}) => ({ id: 41, title: 'Senior Engineer / Tech Lead', company: 'Macquarie Group',
  location: 'Melbourne', url: 'https://www.linkedin.com/jobs/view/1', source: 'linkedin', board: 'LinkedIn', fit: 66,
  status: 'discovered', discovered_at: '2026-12-03T09:00:00', posted: '1d ago', matches: ['Python', 'AWS'], gaps: [],
  missing: [], keywords: [], summary: 'Strong alignment.', snippet: '', agency: false, search_run_id: null,
  application_id: null, application_status: null, stage: null, rejection: null, wizard: WIZARD,
  description: 'Lead platform teams.', description_state: 'PARSED', gap_notes: [], notes: '', resume_id: null,
  fit_analysis: { confidence: 0.74, location_match_score: 35, seniority_match_score: 80, partial_matches: ['Dask'] },
  domain_match: 'MATCH', domain_reason: 'AI check (matches): The role needs Python and AWS. Skills: python, aws.',
  pipeline: ARCHIVED, rank: { position: 30, of: 40, better_than_pct: 25 },
  facts: { work_mode: 'hybrid', salary: null, visa_sponsorship: null,
    route: { who_applies: 'person', label: 'LinkedIn Easy Apply', reason: 'LinkedIn cannot be automated' } }, ...over });

const modal = j => {
  ui.D.jobModal = j; ui.S.jobOpen = j.id; ui.S.jobTab = 'notes';
  const box = document.createElement('div');
  box.innerHTML = ui.renderJobModal();
  return box;
};

beforeEach(() => {
  document.body.innerHTML = '<script id="boot" type="application/json">{"user":{"email":"a@b.c"}}</script><div id="nav"></div><div id="side-foot"></div><div id="side-meta"></div><div id="brand-sub"></div><div id="top"></div><div id="view"></div><div id="overlays"></div><div id="toast"></div>';
  vi.stubGlobal('scrollTo', vi.fn());
  const fetchMock = vi.fn(async () => ({ ok: true, status: 200, text: async () => '{}' }));
  vi.stubGlobal('fetch', fetchMock);
  if (!ui) {
    context = createContext({ document, window, location, history, navigator, URLSearchParams, FormData, File, Intl, setTimeout, clearTimeout, setInterval, clearInterval, console });
    for (const file of ['monitoring.js', 'orchestration.js', 'workers.js', 'settings.js', 'resume_data.js', 'job_data.js', 'knowledge.js', 'inbox.js', 'guide.js', 'job_insights.js']) {
      runInContext(readFileSync(`app/static/${file}`, 'utf8'), context, { filename: resolve(`app/static/${file}`) });
    }
    runInContext(appSource, context, { filename: resolve('app/static/app.js') });
    ui = runInContext(`({${names.join(',')}})`, context);
  }
  context.fetch = fetchMock;
  ui.S.busy = {};
});

describe('job modal for an archived job', () => {
  it('offers the way back as the one primary action, with tailoring as the override', () => {
    const box = modal(job());
    const head = box.querySelector('.modal-head');
    expect(head.querySelector('.btn.primary').dataset.act).toBe('pipeline-rank');
    expect(head.querySelectorAll('.btn.primary')).toHaveLength(1);
    expect(head.textContent).toContain('Tailor anyway');
    expect(head.textContent).not.toContain('Tailor resume');
    expect(head.querySelector('[data-job-held]').textContent).toBe('Archived');
    const banner = box.querySelector('[data-pipeline]');
    expect(banner.querySelector('button')).toBeNull();
    expect(banner.querySelector('[data-pipeline-reason]').textContent).toContain('below your minimum of 72');
  });

  it('marks the stepper on hold instead of calling the next step', () => {
    const box = modal(job());
    const step = box.querySelector('[data-step="Tailored"]');
    expect(step.classList.contains('held')).toBe(true);
    expect(step.textContent).toContain('on hold · archived');
    expect(box.querySelector('.wizard').textContent).not.toContain('next step');
  });

  it('keeps Tailor resume and "next step" for a job that is moving normally', () => {
    const box = modal(job({ pipeline: null }));
    expect(box.querySelector('.modal-head .btn.primary').textContent).toBe('Tailor resume');
    expect(box.querySelector('[data-step="Tailored"]').textContent).toContain('next step');
  });
});

describe('fit card', () => {
  it('holds the domain check, the rank as a position and risks that are not skill gaps', () => {
    const box = modal(job());
    const card = box.querySelector('[data-domain-check]').closest('section');
    expect(card.textContent).toContain('Fit breakdown');
    expect(box.querySelector('[data-domain-check] summary').textContent).toContain('In your target field');
    expect(box.querySelector('[data-fit-rank]').textContent).toBe('#30 of 40 ranked jobs');
    expect(box.textContent).not.toContain('top 75%');
    expect(box.querySelector('[data-fit-stat="partial"]').textContent).toContain('1');
    const risks = box.querySelector('[data-fit-risks]').textContent;
    expect(risks).toContain('Location & work authorization');
    expect(risks).not.toContain('Seniority');
    expect(box.textContent).toContain('The fit risks above are not skill gaps');
  });

  it('counts a gap listed twice once', () => {
    const box = modal(job({ gaps: ['Bazel'], missing: ['bazel'] }));
    expect(box.querySelector('[data-fit-stat="gaps"]').textContent).toContain('1');
  });
});

describe('header facts', () => {
  it('says what the posting states and says when it does not', () => {
    const facts = modal(job()).querySelector('[data-job-facts]').textContent;
    expect(facts).toContain('Hybrid');
    expect(facts).toContain('Salary not listed');
    expect(facts).toContain('You apply · LinkedIn Easy Apply');
    const visa = modal(job({ facts: { ...job().facts, visa_sponsorship: false } }));
    expect(visa.querySelector('[data-job-facts]').textContent).toContain('No visa sponsorship');
    expect(visa.querySelector('[data-fit-risks]').textContent).toContain('No visa sponsorship');
  });
});

describe('structured JD summary', () => {
  it('lists responsibilities, shows skills as chips and drops a role title equal to the job title', () => {
    const box = document.createElement('div');
    box.innerHTML = ui.jdSummary({ structured_description: { job_identity: { title: 'senior engineer / tech lead', seniority: 'Senior' },
      responsibilities: ['Design the platform', 'Work with quants'], required_skills: ['Python', 'Java'] } }, job());
    expect(box.querySelectorAll('[data-jd-field="Responsibilities"] li')).toHaveLength(2);
    expect(box.querySelectorAll('[data-jd-field="Required skills"] .pill')).toHaveLength(2);
    expect(box.querySelector('[data-jd-field="Role"]').textContent.trim()).toBe('RoleSenior');
  });
});

describe('deep link', () => {
  it('puts the open job in the hash and reads it back', () => {
    ui.S.jobOpen = 41; ui.S.screen = 'discovery'; ui.S.discMode = 'triage';
    ui.setHash();
    expect(location.hash).toBe('#discovery/triage?job=41');
    ui.S.jobOpen = null;
    ui.setHash();
    expect(location.hash).toBe('#discovery/triage');
    history.replaceState(null, '', '#discovery/table?job=77');
    ui.readHash();
    expect(ui.S.jobFromHash).toBe(77);
    expect(ui.S.discMode).toBe('table');
    ui.S.jobFromHash = null;
  });
});
