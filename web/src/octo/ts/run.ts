// /run/: watch octo use the app while it happens, and look back at it afterwards.
import {
  ASK_FOR_MORE, askCheck, count, fetchPicture, isReal, outcomeOf, usedUp, type Activity, type Check, type Result, type Token,
} from './check-api';
import { loadClerk, ROUTES, type Clerk } from './clerk';
import { duration, el, say } from './dom';
import { Player } from './run-player';
import { facts, findingBlock, goalRows, Journal, letGo, questionBlock, STAGE_TITLES, Timeline } from './run-records';

const POLL_MS = 2500;
const MISSES_ALLOWED = 20; // octo's backend may restart during a check
const ORDER = ['starting_app', 'using_app', 'confirming', 'fixing'];
// A repeat always starts and repeats; the rest only when something stopped working.
const AFTER_REPEAT = ['searching', 'confirming', 'fixing'];
const RUN_ID = /^[a-z0-9][a-z0-9-]{2,39}$/;
const NOW: Record<string, string> = {
  waiting_for_github: 'Waiting for GitHub to start a machine',
  starting_app: 'Building a private copy of your app',
  using_app: 'Using your app like a person would',
  repeating: 'Doing what people do again',
  searching: 'Finding the commit that broke it',
  confirming: 'Making sure what it found is real',
  fixing: 'Fixing what’s broken, then trying it again',
};

function open(templateId: string): HTMLElement {
  const view = document.getElementById('run-view')!;
  view.replaceChildren((document.getElementById(templateId) as HTMLTemplateElement).content.cloneNode(true));
  return view;
}

function empty(title: string, text: string, ...actions: HTMLElement[]): void {
  const view = open('run-empty');
  view.querySelector('[data-empty-title]')!.textContent = title;
  view.querySelector('[data-empty-text]')!.textContent = text;
  view.querySelector('[data-empty-actions]')!.append(...actions);
}

function linkTo(href: string, label: string, kind = 'primary'): HTMLAnchorElement {
  const link = el('a', `btn btn--${kind}`, label);
  link.href = href;
  return link;
}

class RunPage {
  private readonly activity: Activity[] = [];
  private readonly pictures = new Map<number, Promise<string | null>>();
  private readonly player: Player;
  private readonly journal: Journal;
  private readonly timeline: Timeline;
  private readonly view: HTMLElement;
  private last = 0;
  private check: Check;
  private ticking = 0;

  constructor(check: Check, private readonly token: Token, again: () => void) {
    this.check = check;
    this.view = open('run-page');
    const picture = (seq: number): Promise<string | null> => this.picture(seq);
    this.timeline = new Timeline(this.part('time'), (time) => this.player.goTo(time));
    this.player = new Player(this.part('player'), picture, (frame) => this.timeline.mark(Date.parse(frame.at)));
    this.journal = new Journal(this.part('journal-rows'));
    this.part('again').addEventListener('click', again);
    const filters = [...this.view.querySelectorAll<HTMLButtonElement>('[data-filter]')];
    for (const filter of filters) {
      filter.addEventListener('click', () => {
        this.part('journal').dataset.show = filter.dataset.filter;
        for (const other of filters) other.setAttribute('aria-pressed', String(other === filter));
      });
    }
    this.show(check);
    this.ticking = window.setInterval(() => this.tick(), 1000);
  }

  get runId(): string {
    return this.check.run_id;
  }

  get after(): number {
    return this.last;
  }

  close(): void {
    window.clearInterval(this.ticking);
    for (const picture of this.pictures.values()) void picture.then((url) => url && URL.revokeObjectURL(url));
  }

  private part(name: string): HTMLElement {
    return this.view.querySelector<HTMLElement>(`[data-${name}]`)!;
  }

  private picture(seq: number): Promise<string | null> {
    let picture = this.pictures.get(seq);
    if (!picture) {
      picture = fetchPicture(this.token, this.check.run_id, seq)
        .catch(() => null)
        .then((blob) => {
          if (blob) return URL.createObjectURL(blob);
          this.pictures.delete(seq); // asked again the next time it is needed
          return null;
        });
      this.pictures.set(seq, picture);
    }
    return picture;
  }

  show(check: Check): void {
    this.check = check;
    const fresh = (check.activity ?? []).filter((item) => item.seq > this.last);
    this.last = fresh.at(-1)?.seq ?? this.last;
    this.activity.push(...fresh);
    const { result } = check;
    const live = !result;

    say(this.part('repo'), check.repo);
    say(this.part('status'), result ? outcomeOf(result) : NOW[check.stage] ?? 'Working');
    document.title = live ? 'octo is using your app' : 'what octo did in your app';
    this.part('again').hidden = live;
    const github = this.part('github') as HTMLAnchorElement;
    if (check.github_url?.startsWith('https://github.com/')) {
      github.href = check.github_url;
      github.hidden = false;
    }

    this.part('player').dataset.log = String(result?.status === 'could_not_start');
    this.player.add(fresh);
    this.player.wait(this.waiting(result), result ? ''
      : this.repeat ? 'Next, octo does what people do in your app again' : 'Next, octo looks at every page and picks what to try');
    this.player.update(live);
    this.stages();
    this.records(fresh, result);
    this.tick();
  }

