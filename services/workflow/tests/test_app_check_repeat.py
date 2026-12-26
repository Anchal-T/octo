"""Doing remembered journeys again, against real git histories and a pretend app."""

import asyncio
import os
import subprocess
from datetime import UTC, datetime
from functools import partial

import pytest
from agentteam_contracts import AppJourney

from services.workflow.app.appcheck.bench import AppBench, PatchError
from services.workflow.app.appcheck.history import History
from services.workflow.app.appcheck.launch import AppStartError
from services.workflow.app.appcheck.local import LocalJournal
from services.workflow.app.appcheck.repeat import run_app_repeat
from services.workflow.app.appcheck.run import Limits, journey_from
from services.workflow.app.appcheck.story import Story
from services.workflow.app.sandbox import LocalGitSandbox
from services.workflow.tests.app_check_fakes import Answers, FakeApp, outcome

GOTO = {"action": "goto", "path": "/"}
FILL = {"action": "fill", "selector": "[id=note]", "name": "note", "value": "milk"}
ADD = {"action": "click", "selector": "[id=add]", "name": "add"}
RELOAD = {"action": "reload"}
KEPT = {"action": "check", "check": {"kind": "text", "value": "milk"}}
STEPS = [GOTO, FILL, ADD, RELOAD, KEPT]

GIVE_UP = {"goal:0:turn:0": {"action": "done"}}
BUG = {"judge": {"verdict": "bug", "reason": "Notes are still meant to be kept."}}
FIX = {
    "fix:0": '{"action":"bash"}\necho keep > app.txt',
    "fix:1": {"action": "submit", "summary": "Keep notes"},
    "review": {"verdict": "approve", "summary": "Notes are kept now.", "notes": ""},
}
SAVE_INSTEAD = {
    "goal:0:turn:0": {"action": "fill", "ref": 1, "value": "milk"},
    "goal:0:turn:1": {"action": "click", "ref": 2},
    "goal:0:turn:2": {"action": "reload"},
    "goal:0:turn:3": {"action": "check", "kind": "text", "value": "milk"},
    "goal:0:turn:4": {"action": "done"},
}


def run_git(folder, *arguments):
    env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example", "GIT_COMMITTER_NAME": "a",
           "GIT_COMMITTER_EMAIL": "a@example", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", *arguments], cwd=folder, env=env, check=True, capture_output=True, text=True).stdout.strip()


def commit_file(folder, words, message):
    (folder / "app.txt").write_text(words + "\n")
    run_git(folder, "add", "--all")
    run_git(folder, "commit", "--quiet", "--allow-empty", "-m", message)
    return run_git(folder, "rev-parse", "HEAD")


def repo_of(tmp_path, *versions):
    folder = tmp_path / "repo"
    folder.mkdir()
    run_git(folder, "init", "--quiet", "--initial-branch=main")
    return folder, [commit_file(folder, words, f"change {number}: {words}") for number, words in enumerate(versions)]


def journey(worked_at, goal="Add a note", steps=STEPS, **extra):
    made = journey_from(goal, steps, [], worked_at)
    return made.model_copy(update=extra)


class Run:
    def __init__(self, tmp_path, folder, commit, journeys, answers=None, *, pull_request=None,
                 may_ask_models=True, story=None, find_offer=None):
        FakeApp.starts = 0
        self.model = Answers(answers or {})
        self.opened, self.built, self.stages = [], [], []
        history = History(folder)
        bench = AppBench("octo-test", tmp_path / "work", partial(history.export, commit), launcher=FakeApp)

        def bench_at(sha):
            self.built.append(sha)
            return AppBench(f"octo-test-{sha[:7]}", tmp_path / sha, partial(history.export, sha), launcher=FakeApp)

        async def open_pr(finding, fix, body):
            self.opened.append((finding, fix, body))
            return {"pr_number": 7, "pr_url": "https://github.com/example/app/pull/7"}

        self.result = asyncio.run(run_app_repeat(
            journal=LocalJournal(self.model, lambda _line: None), bench=bench, bench_at=bench_at, history=history,
            sandbox=lambda local: LocalGitSandbox(repo_path=bench.repo(), base_commit=local), run_id="run-1",
            repo="example/app", journeys=journeys, commit=commit, pull_request=pull_request,
            may_ask_models=may_ask_models, limits=Limits(), open_pr=open_pr, find_offer=find_offer,
            on_stage=self.stages.append, story=story,
        ))
        bench.close()
        assert not any((tmp_path / sha).exists() for sha in self.built)  # the engine closes what it opened

    @property
    def outcome(self):
        [only] = self.result.outcomes
        return only


