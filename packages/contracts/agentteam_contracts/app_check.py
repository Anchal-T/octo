"""What octo is asked to try out, and what it found."""

from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import Field

from .models import Contract

REPO_PATTERN = r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$"
RUN_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{2,39}$"

AppCheckStatus = Literal[
    "completed", "could_not_start", "quota_exhausted", "throttled", "failed"
]


# explore: use the app to find out what works. repeat: do again what is known to work.
CheckKind = Literal["explore", "repeat"]
Sha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
MAX_JOURNEYS = 12


class AppCheckRequest(Contract):
    run_id: str = Field(pattern=RUN_ID_PATTERN)
    repo: str = Field(pattern=REPO_PATTERN)
    # Things the owner wants tried, in their words. octo adds its own.
    flows: list[str] = Field(default_factory=list, max_length=10)


class AppFinding(Contract):
    id: str = Field(pattern=r"^[0-9a-f]{16}$")
    title: str
    goal: str
    steps: list[str]
    expected: str
    actual: str
    # fixed: a change was proven to work. confirmed: real, but not fixed yet.
    # unfinished: it was never built, and only its owner can say what it should do.
    status: Literal["fixed", "confirmed", "unfinished", "not_a_bug", "not_repeatable"]
    reason: str | None = None
    question: str | None = None
    patch: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None


class AppJourney(Contract):
    """Something a person does in the app, as steps octo can do again without a model."""

    id: str = Field(pattern=r"^[0-9a-f]{16}$")
    name: str = Field(default="", max_length=60)  # what people read, such as “Sign the guestbook”
    goal: str = Field(min_length=1, max_length=300)  # what octo was asked to do, in full
    steps: list[dict[str, Any]] = Field(min_length=1, max_length=80)
    # What must hold at the end. Steps can hold checks of their own on the way.
    checks: list[dict[str, Any]] = Field(default_factory=list, max_length=5)
    told: list[Annotated[str, Field(max_length=300)]] = Field(max_length=80)  # the steps in plain words
    # The last commit of the default branch it worked on. None: a fix octo offered would
    # make it work, but that fix is not merged yet.
    worked_at: Sha | None = None
    # Set while it is known to be broken, so the cause is looked for only once.
    broken: bool = False
    suspects: list[Sha] = Field(default_factory=list, max_length=50)
    finding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")


class AppJourneyOutcome(Contract):
    """How one journey went on one commit."""

    journey_id: str = Field(pattern=r"^[0-9a-f]{16}$")
    # works
    # changed: it still works, but another way. `learned` has the new steps.
    # broke: it worked on an older commit and the app is broken now. `reason` says so when octo
    #   could not try the older commit again, and then it blames no commit.
    # removed: it is gone on purpose.
    # stale: it now fails on the older commit too, so the code is not the cause.
    # unsteady: it does not end the same way every time.
    # waiting: it never worked yet (see AppJourney.worked_at) and still doesn't.
    # unexplained: it stops every time, but octo can't say it is broken. It may only have been
    #   renamed. `unasked` when it was seen working on the older commit and no model could be
    #   asked why: something did stop, so that is never told as good news.
    # not_tried: octo ran out of time, or the app stopped answering.
    outcome: Literal[
        "works", "changed", "broke", "removed", "stale", "unsteady", "waiting", "unexplained", "not_tried"
    ]
    step: str | None = Field(default=None, max_length=300)  # where it stopped, in plain words
    reason: str | None = Field(default=None, max_length=600)
    # For broke and removed on the default branch: the commits that can be the cause, oldest
    # first. One means octo proved it. Empty means octo could not narrow it down.
    suspects: list[Sha] = Field(default_factory=list, max_length=50)
    finding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    learned: AppJourney | None = None
    unasked: bool = False


class AppCheckResult(Contract):
    run_id: str
    repo: str
    status: AppCheckStatus
    reason: str | None = None
    pages_seen: int = Field(default=0, ge=0)
    goals_tried: list[str] = Field(default_factory=list)
    flows_working: int = Field(default=0, ge=0)
    findings: list[AppFinding] = Field(default_factory=list)
    retry_at: datetime | None = None
    kind: CheckKind = "explore"
    commit: Sha | None = None  # the commit that was tried
    commit_title: str | None = Field(default=None, max_length=120)
    # What an `explore` proved to work, to be done again after every push. With `worked_at`
    # None: the steps of a bug octo offered a fix for, which work once that is merged.
    journeys: list[AppJourney] = Field(default_factory=list, max_length=MAX_JOURNEYS)
    outcomes: list[AppJourneyOutcome] = Field(default_factory=list, max_length=2 * MAX_JOURNEYS)  # of a `repeat`


