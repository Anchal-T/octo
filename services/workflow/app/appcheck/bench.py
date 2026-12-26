"""Hold the app that is being used, so one action at a time can be journaled.

A step is identified by everything done before it (its trail). If the process
restarts, the trail is replayed on a fresh copy of the app and the run carries
on. No model is asked anything twice.
"""

from __future__ import annotations

import functools
import hashlib
import re
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .launch import AppProcess, AppStartError, BrowserError
from .recipe import RecipeError

Trail = list[dict[str, Any]]
SURVEY_PAGES = 12
REPLAYS = 3
_LEAVE_ALONE = re.compile(r"log-?_?out|sign-?_?out|delete|remove|destroy|^mailto:|^tel:|^javascript:", re.IGNORECASE)
_PROTECTED = re.compile(r"^(?:\.github/|octo\.yaml$|\.env(?:\.|$))|/\.env(?:\.|$)")


class PatchError(ValueError):
    """The change can't be used. The message tells the fixer why."""


def event_problem(kind: str, page: dict[str, Any]) -> str | None:
    """What went wrong in the last step, if it is something octo can prove."""
    events = page.get("events", [])
    if kind == "no_server_error":
        found = [e for e in events if e["kind"] == "http" and e["status"] >= 500]
        return f"the server answered {found[0]['status']} to {found[0]['method']} {found[0]['path']}" if found else None
    if kind == "no_script_error":
        found = [e for e in events if e["kind"] == "page_error" and not e["external"]]
        return f"the page's script crashed: {found[0]['message']}" if found else None
    if kind == "no_missing_page":
        found = [e for e in events if e["kind"] == "http" and e["status"] == 404 and e["document"]]
        return f"there is no page at {found[0]['path']}" if found else None
    if kind == "no_broken_image":
        found = page.get("broken_images", [])
        return f"the image “{found[0]}” does not load" if found else None
    raise ValueError(f"unknown event check {kind}")


EVENT_CHECKS = ("no_server_error", "no_script_error", "no_missing_page", "no_broken_image")


def git(tree: Path, *arguments: str, input_text: str | None = None) -> str:
    done = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", *arguments],
        cwd=tree,
        input=input_text,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(tree),
            "GIT_CONFIG_NOSYSTEM": "1",
            # HOME is the app's folder, and its .gitconfig could name commands to run.
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "octo", "GIT_AUTHOR_EMAIL": "octo@localhost",
            "GIT_COMMITTER_NAME": "octo", "GIT_COMMITTER_EMAIL": "octo@localhost",
            # A fixed date gives the same commit id when the tree is made again.
            "GIT_AUTHOR_DATE": "2000-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2000-01-01T00:00:00Z",
        },
    )
    if done.returncode != 0:
        raise PatchError(done.stderr.strip()[:800])
    return done.stdout


def make_repo(tree: Path) -> str:
    """Give an exported tree a git history of one commit and return its id."""
    git(tree, "init", "--quiet", "--initial-branch=main")
    git(tree, "add", "--all", "--force")
    git(tree, "commit", "--quiet", "--allow-empty", "--no-gpg-sign", "--message", "source")
    return git(tree, "rev-parse", "HEAD").strip()


