// /connect/: where people land right after signing in or up. Owned by the connect agent.
//
// Until Clerk answers, the page shows only "loading…". Then:
// - Clerk didn't load: the same honest fallback as the sign-in pages.
// - not signed in: back to sign-in, with a way back here.
// - signed in: the UserButton (how people sign out) and the next step.
// Connecting a repo isn't built yet, so nothing here pretends to connect.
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

function showSignedIn(clerk: Clerk): void {
  const root = show('connect-signed-in');
  const heading = root?.querySelector<HTMLElement>('#connect-head');
  if (heading) greet(heading, clerk.user?.firstName);
  const backendLine = root?.querySelector<HTMLElement>('#connect-backend');
  if (backendLine) void checkBackend(backendLine);
  // Sign-out lands on `/`: `afterSignOutUrl` is set once for every page in clerk.ts
  // (the UserButton's own `afterSignOutUrl` prop is gone from clerk-js v6).
  if (userSlot instanceof HTMLDivElement) clerk.mountUserButton(userSlot);
}

async function start(): Promise<void> {
  const clerk = await loadClerk();
  if (!clerk) {
    show('connect-unavailable');
  } else if (!clerk.isSignedIn || !clerk.user) {
    signIn(clerk);
  } else {
    showSignedIn(clerk);
  }
}

void start();
