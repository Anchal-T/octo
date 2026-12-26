// The parts of /run/ under the player: findings, goals, the journal and its totals.
import { count, isReal, type Activity, type Finding, type Result } from './check-api';
import { duration, el } from './dom';
import { sentence } from './run-player';

type LoadPicture = (seq: number) => Promise<string | null>;
const ROLES: Record<string, string> = { reproducer: 'tries the app', fixer: 'writes the fix', tester: 'second look' };

/** Before and after on top of each other, with a slider between them. */
function compare(before: Activity | undefined, after: Activity | undefined, load: LoadPicture): HTMLElement | null {
  if (!before) return null;
  const image = (item: Activity, alt: string): HTMLImageElement => {
    const node = el('img');
    node.alt = alt;
    void load(item.seq).then((url) => {
      if (url) node.src = url;
    });
    return node;
  };
  const box = el('div', 'compare', image(before, 'Your app with the problem'));
  if (!after) return el('figure', 'compare__figure', box, el('figcaption', '', 'your app with the problem'));
  const top = image(after, 'Your app after the fix');
  top.className = 'compare__after';
  const range = el('input', 'compare__range');
  range.type = 'range';
  range.min = '0';
  range.max = '100';
  range.value = '50';
  range.setAttribute('aria-label', 'Slide between before and after');
  range.addEventListener('input', () => box.style.setProperty('--cut', `${range.value}%`));
  box.append(top, el('span', 'compare__line'), range);
  return el('figure', 'compare__figure', box, el('figcaption', '', el('span', '', 'before'), el('span', '', 'after the fix')));
}

function diff(patch: string): HTMLElement {
  const code = el('code');
  for (const line of patch.split('\n')) {
    if (/^(diff|index|---|\+\+\+) ?/.test(line)) {
      if (line.startsWith('+++ b/')) code.append(el('span', 'diff__file', line.slice(6)));
      continue;
    }
    const kind = line.startsWith('@@') ? 'diff__place' : line.startsWith('+') ? 'diff__added' : line.startsWith('-') ? 'diff__removed' : '';
    code.append(el('span', kind, line || ' '));
  }
  const box = el('pre', 'diff', code);
  box.tabIndex = 0;
  box.setAttribute('aria-label', 'the change');
  return box;
}

export function findingBlock(finding: Finding, activity: Activity[], load: LoadPicture): HTMLElement {
  const about = (kind: string): Activity | undefined => activity.find((item) => item.finding_id === finding.id && item.kind === kind);
  const fixed = about('fixed');
  const words = el('div', 'finding__words',
    el('h3', 'finding__title', finding.title),
    el('dl', 'finding__facts',
      el('dt', '', 'should happen'), el('dd', '', finding.expected),
      el('dt', '', 'did happen'), el('dd', '', finding.actual),
      ...(finding.status === 'fixed' && finding.reason ? [el('dt', '', 'the fix'), el('dd', '', finding.reason)] : [])),
  );
  words.append(el('details', 'finding__steps', el('summary', '', 'see it yourself'),
    el('ol', '', ...finding.steps.map((step) => el('li', '', sentence(step))))));
  if (finding.pr_url?.startsWith('https://github.com/')) {
    const link = el('a', 'btn btn--primary', finding.status === 'fixed' ? 'review the fix on github' : 'see the pull request');
    link.href = finding.pr_url;
    link.target = '_blank';
    link.rel = 'noopener';
    words.append(link, el('p', 'finding__note', 'Nothing changes in your app until you merge it'));
  } else {
    words.append(el('p', 'finding__note', finding.reason ? `Not fixed yet: ${finding.reason}` : 'Not fixed yet.'));
  }
  const block = el('article', 'finding', words, compare(about('repeated'), fixed, load));
  if (fixed?.detail) block.append(diff(fixed.detail));
  return block;
}

/** Something the app shows but that was never built. Only its owner can say what it should do. */
export function questionBlock(finding: Finding): HTMLElement {
  return el('li', 'question',
    el('h3', 'question__title', finding.title),
    el('p', 'question__ask', finding.question ?? ''),
    finding.reason ? el('p', 'question__why', finding.reason) : null,
    el('details', 'finding__steps', el('summary', '', 'see it yourself'),
      el('ol', '', ...finding.steps.map((step) => el('li', '', sentence(step))))));
}

