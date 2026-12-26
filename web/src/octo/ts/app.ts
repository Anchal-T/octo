// /app/: what people do in the app, and on which commits it worked. Everything from the
// backend came from the app or a model: it goes on the page as text, never as markup.
import { askSetup, count, type Token } from './check-api';
import { loadClerk, ROUTES, type Clerk } from './clerk';
import { el } from './dom';

const MAP_URL = '/backend/v1/connections/me/map';
const POLL_MS = 60_000;
const IDLE_MS = 10 * 60_000;
const HEADLINE_GOAL = 90; // characters of a goal that fit a headline

export type AppMapCommit = { sha: string; title: string | null; at: string; github_url: string | null; run_id: string | null };
export type AppMapCell = {
  sha: string;
  outcome: string;
  step: string | null;
  reason: string | null;
  suspects: string[];
  pr_number: number | null;
  pr_url: string | null;
};
export type AppMapRow = { journey_id: string; name: string; goal: string; told: string[]; worked_at: string | null; cells: AppMapCell[] };
export type AppMap = { repo: string; commits: AppMapCommit[]; rows: AppMapRow[] };

type State = 'works' | 'broke' | 'changed' | 'removed' | 'unsure' | 'waiting' | 'untried';

// Each state has its own shape, so colour is never the only difference.
const STATES: Record<State, { name: string; shapes: [string, Record<string, string>][] }> = {
  works: { name: 'worked', shapes: [['path', { d: 'M4 10.5l4 4 8-9' }]] },
  broke: { name: 'broke', shapes: [['rect', { x: '1', y: '1', width: '18', height: '18', rx: '4', class: 'mark__fill' }], ['path', { d: 'M6.5 6.5l7 7m0-7l-7 7', class: 'mark__cut' }]] },
  changed: { name: 'works another way now', shapes: [['path', { d: 'M4 15V11a4 4 0 0 1 4-4h8m-4-4l4 4-4 4' }]] },
  removed: { name: 'taken away', shapes: [['circle', { cx: '10', cy: '10', r: '7.5' }], ['path', { d: 'M6 10h8' }]] },
  unsure: { name: 'not sure', shapes: [['path', { d: 'M7 7.5a3 3 0 1 1 4.3 2.7c-.9.45-1.3 1-1.3 1.9v.4' }], ['path', { d: 'M10 16v.1' }]] },
  waiting: { name: 'waiting for a fix', shapes: [['circle', { cx: '10', cy: '10', r: '7.5', 'stroke-dasharray': '3 2.9' }]] },
  untried: { name: 'not tried', shapes: [['path', { d: 'M9 10h2' }]] },
};

function stateOf(outcome: string | undefined): State {
  switch (outcome) {
    case 'works':
    case 'broke':
    case 'changed':
    case 'removed':
    case 'waiting':
      return outcome;
    case 'stale':
    case 'unsteady':
    case 'unexplained':
      return 'unsure';
    default:
      return 'untried';
  }
}

function mark(state: State): HTMLElement {
  const NS = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(NS, 'svg');
  svg.setAttribute('viewBox', '0 0 20 20');
  svg.setAttribute('aria-hidden', 'true');
  for (const [tag, attributes] of STATES[state].shapes) {
    const shape = document.createElementNS(NS, tag);
    for (const [name, value] of Object.entries(attributes)) shape.setAttribute(name, value);
    svg.append(shape);
  }
  const node = el('span', 'mark');
  node.dataset.state = state;
  node.append(svg);
  return node;
}

const short = (sha: string): string => sha.slice(0, 7);
const code = (sha: string): HTMLElement => el('span', 'mono', short(sha));
const isGithub = (url: string | null | undefined): url is string => Boolean(url?.startsWith('https://github.com/'));

function outside(href: string, label: string | HTMLElement, kind = ''): HTMLAnchorElement {
  const link = el('a', kind, label);
  link.href = href;
  link.target = '_blank';
  link.rel = 'noopener';
  return link;
}

function commitUrl(repo: string, sha: string): string | null {
  return /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo) && /^[0-9a-f]{40}$/.test(sha)
    ? `https://github.com/${repo}/commit/${sha}` : null;
}

