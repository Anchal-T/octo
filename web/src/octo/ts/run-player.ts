// The app as octo sees it. While a check runs it follows along; afterwards it plays the
// whole run again. octo's tentacle goes to the thing octo used, taps it, and the
// picture changes to what the app did.
import type { Activity } from './check-api';
import { capitalized, el, say } from './dom';

type LoadPicture = (seq: number) => Promise<string | null>;

const REACH_MS = 620;
const TAP_MS = 260;
const LOOK_MS = 1100;
const CATCH_UP = 5; // more than this many steps behind: jump ahead
const ROLES: Record<string, string> = { reproducer: 'octo decides', fixer: 'octo works on the fix', tester: 'a second look' };

export function sentence(step: string): string {
  return capitalized(step === 'opened /' ? 'opened the home page' : step);
}

const pause = (ms: number): Promise<void> => new Promise((resolve) => window.setTimeout(resolve, ms));

export class Player {
  private readonly frames: Activity[] = [];
  private readonly all: Activity[] = [];
  private readonly goals = new Map<number, string>();
  private readonly shots: HTMLImageElement[];
  private index = -1;
  private following = true;
  private playing = false;
  private live = false;
  private turn = 0; // raised to stop what is playing now
  private shownGoal: number | null = null;
  private shownSteps = 0;
  private readonly calm = window.matchMedia('(prefers-reduced-motion: reduce)');

  constructor(private readonly root: HTMLElement, private readonly load: LoadPicture, private readonly onShow: (frame: Activity) => void) {
    this.shots = [...root.querySelectorAll<HTMLImageElement>('[data-shot]')];
    this.part('play').addEventListener('click', () => (this.playing ? this.stop() : void this.replay()));
    this.part('follow').addEventListener('click', () => {
      this.following = true;
      this.stop();
      void this.follow();
    });
    this.part<HTMLInputElement>('range').addEventListener('input', (event) => {
      this.jump(Number((event.target as HTMLInputElement).value));
    });
  }

  private part<T extends HTMLElement = HTMLElement>(name: string): T {
    return this.root.querySelector<T>(`[data-${name}]`)!;
  }

  get empty(): boolean {
    return this.frames.length === 0;
  }

  add(items: Activity[]): void {
    for (const item of items) {
      this.all.push(item);
      if (item.kind === 'goal' && item.goal) this.goals.set(item.goal, item.text);
      if (item.has_picture) this.frames.push(item);
    }
  }

  /** What to say while there is no picture to show. */
  wait(text: string, next: string): void {
    say(this.part('wait'), text);
    if (this.empty) say(this.part('goal'), next);
  }

  update(live: boolean): void {
    const wasLive = this.live;
    this.live = live;
    this.root.dataset.empty = String(this.empty);
    this.root.dataset.live = String(live);
    this.controls();
    if (this.empty) return;
    if (live && this.following) void this.follow();
    else if (!live && !wasLive && this.index < 0) void this.show(this.frames.length - 1, false);
    else if (!live && wasLive && this.following) void this.follow();
    else this.side();
  }

  /** Start from the first picture of a goal. */
  playGoal(goal: number): void {
    const at = this.frames.findIndex((frame) => frame.goal === goal);
    if (at < 0) return;
    this.root.scrollIntoView({ behavior: this.calm.matches ? 'auto' : 'smooth', block: 'center' });
    this.jump(at);
    void this.replay();
  }

  /** The last picture taken before this moment. */
  goTo(time: number): void {
    if (this.empty) return;
    this.jump(Math.max(0, this.frames.filter((frame) => Date.parse(frame.at) <= time).length - 1));
  }

  private stop(): void {
    this.turn += 1;
    this.playing = false;
    this.controls();
  }

  private jump(index: number): void {
    this.following = this.live && index === this.frames.length - 1;
    this.stop();
    void this.show(index, false);
  }

  private async replay(): Promise<void> {
    this.following = false;
    if (this.index >= this.frames.length - 1) await this.show(0, false);
    await this.play();
  }

  private async follow(): Promise<void> {
    if (this.playing) return;
    if (this.frames.length - 1 - this.index > CATCH_UP) await this.show(this.frames.length - 3, false);
    await this.play();
  }

  private async play(): Promise<void> {
    const turn = (this.turn += 1);
    this.playing = true;
    this.controls();
    while (this.index < this.frames.length - 1) {
      await this.show(this.index + 1, true, turn);
      if (turn !== this.turn) return;
      await pause(LOOK_MS);
      if (turn !== this.turn) return;
    }
    this.playing = false;
    this.controls();
  }

