"""Step two of connecting a repo: verify the GitHub App installation.

Exchanges the OAuth code GitHub returned during installation for a user access
token, lists the installations that user can see, and confirms the claimed
installation belongs to the octo GitHub App. This module verifies the
installation only; it exposes no HTTP route yet.
"""

from dataclasses import dataclass

import httpx

from .settings import (
    GITHUB_MAX_PAGES,
    GITHUB_PAGE_SIZE,
    GithubSettings,
    SettingsError,
)

OCTO_APP_ID = 5756789

_ACCESS_TOKEN_URL = "https://github.com/login/oauth/access_token"
_USER_INSTALLATIONS_URL = "https://api.github.com/user/installations"


class InstallVerificationError(ValueError):
    pass


class WriteAccessError(InstallVerificationError):
    """The person can see the repository but may not change it."""

    def __init__(self) -> None:
        super().__init__("you need write access to that repository")


@dataclass(frozen=True)
class VerifiedInstallation:
    installation_id: int
    app_id: int
    account_login: str


@dataclass(frozen=True)
class VerifiedRepoInstallation:
    installation_id: int
    app_id: int
    repo_id: int
    repo_full_name: str
    account_login: str


@dataclass(frozen=True)
class VerifiedInstallationRepositories:
    installation: VerifiedInstallation
    repositories: list[dict]


def _validate_credentials(client_id: str, client_secret: str) -> None:
    if not client_id.strip():
        raise SettingsError("GITHUB_APP_CLIENT_ID must be set")
    if not client_secret.strip():
        raise SettingsError("GITHUB_APP_CLIENT_SECRET must be set")


async def _user_token_for_code(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
) -> str:
    _validate_credentials(settings.app_client_id, settings.app_client_secret)
    return await exchange_code(
        http,
        settings.app_client_id,
        settings.app_client_secret,
        code,
    )


async def exchange_code(
    http: httpx.AsyncClient,
    client_id: str,
    client_secret: str,
    code: str,
) -> str:
    _validate_credentials(client_id, client_secret)
    try:
        response = await http.post(
            _ACCESS_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
            },
            headers={"Accept": "application/json"},
        )
    except httpx.HTTPError as error:
        raise InstallVerificationError(
            "GitHub OAuth token exchange request failed"
        ) from error
    try:
        payload = response.json()
    except ValueError as error:
        raise InstallVerificationError(
            "GitHub OAuth token exchange returned invalid JSON"
        ) from error
    if not isinstance(payload, dict):
        raise InstallVerificationError(
            "GitHub OAuth token exchange returned an invalid response"
        )
    if "error" in payload:
        raise InstallVerificationError("GitHub OAuth token exchange failed")
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token.strip():
        raise InstallVerificationError(
            "GitHub OAuth token exchange did not return an access token"
        )
    return access_token


