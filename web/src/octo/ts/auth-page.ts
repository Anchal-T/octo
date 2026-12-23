// Sign-in and sign-up pages. One script for both: the page names the Clerk
// component on its mount node, `<div data-auth="sign-in|sign-up">`.
//
// - Clerk loads: a visitor who is already signed in goes straight on; everyone
//   else gets Clerk's <SignIn /> or <SignUp /> mounted in place of the loading line.
// - Clerk doesn't load (no key in this build, or Clerk unreachable): the page's
//   own "isn't available right now" note is shown instead.
//
// Routing is Clerk's `hash` mode, the default for non-framework SDKs: the
// component's inner steps live in the URL fragment (`/sign-in/#/factor-one`), so
// a static host needs no extra paths.
// https://clerk.com/docs/guides/how-clerk-works/routing
import { loadClerk, ROUTES, type Clerk } from './clerk';

type AuthKind = 'sign-in' | 'sign-up';
type SignInProps = NonNullable<Parameters<Clerk['mountSignIn']>[1]>;
type SignUpProps = NonNullable<Parameters<Clerk['mountSignUp']>[1]>;

const REDIRECT_PARAM = 'redirect_url';

/**
 * A `redirect_url` we will honour: same origin only, and never one of the
 * sign-in or sign-up pages themselves (that would loop). Returned as a path.
 */
function sameOriginPath(raw: string | null): string | null {
  if (!raw) return null;
  let url: URL;
  try {
    url = new URL(raw, window.location.origin);
  } catch {
    return null;
  }
  if (url.origin !== window.location.origin) return null;
  const isAuthPage = [ROUTES.signIn, ROUTES.signUp].some(
    (page) => url.pathname === page.replace(/\/$/, '') || url.pathname.startsWith(page),
  );
  if (isAuthPage) return null;
  return url.pathname + url.search + url.hash;
}

type Redirect = {
  /** Where to go after signing in or up. */
  target: string;
  /** Set when the target came from this page's real query string, so the link to the other page can carry it. */
  fromQuery: string | null;
};

/**
 * Where to go after signing in or up. Clerk's own links (`buildSignInUrl()`,
 * `redirectToSignIn()`) carry `redirect_url` in the fragment's query when the
 * component uses hash routing (`/sign-in/#/?redirect_url=…`); a plain link may
 * carry it in the real query (`/sign-in/?redirect_url=…`). Both are checked.
 */
function afterAuthRedirect(): Redirect {
  const fromQuery = sameOriginPath(new URLSearchParams(window.location.search).get(REDIRECT_PARAM));
  const hash = window.location.hash;
  const hashQuery = hash.includes('?') ? hash.slice(hash.indexOf('?') + 1) : '';
  const fromHash = sameOriginPath(new URLSearchParams(hashQuery).get(REDIRECT_PARAM));
  return { target: fromQuery ?? fromHash ?? ROUTES.afterAuth, fromQuery };
}

/** The other auth page, carrying a `redirect_url` that only lives in this page's real query. */
function otherPage(page: string, redirect: Redirect): string {
  return redirect.fromQuery ? `${page}?${new URLSearchParams({ [REDIRECT_PARAM]: redirect.fromQuery })}` : page;
}

function mount(clerk: Clerk, kind: AuthKind, node: HTMLDivElement, redirect: Redirect): void {
  // `forceRedirectUrl` outranks a `redirect_url` param in Clerk's order
  // (https://clerk.com/docs/guides/development/customize-redirect-urls), so a
  // cross-origin `redirect_url` is never followed; the same-origin one is
  // already in `target`. The other flow's redirect is set too, for sign-in
  // attempts that turn into sign-ups (and the reverse) inside one component.
  const { target } = redirect;
  if (kind === 'sign-in') {
    const props: SignInProps = {
      routing: 'hash',
      signUpUrl: otherPage(ROUTES.signUp, redirect),
      forceRedirectUrl: target,
      signUpForceRedirectUrl: target,
    };
    clerk.mountSignIn(node, props);
  } else {
    const props: SignUpProps = {
      routing: 'hash',
      signInUrl: otherPage(ROUTES.signIn, redirect),
      forceRedirectUrl: target,
      signInForceRedirectUrl: target,
    };
    clerk.mountSignUp(node, props);
  }
}

/** Calls `done` once Clerk has put something into the mount node. */
function whenRendered(node: HTMLElement, done: () => void): void {
  if (node.firstElementChild) {
    done();
    return;
  }
  const observer = new MutationObserver(() => {
    if (!node.firstElementChild) return;
    observer.disconnect();
    done();
  });
  observer.observe(node, { childList: true });
}

async function start(): Promise<void> {
  const node = document.querySelector<HTMLDivElement>('div[data-auth]');
  const kind = node?.dataset.auth;
  if (!node || (kind !== 'sign-in' && kind !== 'sign-up')) return;

  const loading = document.querySelector<HTMLElement>('[data-auth-loading]');
  const fallback = document.querySelector<HTMLElement>('[data-auth-fallback]');
  const showFallback = () => {
    if (loading) loading.hidden = true;
    if (fallback) fallback.hidden = false;
  };

  // The loading line ships hidden so it never shows with JavaScript off.
  if (loading) loading.hidden = false;

  const clerk = await loadClerk();
  if (!clerk) {
    showFallback();
    return;
  }

  const redirect = afterAuthRedirect();
  if (clerk.isSignedIn) {
    window.location.replace(redirect.target);
    return;
  }

  try {
    whenRendered(node, () => {
      if (loading) loading.hidden = true;
      // Clerk's card carries its own step title (an h1 that changes as people move
      // through sign-in), so the page's own head steps aside once the card is in.
      const head = document.querySelector<HTMLElement>('.auth__head');
      if (head) head.hidden = true;
    });
    mount(clerk, kind, node, redirect);
  } catch (error) {
    console.warn(`octo: Clerk ${kind} did not mount`, error);
    showFallback();
  }
}

void start();
