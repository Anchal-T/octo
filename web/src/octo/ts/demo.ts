// The hero animation. A small state machine walks figure.demo through octo's five
// steps by setting data-step ("1".."5") and data-phase (the sub-step) on the root;
// demo.css draws every state. One setTimeout chain drives it, and it is cleared
// whenever the loop pauses: on hover, on focus inside, off-screen, in a hidden tab,
// or when the visitor presses "pause". Under prefers-reduced-motion (and without
// JavaScript) the HTML's data-step="5" stays as a still picture.
//
// ?step=N (1..5) freezes the panel on state N, for checking each state by eye.

type Step = 1 | 2 | 3 | 4 | 5;
type ArmTarget = 'name' | 'photo' | 'save';

interface Phase {
  readonly step: Step;
  readonly name: string;
  readonly ms: number;
  /** Where the tentacle tip rests during this phase; "away" is below the panel, under the save button. */
  readonly arm: ArmTarget | 'away';
}

// One loop, 10.7 s.
const PHASES: readonly Phase[] = [
  { step: 1, name: 'reach-name', ms: 700, arm: 'name' },  // rises to the name field
  { step: 1, name: 'type', ms: 1100, arm: 'name' },       // field lights up, "Lemon pasta" types in
  { step: 2, name: 'reach-photo', ms: 500, arm: 'photo' },
  { step: 2, name: 'upload', ms: 1100, arm: 'photo' },    // taps: chip "uploading…" + progress
  { step: 2, name: 'reach-save', ms: 450, arm: 'save' },
  { step: 3, name: 'broke', ms: 1650, arm: 'save' },      // taps save: "didn’t save"
  { step: 4, name: 'fix', ms: 2500, arm: 'away' },        // drops away; octo's fix note, saved result
  { step: 5, name: 'ask', ms: 1200, arm: 'away' },        // "Want this fix…?", cursor glides in
  { step: 5, name: 'press', ms: 200, arm: 'away' },
  { step: 5, name: 'approved', ms: 1300, arm: 'away' },   // "approved ✓", hold, then loop
];
const FREEZE: Readonly<Record<Step, string>> = { 1: 'type', 2: 'upload', 3: 'broke', 4: 'fix', 5: 'ask' };
const STATIC_PHASE = 'ask'; // matches the HTML: data-step="5" data-phase="ask"
const START_DELAY = 400;

interface Point { readonly x: number; readonly y: number; readonly rot: number }

const num = (value: string | undefined, fallback: number): number => {
  const n = Number(value);
  return value !== undefined && value !== '' && Number.isFinite(n) ? n : fallback;
};

