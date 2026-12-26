#!/usr/bin/env node
// Screenshots of the signed-in states of /app/, and of the newer parts of /connect/ and /run/,
// with EXAMPLE DATA. Every repo, commit, goal and result here is made up. Nothing in this file is
// part of the site: it runs against the dev server and answers `/backend/...` itself.
//
//   npm run dev
//   node scripts/shoot-app.mjs http://localhost:5173 /some/folder
import { mkdirSync } from 'node:fs';
import puppeteer from 'puppeteer-core';

const [base = 'http://localhost:5173', out = 'shots'] = process.argv.slice(2);
mkdirSync(out, { recursive: true });

const sha = (n) => (n * 2654435761 >>> 0).toString(16).padStart(8, '0').repeat(5);
const hoursAgo = (h) => new Date(Date.now() - h * 3600_000).toISOString();
const REPO = 'example-person/example-recipes';
const commits = (n) => Array.from({ length: n }, (_, i) => ({
  sha: sha(i + 1), title: `Example commit ${n - i}: tidy the recipe list`, at: hoursAgo(2 + i * 7),
  github_url: `https://github.com/${REPO}/actions/runs/${1000 + i}`,
  run_id: i ? null : 'p1-1000-1',
}));
const GOALS = ['Add a recipe', 'Find a recipe by name', 'Delete a recipe', 'Save a recipe as a favourite', 'Change the number of servings',
  'Share a recipe with a friend', 'Print the shopping list', 'Sort recipes by cooking time', 'Add a note to a recipe',
  'Switch between grams and cups', 'Plan meals for the week', 'Undo the last change'];
const LONG = 'Add a recipe with twelve ingredients, three steps and photos';
const cell = (c, outcome, more = {}) => ({ sha: c.sha, outcome, step: null, reason: null, suspects: [], pr_number: null, pr_url: null, ...more });
const row = (i, name, cells, worked) => ({
  journey_id: i.toString(16).padStart(16, '0'), name, goal: `${name}, then reload and check it is still there`, worked_at: worked,
  told: ['Open the home page', 'Press “New recipe”', 'Type “Soup” as the name', 'Press “Save”', 'See “Soup” in the list'], cells,
});

function map({ n = 6, goals = 5, kind = 'broke', long = false }) {
  const cs = commits(n);
  const broke = (c) => cell(c, 'broke', {
    step: 'Press “Save”', reason: 'Nothing happens when “Save” is pressed, three times in three. It worked on the commit before.',
    suspects: kind === 'several' ? [cs[0].sha, sha(91), sha(92)] : kind === 'none' ? [] : [cs[0].sha],
    pr_number: 14, pr_url: `https://github.com/${REPO}/pull/14`,
  });
  const rows = GOALS.slice(0, goals).map((goal, i) => {
    const cells = cs.map((c, at) => {
      if (kind === 'calm') return cell(c, 'works');
      if (i === 0 && at === 0 && kind !== 'mixed') return broke(c);
      if (i === 1 && at === 1) return cell(c, 'changed', { step: 'The search box moved into the header' });
      if (i === 2 && at < 2) return cell(c, 'removed', { suspects: [cs[1].sha], reason: 'The commit says deleting was removed.' });
      if (i === 3 && at === 0) return cell(c, 'unsteady', { reason: 'It did not end the same way every time.' });
      if (i === 4 && at === 2) return cell(c, 'not_tried');
      if (i === 5) return cell(c, 'waiting');
      return at > 3 && i % 2 ? null : cell(c, 'works');
    }).filter(Boolean);
    return row(i + 1, long && i === 0 ? LONG : goal, cells, i === 5 ? null : cs[1]?.sha ?? sha(99));
  });
  return { repo: REPO, commits: cs, rows };
}

const setup = (state) => ({
  state, path: '.github/workflows/octo.yml', url: `https://github.com/${REPO}/edit/main/.github/workflows/octo.yml`,
  content: '# Example data, not the real file.\nname: octo\non:\n  repository_dispatch:\n  push:\n    branches: [main]\n  pull_request:\njobs:\n  check:\n    uses: example-person/example/.github/workflows/app-check.yml@main\n',
});

const APP = {
  broke: { map: map({}) },
  several: { map: map({ kind: 'several' }) },
  unnarrowed: { map: map({ kind: 'none' }) },
  calm: { map: map({ kind: 'calm' }) },
  mixed: { map: map({ kind: 'mixed', goals: 6 }) },
  many: { map: map({ n: 30, goals: 12, long: true }) },
  'one-row': { map: map({ n: 1, goals: 1 }) },
  'old-file': { map: map({ kind: 'calm' }), setup: setup('update') },
  'no-push': { map: { repo: REPO, commits: [], rows: map({ kind: 'calm' }).rows.map((r) => ({ ...r, cells: [] })) } },
  nothing: { map: { repo: REPO, commits: [], rows: [] } },
  unconnected: { status: 404 },
  error: { status: 500 },
  loading: { hang: true },
};

