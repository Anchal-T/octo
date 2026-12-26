import asyncio
import io
import json
import subprocess
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from services.workflow.app import app_check_run
from services.workflow.app.app_check_run import unpack
from services.workflow.app.appcheck.bench import AppBench, git, make_repo
from services.workflow.app.appcheck.explore import (
    Cap,
    Controls,
    _dead_controls,
    fingerprint,
    idle_finding,
    use_messages,
)
from services.workflow.app.appcheck.launch import AppStartError
from services.workflow.app.appcheck.local import LocalJournal
from services.workflow.app.appcheck.recipe import production_recipe
from services.workflow.app.appcheck.repair import fix_messages
from services.workflow.app.appcheck.run import Limits, journey_from, run_app_check
from services.workflow.app.appcheck.story import STEPS_LIMIT, Story
from services.workflow.app.main import app
from services.workflow.app.repo_actions import parse_raw_action
from services.workflow.app.sandbox import LocalGitSandbox
from services.workflow.tests.app_check_fakes import Answers, FakeApp, outcome

ADD_A_NOTE = {
    "plan:0": {"goals": ["Add a note and check it stays"]},
    "goal:0:turn:0": {"action": "fill", "ref": 1, "value": "milk"},
    "goal:0:turn:1": {"action": "click", "ref": 2},
    "goal:0:turn:2": {"action": "reload"},
}
LOST = {
    "goal:0:turn:3": {
        "action": "bug", "title": "Notes are lost", "expected": "The note stays", "actual": "It is gone",
        "check": {"kind": "text", "value": "milk"},
    },
    "judge": {"verdict": "bug", "reason": "Lost data."},
}
FIX = {
    "fix:0": '{"action":"bash"}\necho keep > app.txt',
    "fix:1": {"action": "submit", "summary": "Keep notes"},
    "review": {"verdict": "approve", "summary": "Notes are kept now.", "notes": ""},
}


def check(tmp_path, answers, *, app="lose", **options):
    FakeApp.starts = 0
    model = Answers(answers)
    opened = []

    async def open_pr(finding, fix, body):
        opened.append((finding, fix, body))
        return {"pr_number": 7, "pr_url": "https://github.com/example/app/pull/7"}

    def source(tree: Path):
        (tree / "app.txt").write_text(app + "\n")

    bench = AppBench("octo-test", tmp_path / "work", source, launcher=FakeApp)
    options.setdefault("limits", Limits(goals=1))
    result = asyncio.run(
        run_app_check(
            journal=LocalJournal(model, lambda _line: None), bench=bench,
            sandbox=lambda commit: LocalGitSandbox(repo_path=bench.repo(), base_commit=commit),
            run_id="run-1", repo="example/app", flows=[], open_pr=open_pr, **options,
        )
    )
    bench.close()
    return result, model, opened


def test_a_bug_nobody_reported_is_found_proven_fixed_and_offered(tmp_path):
    result, model, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX})
    assert result.status == "completed"
    [finding] = result.findings
    assert (finding.status, finding.pr_number) == ("fixed", 7)
    assert finding.steps == ["opened /", "typed “milk” into “note”", "clicked “add”", "reloaded the page"]
    [(_, fix, body)] = opened
    assert fix.files == [{"path": "app.txt", "content": "keep\n"}]
    assert "failed 3 out of 3 times" in body
    assert {request.source for request in model.requests} == {"app_check"}


def test_a_fix_that_does_not_fix_it_is_never_offered(tmp_path):
    wrong = {**FIX, "fix:0": '{"action":"bash"}\necho nothing > app.txt'}
    wrong |= {f"fix:{turn}": {"action": "submit", "summary": "Fixed"} for turn in range(1, 9)}
    result, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **wrong}, limits=Limits(goals=1, fix_turns=3))
    assert result.findings[0].status == "confirmed"
    assert opened == []