/** Each goal with how it went. Pressing one plays it again. */
export function goalRows(activity: Activity[], result: Result | null, play: (goal: number) => void): HTMLElement[] {
  const verdicts = new Map(activity.filter((item) => item.kind === 'decided').map((item) => [item.finding_id, item.outcome]));
  const goals = activity.filter((item) => item.kind === 'goal' && item.goal);
  const waits = (item: Activity): boolean => verdicts.get(item.finding_id) === 'unfinished';
  if (!goals.length) return (result?.goals_tried ?? []).map((goal) => el('li', 'goal', el('span', 'goal__text', goal)));
  return goals.map((goal) => {
    const own = activity.filter((item) => item.goal === goal.goal);
    const end = own.find((item) => item.kind === 'goal_end')?.outcome;
    const problems = own.filter((item) => item.kind === 'problem');
    const real = problems.some((item) => !verdicts.has(item.finding_id) || verdicts.get(item.finding_id) === 'bug');
    const fixed = problems.length > 0 && problems.every((item) => activity.some((other) => other.kind === 'fixed' && other.finding_id === item.finding_id));
    let state = el('span', 'goal__state', 'trying it now');
    if (problems.some(waits) && !real) state = el('span', 'goal__state', 'not built yet');
    else if (end === 'works') state = el('span', 'pill pill--live', 'works');
    else if (end === 'problem') state = fixed ? el('span', 'pill pill--live', 'broke, now fixed') : real ? el('span', 'pill pill--err', 'broke') : el('span', 'goal__state', 'looked wrong, but isn’t');
    else if (end || result) state = el('span', 'goal__state', 'couldn’t finish');
    const steps = own.filter((item) => item.kind === 'step').length;
    const button = el('button', 'goal__play', el('span', 'goal__text', goal.text));
    button.type = 'button';
    button.setAttribute('aria-label', `Watch: ${goal.text}`);
    button.addEventListener('click', () => play(goal.goal!));
    return el('li', 'goal', button, el('span', 'goal__steps', count(steps, 'step')), state);
  });
}

export function letGo(result: Result | null): HTMLElement | null {
  const items = (result?.findings ?? []).filter((item) => !isReal(item) && item.status !== 'unfinished');
  if (!items.length) return null;
  return el('div', 'let-go', el('h3', '', 'Looked wrong, but isn’t'),
    el('ul', '', ...items.map((item) => {
      const why = item.status === 'not_repeatable' ? 'It didn’t happen every time octo tried it.' : item.reason ?? '';
      return el('li', '', el('strong', '', item.title), why ? ` ${why}` : '');
    })));
}

export class Journal {
  constructor(private readonly rows: HTMLElement) {}

  add(items: Activity[]): void {
    for (const item of items) {
      if (item.kind === 'stage' && item.text !== 'done') this.rows.append(el('li', 'journal__stage', STAGE_TITLES[item.text] ?? item.text));
      if (item.kind === 'model' || item.kind === 'tool') this.rows.append(this.row(item));
    }
  }

  private row(item: Activity): HTMLLIElement {
    const cells = [
      el('span', 'journal__seq', String(item.seq)),
      el('span', 'journal__who', item.kind === 'model' ? ROLES[item.role ?? ''] ?? 'model' : 'octo'),
      el('span', 'journal__what', sentence(item.text)),
      el('span', 'journal__name', item.name ?? ''),
      el('span', 'journal__took', duration(item.took_ms ?? 0)),
    ];
    const row = el('li', 'journal__item');
    row.dataset.kind = item.kind;
    row.dataset.outcome = item.outcome ?? '';
    if (!item.detail) {
      row.append(el('div', 'journal__row', ...cells));
    } else {
      const about = item.kind === 'model' ? [item.model, item.tokens ? count(item.tokens, 'token') : null].filter(Boolean).join(', ') : '';
      const output = el('pre', 'journal__detail', item.detail);
      output.tabIndex = 0;
      row.append(el('details', '', el('summary', 'journal__row', ...cells), about ? el('p', 'journal__about', about) : null, output));
    }
    return row;
  }
}

const TICK_STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800].map((seconds) => seconds * 1000);
const TICKS = 8;

/** The whole run on one line of time. Pressing it takes the player to that moment. */
export class Timeline {
  private readonly bars: { node: HTMLElement; from: number; took: number }[] = [];
  private readonly stages: { node: HTMLElement; from: number }[] = [];
  private start = 0;
  private end = 0;
  private shown = 0;

