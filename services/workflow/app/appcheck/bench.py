"""Hold the app that is being used, so one action at a time can be journaled.

A step is identified by everything done before it (its trail). If the process
restarts, the trail is replayed on a fresh copy of the app and the run carries
on. No model is asked anything twice.
"""

from __future__ import annotations

import functools
import hashlib
import json
import re
import shutil
import subprocess
import threading
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .launch import AppProcess, AppStartError, BrowserError
from .recipe import RecipeError, production_recipe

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
    if kind == IDLE:
        found = [e for e in events if e["kind"] == "idle_control"]
        return f"nothing happens when “{found[0]['name']}” is clicked, because nothing is connected to it" if found else None
    raise ValueError(f"unknown event check {kind}")


IDLE = "no_idle_control"
EVENT_CHECKS = ("no_server_error", "no_script_error", "no_missing_page", "no_broken_image", IDLE)


def git(tree: Path, *arguments: str, input_text: str | None = None) -> str:
    done = _git(tree, arguments, input_text, text=True, errors="replace")
    return done.stdout


def git_bytes(tree: Path, *arguments: str, input_bytes: bytes | None = None) -> bytes:
    """The same, for file names and contents, which need not be text."""
    return _git(tree, arguments, input_bytes).stdout


def _git(tree: Path, arguments: tuple[str, ...], given: str | bytes | None, **how: Any) -> subprocess.CompletedProcess:
    done = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.autocrlf=false", *arguments],
        cwd=tree,
        input=given,
        capture_output=True,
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
        **how,
    )
    if done.returncode != 0:
        error = done.stderr if isinstance(done.stderr, str) else done.stderr.decode(errors="replace")
        raise PatchError(error.strip()[:800])
    return done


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
        self._copies: list[AppProcess] = []  # to prove a problem on several at once
        self._built: dict[str, dict[str, Any]] = {}  # how the unchanged production build behaves
        self._stuck: dict[str, int] = {}  # where steps that used to work now get stuck, every time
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

    @_one_at_a_time
    def mentions(self, names: list[str], limit: int = 1800) -> dict[str, str]:
        """Where the source names these controls, with the lines around them."""
        found = ""
        for name in names:
            try:
                found += git(
                    self.repo(), "grep", "-n", "-I", "-F", "-C", "7", "-e", name, "--", ".",
                    ":!*lock*", ":!*.min.*", ":!*.map", ":!*.svg", ":!*.env*",
                )[: limit // len(names)] + "\n"
            except PatchError:
                continue  # it is written nowhere, for example because it is data
        return {"text": found.strip()}

    @_one_at_a_time
    def merges(self, patch: str, others: list[str]) -> dict[str, Any]:
        """Can this change be merged after the others, each made from the same commit?"""
        tree = self.workdir / "merge"
        shutil.rmtree(tree, ignore_errors=True)
        shutil.copytree(self.repo(), tree, symlinks=True)
        try:
            git(tree, "reset", "--quiet", "--hard")
            start = git(tree, "rev-parse", "HEAD").strip()
            for number, change in enumerate([*others, patch]):
                git(tree, "checkout", "--quiet", "-B", f"change-{number}", start)
                git(tree, "apply", "--index", "--whitespace=nowarn", "-", input_text=change)
                git(tree, "commit", "--quiet", "--no-gpg-sign", "--message", "change")
            for number in range(len(others)):
                git(tree, "merge", "--quiet", "--no-gpg-sign", "--no-edit", f"change-{number}")
            return {"ok": True}
        except PatchError:
            return {"ok": False}
        finally:
            shutil.rmtree(tree, ignore_errors=True)

    # -- using the app -----------------------------------------------------

    @_one_at_a_time
    def press(self, trail: Trail, steps: list[dict[str, Any]]) -> dict[str, Any]:
        """Click each of these from the same place. Returns what does nothing."""
        idle = []
        done = list(trail)
        for step in steps:
            page = self.perform(done, step)
            if "lost" in page:
                break
            problem = event_problem(IDLE, page) if page["done"] else None
            if problem:
                idle.append({"step": step, "actual": problem})
            # A click that did nothing leaves the app as it was, so the next can follow it.
            done = [*done, step] if problem else list(trail)
        return {"idle": idle}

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
                    "steps": here,
                    "idle": idle_controls(page),
                    "controls": [f"{item['role']} “{item.get('name', '')}”" for item in page["elements"]][:14],
                }
            )
            for item in page["elements"]:
                target = item.get("href", "")
                if "#/" not in target:  # else it is a page of its own
                    target = target.split("#")[0]
                if not target or _LEAVE_ALONE.search(target) or _LEAVE_ALONE.search(item.get("name", "")):
                    continue
                target = target.removeprefix(app.origin)
                if not target.startswith("/") and "://" not in target and not target.startswith("//"):
                    target = re.split(r"[?#]", page["path"])[0].rsplit("/", 1)[0] + "/" + target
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
            return self._replay_on(self._fresh(patch), steps, checks)
        except (BrowserError, AppStartError, RecipeError) as error:
            return {"lost": str(error)[:1500]}
        finally:
            self._trails.pop(patch, None)

    def _replay_on(self, app: AppProcess, steps: Trail, checks: list[dict[str, Any]]) -> dict[str, Any]:
        page: dict[str, Any] = {}
        for index, step in enumerate(steps):
            if step["action"] == "check":
                # A remembered path can end on something that must not happen, such as a crash.
                kind = step["check"]["kind"]
                problem = event_problem(kind, page) if kind in EVENT_CHECKS else None
                if problem or (kind not in EVENT_CHECKS and not app.check(step["check"])):
                    return {
                        "stuck": index, "error": problem or describe_failure(step["check"]),
                        "text": page.get("text", "")[:700], "logs": app.logs()[-1500:],
                    }
                continue
            page = app.step(step)
            if not page["done"]:
                return {"stuck": index, "error": page["error"], "text": page["text"][:700], "logs": app.logs()[-1500:]}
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

    def _in_production(self, patch: str, steps: Trail, checks: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The same steps in the app as its visitors get it. None if octo already runs that."""
        tree = self._tree(patch)
        try:
            recipe = production_recipe(tree)
            if recipe is None:
                return None
            with self.launcher(tree, f"{self.name}-{_key(patch)}-built", recipe=recipe) as app:
                app.reset()
                return self._replay_on(app, steps, checks)
        except (BrowserError, AppStartError, RecipeError) as error:
            return {"lost": str(error)[:1500]}

    def _check_production(self, patch: str, steps: Trail, checks: list[dict[str, Any]]) -> tuple[bool | None, str]:
        """Does the change also work once the app is built? None: octo can't tell."""
        result = self._in_production(patch, steps, checks)
        if result is None or result.get("ok"):
            return (None if result is None else True), ""
        # Some apps can't be used here once built, whatever the change. Compare with the original.
        key = json.dumps([steps, checks], sort_keys=True)
        if key not in self._built:
            self._built[key] = self._in_production("", steps, checks) or {}
        before = self._built[key]
        # Stuck where the bug is: then the built app shows the bug, and the change must cure it there too.
        shows_bug = "failed" in before or ("stuck" in before and before["stuck"] == self._stuck.get(key))
        if not before.get("ok") and not shows_bug:
            return None, ""
        return False, result.get("error") or result.get("lost") or ""

    @_one_at_a_time
    def confirm(self, steps: Trail, checks: list[dict[str, Any]], stuck: bool = False) -> dict[str, Any]:
        """A bug is only real if a fresh copy fails the same way every time.

        With `stuck`, getting stuck at the same step every time counts too. That is for
        steps that are known to have worked: a model's own steps may just be wrong."""
        base = self._app("")
        self._trails.pop("", None)
        while len(self._copies) < REPLAYS - 1:
            self._copies.append(self.launcher(self._tree(""), f"{self.name}-base-{len(self._copies) + 2}"))

        def once(app: AppProcess) -> dict[str, Any]:
            try:
                app.reset()
                return self._replay_on(app, steps, checks)
            except (BrowserError, AppStartError, RecipeError) as error:
                return {"lost": str(error)[:1500]}

        with ThreadPoolExecutor(REPLAYS) as pool:
            results = list(pool.map(once, [base, *self._copies]))
        # Three at once can be too much for a small machine, which says nothing about the app.
        results = [once(base) if "lost" in item else item for item in results]
        first = results[0]
        how = "stuck" if stuck and "stuck" in first else "failed"
        same = how in first and all(item.get(how) == first[how] for item in results)
        if same and how == "stuck":
            self._stuck[json.dumps([steps, checks], sort_keys=True)] = first["stuck"]
        lost = next(({"lost": item["lost"]} for item in results if "lost" in item), {})
        return {"confirmed": same, "times": REPLAYS, **first, **lost}

    @_one_at_a_time
    def verify_patch(self, patch: str, steps: Trail, checks: list[dict[str, Any]], healthy: list[Trail],
                     on_working: Callable[[], None] = lambda: None) -> dict[str, Any]:
        """Does the changed app work now, and does what worked before still work?"""
        self._close_copies()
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
            built, error = self._check_production(patch, steps, checks)
            if built is False:
                return {
                    "verified": False,
                    "observation": "It works in the development server, but not in the production build that the "
                    f"app's visitors get:\n{error}\nDon't rely on the development server.",
                }
            return {
                "verified": True,
                "built": built,
                "observation": "The app works now, and what worked before still works."
                + (" So does its production build." if built else ""),
                "changed_files": [item["path"] for item in changed],
            }
        finally:
            self._discard(patch)

    @_one_at_a_time
    def rest(self) -> None:
        """Stop the running copies but keep the source, so that one machine can hold many commits."""
        self._close_copies()
        for patch in list(self._apps):
            self._discard(patch)

    @_one_at_a_time
    def close(self) -> dict[str, Any]:
        self.rest()
        shutil.rmtree(self.workdir, ignore_errors=True)
        return {}

    # -- internals ---------------------------------------------------------

    def _close_copies(self) -> None:
        while self._copies:
            self._copies.pop().close()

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


def idle_controls(page: dict[str, Any]) -> list[dict[str, Any]]:
    """What nothing seems connected to. Clicking it is the proof."""
    return [
        {"action": "click", "selector": item["selector"], "name": item["name"]}
        for item in page["elements"] if item.get("idle") and item.get("name")
    ]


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
        IDLE: "clicking it does something",
    }[check["kind"]]


def describe_failure(check: dict[str, Any]) -> str:
    value = check["value"]
    return {
        "text": f"the page doesn't show “{value}”",
        "no_text": f"the page shows “{value}”",
        "url": f"the address doesn't contain “{value}”",
    }[check["kind"]]
