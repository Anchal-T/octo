<p>
  <a href="https://octo-frontend-tawny.vercel.app"><picture>
    <source media="(prefers-color-scheme: dark)" srcset=".github/assets/banner-dark.png">
    <img alt="octo. You built it. octo keeps it working." src=".github/assets/banner-light.png" width="100%">
  </picture></a>
</p>

octo opens your app in a browser and uses it like a person would. When something doesn't work, it proves the bug on a fresh copy, writes a fix, tries the same steps again, and opens a draft pull request. You decide what gets merged.

**[Try it on your app](https://octo-frontend-tawny.vercel.app/connect/)** or [see a pull request it opened](https://github.com/Anchal-T/pour-and-view/pull/1).

## A bug octo found by itself

In a small drinks shop, octo filled in the contact form and pressed **Send Message**. Nothing happened: no message, no error. Nobody had reported it.

| Before the fix | After the fix |
| --- | --- |
| <img alt="The filled-in contact form after pressing Send Message. Nothing has changed." src=".github/assets/contact-form-before.png" width="440"> | <img alt="The same form after the fix. It is empty again and a note says: Message sent. Thank you for getting in touch!" src=".github/assets/contact-form-after.png" width="440"> |

The button wasn't connected to anything. octo saw it fail 3 times out of 3, each on a fresh copy, then connected it in [pull request #1](https://github.com/Anchal-T/pour-and-view/pull/1). In the same check it found that **Add to Cart** did nothing either, and fixed that in [#2](https://github.com/Anchal-T/pour-and-view/pull/2).

<sub>These pictures were taken by repeating octo's steps on the app with and without its fix.</sub>

## What happens in a check

1. **Build a private copy.** octo works out how your app starts, or reads it from an [`octo.yaml`](#if-octo-cant-start-your-app).
2. **Use it.** It picks a few things people would come to do and tries them in a real browser.
3. **Prove the problem.** The same steps must fail 3 times, each on a fresh copy.
4. **Question it.** A separate review asks whether this is really a bug or how the app is meant to work.
5. **Fix it and try again.** The failing steps must now work, and so must the other things octo did.
6. **Open a draft pull request** with the steps, the cause, the change and the proof.

### After every push

octo remembers the steps that worked and repeats them on each push and pull request. If nothing broke, no AI is used.

If something did break, octo checks that it still works on the older commit, then searches the commits in between to name the one that broke it. When it can't be sure, it says so and blames nobody.

## Put it on your app

1. Sign in at [octo's website](https://octo-frontend-tawny.vercel.app/connect/) and connect a GitHub repo.
2. Add the one workflow file it shows you.
3. Start a check and watch each step as it happens.

Checks run as a GitHub Actions job in your own repo, which is free for public repos. You get 3 checks a month. A check that can't start your app doesn't count. Need more? [Ask here](https://github.com/Anchal-T/octo/issues/new?title=More%20checks%2C%20please).

### If octo can't start your app

Add an `octo.yaml` at the top of your repo. Every line is optional.

```yaml
install: npm ci
start: npm run dev
port: 5173
flows:
  - add a recipe and find it again
notes: The sign-in page accepts any email in development.
```

## What octo can and can't do

- It never changes your main branch. Fixes arrive as draft pull requests.
- The copy it tests has no internet access while it runs. Installing and building it does.
- Parts of your code and pages are sent to an AI model, so don't connect a repo with secrets in it.
- What your app *should* do is octo's judgement. Read the pull request before you merge it.

## How it's built

```mermaid
flowchart LR
    start["A push, a pull request<br/>or a check you start"] --> job["GitHub Actions job<br/>in your repo"]
    job <--> octo["octo's backend"]
    job --> app["Private copy of your app<br/>and a browser"]
    octo --> pr["Draft pull request,<br/>comment and status"]
    octo --> models["AI models"]
```

The job has no GitHub write access and holds no secrets. It proves which repo it runs in with a token GitHub signs, and only the backend can open pull requests.

| Folder | What it does |
| --- | --- |
| [`services/workflow`](services/workflow) | Runs the checks and fixes, and calls the AI models. App checks are in [`app/appcheck`](services/workflow/app/appcheck). |
| [`services/github`](services/github) | Everything that touches GitHub: connected repos, checks, comments and pull requests. |
| [`services/memory`](services/memory) | Remembers facts about a codebase and the commits they are true for. |
| [`services/gateway`](services/gateway) | A read-only public feed of octo's work. |
| [`packages`](packages) | The request and response shapes and helpers the services share. |
| [`web`](web) | The website, with [its own README](web/README.md). |
| [`eval`](eval) | Replays and measurements. |

Python, FastAPI, [Restate](https://restate.dev) for work that survives a crash, [XTDB](https://xtdb.com) and Postgres for storage, Docker, and TypeScript with Vite for the website.

### The research question

Agents that remember a codebase can act on things that are no longer true. octo ties each fact to the commits it holds for, so a fact stops applying on the branch where the code changed.

In a replay of 430 commits of sqlparse with planted facts, this returned **0 out-of-date facts out of 254**. Memory that only knew the time returned 2,563 out of 2,837. That test covers looking facts up, not fixing bugs: in a small live trial of two issues, memory made no difference to the result. [Read the method and its limits.](eval/results/stale-facts-2026-11-15.md)

## Run it on your own machine

You need Python 3.11 or newer, [uv](https://docs.astral.sh/uv/) and Docker.

```bash
git clone https://github.com/Anchal-T/octo && cd octo
uv sync --all-packages
docker build -t octo-tools:1 -f deploy/tools.Dockerfile deploy
cp .env.example .env    # then add a model key

uv run --env-file .env python -m services.workflow.app.appcheck.local path/to/app --flow "add a recipe"
```

Fixes are saved as patches in `octo-findings`, and your app's folder is left alone. `path/to/app` must be a git repository.

To run the tests:

```bash
uv run pytest packages services/github
```

## Status

octo is young. Full checks have run on GitHub and opened the two pull requests above. Repeating steps after every push is new: it passes its tests with a real app and browser, but hasn't run on a live push yet.

Built by [Anchal Tandekar](https://github.com/Anchal-T). Free to use under the [MIT licence](LICENSE).
