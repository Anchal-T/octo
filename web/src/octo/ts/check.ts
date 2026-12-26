// Step 3 on /connect/: lets octo try the connected app. Watching it happens on /run/.
import { askCheck, askSetup, outcomeOf, type AppSetup, type Setup, type Token } from './check-api';
import { ROUTES } from './clerk';
import { el } from './dom';

export function showCheck(root: HTMLElement, token: Token): void {
  const step = root.querySelector<HTMLElement>('#check-step');
  const state = root.querySelector<HTMLElement>('#check-state');
  const status = root.querySelector<HTMLElement>('#check-status');
  const results = root.querySelector<HTMLElement>('#check-results');
  const button = root.querySelector<HTMLButtonElement>('#check-start');
  const watch = root.querySelector<HTMLAnchorElement>('#check-watch');
  const detail = root.querySelector<HTMLElement>('#check-detail');
  const update = root.querySelector<HTMLElement>('#check-update');
  const app = root.querySelector<HTMLAnchorElement>('#check-app');
  if (!step || !state || !status || !results || !button || !watch || !detail || !update || !app) return;

  detail.hidden = false;
  step.classList.replace('connect__step--later', 'connect__step--now');
  step.setAttribute('aria-current', 'step');
  watch.href = ROUTES.run;
  app.href = ROUTES.app;

  function offer(label: string, watchLabel: string | null, canStart = true): void {
    watch!.hidden = watchLabel === null;
    watch!.textContent = watchLabel ?? '';
    button!.hidden = !canStart;
    button!.disabled = false;
    button!.textContent = label;
    button!.className = watchLabel ? 'btn btn--secondary' : 'btn btn--primary';
  }

  // octo runs on GitHub's machines, inside the person's own repo. That takes one small
  // file, which they add themselves so that they see what it allows.
  function askForSetup(setup: Setup): void {
    state!.textContent = 'one more file';
    status!.textContent =
      'octo tries your app on GitHub’s own machines, inside your repo. Add this file once so it can. It lets octo read your repo, not change it.';
    const link = el('a', 'btn btn--primary', 'add the file on github');
    link.href = setup.url;
    link.target = '_blank';
    link.rel = 'noopener';
    const file = el('details', '', el('summary', '', `what’s in ${setup.path}`), el('pre', 'connect__log', setup.content));
    results!.replaceChildren(link, file);
    offer('i’ve added it, try my app', null);
  }

  // An older file only lets octo work when someone asks it to.
  async function offerUpdate(): Promise<void> {
    const setup = await askSetup(token);
    if (setup?.state !== 'update') return;
    update!.replaceChildren(...updateNotice(setup));
    update!.hidden = false;
  }

  async function load(method: 'GET' | 'POST'): Promise<void> {
    // The steps themselves are for /run/, so none are asked for here.
    const answer = await askCheck(token, method, 1_000_000);
    results!.replaceChildren();
    if (answer.kind === 'setup') {
      askForSetup(answer.setup);
    } else if (answer.kind !== 'check') {
      status!.textContent = answer.kind === 'problem' ? answer.message : 'Connect a repo first.';
      offer('try my app', null);
    } else if (method === 'POST') {
      window.location.assign(ROUTES.run);
    } else if (!answer.check) {
      status!.textContent =
        'octo makes a private copy of your app, uses it like a person would, and offers you a fix for what’s broken. Nothing in your repo changes until you merge it.';
      offer('try my app', null);
    } else if (!answer.check.result) {
      state!.textContent = 'working';
      status!.textContent = 'octo is trying your app right now.';
      offer('', 'watch octo work', false);
    } else {
      app!.hidden = false;
      state!.textContent = answer.check.result.status === 'completed' ? 'done' : '';
      status!.textContent = outcomeOf(answer.check.result);
      offer('try it again', 'see what octo did');
    }
  }

  button.addEventListener('click', () => {
    button.disabled = true;
    status.textContent = 'Starting…';
    void load('POST');
  });
  void load('GET');
  void offerUpdate();
}

function updateNotice(setup: AppSetup): HTMLElement[] {
  const file = el('pre', 'connect__log', setup.content);
  file.tabIndex = 0;
  file.setAttribute('aria-label', `the new ${setup.path}`);
  const copy = el('button', 'btn btn--secondary btn--sm', 'copy the file');
  copy.type = 'button';
  const said = el('span', 'connect__copied');
  said.setAttribute('role', 'status');
  copy.addEventListener('click', () => {
    void navigator.clipboard.writeText(setup.content).then(
      () => { said.textContent = 'Copied.'; },
      () => {
        window.getSelection()?.selectAllChildren(file);
        said.textContent = 'Couldn’t copy. The text is selected, copy it yourself.';
      },
    );
  });
  const edit = el('a', 'btn btn--secondary btn--sm', 'edit the file on github');
  edit.href = setup.url;
  edit.target = '_blank';
  edit.rel = 'noopener';
  return [
    el('h2', 'connect__update-title', 'octo can’t see your pushes yet'),
    el('p', 'connect__update-why',
      `Replace ${setup.path} with this, and octo tries your app after every push and on pull requests. On a public repo GitHub’s minutes are free. A private repo uses yours.`),
    file,
    el('div', 'connect__update-actions', copy, edit, said),
  ];
}
