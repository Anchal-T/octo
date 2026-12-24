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


async def list_user_installations(
    http: httpx.AsyncClient,
    user_token: str,
) -> list[dict]:
    installations: list[dict] = []
    for page in range(1, GITHUB_MAX_PAGES + 1):
        try:
            response = await http.get(
                _USER_INSTALLATIONS_URL,
                params={"per_page": GITHUB_PAGE_SIZE, "page": page},
                headers={
                    "Authorization": f"Bearer {user_token}",
                    "Accept": "application/vnd.github+json",
                },
            )
        except httpx.HTTPError as error:
            raise InstallVerificationError(
                "GitHub installations request failed"
            ) from error
        if response.status_code >= 400:
            raise InstallVerificationError(
                f"GitHub installations request returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as error:
            raise InstallVerificationError(
                "GitHub installations response was not valid JSON"
            ) from error
        if not isinstance(payload, dict):
            raise InstallVerificationError(
                "GitHub installations response was not a JSON object"
            )
        items = payload.get("installations")
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            raise InstallVerificationError(
                "GitHub installations response did not contain installations"
            )
        if not items:
            return installations
        installations.extend(items)
    raise InstallVerificationError(
        "GitHub installations pagination exceeded the page cap"
    )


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
