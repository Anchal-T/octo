"""Run one app check on a GitHub Actions machine, in the repo being checked.

    python -m services.workflow.app.appcheck.on_github path/to/app

`.github/workflows/app-check.yml` calls this. The app is built and used here. The
models and the pull request are reached through octo's backend, which knows this run
by the identity token GitHub signs for it. There is no other credential on this machine.

Anyone can read the log of a public repo's run, so it says how far the check is and
never what it found.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import os
import queue
import re
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
from agentteam_contracts import (
    AppCheckActivity,
    AppCheckActivityBatch,
    AppCheckActivityUpload,
    AppCheckResult,
    AppCheckStart,
    GithubWriteOutcome,
    ModelCallRequest,
    ModelOutcome,
)

from ..sandbox import DockerSandbox
from .bench import AppBench, git
from .launch import TOOLS_IMAGE
from .local import MAX_WAIT_S, LocalJournal, copy_source
from .offer import pull_request
from .repair import Fix
from .run import Limits, run_app_check
from .story import Story

AUDIENCE = "octo"
TOKEN_REUSE_S = 120.0  # GitHub's identity tokens live for a few minutes
MODEL_TIMEOUT_S = 660.0
RETRY_WAITS_S = (2.0, 5.0, 15.0, 45.0)
STORY_EVERY_S = 2.0
STORY_BATCH = 50
STORY_BATCH_CHARS = 1_200_000  # the backend takes 2 MB at a time


def say(line: str) -> None:
    print(line, flush=True)


class BackendError(RuntimeError):
    """octo's backend refused, or stayed away. The message is safe to print."""


