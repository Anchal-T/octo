// Step 3 on /connect/: octo tries the connected app. Shows the latest check,
// starts a new one, and follows it until it is done. Everything the backend says
// about the app is put on the page as text, never as markup.

const CHECK_URL = '/backend/v1/connections/me/check';
const POLL_MS = 5000;

const STAGES: Record<string, string> = {
  waiting_for_github: 'Waiting for GitHub to start a machine…',
  starting_app: 'Building a private copy of your app…',
  using_app: 'Using your app like a person would…',
  confirming: 'Making sure what it found is real…',
  fixing: 'Fixing what’s broken, then trying it again…',
};

type Finding = {
  title: string;
  steps: string[];
  expected: string;
  actual: string;
  status: string;
  reason: string | null;
  pr_url: string | null;
};
type Result = {
  status: string;
  reason: string | null;
  goals_tried: string[];
  findings: Finding[];
  retry_at: string | null;
};
type Check = { stage: string; result: Result | null };
type Setup = { reason: string; path: string; content: string; url: string };

type Token = () => Promise<string | null>;

function element<K extends keyof HTMLElementTagNameMap>(
  tag: K,
  className: string,
  text: string,
): HTMLElementTagNameMap[K] {
  const node = document.createElement(tag);
  if (className) node.className = className;
  node.textContent = text;
  return node;
}

function outcomeOf(result: Result, broken: number): string {
  const tried = result.goals_tried.length;
  const things = tried === 1 ? '1 thing' : `${tried} things`;
  const found = broken === 1 ? 'found 1 problem' : `found ${broken} problems`;
  switch (result.status) {
    case 'completed':
      return broken ? `octo tried ${things} in your app and ${found}.` : `octo tried ${things} in your app and found nothing broken.`;
    case 'could_not_start':
      return 'octo couldn’t start your app. If it needs special steps, add an octo.yaml file to your repo that says how to start it.';
    case 'quota_exhausted':
    case 'throttled': {
      const when = result.retry_at ? ` Try again after ${new Date(result.retry_at).toLocaleString()}.` : ' Try again later.';
      return `octo used up its model limit for now.${when}`;
    }
    default:
      return result.reason ? `This check didn’t finish: ${result.reason}.` : 'octo hit a problem of its own. Try again.';
  }
}

function findingItem(finding: Finding): HTMLLIElement {
  const item = element('li', 'connect__finding', '');
  item.append(element('p', 'connect__finding-title', finding.title));
  const steps = element('ol', 'connect__finding-steps', '');
  steps.append(...finding.steps.map((step) => element('li', '', step)));
  const details = document.createElement('details');
  details.append(
    element('summary', '', 'what octo did'),
    steps,
    element('p', '', `Expected: ${finding.expected}`),
    element('p', '', `What happened: ${finding.actual}`),
  );
  item.append(details);
  if (finding.pr_url?.startsWith('https://github.com/')) {
    const link = element('a', 'connect__link', finding.status === 'fixed' ? 'see the fix on github' : 'see the pull request');
    link.href = finding.pr_url;
    item.append(link);
  } else {
    item.append(element('p', 'connect__finding-note', finding.reason ? `Not fixed yet: ${finding.reason}` : 'Not fixed yet.'));
  }
  return item;
}

export function showCheck(root: HTMLElement, token: Token): void {
  const step = root.querySelector<HTMLElement>('#check-step');
  const state = root.querySelector<HTMLElement>('#check-state');
  const status = root.querySelector<HTMLElement>('#check-status');
  const results = root.querySelector<HTMLElement>('#check-results');
  const button = root.querySelector<HTMLButtonElement>('#check-start');
  const detail = root.querySelector<HTMLElement>('#check-detail');
  if (!step || !state || !status || !results || !button || !detail) return;

  detail.hidden = false;
  step.classList.replace('connect__step--later', 'connect__step--now');
  step.setAttribute('aria-current', 'step');

  function render(check: Check | null): void {
    results!.replaceChildren();
    if (check && !check.result) {
      state!.textContent = 'working';
      status!.textContent = `${STAGES[check.stage] ?? 'Working…'} This can take a while, and you can close this page.`;
      button!.hidden = true;
      window.setTimeout(() => void load(), POLL_MS);
      return;
    }
    button!.hidden = false;
    button!.disabled = false;
    if (!check?.result) {
      state!.textContent = '';
      status!.textContent =
        'octo makes a private copy of your app, uses it like a person would, and offers you a fix for what’s broken. Nothing in your repo changes until you merge it.';
      button!.textContent = 'try my app';
      return;
    }
    const real = check.result.findings.filter((item) => item.status === 'fixed' || item.status === 'confirmed');
    state!.textContent = check.result.status === 'completed' ? 'done' : '';
    status!.textContent = outcomeOf(check.result, real.length);
    if (check.result.status === 'could_not_start' && check.result.reason) {
      results!.append(element('pre', 'connect__log', check.result.reason.slice(0, 1200)));
    }
    if (real.length) {
      const list = element('ul', 'connect__findings', '');
      list.append(...real.map(findingItem));
      results!.append(list);
    }
    button!.textContent = 'try it again';
  }

  // octo runs on GitHub's machines, inside the person's own repo. That takes one small
  // file, which they add themselves so that they see what it allows.
  function askForSetup(setup: Setup): void {
    state!.textContent = 'one more file';
    status!.textContent =
      'octo tries your app on GitHub’s own machines, inside your repo. Add this file once so it can. It lets octo read your repo, not change it.';
    const link = element('a', 'btn btn--primary', 'add the file on github');
    link.href = setup.url;
    link.target = '_blank';
    link.rel = 'noopener';
    const details = document.createElement('details');
    details.append(element('summary', '', `what’s in ${setup.path}`), element('pre', 'connect__log', setup.content));
    results!.replaceChildren(link, details);
    button!.hidden = false;
    button!.disabled = false;
    button!.textContent = 'i’ve added it, try my app';
  }

  function problem(message: string): void {
    status!.textContent = message;
    button!.hidden = false;
    button!.disabled = false;
  }

  async function load(method: 'GET' | 'POST' = 'GET'): Promise<void> {
    try {
      const value = await token();
      if (!value) {
        problem('Your sign-in ended. Reload this page to sign in again.');
        return;
      }
      const res = await fetch(CHECK_URL, { method, headers: { Authorization: `Bearer ${value}` }, cache: 'no-store' });
      if (res.ok) render((await res.json()) as Check | null);
      else if (res.status === 409) {
        const { detail } = (await res.json()) as { detail: Setup };
        if (detail.reason === 'setup_needed' && detail.url.startsWith('https://github.com/')) askForSetup(detail);
        else problem('octo can’t try apps right now. Try again later.');
      } else if (res.status === 403) {
        results!.replaceChildren();
        problem('octo can’t open this repo any more. Give it access again on GitHub, or connect a different repo above.');
      } else if (res.status === 429) problem('octo has tried your app as often as it can today. Come back tomorrow.');
      else problem('octo can’t try apps right now. Try again later.');
    } catch {
      problem('We couldn’t reach octo. Try again in a minute.');
    }
  }

  button.addEventListener('click', () => {
    button.disabled = true;
    status.textContent = 'Starting…';
    void load('POST');
  });
  void load();
}