function ago(at: string, style: 'long' | 'short' = 'long'): string {
  const seconds = Math.max(0, (Date.now() - Date.parse(at)) / 1000);
  const format = new Intl.RelativeTimeFormat('en', { numeric: 'auto', style });
  if (seconds < 60) return 'just now';
  if (seconds < 3600) return format.format(-Math.floor(seconds / 60), 'minute');
  if (seconds < 86_400) return format.format(-Math.floor(seconds / 3600), 'hour');
  return format.format(-Math.floor(seconds / 86_400), 'day');
}

function named(goal: string): string {
  const text = goal.trim().replace(/[.!?]+$/, '');
  if (text.length <= HEADLINE_GOAL) return text;
  const cut = text.slice(0, HEADLINE_GOAL);
  return `${cut.slice(0, cut.lastIndexOf(' ') > 0 ? cut.lastIndexOf(' ') : HEADLINE_GOAL).replace(/[,;:]$/, '')}…`;
}

/** How the app stands, from the newest commit octo tried: one sentence, and what else there is to know. */
function standing(map: AppMap): { headline: (string | Node)[]; detail: (string | Node)[] } {
  const newest = map.commits.find((commit) => map.rows.some((row) => row.cells.some((cell) => cell.sha === commit.sha)));
  if (!newest) {
    const things = map.rows.length === 1 ? 'one thing' : `${map.rows.length} things`;
    return { headline: [`octo knows ${things} people do.`], detail: [`It hasn’t tried ${map.rows.length === 1 ? 'it' : 'them'} after a push yet. `] };
  }
  const now = map.rows.map((row) => ({ row, state: stateOf(row.cells.find((cell) => cell.sha === newest.sha)?.outcome) }));
  const of = (...states: State[]): typeof now => now.filter((item) => states.includes(item.state));
  const rest = ([[of('removed'), 'was taken away', 'were taken away'], [of('unsure'), 'is unclear', 'are unclear'],
    [of('waiting'), 'waits for a fix', 'wait for a fix'], [of('untried'), 'wasn’t tried', 'weren’t tried']] as const)
    .filter(([items]) => items.length)
    .map(([items, one, many]) => `${items.length} ${items.length === 1 ? one : many}`)
    .join(', ');
  const detail = [rest ? `${rest}. ` : '', 'Last tried at ', code(newest.sha), `, ${ago(newest.at)}. `];
  const broke = of('broke');
  if (broke.length === 1) {
    const { row } = broke[0];
    return { headline: [`${named(row.name)} broke.`, ...(row.worked_at ? [' It worked until ', code(row.worked_at), '.'] : [])], detail };
  }
  if (broke.length) return { headline: [`${broke.length} of ${now.length} things people do broke.`], detail };
  const works = of('works', 'changed').length;
  if (works === now.length) {
    return { headline: [works === 1 ? 'The one thing people do still works.' : `All ${works} things people do still work.`], detail };
  }
  return { headline: [`${works} of ${count(now.length, 'thing')} people do still ${works === 1 ? 'works' : 'work'}.`], detail };
}

type Picked = { journey: string; sha: string | null };

class MapPage {
  private picked: Picked | null = null;
  private drawn = '';

  constructor(private readonly view: HTMLElement, private map: AppMap) {
    this.part('panel').addEventListener('keydown', (event) => {
      if (event.key === 'Escape') this.close();
    });
    // The newest break is what someone came to read.
    const newest = map.commits[0]?.sha;
    const broken = map.rows.find((row) => row.cells.some((cell) => cell.sha === newest && cell.outcome === 'broke'));
    if (broken) this.picked = { journey: broken.journey_id, sha: newest! };
    this.show(map);
  }

  private part(name: string): HTMLElement {
    return this.view.querySelector<HTMLElement>(`[data-${name}]`)!;
  }