def test_a_change_that_was_never_submitted_is_still_tested(tmp_path):
    looking = {f"fix:{turn}": '{"action":"bash"}\ncat app.txt' for turn in range(1, 3)}
    result, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX, **looking}, limits=Limits(goals=1, fix_turns=3))
    assert result.findings[0].status == "fixed"
    assert opened[0][1].files == [{"path": "app.txt", "content": "keep\n"}]


def test_an_unsubmitted_change_that_does_not_help_is_not_offered(tmp_path):
    wrong = {**FIX, "fix:0": '{"action":"bash"}\necho nothing > app.txt'}
    wrong |= {f"fix:{turn}": '{"action":"bash"}\ncat app.txt' for turn in range(1, 3)}
    result, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **wrong}, limits=Limits(goals=1, fix_turns=3))
    assert result.findings[0].status == "confirmed"
    assert opened == []


def test_a_models_leftover_tool_tag_is_not_part_of_the_command():
    bash = parse_raw_action('{"action": "bash"}\ncat app.py</parameter>', reproducer=False)
    assert bash.command.strip() == "cat app.py"
    kept = 'print("</parameter> in the middle")\n'
    write = parse_raw_action('{"action": "write_file", "path": "a.py"}\n' + kept, reproducer=False)
    assert write.content == kept


def test_what_happens_only_sometimes_is_not_called_a_bug(tmp_path):
    # Starts 1 to 3 look around and try the goal. 4 to 6 try to confirm it.
    result, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST}, app="flaky")
    assert [item.status for item in result.findings] == ["not_repeatable"]
    assert opened == []


def test_the_second_opinion_can_say_no(tmp_path):
    answers = {**ADD_A_NOTE, **LOST, "judge": {"verdict": "not_a_bug", "reason": "Notes are meant to go."}}
    result, _, opened = check(tmp_path, answers)
    assert (result.findings[0].status, result.findings[0].reason) == ("not_a_bug", "Notes are meant to go.")
    assert opened == []


def test_a_model_cannot_claim_a_bug_the_app_does_not_have(tmp_path):
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, **LOST, "goal:0:turn:4": {"action": "done"}}, app="keep")
    assert result.findings == []


def test_a_crash_is_reported_even_if_the_model_ignores_it(tmp_path):
    answers = {**ADD_A_NOTE, "goal:0:turn:2": {"action": "done"}, "judge": LOST["judge"], **FIX}
    result, _, opened = check(tmp_path, answers, app="crash")
    assert result.findings[0].actual == "the server answered 500 to POST /notes"
    assert result.findings[0].status == "fixed"
    assert len(opened) == 1


def test_a_bug_with_a_pull_request_is_left_to_its_owner(tmp_path):
    async def find_offer(_finding):
        return {"pr_number": 3, "pr_url": "https://github.com/example/app/pull/3"}

    result, model, opened = check(tmp_path, {**ADD_A_NOTE, **LOST}, find_offer=find_offer)
    assert (result.findings[0].status, result.findings[0].pr_number) == ("confirmed", 3)
    assert opened == []
    assert not any(request.role == "fixer" for request in model.requests)


def test_a_quota_stop_keeps_what_was_found(tmp_path):
    retry_at = datetime(2026, 12, 26, tzinfo=UTC)
    stop = outcome("quota_exhausted", retry_at=retry_at, scope="day_tokens")
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, "goal:0:turn:2": stop})
    assert (result.status, result.retry_at) == ("quota_exhausted", retry_at)
    assert result.goals_tried == ["Add a note and check it stays"]


def test_one_empty_model_reply_does_not_end_the_check(tmp_path):
    empty = outcome("failed", error_code="invalid_provider_response", reason="empty")
    later = {"goal:0:turn:4": LOST["goal:0:turn:3"], "goal:0:turn:3": empty}
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX, **later})
    assert (result.status, result.findings[0].status) == ("completed", "fixed")


def test_a_bug_already_found_survives_a_model_that_stops_while_looking(tmp_path):
    answers = {
        **ADD_A_NOTE, **LOST, **FIX,
        "plan:0": {"goals": ["Add a note and check it stays", "Add two notes"]},
        "goal:1:turn:0": outcome("failed", error_code="blocked", reason="stopped"),
    }
    result, _, opened = check(tmp_path, answers, limits=Limits(goals=2))
    assert (result.status, result.findings[0].status) == ("completed", "fixed")
    assert len(opened) == 1