  private get repeat(): boolean {
    const { kind, result, stage } = this.check;
    return kind === 'repeat' || result?.kind === 'repeat' || stage === 'repeating' || stage === 'searching';
  }

  private waiting(result: Result | null): string {
    if (!result) {
      return this.check.stage === 'waiting_for_github'
        ? 'GitHub is getting a clean machine ready. This takes up to a minute.'
        : 'octo is building a private copy of your app. The first picture shows up as soon as it opens.';
    }
    if (result.status === 'could_not_start') return result.reason?.slice(0, 1500) ?? 'Your app didn’t start.';
    return 'There are no pictures of this check. Try it again to watch octo work.';
  }

  private stages(): void {
    const { stage, result } = this.check;
    const started = new Map<string, number>();
    for (const item of this.activity) if (item.kind === 'stage') started.set(item.text, Date.parse(item.at));
    const told = started.size > 0;
    let order = ORDER;
    if (this.repeat) {
      // In the order they happened: octo may make sure before it looks for the commit.
      const later = [...new Set([...started.keys(), stage])].filter((name) => AFTER_REPEAT.includes(name));
      order = ['starting_app', 'repeating', ...later];
    }
    // A check that ended early stops at the last step it reached.
    const reached = result ? Math.max(-1, ...order.map((name, at) => (started.has(name) ? at : -1))) : order.indexOf(stage);
    const complete = result?.status === 'completed';
    const about = this.about();
    const cells = order.map((name, at) => {
      const done = complete || at < reached;
      const state = done ? 'done' : at === reached ? (result ? 'stopped' : 'now') : 'later';
      const from = started.get(name);
      const next = started.get(order[at + 1] ?? 'done') ?? started.get('done');
      const time = from && next ? duration(next - from) : '';
      const note = state === 'stopped' ? 'stopped here' : state === 'later' ? '' : about[name];
      return this.stage(STAGE_TITLES[name], state, note, time);
    });
    if (!this.repeat) {
      const fixes = result?.findings.filter((item) => item.pr_url).length ?? 0;
      cells.push(this.stage('Hand it to you', complete ? 'done' : 'later',
        complete ? (fixes ? `${count(fixes, 'pull request')} to review` : 'nothing to review') : '', ''));
    }
    const list = this.part('stages');
    list.hidden = Boolean(result) && !told;
    list.style.setProperty('--stages', String(cells.length));
    list.replaceChildren(...cells);
  }

  private stage(title: string, state: string, note: string, time: string): HTMLLIElement {
    const cell = el('li', 'stage', el('span', 'stage__dot'), el('span', 'stage__title', title),
      el('span', 'stage__note', note), el('span', 'stage__time', time));
    cell.dataset.state = state;
    if (state === 'now') cell.setAttribute('aria-current', 'step');
    return cell;
  }

  private about(): Record<string, string> {
    const of = (kind: string): Activity[] => this.activity.filter((item) => item.kind === kind);
    const decided = of('decided');
    const bugs = decided.filter((item) => item.outcome === 'bug').length;
    const fixed = of('fixed').length;
    return {
      starting_app: of('app')[0]?.text ?? '',
      using_app: `${count(of('step').length, 'step')} for ${count(of('goal').length, 'goal')}`,
      repeating: count(of('step').length, 'step'),
      searching: '',
      confirming: decided.length ? `${count(bugs, 'real problem')} of ${decided.length}` : 'nothing to check',
      fixing: of('fixing').length ? `${fixed} of ${of('fixing').length} fixed` : 'nothing to fix',
    };
  }

