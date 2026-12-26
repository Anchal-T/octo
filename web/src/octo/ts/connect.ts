// /connect/: where people land right after signing in or up. Owned by the connect agent.
//
// Until Clerk answers, the page shows only "loading…". Then:
// - Clerk didn't load: the same honest fallback as the sign-in pages.
// - not signed in: back to sign-in, with a way back here.
// - signed in: the UserButton (how people sign out) and the next step.
//   If GitHub sent `code` (with or without `installation_id`), finish connecting
//   that repo once, with both parameters stripped from the address bar first.
//   Otherwise show the current connection, or ways to connect or install octo.
//   Once a repo is connected, step 3 (check.ts) lets octo try the app.
import { showCheck } from './check';
import { loadClerk, ROUTES, type Clerk } from './clerk';

const view = document.getElementById('connect-view');
const userSlot = document.getElementById('connect-user');

function show(templateId: string): HTMLElement | null {
  const template = document.getElementById(templateId);
  if (!view || !(template instanceof HTMLTemplateElement)) return null;
  view.replaceChildren(template.content.cloneNode(true));
  return view;
}

function greet(heading: HTMLElement, firstName: string | null | undefined): void {
  const name = firstName?.trim();
  if (!name) return; // the template already says "You’re in."
  const accent = document.createElement('span');
  accent.className = 'accent';
  accent.textContent = name; // a name is text, never markup
  heading.replaceChildren('Hi ', accent, '.');
}

function signIn(clerk: Clerk): void {
  // Clerk builds the sign-in URL in the shape its <SignIn /> reads, with
  // `redirect_url` pointing back here. `replace` keeps this page out of the
  // history, so the back button on sign-in doesn't bounce through /connect/.
  const url = clerk.buildSignInUrl({ redirectUrl: window.location.href });
  window.location.replace(url || ROUTES.signIn);
}

// The backend's public health route, served through Vercel (see vercel.json and
// the project rewrite). It returns `{"status":"ok"}` and nothing else. Anything other than that is "offline".
const BACKEND_HEALTH_URL = '/backend/healthz';
const CONNECTIONS_URL = '/backend/v1/connections';
const CONNECTIONS_ME_URL = '/backend/v1/connections/me';
const GITHUB_AUTHORIZE_URL = 'https://github.com/login/oauth/authorize?client_id=Iv23lizz95FzK8OFy4kG';
const GITHUB_INSTALL_URL = 'https://github.com/apps/octo-agent-team/installations/new';

async function checkBackend(line: HTMLElement): Promise<void> {
  try {
    const res = await fetch(BACKEND_HEALTH_URL, {
      cache: 'no-store',
      signal: AbortSignal.timeout(5000),
    });
    const body: unknown = res.ok ? await res.json() : null;
    const ok = typeof body === 'object' && body !== null && (body as { status?: unknown }).status === 'ok';
    line.textContent = ok ? 'octo’s backend is online.' : 'octo’s backend is offline right now. Try again in a minute.';
  } catch {
    line.textContent = 'octo’s backend is offline right now. Try again in a minute.';
  }
}

async function readJson(res: Response): Promise<unknown> {
  try {
    return await res.json();
  } catch {
    return null;
  }
}

function repoNameOf(body: unknown): string | null {
  if (typeof body !== 'object' || body === null) return null;
  const name = (body as { repo_full_name?: unknown }).repo_full_name;
  return typeof name === 'string' && name.trim() ? name.trim() : null;
}

function setStatus(root: HTMLElement, message: string): void {
  const status = root.querySelector<HTMLElement>('#connect-status');
  if (status) status.textContent = message;
}

type ConnectAction = {
  kind: 'link' | 'button';
  label: string;
  href: string;
  assignOnClick?: boolean;
  newTab?: boolean;
};

// The repo picked from a list, kept while GitHub confirms who is asking.
type RepoChoice = { installation_id: number; repo_id: number; repo_full_name: string };
const CHOICE_KEY = 'octo-repo-choice';

function isChoice(value: unknown): value is RepoChoice {
  const item = value as RepoChoice | null;
  return (
    typeof item === 'object' &&
    item !== null &&
    Number.isInteger(item.installation_id) &&
    Number.isInteger(item.repo_id) &&
    typeof item.repo_full_name === 'string'
  );
}