def test_a_dead_button_is_found_even_if_no_goal_clicks_it(tmp_path):
    question = "Where should messages be sent?"
    answers = {
        **ADD_A_NOTE, "goal:0:turn:3": {"action": "done"},
        "judge": {"verdict": "unfinished", "reason": "Sending was never built.", "question": question},
    }
    result, model, opened = check(tmp_path, answers, app="keep dead")
    [finding] = result.findings
    assert (finding.title, finding.status, finding.question) == ("“send” does nothing", "unfinished", question)
    assert finding.steps == ["opened /", "clicked “send”"]
    assert opened == []
    assert not any(request.role == "fixer" for request in model.requests)


def test_a_dead_button_on_the_way_is_one_finding_in_the_models_words(tmp_path):
    answers = {
        "plan:0": {"goals": ["Send a note"]},
        "goal:0:turn:0": {"action": "click", "ref": 3},
        "goal:0:turn:1": {"action": "wait"},
        "goal:0:turn:2": {
            "action": "bug", "title": "Sending does nothing", "expected": "It is sent", "actual": "Nothing",
            "check": {"kind": "text", "value": "sent"},
        },
        "goal:1:turn:0": {"action": "done"},
        "judge": {"verdict": "unfinished", "reason": "Never built.", "question": "Sent to whom?"},
    }
    result, _, _ = check(tmp_path, answers, app="keep dead")
    assert [(item.title, item.status) for item in result.findings] == [("Sending does nothing", "unfinished")]


def test_a_report_belongs_to_the_dead_button_it_names():
    trail, crashes = [{"action": "goto", "path": "/"}], []
    for name in ("Add", "Send Message", "Our Story"):
        click = {"action": "click", "selector": name, "name": name}
        crashes.append(idle_finding("Look around", trail, click, "nothing"))
        trail = [*trail, click]
    assert _dead_controls(crashes, trail, "Send Message button does nothing") == [crashes[1]]
    assert _dead_controls(crashes, trail, "Add and Our Story do nothing") == [crashes[0], crashes[2]]
    assert _dead_controls(crashes, trail, "Nothing happens") == [crashes[2]]  # no name, so it means the last click
    assert _dead_controls(crashes, [*trail, {"action": "reload"}], "The address is wrong") == []


def test_the_fixer_is_told_what_waits_for_the_owner():
    finding = {"title": "Shop does nothing", "steps": [], "expected": "", "actual": ""}
    app = {"kind": "node", "notes": "", "files": []}
    proof = {"error": "", "text": "", "logs": ""}
    said = fix_messages("a/b", app, finding, proof, "", "It should scroll.", ["“Add to Cart” does nothing"])[1]["content"]
    assert "Why it is a bug: It should scroll." in said
    assert "don't build these: “Add to Cart” does nothing" in said


def test_the_judge_sees_the_source_and_the_owners_notes(tmp_path):
    _, model, _ = check(tmp_path, {**ADD_A_NOTE, **LOST, "judge": {"verdict": "not_a_bug", "reason": "x"}}, app="lose note add")
    [asked] = [request for request in model.requests if request.role == "tester"]
    assert "1:lose note add" in asked.messages[1]["content"]
    assert "The owner's notes: none" in asked.messages[1]["content"]


def test_a_fix_that_invents_a_feature_becomes_a_question(tmp_path):
    review = {"verdict": "needs_owner", "summary": "It makes up a mailbox.", "question": "Which address gets these?"}
    result, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX, "review": review})
    assert (result.findings[0].status, result.findings[0].question) == ("unfinished", "Which address gets these?")
    assert opened == []