  private async show(index: number, moving: boolean, turn = this.turn): Promise<void> {
    const frame = this.frames[index];
    if (!frame) return;
    const url = await this.load(frame.seq);
    if (turn !== this.turn) return;
    void this.load(this.frames[index + 1]?.seq ?? frame.seq); // the next one is ready in time
    const before = this.frames[index - 1];
    const arm = this.part('arm');
    if (moving && !this.calm.matches && frame.point && before?.goal === frame.goal) {
      arm.style.setProperty('--x', `${frame.point[0] * 100}cqw`);
      arm.style.setProperty('--y', `${frame.point[1] * 100}cqh`);
      arm.dataset.state = 'reach';
      await pause(REACH_MS);
      if (turn !== this.turn) return;
      arm.dataset.state = 'tap';
      await pause(TAP_MS);
      if (turn !== this.turn) return;
    } else {
      arm.dataset.state = 'away';
    }
    this.index = index;
    this.onShow(frame);
    if (url) this.picture(url, sentence(frame.text));
    say(this.part('page'), frame.page ?? '/');
    this.side();
    this.controls();
  }

  private picture(url: string, alt: string): void {
    const [front, back] = this.shots[0].dataset.on === 'true' ? [this.shots[0], this.shots[1]] : [this.shots[1], this.shots[0]];
    if (front.src === url) return;
    back.src = url;
    back.alt = `Your app: ${alt}`;
    back.dataset.on = 'true';
    front.dataset.on = 'false';
    front.alt = '';
  }

  /** The goal, its steps so far and what octo was thinking, all for the picture shown. */
  private side(): void {
    const frame = this.frames[this.index];
    if (!frame) return;
    const newest = this.following && this.index === this.frames.length - 1;
    const goal = frame.goal;
    const title = goal ? this.goals.get(goal) : frame.finding_id ? 'Making sure, and fixing it' : 'Looking around';
    say(this.part('goal'), title ?? '');

    const list = this.part('steps');
    const steps = this.all.filter((item) =>
      goal ? item.goal === goal && ['step', 'saw', 'problem'].includes(item.kind)
        : frame.finding_id ? item.finding_id === frame.finding_id && item.goal === null
          : item.kind === 'step' && item.goal === null);
    if (goal !== this.shownGoal || steps.length < this.shownSteps) {
      list.replaceChildren();
      this.shownSteps = 0;
      this.shownGoal = goal;
    }
    for (const step of steps.slice(this.shownSteps)) list.append(this.step(step));
    this.shownSteps = steps.length;
    let current: HTMLElement | null = null;
    for (const row of list.querySelectorAll<HTMLElement>('[data-seq]')) {
      const seq = Number(row.dataset.seq);
      row.dataset.state = seq === frame.seq ? 'now' : seq < frame.seq || newest ? 'done' : 'later';
      if (row.dataset.state === 'now') current = row;
    }
    if (current) list.scrollTo({ top: current.offsetTop - list.clientHeight / 2, behavior: this.calm.matches ? 'auto' : 'smooth' });

    const thoughts = this.all.filter((item) => item.kind === 'model' && (newest || item.seq < frame.seq));
    const thought = thoughts.at(-1);
    say(this.part('note-title'), thought ? ROLES[thought.role ?? ''] ?? 'octo' : 'octo');
    say(this.part('note'), thought ? capitalized(thought.text) : 'Opening every page it can find, to see what your app is for');
  }

  private step(item: Activity): HTMLLIElement {
    const text = item.kind === 'problem' ? `Looks wrong: ${item.text}`
      : item.kind === 'fixing' ? 'Working on a fix'
        : item.kind === 'fixed' ? `Fixed: ${item.text}`
          : item.kind === 'step' && item.outcome === 'failed' ? `${sentence(item.text)} (that didn’t work)` : sentence(item.text);
    const row = el('li', 'player__step');
    row.dataset.seq = String(item.seq);
    if (item.kind === 'problem') row.dataset.tone = 'bad';
    if (item.kind === 'fixed') row.dataset.tone = 'good';
    const at = this.frames.indexOf(item);
    if (at < 0) {
      row.append(el('span', 'player__step-text', text));
    } else {
      const button = el('button', 'player__step-text', text);
      button.type = 'button';
      button.addEventListener('click', () => this.jump(at));
      row.append(button);
    }
    return row;
  }

  private controls(): void {
    const total = this.frames.length;
    const range = this.part<HTMLInputElement>('range');
    this.part('controls').hidden = total < 2;
    range.max = String(Math.max(0, total - 1));
    range.value = String(Math.max(0, this.index));
    range.setAttribute('aria-valuetext', sentence(this.frames[this.index]?.text ?? ''));
    this.part('count').textContent = `${this.index + 1} of ${total}`;
    const manual = this.playing && !this.following;
    say(this.part('play'), manual || (this.playing && !this.live) ? 'pause' : 'play');
    this.part('play').hidden = this.live && this.following;
    this.part('follow').hidden = !this.live || this.following;
    say(this.part('mode'), this.live ? (this.following ? 'live' : 'looking back') : this.empty ? '' : 'recording');
  }
}
