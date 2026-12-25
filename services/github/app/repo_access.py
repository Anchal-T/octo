"""GitHub access to one connected repository, with its own small database.

Pull request numbers repeat between repositories, so each one keeps its PRs and
write receipts in a file of its own. The poller only reads the main database.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from .auth import GithubAppTokenSource
from .client import GithubClient
from .connections import connection_for_repo
from .schemas import Clock, Sleep
from .settings import FORBIDDEN_UPSTREAM_REPOS, GithubSettings
from .store import Store


class RepoNotConnected(LookupError):
    pass


@dataclass(frozen=True)
class RepoAccess:
    settings: GithubSettings
    github: GithubClient
    store: Store


class ConnectedRepos:
    def __init__(
        self,
        *,
        settings: GithubSettings,
        store: Store,
        main: GithubClient,
        http: httpx.AsyncClient,
        clock: Clock,
        sleep: Sleep,
    ) -> None:
        self.settings = settings
        self.store = store
        self.main = main
        self.http = http
        self.clock = clock
        self.sleep = sleep
        self._open: dict[tuple[int, int, str], RepoAccess] = {}

    async def access(self, repo_full_name: str) -> RepoAccess:
        name = repo_full_name.casefold()
        if name in FORBIDDEN_UPSTREAM_REPOS:
            raise RepoNotConnected("octo never works on that repository")
        connected = connection_for_repo(self.store, repo_full_name)
        if connected is None:
            if name != self.settings.repo.casefold():
                raise RepoNotConnected("that repository is not connected to octo")
            return await self._configured()
        if self.settings.auth_mode != "app":
            raise RepoNotConnected("connected repositories need the GitHub App")
        key = (connected.installation_id, connected.repo_id, name)
        found = self._open.get(key)
        if found is None:
            github = GithubClient(
                repo=connected.repo_full_name,
                http=self.http,
                clock=self.clock,
                sleep=self.sleep,
                token_source=GithubAppTokenSource(
                    app_id=self.settings.app_id,
                    private_key_pem=self.settings.load_private_key_pem(),
                    repo=connected.repo_full_name,
                    clock=self.clock,
                    installation_id=connected.installation_id,
                ),
            )
            if (await github.get_repo()).id != connected.repo_id:
                raise RepoNotConnected("that name now belongs to a different repository; connect it again")
            # GITHUB_APPROVERS names people for the main repository only.
            settings = replace(self.settings, repo=connected.repo_full_name, approvers=())
            found = RepoAccess(settings, github, self._database(connected.repo_id))
            self._open[key] = found
        return found

    async def _configured(self) -> RepoAccess:
        key = (0, 0, self.settings.repo.casefold())
        if key not in self._open:
            repo_id = (await self.main.get_repo()).id
            self._open[key] = RepoAccess(self.settings, self.main, self._database(repo_id))
        return self._open[key]

    def _database(self, repo_id: int) -> Store:
        return Store(str(Path(self.settings.sqlite_path).parent / "repos" / f"{repo_id}.sqlite"))
