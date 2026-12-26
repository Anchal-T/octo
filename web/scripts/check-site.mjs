#!/usr/bin/env node
// Smoke check for the built octo site: the landing page, the Clerk sign-in and
// sign-up pages, /connect/, /run/ and /app/, each at 1440x900 and 375x812. Every page load gets
// a fresh browser profile, so no Clerk cookie is ever set beforehand (signed out).
//
//   npm run build && npm run preview            # serves dist/ at http://localhost:4173
//   node scripts/check-site.mjs [baseUrl] [--no-clerk]
//   npm run check -- [baseUrl] [--no-clerk]
//
// --no-clerk is for a build made with VITE_CLERK_PUBLISHABLE_KEY= (empty): every
// auth page must show the fallback, and no page may talk to Clerk.
//
// Prints one PASS or FAIL line per check (INFO lines are notes, not checks).
// Exit code: 0 all passed, 1 a check failed, 2 the check couldn't run (bad
// arguments, no Chrome, no server). Chrome comes from CHROME_PATH or
// /usr/bin/google-chrome-stable.
import { existsSync } from 'node:fs';
import puppeteer from 'puppeteer-core';

const USAGE = 'usage: node scripts/check-site.mjs [baseUrl] [--no-clerk]   (baseUrl defaults to http://localhost:4173)';

