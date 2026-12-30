// What octo's backend says about the latest check, and how to ask for one.
// Used by /connect/ (setup), /run/ (watching) and /app/ (the map, from app.ts). Everything in here that came from
// the app or a model is untrusted: put it on the page as text, never as markup.

const CHECK_URL = '/backend/v1/connections/me/check';
const SETUP_URL = '/backend/v1/connections/me/setup';

export type Activity = {
  seq: number;
  at: string;
  kind: string;
  text: string;
  detail: string | null;
  goal: number | null;
  finding_id: string | null;
  outcome: string | null;
  has_picture: boolean;
  page: string | null;
  point: [number, number] | null;
  name: string | null;
  role: string | null;
  model: string | null;
  took_ms: number | null;
  tokens: number | null;
};
export type Finding = {
  id: string;
  title: string;
  steps: string[];
  expected: string;
  actual: string;
  status: string;
  reason: string | null;
  question?: string | null;
  pr_number: number | null;
  pr_url: string | null;
};
export type Result = {
  status: string;
  reason: string | null;
  pages_seen: number;
  goals_tried: string[];
  flows_working: number;
  findings: Finding[];
  retry_at: string | null;
  kind?: 'explore' | 'repeat';
  outcomes?: { outcome: string }[];
};
export type Check = {
  run_id: string;
  repo: string;
  stage: string;
  result: Result | null;
  activity?: Activity[];
  github_url?: string | null;
  kind?: 'explore' | 'repeat';
};
export type Setup = { path: string; content: string; url: string };
/** Whether the repo's workflow file lets octo work. `update`: it can't see pushes yet. */
export type AppSetup = Setup & { state: 'ready' | 'update' | 'missing'; allowance?: Allowance | null };
/** How many checks a person may still ask for this month. `again_on` is a date in UTC. */
export type Allowance = { limit: number; left: number; again_on: string };
export type Token = () => Promise<string | null>;
export type Answer =
  | { kind: 'check'; check: Check | null }
  | { kind: 'setup'; setup: Setup }
  | { kind: 'not_connected' }
  | { kind: 'used_up'; allowance: Allowance }
  // `passing` problems may be gone a moment later, for example while octo restarts.
  | { kind: 'problem'; message: string; passing: boolean };

/** `runId` asks for that check of the repo; without it, the latest one a person started. */
export async function askCheck(token: Token, method: 'GET' | 'POST' = 'GET', after = 0, runId: string | null = null): Promise<Answer> {
  const problem = (message: string, passing = false): Answer => ({ kind: 'problem', message, passing });
  try {
    const value = await token();
    if (!value) return problem('Your sign-in ended. Reload this page to sign in again.');
    const res = await fetch(method === 'GET' ? `${CHECK_URL}?after=${after}${runId ? `&run_id=${encodeURIComponent(runId)}` : ''}` : CHECK_URL, {
      method,
      headers: { Authorization: `Bearer ${value}` },
      cache: 'no-store',
    });
    if (res.ok) return { kind: 'check', check: (await res.json()) as Check | null };
    if (res.status === 409) {
      const { detail } = (await res.json()) as { detail: Setup & { reason: string } };
      if (detail.reason === 'setup_needed' && detail.url.startsWith('https://github.com/')) return { kind: 'setup', setup: detail };
    }
    if (res.status === 404) return { kind: 'not_connected' };
    if (res.status === 403) return problem('octo can’t open this repo any more. Give it access again on GitHub, or connect a different repo.');
    if (res.status === 429) {
      const { detail } = (await res.json()) as { detail: unknown };
      if (typeof detail === 'object' && detail !== null && 'again_on' in detail) return { kind: 'used_up', allowance: detail as Allowance };
    }
    if (res.status === 429) return problem('octo has tried your app as often as it can today. Come back tomorrow.');
    return problem('octo can’t try apps right now. Try again later.', res.status >= 500);
  } catch {
    return problem('We couldn’t reach octo. Try again in a minute.', true);
  }
}

/** Null when it can't be told: the pages then say nothing about it. */
export async function askSetup(token: Token): Promise<AppSetup | null> {
  try {
    const value = await token();
    if (!value) return null;
    const res = await fetch(SETUP_URL, { headers: { Authorization: `Bearer ${value}` }, cache: 'no-store' });
    if (!res.ok) return null;
    const setup = (await res.json()) as AppSetup;
    return setup.state === 'ready' || setup.url.startsWith('https://github.com/') ? setup : null;
  } catch {
    return null;
  }
}

export async function fetchPicture(token: Token, runId: string, seq: number): Promise<Blob | null> {
  const value = await token();
  if (!value) return null;
  const res = await fetch(`${CHECK_URL}/pictures/${seq}?run_id=${encodeURIComponent(runId)}`, {
    headers: { Authorization: `Bearer ${value}` },
    cache: 'no-store',
  });
  return res.ok ? await res.blob() : null;
}

export function isReal(finding: Finding): boolean {
  return finding.status === 'fixed' || finding.status === 'confirmed';
}

export function count(number: number, one: string, many = `${one}s`): string {
  return `${number.toLocaleString('en')} ${number === 1 ? one : many}`;
}

function repeatOf(outcomes: { outcome: string }[]): string {
  const broke = outcomes.filter((item) => item.outcome === 'broke').length;
  const works = outcomes.filter((item) => item.outcome === 'works' || item.outcome === 'changed').length;
  const did = `octo did ${count(outcomes.length, 'thing')} people do again.`;
  if (broke) return `${did} ${broke} broke.`;
  if (works === outcomes.length) return `${did} ${works === 1 ? 'It still works.' : 'All still work.'}`;
  return `${did} ${works} still ${works === 1 ? 'works' : 'work'}.`;
}

/** Where people ask for more checks. Public, and needs only the GitHub account they already use here. */
export const ASK_FOR_MORE = `https://github.com/Anchal-T/octo/issues/new?title=${encodeURIComponent('More checks, please')}&body=${encodeURIComponent('My GitHub username and the repo I connected:\n\nWhat I am building:\n')}`;

export function usedUp({ limit, again_on }: Allowance): string {
  const day = new Date(`${again_on}T00:00:00Z`).toLocaleDateString('en', { month: 'long', day: 'numeric', timeZone: 'UTC' });
  return `This month’s ${count(limit, 'check')} ${limit === 1 ? 'is' : 'are'} used up. You get more on ${day}. Need one sooner? Ask Anchal, who makes octo.`;
}

export function checksLeft({ limit, left }: Allowance): string {
  return left ? `${left} of ${count(limit, 'check')} left this month.` : '';
}

/** The whole check in one sentence. */
export function outcomeOf(result: Result): string {
  const things = count(result.goals_tried.length, 'thing');
  const real = result.findings.filter(isReal);
  const fixed = real.filter((item) => item.pr_url).length;
  const unfinished = result.findings.filter((item) => item.status === 'unfinished').length;
  const questions = unfinished ? ` ${count(unfinished, 'thing isn’t', 'things aren’t')} finished and ${unfinished === 1 ? 'needs' : 'need'} an answer from you.` : '';
  switch (result.status) {
    case 'completed':
      if (result.kind === 'repeat') return repeatOf(result.outcomes ?? []);
      if (!real.length) return `octo tried ${things} in your app and found nothing broken.${questions}`;
      return `octo tried ${things} in your app and found ${count(real.length, 'problem')}. ${fixed ? `${count(fixed, 'fix', 'fixes')} ready for you.` : 'None are fixed yet.'}${questions}`;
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