@pytest.mark.parametrize(("before", "status"), [("lose", "confirmed"), ("broken", "fixed")])
def test_a_fix_must_work_in_production_if_octo_can_run_that(tmp_path, monkeypatch, before, status):
    """`before` is what the unchanged production build does. If it can't start, it proves nothing."""
    monkeypatch.setattr("services.workflow.app.appcheck.bench.production_recipe", lambda _tree: "built")
    start = FakeApp.reset

    def reset(self):
        start(self)
        if self.built and "lose" in self.words and before == "broken":
            raise AppStartError("no production build")

    monkeypatch.setattr(FakeApp, "reset", reset)
    fix = {**FIX, "fix:0": '{"action":"bash"}\necho devonly > app.txt'}
    fix |= {f"fix:{turn}": {"action": "submit", "summary": "Fixed"} for turn in range(1, 9)}
    result, model, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **fix}, limits=Limits(goals=1, fix_turns=3))
    assert result.findings[0].status == status
    assert len(opened) == (status == "fixed")
    if opened:
        assert "production build was tried" not in opened[0][2]
    else:
        assert any("not in the production build" in message["content"] for request in model.requests for message in request.messages)


def test_the_pull_request_says_when_production_was_tried(tmp_path, monkeypatch):
    monkeypatch.setattr("services.workflow.app.appcheck.bench.production_recipe", lambda _tree: "built")
    _, _, opened = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX})
    assert "The production build was tried too" in opened[0][2]


def test_two_changes_to_the_same_lines_do_not_merge(tmp_path):
    bench = AppBench("octo-test", tmp_path / "work", lambda tree: (tree / "app.txt").write_text("\n".join("abcdefghi") + "\n"), launcher=FakeApp)

    def patch(old, new):
        edited = tmp_path / f"edited-{new}"
        subprocess.run(["cp", "-r", bench.repo(), edited], check=True)
        path = edited / "app.txt"
        path.write_text(path.read_text().replace(old, new))
        git(edited, "add", "--all")
        return git(edited, "diff", "--cached", "HEAD")

    first = patch("a", "one")
    assert bench.merges(patch("i", "two"), [first]) == {"ok": True}
    assert bench.merges(patch("a", "three"), [first]) == {"ok": False}


def node_app(tmp_path, scripts, **files):
    (tmp_path / "package.json").write_text(json.dumps({"scripts": scripts}))
    for name, text in files.items():
        (tmp_path / name.replace("__", ".")).write_text(text)
    return production_recipe(tmp_path)


def test_production_is_a_static_page_or_the_start_script(tmp_path):
    page = {"dev": "vite --port 3000", "build": "vite build"}
    built = node_app(tmp_path, page, __env__example="VITE_NAME=a $b\n")
    assert "RUN npm run build" in built.generated
    assert 'ENV VITE_NAME="a \\$b"' in built.generated
    assert "octo-serve.cjs 8000" in built.generated
    server = node_app(tmp_path, {"dev": "next dev", "build": "next build", "start": "next start"})
    assert "npm run build" in server.generated and "npm run start" in server.generated


@pytest.mark.parametrize(
    ("scripts", "files"),
    [
        ({"dev": "vite & node api.js", "build": "vite build"}, {}),  # the page alone is not the app
        ({"dev": "vite", "build": "vite build"}, {"vite__config__ts": "server: {proxy: {}}"}),
        ({"dev": "vite"}, {}),
        ({"start": "node server.js"}, {}),
        ({"dev": "vite", "build": "vite build"}, {"octo__yaml": "start: npm run preview"}),
    ],
)
def test_production_is_left_out_when_octo_cannot_run_it(tmp_path, scripts, files):
    assert node_app(tmp_path, scripts, **files) is None


def test_what_no_goal_touched_becomes_one_more_goal(tmp_path):
    answers = {
        "plan:0": {"goals": ["Look at the page"]},
        "goal:0:turn:0": {"action": "fill", "ref": 1, "value": "milk"},
        "goal:0:turn:1": {"action": "done"},
        "goal:1:turn:0": {"action": "done"},
    }
    result, _, _ = check(tmp_path, answers)
    assert len(result.goals_tried) == 2
    assert "button “add”" in result.goals_tried[1]
    assert "note" not in result.goals_tried[1]