function setup(root: HTMLElement): void {
  const panel = root.querySelector<HTMLElement>('.demo__panel');
  const stage = root.querySelector<HTMLElement>('[data-demo-stage]');
  const layer = root.querySelector<HTMLElement>('[data-demo-arm-layer]');
  const arm = root.querySelector<HTMLElement>('[data-demo-arm]');
  const cursor = root.querySelector<HTMLElement>('[data-demo-cursor]');
  const toggle = root.querySelector<HTMLButtonElement>('[data-demo-toggle]');
  const find = (name: string) => root.querySelector<HTMLElement>(`[data-demo-target="${name}"]`);
  const targets = { name: find('name'), photo: find('photo'), save: find('save'), approve: find('approve') };
  if (!panel || !stage || !layer || !arm || !cursor || !toggle) return;
  if (!targets.name || !targets.photo || !targets.save || !targets.approve) return;
  const approve = targets.approve;
  const armTargets: Record<ArmTarget, HTMLElement> = { name: targets.name, photo: targets.photo, save: targets.save };

  // ----- measuring: target rects relative to the layer that holds the moving part -----
  const pointOn = (el: HTMLElement, within: HTMLElement): Point => {
    const r = el.getBoundingClientRect();
    const box = within.getBoundingClientRect();
    const k = box.width / (within.offsetWidth || box.width || 1) || 1; // undo any ancestor scale
    return {
      x: (r.left - box.left + r.width * num(el.dataset.tipX, 0.5)) / k,
      y: (r.top - box.top + r.height * num(el.dataset.tipY, 0.5)) / k,
      rot: num(el.dataset.tipRotate, 0),
    };
  };
  const armPoint = (t: ArmTarget): Point => pointOn(armTargets[t], layer);
  // Below the app side's bottom edge, a little down-right of a target, so the arm
  // withdraws along its own length.
  const parkedUnder = (t: ArmTarget): Point => {
    const p = armPoint(t);
    return { x: p.x + 50, y: layer.offsetHeight + 60, rot: p.rot + 6 };
  };

  const flush = (el: HTMLElement): void => { void el.offsetWidth; };
  const placeArm = (p: Point, instant: boolean): void => {
    if (instant) arm.style.transition = 'none';
    arm.style.setProperty('--tx', `${p.x.toFixed(1)}px`);
    arm.style.setProperty('--ty', `${p.y.toFixed(1)}px`);
    arm.style.setProperty('--tr', `${p.rot}deg`);
    if (instant) { flush(arm); arm.style.transition = ''; }
  };
  const placeCursor = (instant: boolean): void => {
    const p = pointOn(approve, stage);
    if (instant) cursor.style.transition = 'none';
    cursor.style.setProperty('--cx', `${p.x.toFixed(1)}px`);
    cursor.style.setProperty('--cy', `${p.y.toFixed(1)}px`);
    if (instant) { flush(cursor); cursor.style.transition = ''; }
  };
  const armFor = (phase: Phase): Point => (phase.arm === 'away' ? parkedUnder('save') : armPoint(phase.arm));

  // ----- state -----
  const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const freezeParam = Number(new URLSearchParams(window.location.search).get('step'));
  const frozen: Step | null = freezeParam >= 1 && freezeParam <= 5 && Number.isInteger(freezeParam) ? (freezeParam as Step) : null;

  let index = -1;          // -1: set up at the start, the first phase not entered yet
  let timer = 0;
  let dueAt = 0;
  let remaining = 0;
  let running = false;
  let animated = false;    // the loop is in use (motion allowed, not frozen)
  let userPaused = false;
  let hoverHold = false;
  let focusHold = false;
  let onScreen = false;

  const setState = (step: Step, phase: string): void => {
    root.dataset.step = String(step);
    root.dataset.phase = phase;
  };
  // CSS transitions and keyframes already under way (typing, the upload bar, tap
  // rings) are frozen and resumed with the timer, so a pause holds the picture still.
  const effects = (action: 'pause' | 'play'): void => {
    for (const a of root.getAnimations({ subtree: true })) a[action]();
  };
  const instantly = (change: () => void): void => {
    root.dataset.instant = '';
    change();
    flush(root);
    delete root.dataset.instant;
  };

  const enter = (i: number): void => {
    index = i;
    const phase = PHASES[i];
    if (!phase) return;
    setState(phase.step, phase.name);
    if (phase.name === 'reach-name') placeArm(parkedUnder('name'), true); // start below, then rise
    placeArm(armFor(phase), false);
    if (phase.name === 'ask') placeCursor(false);
  };

  const tick = (): void => {
    timer = 0;
    enter((index + 1) % PHASES.length);
    schedule(PHASES[index]?.ms ?? START_DELAY);
  };
  const schedule = (ms: number): void => {
    dueAt = performance.now() + ms;
    timer = window.setTimeout(tick, ms);
  };
  const play = (): void => {
    if (running) return;
    running = true;
    delete root.dataset.paused;
    effects('play');
    schedule(remaining > 0 ? remaining : index < 0 ? START_DELAY : PHASES[index]?.ms ?? START_DELAY);
    remaining = 0;
  };
  const stop = (): void => {
    if (!running) return;
    running = false;
    root.dataset.paused = '';
    window.clearTimeout(timer);
    timer = 0;
    remaining = Math.max(0, dueAt - performance.now());
    effects('pause');
  };
  const update = (): void => {
    const go = animated && !userPaused && !hoverHold && !focusHold && onScreen && !document.hidden;
    if (go) play(); else stop();
  };

  const renderToggle = (): void => {
    toggle.setAttribute('aria-pressed', String(userPaused));
    toggle.textContent = userPaused ? 'play' : 'pause';
  };

  // Loop on: reset to the start of state 1 without transitions, tentacle parked below.
  const startLoop = (): void => {
    animated = true;
    index = -1;
    remaining = 0;
    instantly(() => {
      setState(1, 'reach-name');
      placeArm(parkedUnder('name'), true);
      placeCursor(true);
      root.dataset.live = '';
    });
    toggle.hidden = false;
    renderToggle();
    update();
  };
  // Loop off: the still picture of state 5, no tentacle, no control.
  const showStill = (step: Step, phase: string, withArm: boolean): void => {
    animated = false;
    stop();
    effects('play'); // a still picture: let anything frozen settle before it is drawn
    delete root.dataset.paused;
    toggle.hidden = true;
    if (frozen) root.dataset.frozen = String(frozen);
    instantly(() => {
      setState(step, phase);
      placeCursor(true);
      const p = PHASES.find((ph) => ph.name === phase);
      if (withArm && p) { placeArm(armFor(p), true); root.dataset.live = ''; } else { delete root.dataset.live; }
    });
  };

  const applyMode = (): void => {
    if (frozen) showStill(frozen, FREEZE[frozen], true);
    else if (motion.matches) showStill(5, STATIC_PHASE, false);
    else startLoop();
  };

  // Re-measure: keep the tentacle and cursor on their targets at every size.
  const reposition = (): void => {
    const phase = PHASES[index] ?? PHASES.find((ph) => ph.name === root.dataset.phase);
    if (root.dataset.live !== undefined) {
      placeArm(index < 0 && animated ? parkedUnder('name') : phase ? armFor(phase) : parkedUnder('save'), true);
    }
    placeCursor(true);
  };

  // ----- wiring -----
  toggle.addEventListener('click', () => {
    userPaused = !userPaused;
    if (!userPaused) { hoverHold = false; focusHold = false; } // "play" means play, even under the pointer
    renderToggle();
    update();
  });
  panel.addEventListener('pointerenter', (e) => { if (e.pointerType !== 'touch') { hoverHold = true; update(); } });
  panel.addEventListener('pointerleave', (e) => { if (e.pointerType !== 'touch') { hoverHold = false; update(); } });
  root.addEventListener('focusin', () => { focusHold = true; update(); });
  root.addEventListener('focusout', (e) => {
    if (!(e.relatedTarget instanceof Node && root.contains(e.relatedTarget))) { focusHold = false; update(); }
  });
  document.addEventListener('visibilitychange', update);
  motion.addEventListener('change', applyMode);

  new IntersectionObserver((entries) => {
    for (const entry of entries) onScreen = entry.isIntersecting;
    update();
  }, { threshold: 0.2 }).observe(root);
  new ResizeObserver(reposition).observe(root);
  void document.fonts?.ready.then(reposition);

  root.dataset.ready = '';
  applyMode();
}

document.querySelectorAll<HTMLElement>('[data-demo]').forEach(setup);
