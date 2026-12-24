from urllib.parse import parse_qs

import httpx
import pytest

from services.github.app.install_verify import (
    OCTO_APP_ID,
    InstallVerificationError,
    VerifiedInstallation,
    exchange_code,
    list_user_installations,
    verify_installation,
)
from services.github.app.settings import (
    GITHUB_MAX_PAGES,
    GithubSettings,
    SettingsError,
)

CLIENT_ID = "Iv23lizz95FzK8OFy4kG"
CLIENT_SECRET = "client-secret-looking-value"
CODE = "oauth-code-looking-value"
USER_TOKEN = "github-user-token-looking-value"


def make_settings(
    *,
    client_id: str = CLIENT_ID,
    client_secret: str = CLIENT_SECRET,
) -> GithubSettings:
    return GithubSettings(
        app_client_id=client_id,
        app_client_secret=client_secret,
        repo="Anchal-T/sqlparse",
    )


def installation(
    installation_id: int = 9001,
    *,
    app_id: int = OCTO_APP_ID,
    account_login: str = "Anchal-T",
) -> dict:
    return {
        "id": installation_id,
        "app_id": app_id,
        "account": {"login": account_login},
    }


def test_settings_read_client_credentials_without_requiring_them():
    settings = GithubSettings.from_env(
        {
            "GITHUB_APP_CLIENT_ID": CLIENT_ID,
            "GITHUB_APP_CLIENT_SECRET": CLIENT_SECRET,
        }
    )
    assert settings.app_client_id == CLIENT_ID
    assert settings.app_client_secret == CLIENT_SECRET
    assert CLIENT_SECRET not in repr(settings)

    empty = GithubSettings.from_env({})
    assert empty.app_client_id == ""
    assert empty.app_client_secret == ""


def test_settings_repr_hides_client_secret():
    settings = make_settings()
    assert settings.app_client_secret == CLIENT_SECRET
    assert CLIENT_SECRET not in repr(settings)


@pytest.mark.anyio
async def test_verify_installation_happy_path():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/login/oauth/access_token":
            assert request.method == "POST"
            assert request.headers["accept"] == "application/json"
            body = parse_qs(request.content.decode("utf-8"))
            assert body["client_id"] == [CLIENT_ID]
            assert body["client_secret"] == [CLIENT_SECRET]
            assert body["code"] == [CODE]
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        if request.url.path == "/user/installations":
            assert request.method == "GET"
            assert request.headers["authorization"] == f"Bearer {USER_TOKEN}"
            assert request.headers["accept"] == "application/vnd.github+json"
            assert request.url.params["per_page"] == "100"
            if request.url.params["page"] == "1":
                return httpx.Response(200, json={"installations": [installation()]})
            return httpx.Response(200, json={"installations": []})
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await verify_installation(http, make_settings(), CODE, 9001)

    assert result == VerifiedInstallation(
        installation_id=9001,
        app_id=OCTO_APP_ID,
        account_login="Anchal-T",
    )
    assert len(seen) == 3


@pytest.mark.anyio
async def test_verify_installation_follows_pagination():
    pages = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        if request.url.path == "/user/installations":
            page = request.url.params["page"]
            pages.append(page)
            if page == "1":
                return httpx.Response(200, json={"installations": [installation(9001)]})
            if page == "2":
                return httpx.Response(
                    200,
                    json={"installations": [installation(9002, account_login="bob")]},
                )
            return httpx.Response(200, json={"installations": []})
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        result = await verify_installation(http, make_settings(), CODE, 9002)

    assert result == VerifiedInstallation(
        installation_id=9002,
        app_id=OCTO_APP_ID,
        account_login="bob",
    )
    assert pages == ["1", "2", "3"]


@pytest.mark.anyio
async def test_verify_installation_rejects_installation_not_in_list():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        if request.url.path == "/user/installations":
            if request.url.params["page"] == "1":
                return httpx.Response(200, json={"installations": [installation(9001)]})
            return httpx.Response(200, json={"installations": []})
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(
            InstallVerificationError,
            match="installation not visible to this user",
        ):
            await verify_installation(http, make_settings(), CODE, 9999)


@pytest.mark.anyio
async def test_verify_installation_rejects_matching_id_for_other_app():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        if request.url.path == "/user/installations":
            if request.url.params["page"] == "1":
                return httpx.Response(
                    200,
                    json={
                        "installations": [installation(9001, app_id=OCTO_APP_ID + 1)]
                    },
                )
            return httpx.Response(200, json={"installations": []})
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(
            InstallVerificationError,
            match="installation not visible to this user",
        ):
            await verify_installation(http, make_settings(), CODE, 9001)


@pytest.mark.anyio
async def test_exchange_code_rejects_oauth_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "error": "bad_verification_code",
                "error_description": "The code passed is incorrect or expired.",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(InstallVerificationError):
            await exchange_code(http, CLIENT_ID, CLIENT_SECRET, CODE)


@pytest.mark.anyio
async def test_exchange_code_rejects_missing_access_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"token_type": "bearer", "scope": ""})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(InstallVerificationError):
            await exchange_code(http, CLIENT_ID, CLIENT_SECRET, CODE)


@pytest.mark.anyio
async def test_list_user_installations_rejects_more_than_page_cap():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"installations": [installation()]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(
            InstallVerificationError,
            match="page cap",
        ):
            await list_user_installations(http, USER_TOKEN)

    assert len(requests) == GITHUB_MAX_PAGES


@pytest.mark.anyio
@pytest.mark.parametrize(
    "failure",
    ["oauth_error", "missing_token", "not_visible"],
)
async def test_errors_never_contain_code_or_client_secret(failure):
    secret = "ghs_secret_looking_client_secret_1234567890"
    code = "oauth_secret_looking_code_0987654321"
    settings = make_settings(client_secret=secret)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            if failure == "oauth_error":
                return httpx.Response(
                    400, json={"error": "incorrect_client_credentials"}
                )
            if failure == "missing_token":
                return httpx.Response(200, json={"token_type": "bearer"})
            return httpx.Response(200, json={"access_token": USER_TOKEN})
        if request.url.path == "/user/installations":
            return httpx.Response(200, json={"installations": []})
        raise AssertionError(f"unexpected request {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(InstallVerificationError) as caught:
            await verify_installation(http, settings, code, 9001)

    message = str(caught.value)
    assert secret not in message
    assert code not in message
    assert secret not in repr(caught.value)
    assert code not in repr(caught.value)


@pytest.mark.anyio
async def test_missing_client_credentials_raise_settings_error_when_verifying():
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        with pytest.raises(SettingsError, match="GITHUB_APP_CLIENT_ID"):
            await verify_installation(http, GithubSettings(), CODE, 9001)
        with pytest.raises(SettingsError, match="GITHUB_APP_CLIENT_SECRET"):
            await verify_installation(
                http, GithubSettings(app_client_id=CLIENT_ID), CODE, 9001
            )

    assert requests == []
