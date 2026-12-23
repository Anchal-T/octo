// Shared Clerk loader for octo's pages. Owned by the integrator.
//
// Clerk's JavaScript SDK (`@clerk/clerk-js`) plus its UI bundle, loaded from the
// instance's Frontend API as in Clerk's JavaScript quickstart:
// https://clerk.com/docs/js-frontend/getting-started/quickstart
// The SDK is imported dynamically, so pages that never call `loadClerk()` don't
// ship it, and a missing or broken key degrades to `null` instead of throwing.
import type { Clerk } from '@clerk/clerk-js';
import { octoAppearance } from './clerk-theme';

export type { Clerk };

export const ROUTES = {
  home: '/',
  signIn: '/sign-in/',
  signUp: '/sign-up/',
  /** Where people land after signing in or up: the next step, connecting a repo. */
  afterAuth: '/connect/',
} as const;

declare global {
  interface Window {
    __internal_ClerkUICtor?: unknown;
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

function loadUiBundle(host: string): Promise<void> {
  if (window.__internal_ClerkUICtor) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const script = document.createElement('script');
    script.src = `https://${host}/npm/@clerk/ui@1/dist/ui.browser.js`;
    script.async = true;
    script.crossOrigin = 'anonymous';
    script.onload = () => resolve();
    script.onerror = () => reject(new Error('Clerk UI bundle failed to load'));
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
      const [{ Clerk: ClerkCtor }] = await Promise.all([import('@clerk/clerk-js'), loadUiBundle(host)]);
      const clerk = new ClerkCtor(PUBLISHABLE_KEY);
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