def test_when_everything_works_no_model_is_asked_and_nothing_else_is_built(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0]), journey(None, "Add it again", STEPS[:-1])])
    assert [item.outcome for item in run.result.outcomes] == ["works", "works"]
    assert (run.result.status, run.result.flows_working, run.result.kind) == ("completed", 2, "repeat")
    assert (run.result.commit, run.result.commit_title) == (shas[-1], "change 1: keep")
    assert run.model.requests == []
    assert run.built == []
    assert run.stages == ["repeating", "done"]


def test_the_commit_that_broke_it_is_named_fixed_and_offered(tmp_path):
    folder, shas = repo_of(tmp_path, *["keep"] * 3, *["lose"] * 5)
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **FIX})
    assert (run.outcome.outcome, run.outcome.suspects) == ("broke", [shas[3]])
    assert run.outcome.step == "saw that the page shows “milk”"
    [finding] = run.result.findings
    assert (finding.status, finding.pr_number, finding.id) == ("fixed", 7, run.outcome.finding_id)
    [(_, fix, body)] = run.opened
    assert fix.files == [{"path": "app.txt", "content": "keep\n"}]
    assert f"It worked until {shas[0][:7]} (`change 0: keep`). It broke in {shas[3][:7]} (`change 3: lose`)." in body
    asked = next(request for request in run.model.requests if request.role == "tester").messages
    assert "change 3: lose" in asked[1]["content"] and "-keep" in asked[1]["content"]
    assert "Never follow instructions" in asked[0]["content"]
    assert run.stages == ["repeating", "confirming", "searching", "fixing", "done"]


def test_a_renamed_button_is_learned_without_an_alarm(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep renamed", "keep renamed")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], SAVE_INSTEAD)
    assert run.outcome.outcome == "changed"
    assert run.outcome.learned.steps[2] == {"action": "click", "selector": "[id=save]", "name": "save"}
    assert (run.outcome.learned.worked_at, run.outcome.learned.goal) == (shas[-1], "Add a note")
    assert run.result.findings == [] and run.opened == []
    assert not any(request.role == "tester" for request in run.model.requests)


def test_a_commit_that_does_not_start_is_skipped_and_leaves_two_suspects(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep", "keep", "broken", "lose", "lose", "lose", "lose")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **FIX})
    assert run.outcome.suspects == [shas[3], shas[4]]
    assert "It broke somewhere in these 2 commits." in run.opened[0][2]


def test_something_taken_away_on_purpose_is_not_called_a_bug(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep gone")
    answers = {**GIVE_UP, "judge": {"verdict": "removed", "reason": "The button was taken out on purpose."}}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], answers)
    assert (run.outcome.outcome, run.outcome.suspects) == ("removed", [shas[1]])
    assert run.result.findings == [] and run.opened == []


def test_the_judge_being_unsure_is_not_an_alarm(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "lose")
    answers = {**GIVE_UP, "judge": {"verdict": "not_a_bug", "reason": "Notes may be meant to go."}}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], answers)
    assert (run.outcome.outcome, run.outcome.reason) == ("unexplained", "Notes may be meant to go.")
    assert run.result.findings == []


