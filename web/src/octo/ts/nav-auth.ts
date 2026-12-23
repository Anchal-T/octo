// Landing page nav: shows a visitor who is already signed in that they are, and
// sends the "look after my app" buttons straight to the next step.
//
// Signed-out visitors never download Clerk. Before loading anything, this reads
// Clerk's `__client_uat` cookie ("updated at"). Clerk's docs list it among the
// cookies on the app's own domain: on a development instance clerk-js sets it,
// in production Clerk's Frontend API does
// (https://clerk.com/docs/guides/development/sdk-development/terminology#cookies).
// clerk-js 6.50.6 (createClientUatCookie) writes "0" when nobody is signed in
// and the client's last update time in seconds when someone is, under
// `__client_uat` and a copy suffixed per publishable key; before it has loaded,
// clerk-js itself treats a value of 0 or less as signed out. So only a value
// above 0 ("maybe signed in") loads Clerk, and only once the page is idle. A
// stale value (an expired session) costs one load, after which clerk-js writes
// "0" again.
//
// Signed in: the nav's "sign in" link gives its slot to Clerk's account button
// (signing out goes to `/`: `afterSignOutUrl` is set once in clerk.ts) and every
// "look after my app" link goes to /connect/. Signed out, or Clerk unavailable,
// the page stays exactly as it was. Nothing here may throw.

type ClerkModule = typeof import('./clerk');
type Clerk = NonNullable<Awaited<ReturnType<ClerkModule['loadClerk']>>>;

const CTA_TEXT = 'look after my app';
const CLIENT_UAT = /(?:^|;\s*)__client_uat(?:_[\w-]+)?=(\d+)/g;

/** True when a `__client_uat` cookie on this site holds a time above 0. */
function maybeSignedIn(): boolean {
  for (const match of document.cookie.matchAll(CLIENT_UAT)) {
    if (Number(match[1]) > 0) return true;
  }
  return false;
}

/** Run `task` once the page has loaded and the main thread is idle (at most 3 s later). */
function whenIdle(task: () => void): void {
  const schedule = () => {
    if (typeof window.requestIdleCallback === 'function') window.requestIdleCallback(task, { timeout: 3000 });
    else window.setTimeout(task, 300);
  };
  if (document.readyState === 'complete') schedule();
  else window.addEventListener('load', schedule, { once: true });
}

function wire(clerk: Clerk, routes: ClerkModule['ROUTES']): void {
  const slot = document.querySelector<HTMLElement>('[data-nav-account]');
  const mount = slot?.querySelector<HTMLDivElement>('div[data-nav-user]') ?? null;
  const ctas = Array.from(document.querySelectorAll<HTMLAnchorElement>(`a[href="${routes.signIn}"]`)).filter(
    (link) => link.textContent?.replace(/\s+/g, ' ').trim().toLowerCase() === CTA_TEXT,
  );
  let signedIn = false;

  const show = (next: boolean) => {
    if (next === signedIn) return;
    signedIn = next;
    for (const link of ctas) link.setAttribute('href', next ? routes.afterAuth : routes.signIn);
    if (!slot || !mount) return;
    if (next) {
      clerk.mountUserButton(mount);
      slot.dataset.auth = 'signed-in';
    } else {
      delete slot.dataset.auth;
      clerk.unmountUserButton(mount);
    }
  };

  // Emits at once with the current state, then on every change (e.g. signing
  // out in another tab). `user` is undefined while Clerk is still deciding.
  clerk.addListener(({ user }) => {
    if (user === undefined) return;
    try {
      show(Boolean(user));
    } catch (error) {
      console.warn('octo: could not show the signed-in nav', error);
    }
  });
}

let started = false;

function start(): void {
  if (started) return;
  started = true;
  whenIdle(() => {
    import('./clerk')
      .then(async ({ loadClerk, ROUTES }) => {
        const clerk = await loadClerk();
        if (clerk) wire(clerk, ROUTES);
      })
      .catch((error: unknown) => console.warn('octo: could not check sign-in', error));
  });
}

try {
  if (maybeSignedIn()) start();
  // Coming back to this page from the browser's back/forward cache after
  // signing in elsewhere on the site: check again.
  window.addEventListener('pageshow', (event) => {
    try {
      if (event.persisted && maybeSignedIn()) start();
    } catch {
      // leave the page as it is
    }
  });
} catch {
  // leave the page as it is
}
