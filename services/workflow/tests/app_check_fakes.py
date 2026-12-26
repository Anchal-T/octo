"""A pretend app and pretend model answers for the app check tests."""

import json
from datetime import UTC, datetime
from pathlib import Path

from agentteam_contracts import ModelOutcome

APPS = Path(__file__).parent / "fixtures" / "apps"

# What a person using the todo app does. Its bug: finishing a to-do isn't saved.
TODO_ANSWERS = {
    "plan:0": {"about": "to-dos", "goals": ["Finish a to-do and check it stays finished"]},
    "goal:0:turn:0": {"action": "fill", "ref": 1, "value": "Water the plants"},
    "goal:0:turn:1": {"action": "click", "ref": 2},
    "goal:0:turn:2": {"action": "click", "ref": 3},
    "goal:0:turn:3": {"action": "check", "kind": "text", "value": "0 left"},
    "goal:0:turn:4": {"action": "reload"},
    "goal:0:turn:5": {
        "action": "bug", "title": "Finished to-dos come back", "expected": "It stays finished",
        "actual": "It is open again", "check": {"kind": "text", "value": "0 left"},
    },
    "judge": {"verdict": "bug", "reason": "Finishing a to-do is lost."},
    "fix:0": '{"action":"bash"}\nsed -i "s/todo.done = !todo.done;/&\\n      save();/" app.js && git diff',
    "fix:1": {"action": "submit", "summary": "Save after finishing a to-do"},
    "review": {"verdict": "approve", "summary": "Finishing a to-do is now saved.", "notes": ""},
}


class Answers:
    """Gives each model step its prepared answer and remembers the prompts."""

    def __init__(self, answers):
        self.answers = answers
        self.requests = []

    def key(self, request):
        kind = request.step.split(":")[0]
        if request.role == "fixer":
            return f"fix:{sum(item.role == 'fixer' for item in self.requests) - 1}"
        return kind if kind in {"judge", "review"} else request.step

    def __call__(self, request):
        self.requests.append(request)
        answer = self.answers[self.key(request)]
        if isinstance(answer, ModelOutcome):
            return answer.model_copy(update={"run_id": request.run_id, "step": request.step})
        return outcome(
            "completed", run_id=request.run_id, step=request.step,
            text=answer if isinstance(answer, str) else json.dumps(answer), tokens_in=1, tokens_out=1,
        )


def outcome(kind, *, run_id="run", step="step", **extra):
    return ModelOutcome(
        outcome=kind, request_id=f"{run_id}:{step}", decided_at=datetime(2026, 12, 25, tzinfo=UTC),
        model_pinned="example-model", provider="example", run_id=run_id, step=step, **extra,
    )


class FakeApp:
    """A one-page notes app. `app.txt` in its source decides which parts work.

    keep:   an added note is still there after a reload
    crash:  adding a note answers 500
    flaky:  the note is lost, except on the fifth start
    dead:   it also has a “send” button that nothing is connected to
    devonly: adding a note works, but not once the app is built for production
    renamed: the “add” button is now called “save”
    gone:    there is no button to add a note any more
    """

    starts = 0

    def __init__(self, tree, name, recipe=None):
        self.built = recipe is not None
        self.tree = tree
        self.origin = "http://localhost:8000"
        self.recipe = type("Recipe", (), {"kind": "static", "flows": (), "notes": ""})()

    def reset(self):
        FakeApp.starts += 1
        self.start = FakeApp.starts
        self.words = (self.tree / "app.txt").read_text().split()
        if "broken" in self.words:
            from services.workflow.app.appcheck.launch import AppStartError

            raise AppStartError("the app did not start: example log")
        self.saved, self.shown, self.typed = [], [], ""

    def button(self):
        if "gone" in self.words:
            return []
        name = "save" if "renamed" in self.words else "add"
        return [{"ref": 2, "role": "button", "name": name, "selector": f"[id={name}]"}]

    def step(self, step):
        events = []
        if step.get("name") == "boom":
            raise RuntimeError("example failure inside octo")
        there = [item["selector"] for item in self.button()]
        if step["action"] == "click" and step["name"] in {"add", "save"} and step["selector"] not in there:
            return {"done": False, "error": "there is no such control", "text": "\n".join(self.shown), "events": []}
        if step["action"] == "fill":
            self.typed = step["value"]
        elif step["name"] == "send" if step["action"] == "click" else False:
            events = [] if "wired" in self.words else [{"kind": "idle_control", "name": "send"}]
        elif step["action"] == "click":
            if "crash" in self.words:
                events = [{"kind": "http", "status": 500, "method": "POST", "path": "/notes", "document": True}]
            else:
                self.shown.append(self.typed)
                if "keep" in self.words or ("devonly" in self.words and not self.built) or ("flaky" in self.words and self.start == 5):
                    self.saved.append(self.typed)
        elif step["action"] in {"reload", "goto"}:
            self.shown = list(self.saved)
        return {
            "done": True, "path": "/", "title": "Notes", "text": "\n".join(self.shown), "text_cut": False,
            "more_elements": 0, "broken_images": [], "events": events,
            "elements": [
                {"ref": 1, "role": "textbox", "name": "note", "selector": "[id=note]"},
                *self.button(),
                *([{"ref": 3, "role": "button", "name": "send", "selector": "[id=send]", "idle": "wired" not in self.words}]
                  if "dead" in self.words else []),
            ],
        }

    def check(self, check):
        return (check["value"] in "\n".join(self.shown)) == (check["kind"] == "text")

    def picture(self):
        """Not a real picture, but it starts like one and says what was on the page."""
        return b"\xff\xd8\xff" + "\n".join(self.shown).encode()

    def logs(self, lines=40):
        return "example server log"

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