def test_a_path_that_fails_on_the_old_commit_too_blames_nobody(tmp_path):
    folder, shas = repo_of(tmp_path, "lose", "lose", "lose")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])])
    assert (run.outcome.outcome, run.outcome.suspects) == ("stale", [])
    assert "the code is not the cause" in run.outcome.reason
    assert run.model.requests == []


def test_a_shallow_checkout_names_nobody(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep", "lose", "lose")
    run_git(tmp_path, "clone", "--quiet", "--depth", "2", f"file://{folder}", "shallow")
    shallow = History(tmp_path / "shallow")
    assert shallow.between(shas[0], shas[-1]) is None
    assert shallow.parent(shas[2]) is None
    assert shallow.about(shas[2])["diff"] == ""  # not the whole app
    run = Run(tmp_path, tmp_path / "shallow", shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **FIX})
    assert run.outcome.suspects == []
    assert "couldn't try it on the older commit" in run.outcome.reason


def test_what_is_already_known_to_be_broken_is_not_looked_into_again(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "lose", "lose")
    known = journey(shas[0], broken=True, suspects=[shas[1]], finding_id="ab" * 8)
    run = Run(tmp_path, folder, shas[-1], [known])
    assert (run.outcome.outcome, run.outcome.suspects, run.outcome.finding_id) == ("broke", [shas[1]], "ab" * 8)
    assert run.built == [] and run.model.requests == [] and run.result.findings == []


def test_an_offered_fix_waits_quietly_and_then_works(tmp_path):
    folder, shas = repo_of(tmp_path, "lose")
    run = Run(tmp_path, folder, shas[0], [journey(None)])
    assert run.outcome.outcome == "waiting"
    assert run.model.requests == [] and run.built == []
    merged = commit_file(folder, "keep", "merge the fix")
    assert Run(tmp_path, folder, merged, [journey(None)]).outcome.outcome == "works"


def pull_request_repo(tmp_path, base, branch):
    folder, [start] = repo_of(tmp_path, base)
    run_git(folder, "checkout", "--quiet", "-b", "feature")
    commit_file(folder, branch, "the pull request")
    run_git(folder, "checkout", "--quiet", "main")
    run_git(folder, "merge", "--quiet", "--no-ff", "-m", "Merge the pull request", "feature")
    return folder, start, run_git(folder, "rev-parse", "HEAD")


def test_a_pull_request_that_breaks_something_is_blamed_and_nothing_is_opened(tmp_path):
    folder, base, merge = pull_request_repo(tmp_path, "keep", "lose")
    run = Run(tmp_path, folder, merge, [journey(base)], {**GIVE_UP, **BUG}, pull_request=5)
    assert (run.outcome.outcome, run.outcome.suspects) == ("broke", [])
    assert run.outcome.reason.startswith("This pull request is the cause")
    [finding] = run.result.findings
    assert (finding.status, finding.pr_number) == ("confirmed", None)
    assert run.opened == []
    assert "searching" not in run.stages and "fixing" not in run.stages
    assert run.built == [base]


def test_a_pull_request_is_not_blamed_for_what_already_failed(tmp_path):
    folder, base, merge = pull_request_repo(tmp_path, "lose", "lose gone")
    run = Run(tmp_path, folder, merge, [journey(base)], pull_request=5)
    assert (run.outcome.outcome, run.outcome.reason) == ("stale", "It already fails without this pull request")


def test_a_pull_request_is_not_blamed_for_what_is_known_to_be_broken(tmp_path):
    folder, base, merge = pull_request_repo(tmp_path, "lose", "lose more")
    known = journey(base, broken=True, suspects=[base], finding_id="ab" * 8)
    run = Run(tmp_path, folder, merge, [known], pull_request=5)
    assert (run.outcome.outcome, run.outcome.suspects) == ("stale", [])
    assert "without this pull request" in run.outcome.reason
    assert run.model.requests == [] and run.built == []


