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


async def _verify_installation_with_token(
    http: httpx.AsyncClient,
    user_token: str,
    installation_id: int,
) -> VerifiedInstallation:
    installations = await list_user_installations(http, user_token)
    for item in installations:
        if item.get("id") == installation_id and item.get("app_id") == OCTO_APP_ID:
            account = item.get("account")
            account_login = (
                account.get("login", "") if isinstance(account, dict) else ""
            )
            return VerifiedInstallation(
                installation_id=installation_id,
                app_id=OCTO_APP_ID,
                account_login=str(account_login or ""),
            )
    raise InstallVerificationError("installation not visible to this user")


async def verify_installation(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
) -> VerifiedInstallation:
    _validate_credentials(settings.app_client_id, settings.app_client_secret)
    user_token = await exchange_code(
        http,
        settings.app_client_id,
        settings.app_client_secret,
        code,
    )
    return await _verify_installation_with_token(http, user_token, installation_id)


async def verify_installation_and_list_repositories(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
) -> VerifiedInstallationRepositories:
    _validate_credentials(settings.app_client_id, settings.app_client_secret)
    user_token = await exchange_code(
        http,
        settings.app_client_id,
        settings.app_client_secret,
        code,
    )
    installation = await _verify_installation_with_token(
        http, user_token, installation_id
    )
    repositories = await list_installation_repositories(
        http, user_token, installation_id
    )
    return VerifiedInstallationRepositories(
        installation=installation,
        repositories=repositories,
    )


async def verify_repo_for_installation(
    http: httpx.AsyncClient,
    settings: GithubSettings,
    code: str,
    installation_id: int,
    repo_id: int,
    repo_full_name: str,
) -> VerifiedRepoInstallation:
    verified = await verify_installation_and_list_repositories(
        http, settings, code, installation_id
    )
    for item in verified.repositories:
        if item.get("id") != repo_id:
            continue
        full_name = item.get("full_name")
        if (
            isinstance(full_name, str)
            and full_name.casefold() == repo_full_name.casefold()
        ):
            return VerifiedRepoInstallation(
                installation_id=verified.installation.installation_id,
                app_id=verified.installation.app_id,
                repo_id=repo_id,
                repo_full_name=full_name,
                account_login=verified.installation.account_login,
            )
    raise InstallVerificationError("repository not visible to this installation")
