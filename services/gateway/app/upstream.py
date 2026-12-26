"""GET-only reads from the github and workflow services."""

import asyncio
import logging
from urllib.parse import quote

import httpx
from agentteam_contracts import GithubActivity, IssueActivity, RunProgress
from pydantic import ValidationError

from .settings import GatewaySettings

logger = logging.getLogger(__name__)

ACTIVITY_LIMIT = 50
PROGRESS_CONCURRENCY = 8


class UpstreamUnavailable(Exception):
    pass


async def read_activity(
    http: httpx.AsyncClient, settings: GatewaySettings
) -> GithubActivity:
    response = await http.get(
        f"{settings.github_url}/v1/activity",
        params={"limit": ACTIVITY_LIMIT},
        headers={"X-Octo-Internal": settings.internal_token},
    )
    if response.status_code != 200:
        raise UpstreamUnavailable(f"github activity returned {response.status_code}")
    return GithubActivity.model_validate_json(response.content)


async def read_progress(
    http: httpx.AsyncClient, settings: GatewaySettings, item: IssueActivity
) -> RunProgress | None:
    """Progress of one run attempt; None when the workflow has nothing for it."""
    key = quote(item.issue_key, safe="")
    response = await http.get(
        f"{settings.workflow_url}/v2/issues/{key}/progress",
        params={"attempt": item.attempt},
    )
    if response.status_code == 200:
        try:
            return RunProgress.model_validate_json(response.content)
        except ValidationError:
            logger.warning("workflow progress for one issue did not match the contract")
            return None
    if response.status_code in (404, 422, 502):
        return None
    raise UpstreamUnavailable(f"workflow progress returned {response.status_code}")


async def read_all_progress(
    http: httpx.AsyncClient, settings: GatewaySettings, items: list[IssueActivity]
) -> list[RunProgress | None]:
    semaphore = asyncio.Semaphore(PROGRESS_CONCURRENCY)

    async def one(item: IssueActivity) -> RunProgress | None:
        async with semaphore:
            return await read_progress(http, settings, item)

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(one(item)) for item in items]
    return [task.result() for task in tasks]
