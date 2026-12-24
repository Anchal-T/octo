// /connect/: where people land right after signing in or up. Owned by the connect agent.
//
// Until Clerk answers, the page shows only "loading…". Then:
// - Clerk didn't load: the same honest fallback as the sign-in pages.
// - not signed in: back to sign-in, with a way back here.
// - signed in: the UserButton (how people sign out) and the next step.
//   If GitHub sent `installation_id` and `code`, finish connecting that repo once,
//   with both parameters stripped from the address bar first. Otherwise show the
//   current connection, or a button to connect a repo.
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
// the project rewrite). It is the only backend path the site uses: it returns
// `{"status":"ok"}` and nothing else. Anything other than that is "offline".
const BACKEND_HEALTH_URL = '/backend/healthz';
const CONNECTIONS_URL = '/backend/v1/connections';
const CONNECTIONS_ME_URL = '/backend/v1/connections/me';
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

function setAction(root: HTMLElement, action: { kind: 'link' | 'button'; label: string } | null): void {
  const slot = root.querySelector<HTMLElement>('#connect-action');
  if (!slot) return;
  if (!action) {
    slot.replaceChildren();
    return;
  }
  const link = document.createElement('a');
  link.href = GITHUB_INSTALL_URL;
  link.textContent = action.label;
  link.className = action.kind === 'button' ? 'btn btn--primary' : 'connect__link';
  slot.replaceChildren(link);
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

function showConnected(root: HTMLElement, repoName: string): void {
  setStatus(root, `Connected to ${repoName}.`);
  setAction(root, { kind: 'link', label: 'Connect a different repo' });
  markStepDone(root);
}

function showConnectable(root: HTMLElement): void {
  setStatus(root, 'You haven’t connected a repo yet.');
  setAction(root, { kind: 'button', label: 'Connect a repo' });
}

function connectErrorMessage(status: number, body: unknown): string {
  switch (status) {
    case 401:
      return 'Your sign-in has a problem. Sign in again, then try connecting.';
    case 403:
      return 'We could not confirm that install. Try connecting again.';
    case 409:
      return 'Choose exactly one repository on GitHub, then try again.';
    case 422: {
      const detail =
        typeof body === 'object' && body !== null ? (body as { detail?: unknown }).detail : undefined;
      if (typeof detail === 'string' && detail.trim()) return detail.trim();
      return 'We could not connect that repo. Check the details and try again.';
    }
    case 503:
      return 'Connecting a repo isn’t available right now. Try again in a minute.';
    default:
      return 'We could not connect that repo. Try connecting again.';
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
async function connectRepo(root: HTMLElement, clerk: Clerk, installationId: string, code: string): Promise<void> {
  const token = await tokenFor(clerk);
  if (!token) {
    signIn(clerk);
    return;
  }
  let res: Response;
  try {
    res = await fetch(CONNECTIONS_URL, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
      },
      body: JSON.stringify({ installation_id: Number(installationId), code }),
      cache: 'no-store',
    });
  } catch {
    setStatus(root, 'We could not connect that repo. Try connecting again.');
    return;
  }
  const body = await readJson(res);
  if (res.ok) {
    const repoName = repoNameOf(body);
    if (repoName) showConnected(root, repoName);
    else setStatus(root, 'We could not connect that repo. Try connecting again.');
    return;
  }
  setStatus(root, connectErrorMessage(res.status, body));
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
    if (repoName) showConnected(root, repoName);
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
  if (params.has('installation_id') && params.has('code')) {
    const installationId = params.get('installation_id') ?? '';
    const code = params.get('code') ?? '';
    // Strip the one-time code before anything else can reuse it on refresh.
    params.delete('installation_id');
    params.delete('code');
    const query = params.toString();
    const next = `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`;
    window.history.replaceState(window.history.state, '', next);
    setStatus(root, 'Connecting your repo…');
    void connectRepo(root, clerk, installationId, code);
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

void start();