class Backend:
    def __init__(
        self,
        run_id: str,
        *,
        http: httpx.Client,
        base_url: str,
        token_url: str,
        token_secret: str,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._run = f"{base_url.rstrip('/')}/v1/runner/{run_id}"
        self._http = http
        self._token_url = token_url
        self._token_secret = token_secret
        self._sleep = sleep
        self._clock = clock
        self._token: tuple[str, float] | None = None

    def _identity(self) -> str:
        if self._token is None or self._clock() - self._token[1] > TOKEN_REUSE_S:
            response = self._http.get(
                self._token_url,
                params={"audience": AUDIENCE},
                headers={"Authorization": f"Bearer {self._token_secret}"},
                timeout=30,
            )
            response.raise_for_status()
            self._token = (response.json()["value"], self._clock())
        return self._token[0]

    def _send(self, method: str, path: str, body: Any = None, *, timeout: float = 90,
              waits: tuple[float, ...] = RETRY_WAITS_S) -> httpx.Response:
        """Every route may be asked twice: each call names what it is about."""
        problem = ""
        for wait in (*waits, None):
            try:
                response = self._http.request(
                    method, f"{self._run}/{path}", json=body, timeout=timeout,
                    headers={"Authorization": f"Bearer {self._identity()}"},
                )
                if response.is_success:
                    return response
                problem = f"octo's backend answered {response.status_code} to {path.partition('/')[0]}"
                if response.status_code < 500:
                    raise BackendError(problem)
            except httpx.HTTPError as error:
                problem = f"octo's backend could not be reached ({type(error).__name__})"
            if wait is not None:
                self._sleep(wait)
        raise BackendError(problem)

    def start(self) -> AppCheckStart:
        return AppCheckStart.model_validate(self._send("POST", "start").json())

    def stage(self, stage: str) -> None:
        self._send("POST", "stage", {"stage": stage})

    def activity(self, items: list[AppCheckActivityUpload]) -> None:
        body = AppCheckActivityBatch(items=items).model_dump(mode="json")
        self._send("POST", "activity", body, timeout=20, waits=(2.0,))

    def call_model(self, request: ModelCallRequest) -> ModelOutcome:
        answer = self._send("POST", "model", request.model_dump(mode="json"), timeout=MODEL_TIMEOUT_S)
        return ModelOutcome.model_validate(answer.json())

    def offer(self, finding_id: str) -> dict[str, Any] | None:
        offer = self._send("GET", f"offers/{finding_id}").json()
        return offer if offer["pr_number"] else None

    def open_pr(self, body: dict[str, Any]) -> GithubWriteOutcome:
        for _ in range(3):
            outcome = GithubWriteOutcome.model_validate(self._send("POST", "prs", body).json())
            if outcome.outcome != "throttled" or outcome.retry_in is None or outcome.retry_in > MAX_WAIT_S:
                break
            self._sleep(outcome.retry_in)
        return outcome

    def finish(self, result: AppCheckResult) -> None:
        self._send("POST", "finish", result.model_dump(mode="json"))


def _size(item: AppCheckActivityUpload) -> int:
    return len(item.picture or "") + 6 * len(item.detail or "")  # at worst, one character is six in JSON


class StorySender:
    """Sends what octo does from a thread of its own, so the check never waits for it.

    What can't be sent is dropped: the result matters, and it goes another way.
    """

    def __init__(self, send: Callable[[list[AppCheckActivityUpload]], None], *, every_s: float = STORY_EVERY_S) -> None:
        self._send = send
        self._every_s = every_s
        self._waiting: queue.SimpleQueue[AppCheckActivityUpload | None] = queue.SimpleQueue()
        self._closing = threading.Event()
        self._thread = threading.Thread(target=self._run, name="octo-story", daemon=True)
        self._thread.start()

    def tell(self, activity: AppCheckActivity, picture: bytes | None) -> None:
        encoded = base64.b64encode(picture).decode() if picture else None
        self._waiting.put(AppCheckActivityUpload(**activity.model_dump(), picture=encoded))

    def close(self, timeout_s: float = 30.0) -> None:
        self._closing.set()
        self._waiting.put(None)
        self._thread.join(timeout_s)

    def _run(self) -> None:
        while (first := self._waiting.get()) is not None:
            self._closing.wait(self._every_s)
            batch, size = [first], _size(first)
            while len(batch) < STORY_BATCH and size < STORY_BATCH_CHARS:
                try:
                    item = self._waiting.get_nowait()
                except queue.Empty:
                    break
                if item is None:
                    self._waiting.put(None)  # for the outer loop
                    break
                batch.append(item)
                size += _size(item)
            try:
                self._send(batch)
            except Exception as error:  # noqa: BLE001 - see above
                say(f"some progress was not shown ({type(error).__name__})")


class GithubJournal(LocalJournal):
    """Asks the models without holding up the rest of the check."""

    def __init__(self, backend: Backend, story: Story) -> None:
        super().__init__(backend.call_model, lambda _line: None)
        self.story = story

    async def call_model(self, name: str, request: ModelCallRequest) -> tuple[ModelOutcome, str]:
        started = time.monotonic()
        answered = await super().call_model(name, request)
        say(f"asked the {request.role}: {answered[0].outcome}")
        await self.story.model(name, request, answered[0], time.monotonic() - started)
        return answered

    async def run_step(self, name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        result = await super().run_step(name, fn, *args, **kwargs)
        await self.story.tool(name, kwargs, result, time.monotonic() - started)
        return result


async def check(folder: Path, backend: Backend, *, launcher: Callable[..., Any] | None = None,
                sandbox: Callable[[AppBench, str], Any] | None = None, limits: Limits | None = None) -> AppCheckResult:
    start = backend.start()
    base_commit = git(folder.resolve(), "-c", "safe.directory=*", "rev-parse", "HEAD").strip()
    bench = AppBench(
        f"octo-{start.run_id}",
        Path(tempfile.mkdtemp(prefix="octo-check-")),
        partial(copy_source, folder.resolve()),
        **({"launcher": launcher} if launcher else {}),
    )

    def on_stage(stage: str) -> None:
        say(f"== {stage}")
        if stage != "done":  # `finish` says so, with the result
            backend.stage(stage)

    async def open_pr(finding: dict[str, Any], fix: Fix, body: str) -> dict[str, Any]:
        request = pull_request(
            start.run_id, finding, fix, body, base_commit=base_commit, base_branch=start.default_branch
        )
        try:
            opened = await asyncio.to_thread(backend.open_pr, request.model_dump(mode="json"))
        except BackendError:
            opened = None
        if opened is None or not opened.html_url:
            # The other findings are still worth reporting.
            return {"reason": "octo has a fix, but GitHub refused the pull request"}
        return {"pr_number": opened.pr_number, "pr_url": opened.html_url}

    async def find_offer(finding: dict[str, Any]) -> dict[str, Any] | None:
        return await asyncio.to_thread(backend.offer, finding["id"])

    def new_sandbox(commit: str) -> Any:
        if sandbox:
            return sandbox(bench, commit)
        return DockerSandbox(image=TOOLS_IMAGE, repo_path=bench.repo(), base_commit=commit)

    sender = StorySender(backend.activity)
    story = Story(sender.tell)
    try:
        return await run_app_check(
            journal=GithubJournal(backend, story), bench=bench, sandbox=new_sandbox, run_id=start.run_id,
            repo=start.repo, flows=start.flows, limits=limits or Limits(), open_pr=open_pr,
            find_offer=find_offer, on_stage=on_stage, story=story,
        )
    finally:
        await asyncio.to_thread(sender.close)
        await asyncio.to_thread(bench.close)


def run(folder: Path, run_id: str, backend: Backend, **options: Any) -> int:
    try:
        result = asyncio.run(check(folder, backend, **options))
    except Exception as error:  # noqa: BLE001 - whatever happened, the owner must be told
        # The message could quote the app, so only the kind and the place are logged.
        where = "".join(traceback.format_tb(error.__traceback__))
        say(f"octo stopped: {error if isinstance(error, BackendError) else type(error).__name__}\n{where}")
        result = AppCheckResult(run_id=run_id, repo="", status="failed", reason="octo hit a problem of its own")
    try:
        backend.finish(result)
    except (BackendError, httpx.HTTPError) as error:
        say(f"octo could not report the result: {error}")
        return 1
    say(f"finished: {result.status}. See the result on octo's website")
    # An app that would not start is an answer, not a broken workflow.
    return 1 if result.status == "failed" else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    folder = parser.parse_args().folder
    # Taken out of the environment, so that nothing started from here inherits them.
    settings = {
        name: os.environ.pop(name, "")
        for name in ("OCTO_RUN_ID", "OCTO_BACKEND", "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    }
    missing = [name for name, value in settings.items() if not value]
    if missing:
        say(f"not set: {', '.join(missing)}")
        return 2
    run_id = settings["OCTO_RUN_ID"]
    if re.fullmatch(r"[a-z0-9][a-z0-9-]{2,39}", run_id) is None:
        say("OCTO_RUN_ID is not a check id")
        return 2
    with httpx.Client() as http:
        backend = Backend(
            run_id, http=http, base_url=settings["OCTO_BACKEND"],
            token_url=settings["ACTIONS_ID_TOKEN_REQUEST_URL"],
            token_secret=settings["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
        )
        return run(folder, run_id, backend)


if __name__ == "__main__":
    sys.exit(main())