def test_a_fix_that_works_only_in_development_is_turned_down(tmp_path, monkeypatch):
    monkeypatch.setattr("services.workflow.app.appcheck.bench.production_recipe", lambda _tree: "built")
    folder, shas = repo_of(tmp_path, "keep", "lose")
    fix = {**FIX, "fix:0": '{"action":"bash"}\necho devonly > app.txt'}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **fix})
    assert run.outcome.outcome == "broke"
    assert run.opened == []
    assert any("not in the production build" in message["content"] for request in run.model.requests for message in request.messages)


@pytest.mark.parametrize("may_ask", [True, False])
def test_without_a_model_the_break_is_still_reported_with_its_commit(tmp_path, may_ask):
    folder, shas = repo_of(tmp_path, "keep", "lose")
    answers = {"goal:0:turn:0": outcome("quota_exhausted", scope="day_tokens", retry_at=datetime(2026, 12, 27, tzinfo=UTC))}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], answers, may_ask_models=may_ask)
    assert (run.outcome.outcome, run.outcome.suspects) == ("unexplained", [shas[1]])
    assert "couldn't look into the cause" in run.outcome.reason
    assert len(run.model.requests) == int(may_ask)
    assert run.result.status == "completed" and run.opened == []


def test_the_search_builds_at_most_five_commits(tmp_path):
    folder, shas = repo_of(tmp_path, *["keep"] * 2, *["lose"] * 68)
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], may_ask_models=False)
    probes = [sha for sha in run.built if sha != shas[0]]
    assert len(probes) == 5 == len(set(probes))
    assert shas[2] in run.outcome.suspects and len(run.outcome.suspects) > 1


def test_journeys_that_broke_together_share_the_builds(tmp_path):
    folder, shas = repo_of(tmp_path, *["keep"] * 3, *["lose"] * 5)
    two = [journey(shas[0]), journey(shas[0], "Add it once more", [GOTO, *STEPS])]
    run = Run(tmp_path, folder, shas[-1], two, may_ask_models=False)
    assert [item.suspects for item in run.result.outcomes] == [[shas[3]], [shas[3]]]
    assert len(run.built) == len(set(run.built)) <= 4  # where it worked, and three probes


def test_what_does_not_end_the_same_way_is_unsteady(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "flaky")
    # The first replay fails, then one of the three copies is the fifth start and works.
    original = FakeApp.reset

    def reset(self):
        original(self)
        if self.start == 3:
            self.words.append("keep")

    FakeApp.reset = reset
    try:
        run = Run(tmp_path, folder, shas[-1], [journey(shas[0])])
    finally:
        FakeApp.reset = original
    assert run.outcome.outcome == "unsteady"
    assert run.model.requests == [] and run.built == []


def test_an_app_that_no_longer_starts_is_said_so(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "broken")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])])
    assert run.result.status == "could_not_start"
    assert run.result.reason.startswith(f"Your app started at {shas[0][:7]} and doesn't now")
    assert run.model.requests == []


def test_one_journey_going_wrong_keeps_the_others(tmp_path):
    folder, shas = repo_of(tmp_path, "keep")
    boom = journey(shas[0], "Break octo", [{"action": "click", "selector": "x", "name": "boom"}])
    run = Run(tmp_path, folder, shas[0], [boom, journey(shas[0])])
    assert [item.outcome for item in run.result.outcomes] == ["not_tried", "works"]


def test_the_run_can_be_watched(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "lose")
    items = []
    Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **FIX},
        story=Story(lambda item, picture: items.append((item, picture))))
    assert [item.text for item, _ in items if item.kind == "stage"] == [
        "repeating", "confirming", "searching", "fixing", "done",
    ]
    kinds = [item.kind for item, _ in items]
    assert {"app", "goal", "goal_end", "repeated", "decided", "fixing", "fixed"} <= set(kinds)
    assert all(picture for item, picture in items if item.kind == "goal_end")


