"""Check an app in a folder on this machine, with no GitHub and no Restate.

    python -m services.workflow.app.appcheck.local path/to/app --flow "add a recipe"

It prints what it found and writes each fix as a .patch file. The folder
itself is never changed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

from agentteam_common import Settings
from agentteam_contracts import (
    AppCheckResult,
    EventWrite,
    ModelCallRequest,
    ModelOutcome,
)

from ..sandbox import DockerSandbox
from .bench import AppBench, git
from .launch import TOOLS_IMAGE, AppProcess
from .repair import Fix
from .run import Limits, run_app_check

MAX_WAIT_S = 120.0


class LocalJournal:
    """Runs every step once. There is nothing to resume, so nothing is stored."""

    def __init__(self, model: Callable[[ModelCallRequest], ModelOutcome], say: Callable[[str], None]) -> None:
        self.model = model
        self.say = say

    async def call_model(self, name: str, request: ModelCallRequest) -> tuple[ModelOutcome, str]:
        for _ in range(3):
            outcome = self.model(request)
            if outcome.outcome != "throttled" or (outcome.retry_in or 0) > MAX_WAIT_S:
                break
            await asyncio.sleep(outcome.retry_in or 1)
        self.say(f"  {name}: {(outcome.text or outcome.outcome).strip()[:300]}")
        return outcome, outcome.provider or ""

    async def run_step(self, name: str, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        started = time.monotonic()
        result = await asyncio.to_thread(fn, *args, **kwargs)
        self.say(f"  {name} ({time.monotonic() - started:.1f}s)")
        return result

    async def record_event(self, name: str, event: EventWrite) -> str:
        return event.idempotency_key


def copy_source(folder: Path, target: Path) -> None:
    """Copy what git would ship, so local secrets and installs stay behind."""
    listed = git(folder, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in filter(None, listed.split("\0")):
        source = folder / name
        if source.is_symlink() or not source.is_file():
            continue
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_bytes(source.read_bytes())
        (target / name).chmod(source.stat().st_mode & 0o777)


async def check_folder(
    folder: Path,
    *,
    model: Callable[[ModelCallRequest], ModelOutcome],
    flows: list[str],
    out: Path,
    limits: Limits | None = None,
    build_network: str = "",
    say: Callable[[str], None] = lambda _line: None,
) -> AppCheckResult:
    run_id = f"local-{uuid.uuid4().hex[:8]}"
    bench = AppBench(
        f"octo-{run_id}",
        Path(tempfile.mkdtemp(prefix="octo-check-")),
        partial(copy_source, folder.resolve()),
        launcher=partial(AppProcess, build_network=build_network),
    )

    async def save_patch(finding: dict[str, Any], fix: Fix, body: str) -> dict[str, Any]:
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{finding['id']}.patch").write_text(fix.patch, encoding="utf-8")
        (out / f"{finding['id']}.md").write_text(f"# {finding['title']}\n\n{body}", encoding="utf-8")
        return {}

    try:
        return await run_app_check(
            journal=LocalJournal(model, say),
            bench=bench,
            sandbox=lambda commit: DockerSandbox(image=TOOLS_IMAGE, repo_path=bench.repo(), base_commit=commit),
            run_id=run_id,
            repo=f"local/{folder.resolve().name}",
            flows=flows,
            limits=limits or Limits(),
            open_pr=save_patch,
            on_stage=lambda stage: say(f"== {stage}"),
        )
    finally:
        bench.close()


def _model_client() -> Callable[[ModelCallRequest], ModelOutcome]:
    import httpx

    from ..models import Ledger, ModelClient, Store

    settings = Settings.from_env()
    store = Store(settings)
    client = ModelClient(
        settings=settings, ledger=Ledger(settings, store), store=store,
        http=httpx.Client(), now=lambda: datetime.now(UTC),
    )
    return client.call


def main() -> int:
    parser = argparse.ArgumentParser(description="Use an app like a person would, and fix what's broken.")
    parser.add_argument("folder", type=Path)
    parser.add_argument("--flow", action="append", default=[], help="something to try, in your own words (repeatable)")
    parser.add_argument("--goals", type=int, default=Limits.goals)
    parser.add_argument("--out", type=Path, default=Path("octo-findings"))
    parser.add_argument("--build-network", default="", help="Docker network for installing the app, such as host")
    options = parser.parse_args()
    if not (options.folder / ".git").exists():
        parser.error(f"{options.folder} is not a git repository")
    result = asyncio.run(
        check_folder(
            options.folder, model=_model_client(), flows=options.flow, out=options.out,
            limits=Limits(goals=options.goals), build_network=options.build_network,
            say=lambda line: print(line, file=sys.stderr, flush=True),
        )
    )
    print(result.model_dump_json(indent=2, exclude={"findings": {"__all__": {"patch"}}}))
    return 0 if result.status == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