  constructor(private readonly root: HTMLElement, goTo: (time: number) => void) {
    this.part('lanes').addEventListener('click', (event) => {
      const box = this.part('lanes').getBoundingClientRect();
      goTo(this.start + ((event.clientX - box.left) / box.width) * (this.end - this.start));
    });
  }

  private part(name: string): HTMLElement {
    return this.root.querySelector<HTMLElement>(`[data-time-${name}]`)!;
  }

  add(items: Activity[]): void {
    if (!items.length) return;
    for (const item of items) {
      const at = Date.parse(item.at);
      const took = item.took_ms ?? 0;
      this.start = this.start ? Math.min(this.start, at - took) : at - took;
      this.end = Math.max(this.end, at);
      if (item.kind === 'stage' && item.text !== 'done') {
        const node = el('span', 'time__stage', STAGE_TITLES[item.text] ?? item.text);
        this.stages.push({ node, from: at });
        this.part('stages').append(node);
      }
      if (item.kind !== 'model' && item.kind !== 'tool') continue;
      const node = el('span', 'time__bar');
      node.dataset.kind = item.kind;
      node.dataset.outcome = item.outcome ?? '';
      node.title = `${sentence(item.text)}, ${duration(took)}`;
      this.bars.push({ node, from: at - took, took });
      this.part('lanes').append(node);
    }
    this.draw();
  }

  /** Mark the moment of the picture in the player. */
  mark(time: number): void {
    this.shown = time;
    this.part('head').style.setProperty('--at', String(this.at(time)));
  }

  private at(time: number): number {
    return Math.min(1, Math.max(0, (time - this.start) / Math.max(1, this.end - this.start)));
  }

  private draw(): void {
    const whole = Math.max(1, this.end - this.start);
    for (const { node, from, took } of this.bars) {
      node.style.setProperty('--at', String(this.at(from)));
      node.style.setProperty('--long', String(took / whole));
    }
    this.stages.forEach(({ node, from }, index) => {
      const next = this.stages[index + 1]?.from ?? this.end;
      node.style.setProperty('--at', String(this.at(from)));
      node.style.setProperty('--long', String(this.at(next) - this.at(from)));
    });
    const step = TICK_STEPS.find((size) => whole / size <= TICKS) ?? 3_600_000;
    const ticks: HTMLElement[] = [];
    for (let time = 0; time <= whole * 0.96; time += step) {
      const tick = el('span', 'time__tick', time ? duration(time).replace('.0', '').replace(' m 00 s', ' min') : '0');
      tick.style.setProperty('--at', String(time / whole));
      ticks.push(tick);
    }
    this.part('ticks').replaceChildren(...ticks);
    if (this.shown) this.mark(this.shown);
  }
}

export const STAGE_TITLES: Record<string, string> = {
  starting_app: 'Start your app',
  using_app: 'Use it',
  repeating: 'Doing what people do again',
  searching: 'Finding the commit that broke it',
  confirming: 'Make sure',
  fixing: 'Fix it',
};

export function facts(activity: Activity[], result: Result | null, runId: string): [string, string][] {
  const models = activity.filter((item) => item.kind === 'model');
  const tools = activity.filter((item) => item.kind === 'tool');
  const took = (items: Activity[]): number => items.reduce((sum, item) => sum + (item.took_ms ?? 0), 0);
  const app = activity.find((item) => item.kind === 'app');
  const names = [...new Set(models.map((item) => item.model).filter((name): name is string => Boolean(name)))];
  const some = (number: number): string | null => (number ? number.toLocaleString('en') : null);
  const rows: [string, string | null][] = [
    ['your app', app?.text ?? null],
    ['pages seen', some(result?.pages_seen ?? 0)],
    ['steps taken', some(activity.filter((item) => item.kind === 'step').length)],
    ['pictures', some(activity.filter((item) => item.has_picture).length)],
    ['model calls', some(models.length)],
    ['tokens', some(models.reduce((sum, item) => sum + (item.tokens ?? 0), 0))],
    ['models thinking', models.length ? duration(took(models)) : null],
    ['octo in your app', tools.length ? duration(took(tools)) : null],
    ['model', names.join(', ') || null],
    ['ran on', 'a fresh GitHub machine'],
    ['run', runId],
  ];
  return rows.filter((row): row is [string, string] => row[1] !== null);
}