def test_rows_of_the_same_control_count_once():
    def row(number):
        return [
            {"role": "checkbox", "name": f"task {number}", "selector": f"li:nth-of-type({number}) > input"},
            {"role": "button", "name": "delete", "selector": f"li:nth-of-type({number}) > button"},
            {"role": "link", "name": "home", "selector": "a"},
        ]

    page = {"elements": row(1) + row(2)}
    controls = Controls()
    controls.look(page)
    assert controls.leftover_goal().count("“") == 2
    controls.use(page, {"action": "click", "selector": "li:nth-of-type(2) > input"})
    controls.use(page, {"action": "click", "selector": "li:nth-of-type(1) > button"})
    assert controls.leftover_goal() is None


def test_an_app_that_does_not_start_says_why(tmp_path):
    result, model, _ = check(tmp_path, {}, app="broken")
    assert result.status == "could_not_start"
    assert "example log" in result.reason
    assert model.requests == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("ln -s /etc/passwd app2.txt", "link or a program file"),
        ("chmod +x app.txt", "link or a program file"),
        ("mkdir .github; echo x > .github/a.yml", "must not be changed"),
        ("echo x > octo.yaml", "must not be changed"),
        ("echo x > .env", "must not be changed"),
    ],
)
def test_a_fix_may_only_change_ordinary_source_files(tmp_path, change, message):
    bench = AppBench("octo-test", tmp_path / "work", lambda tree: (tree / "app.txt").write_text("lose\n"), launcher=FakeApp)
    edited = tmp_path / "edited"
    subprocess.run(["cp", "-r", bench.repo(), edited], check=True)
    subprocess.run(change, shell=True, cwd=edited, check=True)
    git(edited, "add", "--all", "--force")
    result = bench.verify_patch(git(edited, "diff", "--cached", "HEAD"), [{"action": "goto", "path": "/"}], [], [])
    assert not result["verified"]
    assert message in result["observation"]


def test_a_long_page_still_fits_the_models_limit():
    page = {
        "path": "/", "title": "t", "text": "word " * 5000, "text_cut": True, "more_elements": 3,
        "elements": [{"ref": n, "role": "link", "name": "n" * 60} for n in range(200)],
    }
    for cap in (Cap(5500), Cap(5500, strict=True)):
        assert cap.fits(use_messages("goal", [{"action": "reload"}] * 50, page, "", 3, cap))


def test_the_same_bug_keeps_its_id():
    check_500 = [{"kind": "no_server_error"}]
    assert fingerprint([], check_500, "the server answered 500 to GET /recipes/1") == fingerprint(
        [{"action": "reload"}], check_500, "the server answered 500 to GET /recipes/27"
    )


def test_source_archives_cannot_write_outside_their_folder(tmp_path):
    def archive(link=None):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as tar:
            info = tarfile.TarInfo("app-abc/readme.md")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"hi"))
            if link:
                member = tarfile.TarInfo("app-abc/link")
                member.type, member.linkname = tarfile.SYMTYPE, link
                tar.addfile(member)
        data.seek(0)
        return data

    target = tmp_path / "ok"
    target.mkdir()
    unpack(archive(), target)
    assert (target / "readme.md").read_text() == "hi"
    for link in ("/etc/passwd", "../../secret"):
        with pytest.raises(tarfile.TarError):
            unpack(archive(link), target)


def test_start_and_status_need_the_shared_token(monkeypatch):
    async def call(method, headers):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            body = {"json": {"run_id": "run-1", "repo": "example/app"}} if method == "POST" else {}
            path = "/v1/app-checks" if method == "POST" else "/v1/app-checks/run-1"
            return (await client.request(method, path, headers=headers, **body)).status_code

    for method in ("POST", "GET"):
        monkeypatch.setattr(app_check_run, "config", app_check_run.AppCheckSettings())
        assert asyncio.run(call(method, {})) == 503
        monkeypatch.setattr(app_check_run, "config", app_check_run.AppCheckSettings(enabled=True, internal_token="example"))
        assert asyncio.run(call(method, {"X-Octo-Internal": "wrong"})) == 401


