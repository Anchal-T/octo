// What octo's backend says about the latest check, and how to ask for one.
// Used by /connect/ (setup) and /run/ (watching). Everything in here that came from
// the app or a model is untrusted: put it on the page as text, never as markup.

const CHECK_URL = '/backend/v1/connections/me/check';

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
};
export type Check = {
  run_id: string;
  repo: string;
  stage: string;
  result: Result | null;
  activity?: Activity[];
  github_url?: string | null;
};
export type Setup = { path: string; content: string; url: string };
export type Token = () => Promise<string | null>;
export type Answer =
  | { kind: 'check'; check: Check | null }
  | { kind: 'setup'; setup: Setup }
  | { kind: 'not_connected' }
  // `passing` problems may be gone a moment later, for example while octo restarts.
  | { kind: 'problem'; message: string; passing: boolean };

export async function askCheck(token: Token, method: 'GET' | 'POST' = 'GET', after = 0): Promise<Answer> {
  const problem = (message: string, passing = false): Answer => ({ kind: 'problem', message, passing });
  try {
    const value = await token();
    if (!value) return problem('Your sign-in ended. Reload this page to sign in again.');
    const res = await fetch(method === 'GET' ? `${CHECK_URL}?after=${after}` : CHECK_URL, {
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
    if (res.status === 429) return problem('octo has tried your app as often as it can today. Come back tomorrow.');
    return problem('octo can’t try apps right now. Try again later.', res.status >= 500);
  } catch {
    return problem('We couldn’t reach octo. Try again in a minute.', true);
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

/** The whole check in one sentence. */
export function outcomeOf(result: Result): string {
  const things = count(result.goals_tried.length, 'thing');
  const real = result.findings.filter(isReal);
  const fixed = real.filter((item) => item.pr_url).length;
  const unfinished = result.findings.filter((item) => item.status === 'unfinished').length;
  const questions = unfinished ? ` ${count(unfinished, 'thing isn’t', 'things aren’t')} finished and ${unfinished === 1 ? 'needs' : 'need'} an answer from you.` : '';
  switch (result.status) {
    case 'completed':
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