function takeChoice(): RepoChoice | null {
  try {
    const saved: unknown = JSON.parse(window.sessionStorage.getItem(CHOICE_KEY) ?? 'null');
    window.sessionStorage.removeItem(CHOICE_KEY);
    return isChoice(saved) ? saved : null;
  } catch {
    return null;
  }
}

function showChoices(root: HTMLElement, choices: RepoChoice[]): void {
  setStatus(root, 'Which one should octo look after?');
  const slot = root.querySelector<HTMLElement>('#connect-action');
  slot?.replaceChildren(
    ...choices.map((choice) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'btn btn--secondary';
      button.textContent = choice.repo_full_name;
      button.addEventListener('click', () => {
        // GitHub's code works once, so a second one is needed. It comes straight back.
        window.sessionStorage.setItem(CHOICE_KEY, JSON.stringify(choice));
        window.location.assign(GITHUB_AUTHORIZE_URL);
      });
      return button;
    }),
  );
}

const CONNECT_REPO_ACTION: ConnectAction = {
  kind: 'button',
  label: 'Connect a repo',
  href: GITHUB_AUTHORIZE_URL,
  assignOnClick: true,
};
const INSTALL_OCTO_ACTION: ConnectAction = {
  kind: 'link',
  label: 'Install octo on a new repo',
  href: GITHUB_INSTALL_URL,
};

function setActions(root: HTMLElement, actions: ConnectAction[]): void {
  const slot = root.querySelector<HTMLElement>('#connect-action');
  if (!slot) return;
  if (!actions.length) {
    slot.replaceChildren();
    return;
  }
  const nodes = actions.map((action) => {
    const link = document.createElement('a');
    link.href = action.href;
    link.textContent = action.label;
    link.className = action.kind === 'button' ? 'btn btn--primary' : 'connect__link';
    if (action.newTab) {
      link.target = '_blank';
      link.rel = 'noopener';
    }
    if (action.assignOnClick) {
      link.addEventListener('click', (event) => {
        event.preventDefault();
        window.location.assign(action.href);
      });
    }
    return link;
  });
  slot.replaceChildren(...nodes);
}

function markStepDone(root: HTMLElement): void {
  const step = root.querySelector<HTMLElement>('#connect-step');
  if (!step) return;
  step.classList.remove('connect__step--now');
  step.classList.add('connect__step--done');
  step.removeAttribute('aria-current');
  const state = root.querySelector<HTMLElement>('#connect-step-state');
  if (state) state.textContent = 'done';
}

function showConnected(root: HTMLElement, clerk: Clerk, repoName: string): void {
  setStatus(root, `Connected to ${repoName}.`);
  // GitHub's install page doesn't lead back here once octo is installed, so choosing
  // a repo goes through sign-in, which does. The install page opens beside this one.
  setActions(root, [
    { kind: 'link', label: 'Connect a different repo', href: GITHUB_AUTHORIZE_URL, assignOnClick: true },
    { kind: 'link', label: 'Let octo see another repo', href: GITHUB_INSTALL_URL, newTab: true },
  ]);
  markStepDone(root);
  const sub = root.querySelector<HTMLElement>('#connect-sub');
  if (sub) sub.textContent = 'Your app is connected. Now let octo try it.';
  showCheck(root, () => tokenFor(clerk));
}

function showConnectable(root: HTMLElement): void {
  setStatus(root, 'You haven’t connected a repo yet.');
  setActions(root, [CONNECT_REPO_ACTION, INSTALL_OCTO_ACTION]);
}

type ConnectError = {
  message: string;
  actions?: ConnectAction[];
};

function connectError(status: number, body: unknown): ConnectError {
  switch (status) {
    case 401:
      return { message: 'Your sign-in has a problem. Sign in again, then try connecting.' };
    case 403:
      if ((body as { detail?: unknown } | null)?.detail === 'you need write access to that repository') {
        return { message: 'You need write access to that repo to connect it. Ask its owner, or choose another one.' };
      }
      return { message: 'We could not confirm that install. Try connecting again.' };
    case 409:
      return { message: 'Choose exactly one repository for octo, then try again.' };
    case 422: {
      const detail =
        typeof body === 'object' && body !== null ? (body as { detail?: unknown }).detail : undefined;
      const trimmed = typeof detail === 'string' ? detail.trim() : '';
      if (trimmed.toLowerCase() === 'install octo on one repository') {
        return {
          message: 'Install octo on one repository first.',
          actions: [{ ...INSTALL_OCTO_ACTION, kind: 'button' }],
        };
      }
      if (trimmed) return { message: trimmed };
      return { message: 'We could not connect that repo. Check the details and try again.' };
    }
    case 503:
      return { message: 'Connecting a repo isn’t available right now. Try again in a minute.' };
    default:
      return { message: 'We could not connect that repo. Try connecting again.' };
  }
}