def test_an_apps_own_git_settings_never_run_anything(tmp_path):
    tree, ran = tmp_path / "app", tmp_path / "ran"
    (tree / ".config/git").mkdir(parents=True)
    settings = f'[core]\n\tfsmonitor = "touch {ran}; false"\n[filter "x"]\n\tclean = "touch {ran}; cat"\n'
    (tree / ".gitconfig").write_text(settings)
    (tree / ".config/git/config").write_text(settings)
    (tree / ".gitattributes").write_text("* filter=x\n")
    (tree / "app.txt").write_text("hello\n")
    make_repo(tree)
    git(tree, "status")
    assert not ran.exists()


def told(tmp_path, answers, **options):
    items = []
    result, _, _ = check(tmp_path, answers, story=Story(lambda item, picture: items.append((item, picture))), **options)
    return result, items


def test_the_owner_can_follow_what_octo_does(tmp_path):
    result, items = told(tmp_path, {**ADD_A_NOTE, **LOST, **FIX})
    [finding] = result.findings
    assert [item.text for item, _ in items if item.kind == "stage"] == [
        "starting_app", "using_app", "confirming", "fixing", "done",
    ]
    assert [item.seq for item, _ in items] == list(range(1, len(items) + 1))
    items = [(item, picture) for item, picture in items if item.kind not in {"stage", "app"}]
    assert [(item.kind, item.goal, item.outcome) for item, _ in items] == [
        ("step", None, None), ("goal", 1, None), *[("step", 1, None)] * 4, ("problem", 1, None),
        ("goal_end", 1, "problem"), ("repeated", None, None), ("decided", None, "bug"), ("fixing", None, None),
        ("fixed", None, None),
    ]
    assert "+keep" in items[-1][0].detail
    assert [item.text for item, _ in items if item.goal and item.kind == "step"] == finding.steps
    assert {item.finding_id for item, _ in items if item.kind in {"problem", "repeated", "decided", "fixed"}} == {finding.id}
    pictures = {item.kind: picture for item, picture in items}
    assert b"milk" not in pictures["repeated"]  # before: the note is gone
    assert b"milk" in pictures["fixed"]  # after: it stays


def test_the_story_says_what_worked_and_what_only_looked_wrong(tmp_path):
    answers = {**ADD_A_NOTE, "goal:0:turn:3": {"action": "check", "kind": "text", "value": "milk"}, "goal:0:turn:4": {"action": "done"}}
    _, items = told(tmp_path / "works", answers, app="keep")
    assert [item.outcome for item, _ in items if item.kind == "goal_end"] == ["works"]
    assert "saw that the page shows “milk”" in [item.text for item, _ in items]
    _, items = told(tmp_path / "meant", {**ADD_A_NOTE, **LOST, "judge": {"verdict": "not_a_bug", "reason": "Notes are meant to go."}})
    assert [(item.outcome, item.text) for item, _ in items if item.kind == "decided"] == [("not_a_bug", "Notes are meant to go.")]
    _, items = told(tmp_path / "stops", {**ADD_A_NOTE, "goal:0:turn:1": outcome("failed", error_code="blocked", reason="stopped")})
    assert (items[-1][0].kind, items[-1][0].outcome) == ("goal_end", "unfinished")


def test_a_story_that_breaks_changes_nothing(tmp_path, monkeypatch):
    def broken(*_args):
        raise RuntimeError("example")

    expected = check(tmp_path / "a", {**ADD_A_NOTE, **LOST, **FIX})[0]
    assert check(tmp_path / "b", {**ADD_A_NOTE, **LOST, **FIX}, story=Story(broken))[0] == expected
    monkeypatch.setattr(FakeApp, "picture", broken)
    result, items = told(tmp_path / "c", {**ADD_A_NOTE, **LOST, **FIX})
    assert result == expected
    assert not any(item.has_picture for item, _ in items)