  show(map: AppMap): void {
    this.map = map;
    const head = this.part('headline');
    const { headline: words, detail } = standing(map);
    const text = words.map((word) => (typeof word === 'string' ? word : word.textContent)).join('');
    if (head.textContent !== text) head.replaceChildren(...words);
    head.dataset.long = String(text.length > 90);

    const url = `https://github.com/${map.repo}`;
    this.part('repo').replaceChildren(...detail, 'In ', /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(map.repo) ? outside(url, map.repo) : map.repo);

    const drawn = JSON.stringify(map);
    if (drawn === this.drawn) return; // keep focus and scroll where they are
    this.drawn = drawn;
    // Only the marks that are in the grid need explaining.
    const shown = new Set(map.rows.flatMap((row) => map.commits.map(({ sha }) => stateOf(row.cells.find((cell) => cell.sha === sha)?.outcome))));
    this.part('key').replaceChildren(
      ...(Object.keys(STATES) as State[]).filter((state) => shown.has(state)).map((state) => el('li', '', mark(state), STATES[state].name)),
    );
    const focused = (document.activeElement as HTMLElement | null)?.dataset.pick;
    this.table();
    this.panel();
    if (focused) this.view.querySelector<HTMLElement>(`[data-pick="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
    const scroll = this.part('scroll');
    // Only a box that scrolls needs to be reached with the keyboard.
    if (scroll.scrollWidth > scroll.clientWidth) {
      scroll.tabIndex = 0;
      scroll.setAttribute('role', 'region');
      scroll.setAttribute('aria-label', 'the grid, scrolls to older commits');
    }
  }

  private table(): void {
    const { commits, rows } = this.map;
    const corner = el('th', 'map__corner', 'What people do');
    corner.scope = 'col';
    const columns = commits.map((commit) => {
      const cell = el('th', 'map__commit', code(commit.sha), el('span', 'map__when', ago(commit.at, 'short')),
        commit.title ? el('span', 'visually-hidden', commit.title) : null);
      cell.scope = 'col';
      if (commit.title) cell.title = commit.title;
      return cell;
    });
    this.part('head').replaceChildren(el('tr', '', corner, ...columns));
    this.part('rows').replaceChildren(...rows.map((row) => {
      const goal = this.button('map__goal', { journey: row.journey_id, sha: null });
      goal.append(row.name);
      const name = el('th', '', goal, row.worked_at ? null : el('span', 'map__waiting', 'not working yet'));
      name.scope = 'row';
      return el('tr', '', name, ...commits.map((commit) => {
        const cell = row.cells.find((item) => item.sha === commit.sha);
        const state = stateOf(cell?.outcome);
        const words = el('span', 'visually-hidden', STATES[state].name);
        if (state === 'works' || state === 'untried') return el('td', '', el('span', 'map__cell', mark(state), words));
        const button = this.button('map__cell', { journey: row.journey_id, sha: commit.sha });
        button.append(mark(state), words);
        button.setAttribute('aria-label', `${STATES[state].name}: ${row.name}, at ${short(commit.sha)}. Show details`);
        return el('td', '', button);
      }));
    }));
    this.press();
  }

  private button(kind: string, what: Picked): HTMLButtonElement {
    const button = el('button', kind);
    button.type = 'button';
    button.dataset.pick = `${what.journey} ${what.sha ?? ''}`;
    button.addEventListener('click', () => {
      this.picked = what;
      this.press();
      this.panel();
      const panel = this.part('panel');
      panel.focus({ preventScroll: true });
      panel.scrollIntoView({ block: 'nearest' });
    });
    return button;
  }

  private press(): void {
    const key = this.picked ? `${this.picked.journey} ${this.picked.sha ?? ''}` : '';
    for (const button of this.view.querySelectorAll<HTMLElement>('[data-pick]')) {
      button.setAttribute('aria-pressed', String(button.dataset.pick === key));
    }
  }

  private close(): void {
    const from = this.view.querySelector<HTMLElement>('[data-pick][aria-pressed="true"]');
    this.picked = null;
    this.press();
    this.panel();
    from?.focus();
  }

  private panel(): void {
    const panel = this.part('panel');
    const row = this.map.rows.find((item) => item.journey_id === this.picked?.journey);
    if (!row) {
      const title = el('h2', 'panel__hint', 'Choose a thing people do to see its steps, or a mark to see what happened.');
      title.id = 'panel-title';
      panel.replaceChildren(title);
      return;
    }
    const title = el('h2', 'panel__title', row.name);
    title.id = 'panel-title';
    title.dataset.long = String(row.name.length > 40);
    const close = el('button', 'panel__close', 'close');
    close.type = 'button';
    close.addEventListener('click', () => this.close());
    const cell = row.cells.find((item) => item.sha === this.picked!.sha);
    const body = cell ? this.happened(row, cell) : this.steps(row);
    panel.replaceChildren(close, title, ...body.filter((node): node is HTMLElement => node !== null));
  }

  private steps(row: AppMapRow): (HTMLElement | null)[] {
    return [
      row.worked_at ? null : el('p', 'panel__note', 'octo will watch this once its fix is merged.'),
      el('h3', 'panel__sub', 'How it’s done'),
      el('ol', 'panel__steps', ...row.told.map((step) => el('li', '', step))),
    ];
  }

  private happened(row: AppMapRow, cell: AppMapCell): (HTMLElement | null)[] {
    const state = stateOf(cell.outcome);
    const commit = this.map.commits.find((item) => item.sha === cell.sha);
    const said: Record<string, string> = {
      broke: 'Broke', changed: 'Works another way now', removed: 'Taken away', unsure: 'octo isn’t sure', waiting: 'Still waiting for a fix',
    };
    const nodes: (HTMLElement | null)[] = [
      el('p', 'panel__state', mark(state), el('span', '', `${said[state] ?? STATES[state].name} at `, code(cell.sha))),
      cell.step ? el('h3', 'panel__sub', state === 'changed' ? 'Where it differs' : 'Where it stopped') : null,
      cell.step ? el('p', 'panel__text', cell.step) : null,
      cell.reason ? el('h3', 'panel__sub', 'Why') : null,
      cell.reason ? el('p', 'panel__text', cell.reason) : null,
    ];
    if (state === 'broke' || state === 'removed') nodes.push(...this.suspects(cell.suspects, state === 'broke' ? 'broke it' : 'took it away'));
    const watch = commit?.run_id ? el('a', 'btn btn--secondary btn--sm', 'see it happen') : null;
    if (watch) watch.href = `${ROUTES.run}?run=${encodeURIComponent(commit!.run_id!)}`;
    const links = [
      isGithub(cell.pr_url) ? outside(cell.pr_url, cell.pr_number ? `see pull request #${cell.pr_number}` : 'see the pull request', 'btn btn--primary btn--sm') : null,
      watch,
      isGithub(commit?.github_url) ? outside(commit.github_url, 'the run on github', 'panel__link') : null,
    ];
    if (links.some(Boolean)) nodes.push(el('div', 'panel__links', ...links));
    nodes.push(el('details', 'panel__how', el('summary', '', 'how it’s done'),
      el('ol', 'panel__steps', ...row.told.map((step) => el('li', '', step)))));
    return nodes;
  }