async function tokenFor(clerk: Clerk): Promise<string | null> {
  if (!clerk.session) return null;
  try {
    return (await clerk.session.getToken()) ?? null;
  } catch {
    return null;
  }
}

// POST the one-time GitHub code. Never log the code or the Clerk token.
async function connectRepo(
  root: HTMLElement,
  clerk: Clerk,
  code: string,
  installationId: string | null,
): Promise<void> {
  const token = await tokenFor(clerk);
  if (!token) {
    signIn(clerk);
    return;
  }
  const choice = takeChoice();
  const payload: { code: string } & Partial<RepoChoice> = { code, ...choice };
  if (!choice && installationId !== null) payload.installation_id = Number(installationId);
  let res: Response;
  try {
    res = await fetch(CONNECTIONS_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
      cache: 'no-store',
    });
  } catch {
    setStatus(root, 'We could not connect that repo. Try connecting again.');
    return;
  }
  const body = await readJson(res);
  if (res.ok) {
    const repoName = repoNameOf(body);
    if (repoName) showConnected(root, clerk, repoName);
    else setStatus(root, 'We could not connect that repo. Try connecting again.');
    return;
  }
  const offered = (body as { repositories?: unknown } | null)?.repositories;
  if (res.status === 409 && Array.isArray(offered)) {
    const choices = offered.filter(isChoice);
    if (choices.length) {
      showChoices(root, choices);
      return;
    }
  }
  const error = connectError(res.status, body);
  setStatus(root, error.message);
  setActions(root, error.actions ?? []);
}

async function checkConnection(root: HTMLElement, clerk: Clerk): Promise<void> {
  const token = await tokenFor(clerk);
  if (!token) {
    signIn(clerk);
    return;
  }
  let res: Response;
  try {
    res = await fetch(CONNECTIONS_ME_URL, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
    });
  } catch {
    setStatus(root, 'We could not check your connection right now.');
    return;
  }
  const body = await readJson(res);
  if (res.ok) {
    const repoName = repoNameOf(body);
    if (repoName) showConnected(root, clerk, repoName);
    else setStatus(root, 'We could not check your connection right now.');
    return;
  }
  if (res.status === 404) {
    showConnectable(root);
    return;
  }
  setStatus(root, 'We could not check your connection right now.');
}

function showSignedIn(clerk: Clerk): void {
  const root = show('connect-signed-in');
  const heading = root?.querySelector<HTMLElement>('#connect-head');
  if (heading) greet(heading, clerk.user?.firstName);
  const backendLine = root?.querySelector<HTMLElement>('#connect-backend');
  if (backendLine) void checkBackend(backendLine);
  // Sign-out lands on `/`: `afterSignOutUrl` is set once for every page in clerk.ts
  // (the UserButton's own `afterSignOutUrl` prop is gone from clerk-js v6).
  if (userSlot instanceof HTMLDivElement) clerk.mountUserButton(userSlot);
  if (!root) return;

  const params = new URLSearchParams(window.location.search);
  if (params.has('code')) {
    const code = params.get('code') ?? '';
    const installationId = params.get('installation_id')?.trim() || null;
    // Strip the one-time code before anything else can reuse it on refresh.
    params.delete('installation_id');
    params.delete('code');
    const query = params.toString();
    const next = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
    window.history.replaceState(window.history.state, '', next);
    setStatus(root, 'Connecting your repo…');
    void connectRepo(root, clerk, code, installationId);
  } else {
    void checkConnection(root, clerk);
  }
}

async function start(): Promise<void> {
  const clerk = await loadClerk();
  if (!clerk) {
    show('connect-unavailable');
  } else if (!clerk.isSignedIn || !clerk.user || !clerk.session) {
    signIn(clerk);
  } else {
    showSignedIn(clerk);
  }
}

if (!document.documentElement.dataset.example) void start();