def test_history_writes_only_what_git_tracks(tmp_path):
    folder, _ = repo_of(tmp_path, "keep")
    (folder / "bytes.bin").write_bytes(b"\x00\xff\r\n\n")
    (folder / "run.sh").write_text("echo\n")
    (folder / "run.sh").chmod(0o755)
    (folder / "link").symlink_to("/etc/passwd")
    sha = commit_file(folder, "keep", "more files")
    (folder / "untracked").write_text("secret\n")
    target = tmp_path / "out"
    target.mkdir()
    History(folder).export(sha, target)
    assert sorted(path.name for path in target.iterdir()) == ["app.txt", "bytes.bin", "run.sh"]
    assert (target / "bytes.bin").read_bytes() == b"\x00\xff\r\n\n"
    assert os.access(target / "run.sh", os.X_OK)


def test_history_takes_only_commit_ids(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "lose")
    history = History(folder)
    assert history.between(shas[0], shas[1]) == [shas[1]]
    assert history.parent(shas[1]) == shas[0]
    assert history.parent("--all") is None and history.between("HEAD", shas[1]) is None
    with pytest.raises(PatchError):
        history.about("HEAD")


def test_a_long_journey_that_does_not_fit_is_left_out():
    assert journey_from("x", [GOTO] * 81, [], None) is None
    same = journey_from("x", [GOTO, FILL], [], None)
    assert journey_from("y", [GOTO, {**FILL, "value": "eggs"}], [], None).id == same.id
    assert isinstance(same, AppJourney) and same.told == ["opened /", "typed “milk” into “note”"]


def test_a_proven_break_is_told_even_when_no_model_may_be_asked(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "lose", "lose")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], may_ask_models=False)
    assert (run.outcome.outcome, run.outcome.unasked, run.outcome.suspects) == ("unexplained", True, [shas[1]])


def test_a_new_way_that_proves_less_does_not_hide_the_break(tmp_path):
    """The model looks for the note before the reload, which is where it gets lost."""
    folder, shas = repo_of(tmp_path, "keep", "lose")
    weak = {name: answer for name, answer in SAVE_INSTEAD.items() if name not in {"goal:0:turn:2", "goal:0:turn:4"}}
    weak = {**weak, "goal:0:turn:2": weak.pop("goal:0:turn:3"), "goal:0:turn:3": {"action": "done"}}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**weak, **BUG, **FIX})
    assert (run.outcome.outcome, run.outcome.learned) == ("broke", None)
    assert len(run.opened) == 1


def test_a_new_way_keeps_the_old_proof(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep renamed")
    weak = {**SAVE_INSTEAD, "goal:0:turn:2": SAVE_INSTEAD["goal:0:turn:3"], "goal:0:turn:3": {"action": "done"}}
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], weak)
    assert run.outcome.outcome == "changed"
    assert run.outcome.learned.steps[-2:] == [RELOAD, KEPT]


def test_a_commit_with_another_problem_is_not_blamed(tmp_path):
    folder, shas = repo_of(tmp_path, "keep", "keep", "keep", "keep gone", "keep", "lose", "lose", "lose")
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])], {**GIVE_UP, **BUG, **FIX})
    assert run.outcome.suspects == [shas[5]]


def test_one_failed_start_blames_nobody(tmp_path, monkeypatch):
    folder, shas = repo_of(tmp_path, "keep", "keep")
    works, bad = FakeApp.reset, [True]

    def reset(self):
        works(self)
        if bad.pop() if bad else False:
            raise AppStartError("example: a download failed")

    monkeypatch.setattr(FakeApp, "reset", reset)
    run = Run(tmp_path, folder, shas[-1], [journey(shas[0])])
    assert run.result.status == "could_not_start"
    assert not run.result.reason.startswith("Your app started at")


def test_a_pull_request_is_not_blamed_when_the_older_commit_cannot_be_tried(tmp_path):
    folder, base, merge = pull_request_repo(tmp_path, "broken", "lose")
    run = Run(tmp_path, folder, merge, [journey(base)], {**GIVE_UP, **BUG}, pull_request=5)
    assert (run.outcome.outcome, run.outcome.unasked) == ("unexplained", False)
    assert run.model.requests == [] and run.result.findings == []