def _one_at_a_time(method: Callable[..., Any]) -> Callable[..., Any]:
    """A retried step waits for the one it replaces instead of sharing its app."""

    @functools.wraps(method)
    def locked(self: AppBench, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


class AppBench:
    def __init__(
        self,
        name: str,
        workdir: Path,
        source: Callable[[Path], None],
        *,
        launcher: Callable[..., AppProcess] = AppProcess,
    ) -> None:
        self.name = name
        self.workdir = workdir
        self.source = source
        self.launcher = launcher
        self._apps: dict[str, AppProcess] = {}
        self._trails: dict[str, Trail] = {}
        self._lock = threading.RLock()

    # -- source ------------------------------------------------------------

    @_one_at_a_time
    def repo(self) -> Path:
        """The app's source with one local commit, fetched again if it is gone."""
        path = self.workdir / "source"
        if not (path / ".git" / "octo-ready").is_file():
            shutil.rmtree(path, ignore_errors=True)
            path.mkdir(parents=True)
            self.source(path)
            shutil.rmtree(path / ".git", ignore_errors=True)
            make_repo(path)
            (path / ".git" / "octo-ready").touch()
        return path

    @_one_at_a_time
    def prepare(self) -> dict[str, Any]:
        """Start the app once and report how it runs, or why it doesn't."""
        try:
            repo = self.repo()
            app = self._app("")
            app.reset()
        except (AppStartError, RecipeError, BrowserError) as error:
            return {"error": str(error)[:2500]}
        self._trails[""] = []
        readme = next((path for path in sorted(repo.iterdir()) if path.name.lower().startswith("readme")), None)
        return {
            "kind": app.recipe.kind,
            "origin": app.origin,
            "local_commit": git(repo, "rev-parse", "HEAD").strip(),
            "flows": list(app.recipe.flows),
            "notes": app.recipe.notes,
            "readme": readme.read_text(encoding="utf-8", errors="replace")[:1500] if readme and readme.is_file() else "",
            "files": git(repo, "ls-files").splitlines()[:400],
        }

    @_one_at_a_time
    def files_after(self, patch: str) -> list[dict[str, Any]]:
        """The full text of every file a patch changes, for the pull request."""
        tree = self._tree(patch)
        files = []
        listed = git(tree, "diff", "--raw", "-z", "--no-renames", "HEAD").split("\0")
        for change, path in zip(listed[::2], listed[1::2], strict=False):
            old_mode, new_mode, *_ = change.removeprefix(":").split()
            if new_mode == "000000":
                files.append({"path": path, "content": None})
                continue
            # A link could point at a file of ours, and the pull request can
            # only hold ordinary files.
            if new_mode != "100644" or old_mode not in {"000000", "100644"}:
                raise PatchError(f"{path} is a link or a program file, which octo can't change")
            try:
                content = (tree / path).read_text(encoding="utf-8")
            except UnicodeDecodeError as error:
                raise PatchError(f"{path} is not a text file") from error
            files.append({"path": path, "content": content})
        return files

    # -- using the app -----------------------------------------------------

    @_one_at_a_time
    def survey(self) -> dict[str, Any]:
        """Open the pages that links lead to, as someone looking around would."""
        app = self._fresh("")
        pages: list[dict[str, Any]] = []
        problems: list[dict[str, Any]] = []
        waiting: deque[tuple[str, Trail]] = deque([("/", [])])
        seen = {"/"}
        while waiting and len(pages) < SURVEY_PAGES:
            path, trail = waiting.popleft()
            step = {"action": "goto", "path": path}
            page = app.step(step)
            here = [*trail, step] if not trail else [{"action": "goto", "path": trail[-1]["path"]}, step]
            if not page["done"]:
                continue
            for kind in EVENT_CHECKS:
                problem = event_problem(kind, page)
                if problem and not any(item["actual"] == problem for item in problems):
                    problems.append({"kind": kind, "actual": problem, "steps": here, "from": trail[-1]["path"] if trail else ""})
            pages.append(
                {
                    "path": page["path"],
                    "title": page["title"],
                    "controls": [f"{item['role']} “{item.get('name', '')}”" for item in page["elements"]][:14],
                }
            )
            for item in page["elements"]:
                target = item.get("href", "").split("#")[0]
                if not target or _LEAVE_ALONE.search(target) or _LEAVE_ALONE.search(item.get("name", "")):
                    continue
                target = target.removeprefix(app.origin)
                if not target.startswith("/") and "://" not in target and not target.startswith("//"):
                    target = page["path"].split("?")[0].rsplit("/", 1)[0] + "/" + target
                # One example of /recipes/1, /recipes/2… is enough.
                shape = re.sub(r"\d+", "N", target)
                if target.startswith("/") and not target.startswith("//") and shape not in seen:
                    seen.add(shape)
                    waiting.append((target, here))
        self._trails.pop("", None)
        return {"pages": pages, "problems": problems}

    @_one_at_a_time
    def perform(self, trail: Trail, step: dict[str, Any], patch: str = "") -> dict[str, Any]:
        """Do one thing after `trail` and say what the page shows."""
        for attempt in (1, 2):
            try:
                app = self._at(trail, patch)
                self._trails.pop(patch, None)
                page = app.step(step)
                self._trails[patch] = [*trail, step] if page["done"] else []
                if not page["done"]:
                    self._trails.pop(patch)
                return page
            except (BrowserError, AppStartError) as error:
                self._trails.pop(patch, None)
                if attempt == 2:
                    return {"lost": str(error)[:800]}
        raise AssertionError("unreachable")

    @_one_at_a_time
    def check(self, trail: Trail, check: dict[str, Any], patch: str = "") -> dict[str, Any]:
        for attempt in (1, 2):
            try:
                return {"holds": self._at(trail, patch).check(check)}
            except (BrowserError, AppStartError) as error:
                self._trails.pop(patch, None)
                if attempt == 2:
                    return {"lost": str(error)[:800]}
        raise AssertionError("unreachable")

    @_one_at_a_time
    def picture(self, patch: str = "") -> bytes | None:
        """The page as it is now, or None. It never moves the app or stops a check."""
        app = self._apps.get(patch)
        if app is None:
            return None
        try:
            return app.picture()
        except Exception:  # noqa: BLE001 - see above
            # The browser may be gone, so the next step starts from a fresh app.
            self._trails.pop(patch, None)
            return None

    @_one_at_a_time
    def replay(self, steps: Trail, checks: list[dict[str, Any]], patch: str = "") -> dict[str, Any]:
        """Do the whole thing again on a fresh app.

        `failed` is the first check that does not hold. `stuck` means a step
        itself could not be done, which proves nothing about the check.
        """
        try:
            app = self._fresh(patch)
            page: dict[str, Any] = {}
            for index, step in enumerate(steps):
                if step["action"] == "check":
                    if not app.check(step["check"]):
                        return {"stuck": index, "error": describe_failure(step["check"]), "text": page.get("text", "")[:700]}
                    continue
                page = app.step(step)
                if not page["done"]:
                    return {"stuck": index, "error": page["error"], "text": page["text"][:700]}
            for index, check in enumerate(checks):
                problem = event_problem(check["kind"], page) if check["kind"] in EVENT_CHECKS else None
                if problem or (check["kind"] not in EVENT_CHECKS and not app.check(check)):
                    return {
                        "failed": index,
                        "error": problem or describe_failure(check),
                        "path": page.get("path", ""),
                        "text": page.get("text", "")[:900],
                        "logs": app.logs()[-1500:],
                    }
            return {"ok": True, "text": page.get("text", "")[:700]}
        except (BrowserError, AppStartError, RecipeError) as error:
            return {"lost": str(error)[:1500]}
        finally:
            self._trails.pop(patch, None)

    @_one_at_a_time
    def confirm(self, steps: Trail, checks: list[dict[str, Any]]) -> dict[str, Any]:
        """A bug is only real if a fresh copy fails the same way every time."""
        results = [self.replay(steps, checks) for _ in range(REPLAYS)]
        first = results[0]
        same = all("failed" in item and item["failed"] == first["failed"] for item in results) if "failed" in first else False
        return {"confirmed": same, "times": REPLAYS, **first}

    @_one_at_a_time
    def verify_patch(self, patch: str, steps: Trail, checks: list[dict[str, Any]], healthy: list[Trail],
                     on_working: Callable[[], None] = lambda: None) -> dict[str, Any]:
        """Does the changed app work now, and does what worked before still work?"""
        try:
            changed = self.files_after(patch)
            for item in changed:
                if _PROTECTED.search(item["path"]):
                    raise PatchError(f"{item['path']} must not be changed")
        except PatchError as error:
            return {"verified": False, "observation": f"The change can't be used: {error}"}
        try:
            result = self.replay(steps, checks, patch)
            if not result.get("ok"):
                if "lost" in result:
                    return {"verified": False, "observation": "The app does not start with this change:\n" + result["lost"]}
                where = describe_step(steps[result["stuck"]]) if "stuck" in result else "at the end"
                return {
                    "verified": False,
                    "observation": f"Still broken ({where}): {result['error']}\n"
                    f"The page shows:\n{result['text']}\nServer log:\n{result.get('logs', '')}",
                }
            on_working()
            for flow in healthy:
                again = self.replay(flow, [], patch)
                if not again.get("ok"):
                    return {
                        "verified": False,
                        "observation": "The bug is fixed, but this worked before and now doesn't:\n"
                        + "\n".join(describe_step(step) for step in flow)
                        + f"\n{again.get('error') or again.get('lost')}\n{again.get('text', '')}",
                    }
            return {
                "verified": True,
                "observation": "The app works now, and what worked before still works.",
                "changed_files": [item["path"] for item in changed],
            }
        finally:
            self._discard(patch)

    @_one_at_a_time
    def close(self) -> dict[str, Any]:
        for patch in list(self._apps):
            self._discard(patch)
        shutil.rmtree(self.workdir, ignore_errors=True)
        return {}

    # -- internals ---------------------------------------------------------

    def _tree(self, patch: str) -> Path:
        key = _key(patch)
        path = self.workdir / f"tree-{key}"
        if not (path / ".git" / "octo-ready").is_file():
            repo = self.repo()
            shutil.rmtree(path, ignore_errors=True)
            shutil.copytree(repo, path, symlinks=True)
            (path / ".git" / "octo-ready").unlink()
            if patch.strip():
                # Copied files look modified to git until it reads them again.
                git(path, "reset", "--quiet", "--hard")
                git(path, "apply", "--index", "--whitespace=nowarn", "-", input_text=patch)
            (path / ".git" / "octo-ready").touch()
        return path

    def _app(self, patch: str) -> AppProcess:
        app = self._apps.get(patch)
        if app is None:
            app = self.launcher(self._tree(patch), f"{self.name}-{_key(patch)}")
            self._apps[patch] = app
        return app

    def _fresh(self, patch: str) -> AppProcess:
        app = self._app(patch)
        self._trails.pop(patch, None)
        app.reset()
        self._trails[patch] = []
        return app

    def _at(self, trail: Trail, patch: str) -> AppProcess:
        done = [step for step in trail if step["action"] != "check"]
        if self._trails.get(patch) is not None and [
            step for step in self._trails[patch] if step["action"] != "check"
        ] == done:
            return self._app(patch)
        app = self._fresh(patch)
        self._trails.pop(patch, None)
        for step in done:
            page = app.step(step)
            if not page["done"]:
                raise BrowserError(f"could not repeat “{describe_step(step)}”: {page['error']}")
        self._trails[patch] = list(trail)
        return app

    def _discard(self, patch: str) -> None:
        self._trails.pop(patch, None)
        app = self._apps.pop(patch, None)
        if app is not None:
            app.close()
        if patch:
            shutil.rmtree(self.workdir / f"tree-{_key(patch)}", ignore_errors=True)


def _key(patch: str) -> str:
    return hashlib.sha256(patch.encode()).hexdigest()[:8] if patch.strip() else "base"


def describe_step(step: dict[str, Any]) -> str:
    action, name = step["action"], step.get("name") or step.get("selector", "")
    if action == "check":
        return f"saw that {describe_check(step['check'])}"
    return {
        "goto": lambda: f"opened {step['path']}",
        "back": lambda: "went back",
        "reload": lambda: "reloaded the page",
        "wait": lambda: "waited a moment",
        "press": lambda: f"pressed {step['key']}",
        "click": lambda: f"clicked “{name}”",
        "fill": lambda: f"typed “{step['value']}” into “{name}”",
        "select": lambda: f"chose “{step['value']}” in “{name}”",
        "upload": lambda: f"added the file {step.get('value') or 'octo-photo.png'} to “{name}”",
    }[action]()


def describe_check(check: dict[str, Any]) -> str:
    value = check.get("value", "")
    return {
        "text": f"the page shows “{value}”",
        "no_text": f"the page does not show “{value}”",
        "url": f"the address contains “{value}”",
        "no_server_error": "the server answers without an error",
        "no_script_error": "the page's script doesn't crash",
        "no_missing_page": "the link leads to a page",
        "no_broken_image": "the page's images load",
    }[check["kind"]]


def describe_failure(check: dict[str, Any]) -> str:
    value = check["value"]
    return {
        "text": f"the page doesn't show “{value}”",
        "no_text": f"the page shows “{value}”",
        "url": f"the address doesn't contain “{value}”",
    }[check["kind"]]
