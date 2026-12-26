// Shared Clerk loader for octo's pages. Owned by the integrator.
//
// Clerk's JavaScript SDK and its UI bundle, both loaded with script tags from the
// instance's Frontend API, as in the `<script>` option of Clerk's JavaScript
// quickstart: https://clerk.com/docs/js-frontend/getting-started/quickstart
// The browser build is split into chunks that load on demand, so this is far
// lighter than bundling the npm package (about 1.6 MB raw). Pages that never
// call `loadClerk()` load none of it, and a missing or broken key degrades to
// `null` instead of throwing. `@clerk/clerk-js` is installed for its types only.
import type { Clerk } from '@clerk/clerk-js';
import { octoAppearance } from './clerk-theme';

export type { Clerk };

export const ROUTES = {
  home: '/',
  signIn: '/sign-in/',
  signUp: '/sign-up/',
  /** Where people land after signing in or up: the next step, connecting a repo. */
  afterAuth: '/connect/',
  /** Where people watch octo use their app. */
  run: '/run/',
  /** What people do in the app, commit by commit. */
  app: '/app/',
} as const;

declare global {
  interface Window {
    __internal_ClerkUICtor?: unknown;
    /** Set by clerk.browser.js when its script tag carries data-clerk-publishable-key. */
    Clerk?: Clerk;
  }
}

const PUBLISHABLE_KEY: string | undefined = import.meta.env.VITE_CLERK_PUBLISHABLE_KEY;

/** True when this build has a Clerk publishable key at all. */
export const clerkConfigured = typeof PUBLISHABLE_KEY === 'string' && /^pk_(test|live)_/.test(PUBLISHABLE_KEY);

function frontendApi(key: string): string | null {
  try {
    const host = atob(key.split('_')[2] ?? '').replace(/\$$/, '');
    return /^[a-z0-9.-]+$/i.test(host) ? host : null;
  } catch {
    return null;
  }
}

function loadScript(src: string, attributes: Record<string, string> = {}): Promise<void> {
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = src;
    script.async = true;
    script.crossOrigin = 'anonymous';
    for (const [name, value] of Object.entries(attributes)) script.setAttribute(name, value);
    script.onload = () => resolve();
    script.onerror = () => reject(new Error(`failed to load ${src}`));
    document.head.appendChild(script);
  });
}

let loading: Promise<Clerk | null> | null = null;

/**
 * Load and initialise Clerk once per page. Resolves to `null` when the build has
 * no publishable key or Clerk can't be reached, so callers can show an honest
 * fallback instead of a broken form.
 */
export function loadClerk(): Promise<Clerk | null> {
  if (loading) return loading;
  loading = (async () => {
    if (!clerkConfigured || !PUBLISHABLE_KEY) return null;
    const host = frontendApi(PUBLISHABLE_KEY);
    if (!host) return null;
    try {
      await Promise.all([
        window.__internal_ClerkUICtor ? Promise.resolve() : loadScript(`https://${host}/npm/@clerk/ui@1/dist/ui.browser.js`),
        window.Clerk ? Promise.resolve() : loadScript(`https://${host}/npm/@clerk/clerk-js@6/dist/clerk.browser.js`, {
          'data-clerk-publishable-key': PUBLISHABLE_KEY,
        }),
      ]);
      const clerk = window.Clerk;
      if (!clerk) throw new Error('clerk.browser.js did not create window.Clerk');
      await clerk.load({
        ui: { ClerkUI: window.__internal_ClerkUICtor },
        appearance: octoAppearance,
        signInUrl: ROUTES.signIn,
        signUpUrl: ROUTES.signUp,
        signInFallbackRedirectUrl: ROUTES.afterAuth,
        signUpFallbackRedirectUrl: ROUTES.afterAuth,
        afterSignOutUrl: ROUTES.home,
      } as Parameters<Clerk['load']>[0]);
      return clerk;
    } catch (error) {
      console.warn('octo: Clerk did not load', error);
      return null;
    }
  })();
  return loading;
}