  private suspects(shas: string[], did: string): HTMLElement[] {
    if (!shas.length) return [el('p', 'panel__text panel__cause', `octo couldn’t narrow down which commit ${did}.`)];
    const item = (sha: string): HTMLElement => {
      const url = commitUrl(this.map.repo, sha);
      const title = this.map.commits.find((commit) => commit.sha === sha)?.title;
      return el('li', '', url ? outside(url, code(sha)) : code(sha), title ? ` ${title}` : '');
    };
    return [
      el('h3', 'panel__sub panel__cause', shas.length === 1 ? `This commit ${did}` : `One of these ${shas.length} commits ${did}`),
      el('ul', 'panel__commits', ...shas.map(item)),
    ];
  }
}

function open(templateId: string): HTMLElement {
  const view = document.getElementById('app-view')!;
  view.replaceChildren((document.getElementById(templateId) as HTMLTemplateElement).content.cloneNode(true));
  return view;
}

function empty(title: string, text: string, ...actions: HTMLElement[]): HTMLElement {
  const view = open('app-empty');
  view.querySelector('[data-empty-title]')!.textContent = title;
  view.querySelector('[data-empty-text]')!.textContent = text;
  view.querySelector('[data-empty-actions]')!.append(...actions);
  return view;
}

function linkTo(href: string, label: string, kind = 'primary'): HTMLAnchorElement {
  const link = el('a', `btn btn--${kind}`, label);
  link.href = href;
  return link;
}

type Answer = { kind: 'map'; map: AppMap } | { kind: 'not_connected' } | { kind: 'problem'; message: string };