def test_a_long_story_keeps_room_for_what_was_found():
    items = []
    story = Story(lambda item, picture: items.append((item, picture)))

    async def tell():
        for _ in range(STEPS_LIMIT + 5):
            await story.add("step", "x" * 500, photo=lambda: b"x" * 100_000)
        await story.add("repeated", "example", photo=lambda: b"x" * 100_000)
        await story.add("fixed", "example", picture=b"x" * 200_000)  # too large to send

    asyncio.run(tell())
    assert len(items) == STEPS_LIMIT + 2
    assert sum(picture is not None for _, picture in items[:-2]) == 30
    assert [item.has_picture for item, _ in items[-2:]] == [True, False]
    assert len(items[0][0].text) == 400


COMMIT = "a" * 40
KEPT_NOTE = [
    {"action": "goto", "path": "/"},
    {"action": "fill", "selector": "[id=note]", "name": "note", "value": "milk"},
    {"action": "click", "selector": "[id=add]", "name": "add"},
    {"action": "reload"},
    {"action": "check", "check": {"kind": "text", "value": "milk"}},
]
WORKS = {"goal:0:turn:3": {"action": "check", "kind": "text", "value": "milk"}, "goal:0:turn:4": {"action": "done"}}


def test_what_works_from_an_empty_app_is_remembered(tmp_path):
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, **WORKS}, app="keep", commit=COMMIT)
    [journey] = result.journeys
    assert (journey.goal, journey.worked_at, journey.steps) == ("Add a note and check it stays", COMMIT, KEPT_NOTE)
    assert journey.told[-1] == "saw that the page shows “milk”"
    assert (result.commit, result.flows_working) == (COMMIT, 1)


def test_known_journeys_are_done_first_without_a_model_and_not_planned_again(tmp_path):
    known = journey_from("Keep a note", KEPT_NOTE, [], "b" * 40)
    answers = {"plan:0": {"goals": ["Keep a note", "Add another"]}, "goal:0:turn:0": {"action": "done"},
               "goal:1:turn:0": {"action": "done"}}
    result, model, _ = check(tmp_path, answers, app="keep", commit=COMMIT, known=[known], limits=Limits(goals=2))
    assert "Already tried and working, so list different ones: Keep a note" in model.requests[0].messages[1]["content"]
    assert "Keep a note" not in result.goals_tried
    assert [(item.id, item.worked_at) for item in result.journeys] == [(known.id, COMMIT)]


def test_what_is_remembered_has_a_short_name(tmp_path):
    goal = {"name": "Add a note.", "goal": "Add a note by typing it and pressing add, then reload and check it stays"}
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, **WORKS, "plan:0": {"goals": [goal]}}, app="keep", commit=COMMIT)
    [journey] = result.journeys
    assert (journey.name, journey.goal) == ("Add a note", goal["goal"])
    assert len(journey_from("word " * 40, KEPT_NOTE, [], COMMIT).name) <= 60


def test_a_known_journey_that_stopped_working_is_tried_first(tmp_path):
    broken = journey_from("Keep a note", KEPT_NOTE, [], "b" * 40)
    offered = journey_from("Send a note", [*KEPT_NOTE, {"action": "reload"}], [], None)
    answers = {"plan:0": {"goals": ["Look around the page"]}, "goal:0:turn:0": {"action": "done"},
               "goal:1:turn:0": {"action": "done"}, "goal:2:turn:0": {"action": "done"}}
    result, _, _ = check(tmp_path, answers, commit=COMMIT, known=[offered, broken], limits=Limits(goals=2))
    assert result.goals_tried[:2] == ["Keep a note", "Look around the page"]
    assert result.journeys == [offered, broken]


def test_a_fix_offered_is_remembered_as_not_working_yet(tmp_path):
    result, _, _ = check(tmp_path, {**ADD_A_NOTE, **LOST, **FIX}, commit=COMMIT)
    [journey] = result.journeys
    assert (journey.worked_at, journey.checks) == (None, [{"kind": "text", "value": "milk"}])