class AppCheckStart(Contract):
    """What a check on GitHub's machines is told when it begins."""

    run_id: str
    repo: str
    default_branch: str
    flows: list[str] = Field(default_factory=list)
    kind: CheckKind = "explore"
    # What octo knows people do in this app. An `explore` looks for more; a `repeat` does these again.
    journeys: list[AppJourney] = Field(default_factory=list)
    pull_request: int | None = Field(default=None, ge=1)
    may_ask_models: bool = True


class AppCheckStage(Contract):
    stage: Literal["starting_app", "using_app", "repeating", "searching", "confirming", "fixing"]


class AppCheckActivity(Contract):
    """One thing octo did in the app, in words its owner can follow."""

    seq: int = Field(ge=1, le=10_000)
    at: datetime
    kind: Literal[
        "stage", "app",  # how far the check is, and what kind of app it found
        "goal", "step", "saw", "problem", "goal_end",  # using the app
        "repeated", "decided", "fixing", "fixed",  # one finding
        "model", "tool",  # the journal: every model call and everything run
    ]
    text: str = Field(max_length=400)
    # A model's reply, a command's output or the change itself.
    detail: str | None = Field(default=None, max_length=4000)
    goal: int | None = Field(default=None, ge=1)
    finding_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{16}$")
    outcome: Literal[
        "works", "problem", "unfinished", "failed", "bug", "not_a_bug", "not_repeatable", "completed", "stopped"
    ] | None = None
    has_picture: bool = False
    # For a step: the page it ended on, and where on the picture before it octo pointed.
    page: str | None = Field(default=None, max_length=300)
    point: tuple[Annotated[float, Field(ge=0, le=1)], Annotated[float, Field(ge=0, le=1)]] | None = None
    # For the journal.
    name: str | None = Field(default=None, max_length=160)
    role: str | None = Field(default=None, max_length=40)
    model: str | None = Field(default=None, max_length=120)
    took_ms: int | None = Field(default=None, ge=0)
    tokens: int | None = Field(default=None, ge=0)


class AppCheckActivityUpload(AppCheckActivity):
    picture: str | None = Field(default=None, max_length=200_000)  # a JPEG, in base64


class AppCheckActivityBatch(Contract):
    items: list[AppCheckActivityUpload] = Field(min_length=1, max_length=50)


class AppCheckState(Contract):
    """Progress of the latest check, for the website and the CLI."""

    run_id: str
    repo: str
    stage: str
    result: AppCheckResult | None = None
    # Only for checks on GitHub's machines, and only for the latest check of a repo.
    activity: list[AppCheckActivity] = Field(default_factory=list)
    github_url: str | None = None
    kind: CheckKind = "explore"


class AppMapCommit(Contract):
    """One commit of the default branch that octo tried."""

    sha: Sha
    title: str | None = None
    at: datetime
    github_url: str | None = None  # the run on GitHub
    run_id: str | None = None  # only while that run can still be watched


class AppMapCell(Contract):
    sha: Sha
    outcome: str  # as in AppJourneyOutcome
    step: str | None = None
    reason: str | None = None
    suspects: list[Sha] = Field(default_factory=list)
    pr_number: int | None = None
    pr_url: str | None = None


class AppMapRow(Contract):
    journey_id: str
    name: str
    goal: str
    told: list[str]
    worked_at: Sha | None = None
    cells: list[AppMapCell] = Field(default_factory=list)  # only commits it was tried on


class AppMap(Contract):
    """What people do in the app, and on which commits it worked."""

    repo: str
    commits: list[AppMapCommit] = Field(default_factory=list)  # newest first
    rows: list[AppMapRow] = Field(default_factory=list)


class AppCheckAllowance(Contract):
    """How many checks a person may still ask for this month."""

    limit: int = Field(ge=0)
    left: int = Field(ge=0)
    again_on: date  # when the next month's checks start (UTC)


class AppSetup(Contract):
    """Whether the repo's workflow file lets octo work."""

    # update: an older file that lets octo work only when someone asks it to.
    # The file's fields are empty when checks run on the server, which needs no file.
    state: Literal["ready", "update", "missing"]
    path: str
    content: str
    url: str  # where on GitHub to add or edit the file
    allowance: AppCheckAllowance | None = None
