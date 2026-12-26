"""What octo does in an app, told as it happens, for the person who owns the app.

A check works the same without it. Nothing that goes wrong here may reach the check.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from agentteam_contracts import AppCheckActivity, ModelCallRequest, ModelOutcome

from ..repo_actions import parse_raw_action
from ..roles import _decode_json_object
from .bench import describe_step

logger = logging.getLogger(__name__)

TEXT_LIMIT = 400
DETAIL_LIMIT = 4000
JOURNAL_LIMIT = 450
# The backend takes a little more than this. The rest is kept free for what was found.
STEPS_LIMIT = 160
STEP_PICTURES = 60
STEP_PICTURE_BYTES = 3_000_000
PICTURE_BYTES = 150_000

Tell = Callable[[AppCheckActivity, bytes | None], None]
Photo = Callable[[], bytes | None]


class Story:
    def __init__(self, tell: Tell | None = None) -> None:
        self._tell = tell
        self._seq = 0
        self._steps = 0
        self._journal = 0
        self._pictures = 0
        self._picture_bytes = 0

    @property
    def told(self) -> bool:
        return self._tell is not None

    async def add(self, kind: str, text: str, *, photo: Photo | None = None, picture: bytes | None = None,
                  detail: str | None = None, **about: Any) -> None:
        if self._tell is None:
            return
        try:
            is_step = kind in {"step", "saw"}
            is_journal = kind in {"model", "tool"}
            if (is_step and self._steps >= STEPS_LIMIT) or (is_journal and self._journal >= JOURNAL_LIMIT):
                return
            room = self._pictures < STEP_PICTURES and self._picture_bytes < STEP_PICTURE_BYTES
            if photo is not None and (room or not is_step):
                picture = await asyncio.to_thread(photo)
            if picture is not None and len(picture) > PICTURE_BYTES:
                picture = None
            text = " ".join(text.split())
            if detail is not None:
                detail = detail.strip() if len(detail.strip()) <= DETAIL_LIMIT else detail.strip()[: DETAIL_LIMIT - 1] + "…"
            activity = AppCheckActivity(
                seq=self._seq + 1, at=datetime.now(UTC), kind=kind, has_picture=picture is not None,
                text=text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…",
                detail=detail or None, **about,
            )
            self._seq += 1
            self._journal += is_journal
            if is_step:
                self._steps += 1
                self._pictures += picture is not None
                self._picture_bytes += len(picture or b"")
            self._tell(activity, picture)
        except Exception as error:  # noqa: BLE001 - see above
            logger.warning("story_skipped kind=%s error_type=%s", kind, type(error).__name__)

    async def model(self, name: str, request: ModelCallRequest, outcome: ModelOutcome, took_s: float) -> None:
        await self.add(
            "model", _quietly(_about_reply, request, outcome) or "answered", detail=outcome.text or outcome.reason,
            outcome="completed" if outcome.outcome == "completed" else "stopped", name=name[:160], role=request.role,
            model=(outcome.model_reported or outcome.model_pinned)[:120], took_ms=int(took_s * 1000),
            tokens=outcome.tokens_in + outcome.tokens_out,
        )

    async def tool(self, name: str, arguments: dict[str, Any], result: Any, took_s: float) -> None:
        text, detail, failed = _quietly(_about_result, name, arguments, result) or ("done", None, False)
        await self.add(
            "tool", text, detail=detail, outcome="failed" if failed else "completed", name=name[:160],
            took_ms=int(took_s * 1000),
        )


def _quietly(describe: Callable[..., Any], *arguments: Any) -> Any:
    try:
        return describe(*arguments)
    except Exception:  # noqa: BLE001 - only words for the owner; the check goes on
        return None


def _about_reply(request: ModelCallRequest, outcome: ModelOutcome) -> str:
    """What a model decided, in one line. Its whole reply is shown under it."""
    if outcome.outcome != "completed":
        return f"no answer ({outcome.error_code or outcome.outcome})"
    if request.role == "fixer":
        action = parse_raw_action(outcome.text, reproducer=False)
        kind = getattr(action, "kind", None)
        if kind == "bash":
            return f"runs {action.command.strip().splitlines()[0]}"
        if kind == "write_file":
            return f"writes {action.path}"
        return f"hands in the fix: {action.summary}" if kind == "submit" else "a reply octo could not read"
    data = _decode_json_object(outcome.text)
    if not data:
        return "a reply octo could not read"
    if "goals" in data:
        return f"plans {len(data['goals'])} thing{'' if len(data['goals']) == 1 else 's'} to try"
    if "verdict" in data:
        verdict = {"bug": "it is a real bug", "not_a_bug": "not a bug", "unfinished": "it was never finished",
                   "removed": "it was taken away on purpose", "approve": "approves the fix", "needs_owner": "its owner has to decide first"}
        why = data.get("reason") or data.get("summary") or data.get("notes") or ""
        return f"{verdict.get(data['verdict'], 'asks for changes')}: {why}".rstrip(": ")
    action, value = data.get("action"), data.get("value") or data.get("path") or data.get("key") or ""
    if action == "bug":
        return f"reports a bug: {data.get('title')}"
    words = {
        "click": f"clicks item {data.get('ref')}", "fill": f"types “{value}” into item {data.get('ref')}",
        "select": f"chooses “{value}” in item {data.get('ref')}", "upload": f"adds a file to item {data.get('ref')}",
        "press": f"presses {value}", "goto": f"opens {value}", "reload": "reloads the page", "back": "goes back",
        "wait": "waits", "check": f"checks for “{value}”", "done": "says the goal is reached",
    }
    return words.get(action, "a reply octo could not read")


def _about_result(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> tuple[str, str | None, bool]:
    """What a step did, its output, and whether it went wrong."""
    kind = name.partition(":")[0]
    if kind in {"between", "parent", "about"}:
        return "looked at the git history", None, False
    if "lost" in result or (name == "prepare" and "error" in result):
        return "the app stopped answering" if "lost" in result else "the app did not start", result.get("lost") or result["error"], True
    if name == "prepare":
        return "built and started a private copy of the app", None, False
    if name == "survey":
        return f"opened {len(result['pages'])} page{'' if len(result['pages']) == 1 else 's'}", "\n".join(f"{page['path']}  {page['title']}" for page in result["pages"]), False
    if kind == "prepare":  # an older commit; the new one is just "prepare"
        failed = "error" in result
        return "an older commit did not start" if failed else "built an older commit", result.get("error"), failed
    if kind in {"known", "repeat", "learn", "control", "probe"}:
        where = " on an older commit" if kind in {"control", "probe"} else ""
        ok = bool(result.get("ok"))
        return f"did it again{where}: {'it works' if ok else 'it stops'}", result.get("error"), not ok
    if "step" in arguments:
        return describe_step(arguments["step"]), result.get("error"), not result["done"]
    if "holds" in result:
        return "the page shows it" if result["holds"] else "the page does not show it", None, not result["holds"]
    if "confirmed" in result:
        text = f"same result {result['times']} times out of {result['times']}" if result["confirmed"] else "not the same every time"
        return text, result.get("error"), False
    if "exit_code" in result:
        files = ", ".join(result.get("changed_files") or [])
        if ":verify" in name or name.startswith("verify"):
            text = "the app works with the change" if result["verified"] else "not fixed yet"
        else:
            text = f"exit {result['exit_code']}" + (f", changed {files}" if files else "")
        return text, result.get("observation"), bool(result["exit_code"])
    if name.startswith("files:"):
        return "read the changed files for the pull request", None, False
    if name.startswith("guard:"):
        return "tried again what already worked", result.get("error"), not result.get("ok")
    if name.startswith("press:"):
        names = [f"“{item['step']['name']}”" for item in result["idle"]]
        return f"clicked what nobody had used: {', '.join(names) + ' do nothing' if names else 'it all does something'}", None, False
    if name.startswith("source:"):
        return "looked up these controls in the source", result["text"] or None, False
    if name.startswith("merges:"):
        return "this fix can be merged with the others" if result["ok"] else "this fix clashes with another one", None, not result["ok"]
    return "done", None, False
