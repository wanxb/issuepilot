"""GitHubService unit tests."""
from __future__ import annotations

import pytest
import respx
from httpx import Response

from app.services.github_service import (
    GITHUB_API_BASE,
    GitHubService,
    GitHubServiceError,
    is_bad_credentials_error,
)


@pytest.mark.asyncio
@respx.mock(base_url=GITHUB_API_BASE)
async def test_fork_repo_bad_credentials_preserves_status(
    respx_mock: respx.Router,
) -> None:
    respx_mock.post("/repos/o/r/forks").mock(
        return_value=Response(401, json={"message": "Bad credentials"}),
    )

    svc = GitHubService.from_tokens(dev_token="bad-token")
    with pytest.raises(GitHubServiceError) as exc:
        await svc.fork_repo("o/r")

    assert exc.value.status_code == 401
    assert is_bad_credentials_error(exc.value)


def test_bad_credentials_helper_rejects_permission_errors() -> None:
    exc = GitHubServiceError("fork failed: 403 Resource not accessible", status_code=403)
    assert not is_bad_credentials_error(exc)
