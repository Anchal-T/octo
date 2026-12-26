"""A push that breaks a real app, from the push to the pull request and the owner's grid.

Real Docker, a real browser, a real git history and the real command. Only GitHub and the
model are stand-ins.
"""

import asyncio
import json
import shutil

from deploy.tests.test_app_check_on_github import NOW, RUN, GithubWorld
from deploy.tests.test_app_check_on_github_live import pytestmark, run_the_command  # noqa: F401
from services.workflow.app.appcheck.bench import git, make_repo
from services.workflow.tests.app_check_fakes import APPS, TODO_ANSWERS

BROKEN = "todo.done = !todo.done;"
WORKING = f"{BROKEN}\n      save();"
STAYS = {"action": "check", "kind": "text", "value": "0 left"}
LEARN = {
    **{name: answer for name, answer in TODO_ANSWERS.items() if name.startswith("goal")},
    "plan:0": {"about": "to-dos", "goals": [{"name": "Finish a to-do", "goal": "Finish a to-do and check it stays finished"}]},
    "goal:0:turn:5": STAYS,
    "goal:0:turn:6": {"action": "done"},
}
EXPLAIN = {
    "goal:0:turn:0": {"action": "done"},  # there is no other way to do it
    **{name: TODO_ANSWERS[name] for name in ("judge", "fix:0", "fix:1", "review")},
}


def commit(folder, message, **files):
    for name, (old, new) in files.items():
        path = folder / name.replace("_", ".")
        text = path.read_text()
        assert old in text
        path.write_text(text.replace(old, new))
    git(folder, "commit", "--quiet", "--all", "--no-gpg-sign", "--message", message)
    return git(folder, "rev-parse", "HEAD").strip()


def asked(world, role=None):
    return [call for call in world.model_calls if role in (None, call.role)]


def test_the_commit_that_broke_a_real_app_is_named_and_fixed(tmp_path):
    folder = tmp_path / "checkout"
    shutil.copytree(APPS / "todo", folder)
    app = (folder / "app.js").read_text()
    assert app.count(BROKEN) == 1
    (folder / "app.js").write_text(app.replace(BROKEN, WORKING))
    first = make_repo(folder)
    world = GithubWorld(tmp_path, answers=LEARN)
    world.shop.refs["heads/main"] = first

    def the_map():
        return asyncio.run(world.website("GET", "/v1/connections/me/map")).json()

    # Someone asks for a check. The app works, so octo remembers how it is used.
    assert asyncio.run(world.website("POST")).status_code == 202
    done = run_the_command(world, folder, {"OCTO_RUN_ID": RUN}, run_id="600")
    assert done.returncode == 0, done.stdout + done.stderr
    [row] = the_map()["rows"]
    assert (row["name"], row["worked_at"]) == ("Finish a to-do", first)
    assert [(cell["sha"], cell["outcome"]) for cell in row["cells"]] == [(first, "works")]

    # A pull request that breaks nothing: no model, no comment, a green mark.
    world.model.answers, world.model_calls = {}, []
    git(folder, "checkout", "--quiet", "-b", "feature")
    head = commit(folder, "Say it another way", index_html=("<body>", "<body><!-- example -->"))
    git(folder, "checkout", "--quiet", "main")
    git(folder, "merge", "--quiet", "--no-ff", "--no-gpg-sign", "--message", "Merge", "feature")
    merge = git(folder, "rev-parse", "HEAD").strip()
    world.shop.pulls[7] = {
        "number": 7, "html_url": "https://github.com/example-org/shop/pull/7", "state": "open", "merged": False,
        "draft": False, "title": "Example", "head": {"ref": "feature", "sha": head}, "base": {"ref": "main"},
        "user": {"login": "someone"}, "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
    }
    world.shop.git_commits[merge] = {"tree": "9" * 40, "parents": [first, head]}
    done = run_the_command(
        world, folder, {"GITHUB_EVENT_NAME": "pull_request"}, run_id="601", run_attempt="1",
        event_name="pull_request", ref="refs/pull/7/merge", sha=merge,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert [item["state"] for item in world.shop.statuses[head]] == ["success"]
    assert asked(world) == []
    assert not world.shop.comments.get(7)

    # Three commits are pushed at once, and the one in the middle breaks it.
    world.model.answers = EXPLAIN
    commit(folder, "Tidy the page", index_html=("<!-- example -->", ""))
    guilty = commit(folder, "Tidy the list", app_js=(WORKING, BROKEN))
    pushed = commit(folder, "Tidy the page again", index_html=("<body>", "<body><!-- tidy -->"))
    world.shop.refs["heads/main"] = pushed
    done = run_the_command(
        world, folder, {"GITHUB_EVENT_NAME": "push"}, run_id="602", run_attempt="1",
        event_name="push", ref="refs/heads/main", sha=pushed,
    )
    log = done.stdout + done.stderr
    assert done.returncode == 0, log

    [row] = the_map()["rows"]
    newest = row["cells"][0]
    assert (newest["sha"], newest["outcome"], newest["suspects"]) == (pushed, "broke", [guilty]), json.dumps(row)
    assert row["worked_at"] == first
    [pull] = [item for number, item in world.shop.pulls.items() if number != 7]
    assert pull["draft"] is True
    assert newest["pr_url"] == pull["html_url"]
    assert f"It broke in {guilty[:7]} (`Tidy the list`)." in pull["body"]
    [status] = world.shop.statuses[pushed]
    assert (status["state"], status["description"]) == (
        "failure", "0 of 1 things people do still work; 1 stopped working"
    )
    for private in ("Finish a to-do", "0 left", "Tidy the list", "Water the plants"):
        assert private not in log