const ROUTES = ['/', '/sign-in/', '/sign-up/', '/connect/', '/run/', '/app/'];
const VIEWPORTS = [
  { label: '1440x900', width: 1440, height: 900 },
  { label: '375x812', width: 375, height: 812, isMobile: true, hasTouch: true },
];
const UI_TIMEOUT_MS = 15_000; // a Clerk form, the fallback, or the redirect to sign-in must show up by then
const SETTLE_MS = 1_500; // let a just-mounted form finish rendering before measuring it
const NAV_TIMEOUT_MS = 30_000;
const RUN_TIMEOUT_MS = 5 * 60_000;
const FALLBACK_TEXT = 'Sign-in (or Sign-up) isn’t available right now';
const FALLBACK = /Sign-(?:in|up) isn[’']t available right now/i; // either page's wording, either apostrophe
const SIGNED_IN_COPY = [/(?:^|[^A-Za-z])Hi\s/, /You[’']re in\./];
const AUTH_PAGES = {
  '/sign-in/': { component: 'cl-signIn-root', linksTo: '/sign-up/' },
  '/sign-up/': { component: 'cl-signUp-root', linksTo: '/sign-in/' },
};

// ---------- arguments ----------

const args = process.argv.slice(2);
if (args.includes('--help') || args.includes('-h')) {
  console.log(USAGE);
  process.exit(0);
}
const noClerk = args.includes('--no-clerk');
const unknown = args.filter((a) => a.startsWith('-') && a !== '--no-clerk');
const positional = args.filter((a) => !a.startsWith('-'));
if (unknown.length || positional.length > 1) {
  console.error(`unexpected argument: ${[...unknown, ...positional.slice(1)].join(' ')}\n${USAGE}`);
  process.exit(2);
}
let base;
try {
  base = new URL(positional[0] ?? 'http://localhost:4173');
  if (base.protocol !== 'http:' && base.protocol !== 'https:') throw new Error('not http');
} catch {
  console.error(`not an http(s) URL: ${positional[0]}\n${USAGE}`);
  process.exit(2);
}
const urlFor = (route) => new URL(route, base).href;

// ---------- small helpers ----------

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const secs = (ms) => `${(ms / 1000).toFixed(1)} s`;
const quote = (s, max = 60) => {
  const t = String(s).replace(/\s+/g, ' ').trim();
  return `“${t.length > max ? `${t.slice(0, max - 1)}…` : t}”`;
};
const isClerkHost = (host) => /(^|\.)clerk\.accounts\.dev$/i.test(host) || /(^|\.)clerk\.com$/i.test(host);
// Clerk's dev Frontend API host encodes the publishable key, so mask it (and long ids) in output.
const maskClerkUrl = (u) =>
  `${u.protocol}//${u.hostname
    .replace(/^[^.]+(?=\.clerk\.accounts\.dev$)/i, '<instance>')
    .split('.')
    .map((label) => (label.length > 20 ? '…' : label))
    .join('.')}${u.pathname}`;
const isNavigationAbort = (e) => /ERR_ABORTED|context was destroyed|frame was detached|Navigating frame/i.test(String(e?.message ?? e));

// Status of a same-origin URL as the server answers it (redirects followed), or null.
async function statusOf(url) {
  try {
    const res = await fetch(url, { redirect: 'follow', signal: AbortSignal.timeout(5_000) });
    return res.status;
  } catch {
    return null;
  }
}

// One page load = one fresh browser context (no cookies), with error and Clerk-request capture.
async function openPage(browser, vp) {
  const context = await browser.createBrowserContext();
  const page = await context.newPage();
  page.setDefaultTimeout(NAV_TIMEOUT_MS);
  await page.setViewport({ width: vp.width, height: vp.height, deviceScaleFactor: 1, isMobile: !!vp.isMobile, hasTouch: !!vp.hasTouch });
  const errors = [];
  const clerkRequests = [];
  page.on('console', (msg) => {
    if (msg.type() !== 'error') return;
    const where = msg.location()?.url;
    errors.push(`console error: ${msg.text()}${where ? ` (${where})` : ''}`);
  });
  page.on('pageerror', (err) => errors.push(`uncaught: ${err?.message ?? err}`));
  page.on('request', (req) => {
    try {
      const u = new URL(req.url());
      if (isClerkHost(u.hostname)) clerkRequests.push(`${req.method()} ${maskClerkUrl(u)}`);
    } catch {
      // data: and blob: URLs have no host worth checking
    }
  });
  return { context, page, errors, clerkRequests };
}

// Evaluate in the page, but treat "the page is mid-navigation" as "no answer yet".
async function safeEval(page, fn, ...fnArgs) {
  try {
    return await page.evaluate(fn, ...fnArgs);
  } catch (e) {
    if (isNavigationAbort(e) || /Execution context|Target closed|Session closed/i.test(String(e?.message))) return null;
    throw e;
  }
}

// ---------- in-page probes (run inside the browser) ----------

function h1Probe() {
  const CLERK_EL = '[class^="cl-"], [class*=" cl-"]';
  const clean = (el) => (el.textContent ?? '').replace(/\s+/g, ' ').trim();
  const all = [...document.querySelectorAll('h1')];
  const shown = all.filter((h) => h.checkVisibility());
  return {
    shown: shown.map((h) => ({ text: clean(h), clerk: !!h.closest(CLERK_EL) })),
    hidden: all.length - shown.length,
  };
}

function overflowProbe() {
  const doc = document.documentElement;
  const cw = doc.clientWidth;
  const sw = doc.scrollWidth;
  if (sw <= cw) return { sw, cw, culprits: [] };
  const clipped = (el) => {
    for (let p = el.parentElement; p && p !== document.body && p !== doc; p = p.parentElement) {
      if (getComputedStyle(p).overflowX !== 'visible') return true;
    }
    return false;
  };
  const over = [...document.body.querySelectorAll('*')].filter((el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.right > cw + 0.5 && !clipped(el);
  });
  const leaves = over.filter((el) => !over.some((o) => o !== el && el.contains(o)));
  const name = (el) =>
    el.tagName.toLowerCase() + (el.id ? `#${el.id}` : '') + [...el.classList].slice(0, 2).map((c) => `.${c}`).join('');
  return { sw, cw, culprits: leaves.slice(0, 3).map((el) => `${name(el)} (right edge ${Math.round(el.getBoundingClientRect().right)}px)`) };
}

function authStateProbe(fallbackSource, fallbackFlags) {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && el.checkVisibility();
  };
  const root = [...document.querySelectorAll('.cl-rootBox')].find(visible);
  let clerk = null;
  if (root) clerk = [...root.classList].find((c) => /^cl-[A-Za-z]+-root$/.test(c)) ?? 'cl-rootBox';
  else {
    const any = [...document.querySelectorAll('[class^="cl-"], [class*=" cl-"]')].find(visible);
    if (any) clerk = [...any.classList].find((c) => c.startsWith('cl-'));
  }
  const text = document.body ? document.body.innerText : '';
  const match = text.match(new RegExp(fallbackSource, fallbackFlags));
  return { clerk, fallback: match ? match[0] : null, path: location.pathname, text: text.replace(/\s+/g, ' ').trim().slice(0, 120) };
}

// Installed before the page loads: reports the first signed-in greeting it ever renders.
function watchSignedInCopy(sources) {
  if (window !== window.top || !location.pathname.startsWith('/connect')) return;
  const patterns = sources.map((s) => new RegExp(s));
  let reported = false;
  const scan = () => {
    if (reported || !document.body || typeof window.__octoCheckSawSignedIn !== 'function') return;
    const text = document.body.innerText;
    for (const re of patterns) {
      const m = re.exec(text);
      if (m) {
        reported = true;
        window.__octoCheckSawSignedIn(text.slice(m.index, m.index + 60));
        return;
      }
    }
  };
  new MutationObserver(scan).observe(document, { subtree: true, childList: true, characterData: true, attributes: true });
  addEventListener('DOMContentLoaded', scan);
  addEventListener('load', scan);
}

// ---------- checks shared by pages ----------

async function checkH1(page, add) {
  const info = await page.evaluate(h1Probe);
  const extra = info.hidden ? `; ${info.hidden} more not rendered` : '';
  if (info.shown.length === 1) return add(true, 'h1', `one h1: ${quote(info.shown[0].text)}${extra}`);
  const list = info.shown.map((h) => `${quote(h.text, 40)}${h.clerk ? ' (Clerk’s form title)' : ''}`).join(', ');
  add(false, 'h1', `${info.shown.length} rendered h1 elements${list ? `: ${list}` : ''}${extra}`);
}

async function checkOverflow(page, add) {
  const o = await page.evaluate(overflowProbe);
  if (o.sw <= o.cw) return add(true, 'overflow', `no horizontal scroll (scrollWidth ${o.sw} <= clientWidth ${o.cw})`);
  add(false, 'overflow', `scrolls sideways: scrollWidth ${o.sw} > clientWidth ${o.cw}${o.culprits.length ? `; widest: ${o.culprits.join(', ')}` : ''}`);
}

function checkNoClerkRequests(s, add, why) {
  if (!s.clerkRequests.length) return add(true, 'clerk-requests', `no request to *.clerk.accounts.dev or *.clerk.com (${why})`);
  const shown = [...new Set(s.clerkRequests)];
  add(false, 'clerk-requests', `${s.clerkRequests.length} request(s) to Clerk (${why}): ${shown.slice(0, 3).join(', ')}${shown.length > 3 ? ', …' : ''}`);
}

function noteErrors(s, add) {
  for (const e of [...new Set(s.errors)].slice(0, 5)) add(null, 'errors', e);
}

// Wait up to UI_TIMEOUT_MS for a mounted Clerk component or the fallback text.
async function waitForAuthUi(page) {
  const start = Date.now();
  let state = null;
  while (Date.now() - start < UI_TIMEOUT_MS) {
    state = (await safeEval(page, authStateProbe, FALLBACK.source, FALLBACK.flags)) ?? state;
    if (state && (state.clerk || state.fallback)) {
      const ms = Date.now() - start;
      await sleep(SETTLE_MS);
      state = (await safeEval(page, authStateProbe, FALLBACK.source, FALLBACK.flags)) ?? state;
      return { ...state, ms, timedOut: false };
    }
    await sleep(250);
  }
  return { clerk: null, fallback: null, text: '', ...state, ms: Date.now() - start, timedOut: true };
}

// ---------- page checks ----------

async function checkLanding(browser, vp, add) {
  const s = await openPage(browser, vp);
  try {
    const res = await s.page.goto(urlFor('/'), { waitUntil: 'load', timeout: NAV_TIMEOUT_MS });
    if (!res || res.status() !== 200) return add(false, 'load', `returned HTTP ${res?.status() ?? 'nothing'}`);
    // Let late scripts run, and scroll through once so anything loaded on scroll is caught too.
    await s.page.waitForNetworkIdle({ idleTime: 500, timeout: 10_000 }).catch(() => {});
    await s.page.evaluate(async () => {
      for (let y = 0; y < document.documentElement.scrollHeight; y += innerHeight) {
        scrollTo(0, y);
        await new Promise((r) => setTimeout(r, 100));
      }
      scrollTo(0, 0);
    });
    await s.page.waitForNetworkIdle({ idleTime: 500, timeout: 5_000 }).catch(() => {});
    await sleep(500);

    await checkH1(s.page, add);
    await checkOverflow(s.page, add);

    const links = await s.page.evaluate((routes) => {
      const out = { checked: 0, bad: [] };
      for (const a of document.querySelectorAll('a[href^="/"], a[href^="#"]')) {
        const href = a.getAttribute('href');
        if (href.startsWith('//')) continue; // protocol-relative: another site
        out.checked++;
        const u = new URL(href, location.href);
        if (!routes.includes(u.pathname)) out.bad.push(`${href} (not a page)`);
        else if (u.hash && u.pathname === location.pathname) {
          const id = decodeURIComponent(u.hash.slice(1));
          if (!id || !document.getElementById(id)) out.bad.push(`${href} (no element with that id)`);
        } else if (href === '#') out.bad.push('# (empty anchor)');
      }
      return out;
    }, ROUTES);
    if (links.bad.length) add(false, 'links', `${links.bad.length} of ${links.checked} internal links go nowhere: ${links.bad.slice(0, 5).join(', ')}`);
    else add(true, 'links', `all ${links.checked} internal links point to ${ROUTES.join(' ')} or an id on this page`);

    const demo = await s.page.$('[data-demo]');
    add(!!demo, 'demo', demo ? 'hero demo [data-demo] is on the page' : 'no [data-demo] element: the hero demo is missing');

    checkNoClerkRequests(s, add, 'fresh profile, no Clerk cookie');

    const errs = [...new Set(s.errors)];
    if (errs.length) add(false, 'errors', `${errs.length} console/page error(s): ${errs.slice(0, 3).join(' | ')}`);
    else add(true, 'errors', 'no console errors or uncaught page errors');
  } finally {
    await s.context.close().catch(() => {});
  }
}

async function checkAuthPage(browser, vp, route, add) {
  const { component, linksTo } = AUTH_PAGES[route];
  const s = await openPage(browser, vp);
  try {
    const res = await s.page.goto(urlFor(route), { waitUntil: 'domcontentloaded', timeout: NAV_TIMEOUT_MS });
    if (!res || res.status() !== 200) return add(false, 'load', `returned HTTP ${res?.status() ?? 'nothing'}`);

    const ui = await waitForAuthUi(s.page);
    const fallbackNote = `fallback ${quote(ui.fallback)} shown after ${secs(ui.ms)}`;
    if (ui.timedOut) {
      add(false, 'auth-ui', `neither a Clerk form (.cl-*) nor ${quote(FALLBACK_TEXT)} appeared within ${secs(UI_TIMEOUT_MS)}; page text: ${quote(ui.text || '(empty)', 80)}`);
    } else if (ui.clerk && ui.fallback) {
      add(false, 'auth-ui', `both a Clerk form (.${ui.clerk}) and the fallback text are showing`);
    } else if (noClerk) {
      if (ui.clerk) add(false, 'auth-ui', `Clerk form mounted (.${ui.clerk}) in a --no-clerk run; expected the fallback`);
      else add(true, 'auth-ui', fallbackNote);
    } else if (ui.clerk) {
      const wrong = /-root$/.test(ui.clerk) && ui.clerk !== component;
      add(!wrong, 'auth-ui', wrong ? `mounted .${ui.clerk}, expected .${component}` : `Clerk form mounted (.${ui.clerk}) after ${secs(ui.ms)}`);
    } else {
      add(true, 'auth-ui', `${fallbackNote} (Clerk did not mount)`);
    }

    await checkH1(s.page, add);
    await checkOverflow(s.page, add);

    if (noClerk) {
      checkNoClerkRequests(s, add, '--no-clerk build');
    } else {
      // Clerk's own footer link counts; Clerk writes it without the trailing slash, so accept both
      // spellings and then ask the server whether the link really opens a page.
      const bare = linksTo.replace(/\/$/, '');
      const found = await s.page.evaluate((paths) => {
        const CLERK_EL = '[class^="cl-"], [class*=" cl-"]';
        const out = [];
        for (const a of document.querySelectorAll('a[href]')) {
          const u = new URL(a.href, location.href);
          if (u.origin !== location.origin || !paths.includes(u.pathname) || !a.checkVisibility()) continue;
          out.push({ url: u.origin + u.pathname + u.search, path: u.pathname, clerk: !!a.closest(CLERK_EL), text: (a.textContent ?? '').trim() });
        }
        return out;
      }, [linksTo, bare]);
      if (!found.length) {
        add(false, 'cross-link', `no visible link to ${linksTo} anywhere on the page`);
      } else {
        const checked = [];
        for (const link of found) checked.push({ ...link, status: await statusOf(link.url) });
        const describe = (l) => `${l.path}${l.clerk ? ' (Clerk’s footer link' : ' (page link'}${l.text ? ` ${quote(l.text, 30)}` : ''})`;
        const good = checked.find((l) => l.status === 200);
        if (good) add(true, 'cross-link', `links to ${describe(good)}`);
        else add(false, 'cross-link', `every link to ${linksTo} is broken here: ${checked.map((l) => `${describe(l)} returns HTTP ${l.status ?? 'no answer'}`).join(', ')}`);
      }
    }
    noteErrors(s, add);
  } finally {
    await s.context.close().catch(() => {});
  }
}

// /connect/, /run/ and /app/: signed out, each sends you to sign in or shows the fallback.
async function checkMembersPage(browser, vp, route, add) {
  const s = await openPage(browser, vp);
  try {
    let saw = null;
    await s.page.exposeFunction('__octoCheckSawSignedIn', (snippet) => {
      saw ??= snippet;
    });
    await s.page.evaluateOnNewDocument(watchSignedInCopy, SIGNED_IN_COPY.map((re) => re.source));

    const start = Date.now();
    let res = null;
    try {
      res = await s.page.goto(urlFor(route), { waitUntil: 'domcontentloaded', timeout: NAV_TIMEOUT_MS });
    } catch (e) {
      if (!isNavigationAbort(e)) throw e; // a redirect that beats DOMContentLoaded is fine
    }
    if (res && res.status() !== 200) return add(false, 'load', `returned HTTP ${res.status()}`);

    let outcome = null;
    let state = null;
    while (Date.now() - start < UI_TIMEOUT_MS) {
      const path = new URL(s.page.url()).pathname;
      if (path.startsWith('/sign-in/')) {
        outcome = { kind: 'redirect', ms: Date.now() - start, path };
        break;
      }
      state = (await safeEval(s.page, authStateProbe, FALLBACK.source, FALLBACK.flags)) ?? state;
      if (state?.fallback && state.path.startsWith(route.slice(0, -1))) {
        outcome = { kind: 'fallback', ms: Date.now() - start };
        break;
      }
      await sleep(250);
    }
    if (outcome?.kind === 'fallback') await sleep(SETTLE_MS); // give a late greeting the chance to show

    const finalPath = new URL(s.page.url()).pathname;
    if (!outcome) {
      add(false, 'signed-out', `in ${secs(UI_TIMEOUT_MS)} it neither went to /sign-in/ nor showed the fallback; now on ${finalPath}, text: ${quote(state?.text || '(empty)', 80)}`);
    } else if (outcome.kind === 'redirect') {
      if (noClerk) add(false, 'signed-out', `went to ${outcome.path} after ${secs(outcome.ms)} in a --no-clerk run; expected the fallback on ${route}`);
      else add(true, 'signed-out', `sent to ${outcome.path} after ${secs(outcome.ms)}`);
    } else {
      add(true, 'signed-out', `fallback ${quote(state.fallback)} shown on ${route} after ${secs(outcome.ms)}${noClerk ? '' : ' (no redirect to sign-in)'}`);
    }

    if (saw) add(false, 'signed-in-copy', `showed signed-in copy while signed out: ${quote(saw)}`);
    else add(true, 'signed-in-copy', 'never showed “Hi ” or “You’re in.” while signed out');

    // When the page stays put (the fallback), it is a page people read, so hold it to the same rules.
    if (finalPath.startsWith(route.slice(0, -1))) {
      await checkH1(s.page, add);
      await checkOverflow(s.page, add);
    }
    if (noClerk) checkNoClerkRequests(s, add, '--no-clerk build');
    noteErrors(s, add);
  } finally {
    await s.context.close().catch(() => {});
  }
}

// ---------- run ----------

const chrome = process.env.CHROME_PATH || '/usr/bin/google-chrome-stable';
if (!existsSync(chrome)) {
  console.error(`no Chrome at ${chrome}; set CHROME_PATH to a Chrome or Chromium binary`);
  process.exit(2);
}
if ((await statusOf(urlFor('/'))) === null) {
  console.error(`no response from ${base.origin}; build and serve the site first: npm run build && npm run preview`);
  process.exit(2);
}

console.log(`octo site check: ${base.origin}  ${noClerk ? '(--no-clerk: expecting the fallback and no Clerk requests)' : '(Clerk configured)'}`);
let browser = null;
let passed = 0;
let failed = 0;
const shutdown = async (code, message) => {
  if (message) console.log(message);
  await browser?.close().catch(() => {});
  process.exit(code);
};
process.on('SIGINT', () => shutdown(130, 'interrupted'));
process.on('SIGTERM', () => shutdown(143, 'terminated'));
setTimeout(() => shutdown(1, `FAIL  run: still going after ${RUN_TIMEOUT_MS / 60_000} min, gave up`), RUN_TIMEOUT_MS).unref();

try {
  browser = await puppeteer.launch({ executablePath: chrome, headless: true, protocolTimeout: 60_000 });
  const pageChecks = {
    '/': (vp, add) => checkLanding(browser, vp, add),
    '/sign-in/': (vp, add) => checkAuthPage(browser, vp, '/sign-in/', add),
    '/sign-up/': (vp, add) => checkAuthPage(browser, vp, '/sign-up/', add),
    '/connect/': (vp, add) => checkMembersPage(browser, vp, '/connect/', add),
    '/run/': (vp, add) => checkMembersPage(browser, vp, '/run/', add),
    '/app/': (vp, add) => checkMembersPage(browser, vp, '/app/', add),
  };
  for (const route of ROUTES) {
    // Both viewports load in parallel; lines print in a fixed order once both are done.
    const batches = await Promise.all(
      VIEWPORTS.map(async (vp) => {
        const lines = [];
        const add = (ok, name, reason) => lines.push({ ok, name, reason });
        try {
          await pageChecks[route](vp, add);
        } catch (e) {
          add(false, 'run', `could not finish checking this page: ${String(e?.message ?? e).split('\n')[0]}`);
        }
        return { vp, lines };
      }),
    );
    for (const { vp, lines } of batches) {
      for (const { ok, name, reason } of lines) {
        if (ok === true) passed++;
        else if (ok === false) failed++;
        const status = ok === null ? 'INFO' : ok ? 'PASS' : 'FAIL';
        console.log(`${status}  ${vp.label.padEnd(8)}  ${route.padEnd(9)}  ${name}: ${reason}`);
      }
    }
  }
} catch (e) {
  failed++;
  console.log(`FAIL  run: ${String(e?.message ?? e).split('\n')[0]}`);
} finally {
  await browser?.close().catch(() => {});
}
console.log(`\n${passed + failed} checks: ${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