async def _list_paginated(
    http: httpx.AsyncClient,
    user_token: str,
    url: str,
    items_key: str,
    resource_label: str,
) -> list[dict]:
    items_out: list[dict] = []
    for page in range(1, GITHUB_MAX_PAGES + 1):
        try:
            response = await http.get(
                url,
                params={"per_page": GITHUB_PAGE_SIZE, "page": page},
                headers={
                    "Authorization": f"Bearer {user_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
        except httpx.HTTPError as error:
            raise InstallVerificationError(
                f"GitHub {resource_label} request failed"
            ) from error
        if response.status_code >= 400:
            raise InstallVerificationError(
                f"GitHub {resource_label} request returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise InstallVerificationError(
                f"GitHub {resource_label} response was not valid JSON"
            ) from error
        if not isinstance(payload, dict):
            raise InstallVerificationError(
                f"GitHub {resource_label} response was not a JSON object"
            )
        items = payload.get(items_key)
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            raise InstallVerificationError(
                f"GitHub {resource_label} response did not contain {items_key}"
            )
        if not items:
            return items_out
        items_out.extend(items)
    raise InstallVerificationError(
        f"GitHub {resource_label} pagination exceeded the page cap"
    )


async def list_user_installations(
    http: httpx.AsyncClient,
    user_token: str,
) -> list[dict]:
    return await _list_paginated(
        http,
        user_token,
        _USER_INSTALLATIONS_URL,
        "installations",
        "installations",
    )


async def list_installation_repositories(
    http: httpx.AsyncClient,
    user_token: str,
    installation_id: int,
) -> list[dict]:
    return await _list_paginated(
        http,
        user_token,
        (f"https://api.github.com/user/installations/{installation_id}/repositories"),
        "repositories",
        "installation repositories",
    )


def _verified_installation_from_item(item: dict) -> VerifiedInstallation | None:
    if item.get("app_id") != OCTO_APP_ID:
        return None
    installation_id = item.get("id")
    if isinstance(installation_id, bool) or not isinstance(installation_id, int):
        raise InstallVerificationError("installation response was malformed")
    account = item.get("account")
    account_login = account.get("login", "") if isinstance(account, dict) else ""
    return VerifiedInstallation(
        installation_id=installation_id,
        app_id=OCTO_APP_ID,
        account_login=str(account_login or ""),
    )


def verified_repo_from_item(
    installation: VerifiedInstallation,
    item: dict,
) -> VerifiedRepoInstallation:
    item_repo_id = item.get("id")
    item_full_name = item.get("full_name")
    if (
        isinstance(item_repo_id, bool)
        or not isinstance(item_repo_id, int)
        or not isinstance(item_full_name, str)
    ):
        raise InstallVerificationError("installation repository response was malformed")
    return VerifiedRepoInstallation(
        installation_id=installation.installation_id,
        app_id=installation.app_id,
        repo_id=item_repo_id,
        repo_full_name=item_full_name,
        account_login=installation.account_login,
    )


def can_write(item: dict) -> bool:
    """Whether the signed-in person may push to this repository.

    octo reads the code, posts findings and opens pull requests, so being able to
    see a repository is not enough. No answer from GitHub counts as no.
    """
    permissions = item.get("permissions")
    if not isinstance(permissions, dict):
        return False
    return any(permissions.get(name) is True for name in ("push", "maintain", "admin"))


def writable_repositories(items: list[dict]) -> list[dict]:
    """The repositories the person may connect; refuses when none of them is."""
    writable = [item for item in items if can_write(item)]
    if items and not writable:
        raise WriteAccessError()
    return writable


async def _verify_installation_with_token(
    http: httpx.AsyncClient,
    user_token: str,
    installation_id: int,
) -> VerifiedInstallation:
    installations = await list_user_installations(http, user_token)
    for item in installations:
        if item.get("id") != installation_id:
            continue
        installation = _verified_installation_from_item(item)
        if installation is not None:
            return installation
    raise InstallVerificationError("installation not visible to this user")


async def verify_installation(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
) -> VerifiedInstallation:
    user_token = await _user_token_for_code(http, settings, code)
    return await _verify_installation_with_token(http, user_token, installation_id)


async def verify_installation_and_list_repositories(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
) -> VerifiedInstallationRepositories:
    user_token = await _user_token_for_code(http, settings, code)
    installation = await _verify_installation_with_token(
        http, user_token, installation_id
    )
    repositories = await list_installation_repositories(
        http, user_token, installation_id
    )
    return VerifiedInstallationRepositories(
        installation=installation,
        repositories=writable_repositories(repositories),
    )


async def list_verified_repo_installations(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
) -> list[VerifiedRepoInstallation]:
    user_token = await _user_token_for_code(http, settings, code)
    installations = await list_user_installations(http, user_token)
    verified_installations = [
        installation
        for item in installations
        if (installation := _verified_installation_from_item(item)) is not None
    ]
    found: list[tuple[VerifiedInstallation, dict]] = []
    for installation in verified_installations:
        repositories = await list_installation_repositories(
            http, user_token, installation.installation_id
        )
        found.extend((installation, item) for item in repositories)
    writable = writable_repositories([item for _, item in found])
    return [
        verified_repo_from_item(installation, item)
        for installation, item in found
        if item in writable
    ]


async def verify_repo_for_installation(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
    repo_id: int,
    repo_full_name: str,
) -> VerifiedRepoInstallation:
    user_token = await _user_token_for_code(http, settings, code)
    installation = await _verify_installation_with_token(
        http, user_token, installation_id
    )
    for item in await list_installation_repositories(http, user_token, installation_id):
        if item.get("id") != repo_id:
            continue
        full_name = item.get("full_name")
        if (
            isinstance(full_name, str)
            and full_name.casefold() == repo_full_name.casefold()
        ):
            if not can_write(item):
                raise WriteAccessError()
            return VerifiedRepoInstallation(
                installation_id=installation.installation_id,
                app_id=installation.app_id,
                repo_id=repo_id,
                repo_full_name=full_name,
                account_login=installation.account_login,
            )
    raise InstallVerificationError("repository not visible to this installation")