async function askMap(token: Token): Promise<Answer> {
  const problem = (message: string): Answer => ({ kind: 'problem', message });
  try {
    const value = await token();
    if (!value) return problem('Your sign-in ended. Reload this page to sign in again.');
    const res = await fetch(MAP_URL, { headers: { Authorization: `Bearer ${value}` }, cache: 'no-store' });
    if (res.ok) return { kind: 'map', map: (await res.json()) as AppMap };
    if (res.status === 404) return { kind: 'not_connected' };
    if (res.status === 403) return problem('octo can’t open this repo any more. Give it access again on GitHub, or connect a different repo.');
    return problem('octo can’t show your app right now. Try again in a minute.');
  } catch {
    return problem('We couldn’t reach octo. Try again in a minute.');
  }
}

export async function startApp(token: Token): Promise<void> {
  let page: MapPage | null = null;
  let shown = ''; // what is on screen, so a poll that changes nothing redraws nothing
  let oldFile = false;
  let used = Date.now();
  let timer = 0;
  let asking = false;

  function notice(): void {
    const box = document.querySelector<HTMLElement>('#app-view [data-notice]');
    if (!box) return;
    box.hidden = !oldFile;
    if (!oldFile || box.childElementCount) return;
    const link = el('a', '', 'Update the file');
    link.href = ROUTES.afterAuth;
    box.append(el('p', '', el('strong', '', 'octo can’t see your pushes yet.'), ' ', link, ' so it tries your app after each one.'));
  }

  function draw(answer: Answer): void {
    if (answer.kind === 'map' && answer.map.rows.length) {
      shown = 'map';
      if (page) page.show(answer.map);
      else page = new MapPage(open('app-page'), answer.map);
    } else if (answer.kind === 'problem') {
      if (page) return; // what is on screen is still true; the next poll tries again
      const retry = el('button', 'btn btn--primary', 'try again');
      retry.type = 'button';
      retry.addEventListener('click', () => {
        shown = '';
        void load();
      });
      shown = 'problem';
      empty('We can’t show your app right now', answer.message, retry);
    } else {
      page = null;
      const next = answer.kind === 'map' ? 'nothing' : 'unconnected';
      if (shown === next) return;
      shown = next;
      if (answer.kind === 'map') {
        empty('octo hasn’t learned your app yet', 'Start a check. What works then shows up here, and octo tries it again after every push.',
          linkTo(ROUTES.afterAuth, 'start a check'));
      } else {
        empty('Connect your app first', 'octo needs to know which repo your app lives in.', linkTo(ROUTES.afterAuth, 'connect a repo'));
      }
    }
  }

  async function load(): Promise<void> {
    window.clearTimeout(timer);
    if (asking) return;
    asking = true;
    const [answer, setup] = await Promise.all([askMap(token), askSetup(token)]);
    asking = false;
    oldFile = answer.kind === 'map' && Boolean(setup) && setup!.state !== 'ready';
    draw(answer);
    notice();
    if (answer.kind === 'map') schedule();
  }

  function schedule(): void {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      if (document.visibilityState !== 'visible' || Date.now() - used > IDLE_MS) timer = 0;
      else void load();
    }, POLL_MS);
  }

  // Someone is back after polling stopped: start again, but never sooner than a full wait.
  const touched = (): void => {
    used = Date.now();
    if (!timer && !asking && (shown === 'map' || shown === 'nothing')) schedule();
  };
  for (const name of ['pointerdown', 'pointermove', 'keydown', 'scroll']) window.addEventListener(name, touched, { passive: true });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') touched();
  });
  await load();
}

async function start(): Promise<void> {
  const clerk: Clerk | null = await loadClerk();
  if (!clerk) {
    empty('Sign-in isn’t available right now', 'Try again in a minute.', linkTo(ROUTES.home, 'back to octo', 'secondary'));
  } else if (!clerk.isSignedIn || !clerk.session) {
    window.location.replace(clerk.buildSignInUrl({ redirectUrl: window.location.href }) || ROUTES.signIn);
  } else {
    const slot = document.getElementById('app-user');
    if (slot instanceof HTMLDivElement) clerk.mountUserButton(slot);
    void startApp(async () => (await clerk.session?.getToken().catch(() => null)) ?? null);
  }
}

if (!document.documentElement.dataset.example) void start();