const run = 'example-run-1';
const act = (seq, kind, text) => ({ seq, at: hoursAgo(1 - seq / 3600), kind, text, detail: null, goal: null, finding_id: null, outcome: null, has_picture: false, page: null, point: null, name: null, role: null, model: null, took_ms: null, tokens: null });
const repeatCheck = {
  run_id: run, repo: REPO, stage: 'searching', kind: 'repeat', result: null, github_url: `https://github.com/${REPO}/actions/runs/1`,
  activity: [act(1, 'stage', 'starting_app'), act(2, 'app', 'an example web app'), act(3, 'stage', 'repeating'), act(4, 'step', 'opened /'), act(5, 'stage', 'searching')],
};

const browser = await puppeteer.launch({ executablePath: process.env.CHROME_PATH || '/usr/bin/google-chrome-stable', headless: true });
const problems = [];

async function shoot(name, path, width, answer, start, after) {
  const page = await browser.newPage();
  await page.setViewport({ width, height: width < 500 ? 812 : 900, isMobile: width < 500, hasTouch: width < 500 });
  page.on('pageerror', (e) => problems.push(`${name} ${width}: ${e.message}`));
  await page.setRequestInterception(true);
  page.on('request', async (req) => {
    const url = new URL(req.url());
    if (req.isNavigationRequest()) {
      // Marks the page as an example before its script runs, so it doesn't ask Clerk.
      const html = await (await fetch(req.url())).text();
      return req.respond({ status: 200, contentType: 'text/html', body: html.replace('<html lang="en">', '<html lang="en" data-example="true">') });
    }
    if (!url.pathname.startsWith('/backend/')) return req.continue();
    const [status, body] = answer(url);
    if (status === 'hang') return undefined;
    return req.respond({ status, contentType: 'application/json', body: JSON.stringify(body) });
  });
  await page.goto(new URL(path, base).href, { waitUntil: 'domcontentloaded' });
  await page.evaluate(start);
  await new Promise((r) => setTimeout(r, 900));
  if (after) await after(page);
  const wide = await page.evaluate(() => [document.documentElement.scrollWidth, document.documentElement.clientWidth]);
  if (wide[0] > wide[1]) problems.push(`${name} ${width}: page scrolls sideways (${wide})`);
  await page.screenshot({ path: `${out}/${name}-${width}.png`, fullPage: true });
  await page.close();
}

const startApp = async () => {
  const app = await import('/src/octo/ts/app.ts');
  void app.startApp(async () => 'example');
};
const appAnswer = (state) => (url) => {
  if (state.hang) return ['hang'];
  if (url.pathname.endsWith('/setup')) return [200, state.setup ?? setup('ready')];
  return state.map ? [200, state.map] : [state.status, {}];
};

for (const width of [1440, 1024, 768, 375]) {
  const states = width === 1440 || width === 375 ? Object.keys(APP) : ['broke', 'many'];
  for (const name of states) await shoot(`app-${name}`, '/app/', width, appAnswer(APP[name]), startApp);
  if (width === 1440 || width === 375) {
    await shoot('app-steps', '/app/', width, appAnswer(APP.mixed), startApp, (page) => page.click('tbody tr:nth-child(6) .map__goal'));
    await shoot('connect-update', '/connect/', width, (url) => {
      if (url.pathname.endsWith('/setup')) return [200, setup('update')];
      return [200, { run_id: run, repo: REPO, stage: 'done', result: { status: 'completed', reason: null, pages_seen: 3, goals_tried: ['Add a recipe'], flows_working: 1, findings: [], retry_at: null } }];
    }, async () => {
      const { showCheck } = await import('/src/octo/ts/check.ts');
      const view = document.getElementById('connect-view');
      view.replaceChildren(document.getElementById('connect-signed-in').content.cloneNode(true));
      showCheck(view, async () => 'example');
    });
    await shoot('run-repeat', '/run/', width, () => [200, repeatCheck], async () => {
      const { startRun } = await import('/src/octo/ts/run.ts');
      startRun(async () => 'example');
    });
  }
}
await browser.close();
console.log(problems.length ? problems.join('\n') : 'no page errors and no sideways scrolling');