  private records(fresh: Activity[], result: Result | null): void {
    const picture = (seq: number): Promise<string | null> => this.picture(seq);
    const real = result?.findings.filter(isReal) ?? [];
    this.part('findings-section').hidden = !real.length;
    if (real.length) {
      say(this.part('findings-title'), real.length === 1 ? 'What broke' : `What broke, ${real.length} things`);
      this.part('findings').replaceChildren(...real.map((item) => findingBlock(item, this.activity, picture)));
    }
    const questions = result?.findings.filter((item) => item.status === 'unfinished') ?? [];
    this.part('questions-section').hidden = !questions.length;
    this.part('questions').replaceChildren(...questions.map(questionBlock));
    const goals = goalRows(this.activity, result, (goal) => this.player.playGoal(goal));
    const dropped = letGo(result);
    this.part('goals-section').hidden = !goals.length;
    if (fresh.length || result) {
      this.part('goals').replaceChildren(...goals);
      this.part('let-go').replaceChildren(...(dropped ? [dropped] : []));
    }
    this.part('journal-section').hidden = !this.activity.some((item) => item.kind === 'model' || item.kind === 'tool');
    this.journal.add(fresh);
    this.part('time-section').hidden = !this.activity.some((item) => item.took_ms);
    this.timeline.add(fresh);
    this.part('journal-live').hidden = Boolean(result);
    this.part('facts').replaceChildren(
      ...facts(this.activity, result, this.check.run_id).flatMap(([name, value]) => [el('dt', '', name), el('dd', '', value)]),
    );
  }

  private tick(): void {
    const first = this.activity[0];
    const end = this.check.result ? Date.parse(this.activity.at(-1)?.at ?? '') : Date.now();
    this.part('clock').parentElement!.hidden = !first;
    if (!first) return;
    say(this.part('clock-label'), this.check.result ? 'took' : 'running for');
    say(this.part('clock'), duration(Math.max(1000, end - Date.parse(first.at))));
  }
}

/** The check named in the address, if it names one octo could have made. */
function askedRun(): string | null {
  const run = new URLSearchParams(window.location.search).get('run');
  return run && RUN_ID.test(run) ? run : null;
}

async function watch(token: Token): Promise<void> {
  let runId = askedRun();
  let page: RunPage | null = null;
  let misses = 0;

  async function again(): Promise<void> {
    const answer = await askCheck(token, 'POST');
    if (answer.kind === 'check') {
      if (runId) window.history.replaceState(null, '', ROUTES.run); // the new check, not the one named before
      runId = null;
      await look();
    }
    else if (answer.kind === 'used_up') {
      page?.close();
      page = null;
      empty('That’s all for this month', usedUp(answer.allowance),
        linkTo(ASK_FOR_MORE, 'ask for more checks'), linkTo(ROUTES.run, 'back to the last run', 'secondary'));
    }
    else if (answer.kind === 'problem') {
      page?.close();
      page = null;
      empty('Not right now', answer.message, linkTo(ROUTES.run, 'back to the last run', 'secondary'));
    } else window.location.assign(ROUTES.afterAuth); // it needs a file or a repo: that page explains
  }

  async function look(): Promise<void> {
    const answer = await askCheck(token, 'GET', page?.after ?? 0, runId);
    if (answer.kind === 'problem') {
      misses += 1;
      if (page && answer.passing && misses <= MISSES_ALLOWED) window.setTimeout(() => void look(), POLL_MS);
      else empty('We lost sight of octo', answer.message, linkTo(ROUTES.run, 'look again'));
      return;
    }
    misses = 0;
    if (runId && (answer.kind === 'not_connected' || (answer.kind === 'check' && !answer.check))) {
      empty('octo doesn’t have that check', 'It may be an old one, or from another repo.', linkTo(ROUTES.run, 'see the latest check'));
      return;
    }
    if (answer.kind !== 'check' || !answer.check) {
      const connected = answer.kind === 'check';
      empty(
        connected ? 'octo hasn’t tried your app yet' : 'Connect your app first',
        connected ? 'Start a check, then watch every click it makes here.' : 'octo needs to know which repo your app lives in.',
        linkTo(ROUTES.afterAuth, connected ? 'try my app' : 'connect a repo'),
      );
      return;
    }
    if (page && page.runId !== answer.check.run_id) {
      page.close();
      page = null;
      await look(); // a new check: ask for all of it
      return;
    }
    if (page) page.show(answer.check);
    else page = new RunPage(answer.check, token, () => void again());
    if (!answer.check.result) window.setTimeout(() => void look(), POLL_MS);
  }

  await look();
}

export function startRun(token: Token): void {
  void watch(token);
}

async function start(): Promise<void> {
  const clerk: Clerk | null = await loadClerk();
  if (!clerk) {
    empty('Sign-in isn’t available right now', 'Try again in a minute.', linkTo(ROUTES.home, 'back to octo', 'secondary'));
  } else if (!clerk.isSignedIn || !clerk.session) {
    window.location.replace(clerk.buildSignInUrl({ redirectUrl: window.location.href }) || ROUTES.signIn);
  } else {
    const slot = document.getElementById('run-user');
    if (slot instanceof HTMLDivElement) clerk.mountUserButton(slot);
    startRun(async () => (await clerk.session?.getToken().catch(() => null)) ?? null);
  }
}

if (!document.documentElement.dataset.example) void start();
