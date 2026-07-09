"""4.x: daily_crawl_issue_cap 集成测试。

CrawlerService.from_target 应该按全局每日 CRAWL issue 上限截断新增插入。
手动 URL 路径 (_upsert_issues 默认 daily_budget=None) 不受影响 — 已有
test_manual_submit_api.py 覆盖。

依赖：docker-compose postgres + RUN_INTEGRATION_TESTS=1。
"""
from __future__ import annotations

import os
import subprocess
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import respx

import app.services.crawler_service as crawler_mod
from app.core.config import get_settings
from app.db.database import session_scope
from app.github.client import GITHUB_API_BASE, GitHubClient
from app.services.crawler_service import CrawlerService

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION_TESTS") != "1",
    reason="set RUN_INTEGRATION_TESTS=1 to run",
)


def _truncate_db() -> None:
    subprocess.run(
        [
            "docker", "exec", "issuepilot-postgres-1",
            "psql", "-U", "issuepilot", "-d", "issuepilot", "-c",
            "TRUNCATE TABLE llm_call_logs, evaluations, issues, "
            "crawl_jobs, repositories RESTART IDENTITY CASCADE;",
        ],
        check=True, capture_output=True,
    )


@pytest.fixture(autouse=True)
def _no_real_celery(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """禁用 Celery send_task + profile enqueue。"""
    monkeypatch.setattr(
        crawler_mod.CrawlerService, "_enqueue_analyze", lambda self, ids: None,
    )
    monkeypatch.setattr(
        crawler_mod.CrawlerService,
        "_maybe_enqueue_profile",
        lambda self, repo, is_new: None,
    )
    yield


@pytest.fixture(autouse=True)
def _settings_cache_clear() -> Iterator[None]:
    """每个测试都重置 settings lru_cache（避免 env 改了不生效）。"""
    get_settings.cache_clear()  # type: ignore[attr-defined]
    yield
    get_settings.cache_clear()  # type: ignore[attr-defined]


def _repo_json(full_name: str, *, gh_id: int) -> dict[str, Any]:
    owner, name = full_name.split("/")
    return {
        "id": gh_id,
        "name": name,
        "full_name": full_name,
        "owner": {"login": owner, "type": "User"},
        "description": "demo",
        "language": "Python",
        "stargazers_count": 100,
        "open_issues_count": 5,
        "pushed_at": "2026-06-01T00:00:00Z",
    }


def _issue_json(full_name: str, number: int) -> dict[str, Any]:
    return {
        "id": hash((full_name, number)) & 0x7FFFFFFF,
        "number": number,
        "title": f"{full_name}#{number}",
        "body": "demo body",
        "state": "open",
        "html_url": f"https://github.com/{full_name}/issues/{number}",
        "user": {"login": "alice", "type": "User"},
        "labels": [],
        "pull_request": None,
        "created_at": "2026-06-01T00:00:00Z",
        "updated_at": "2026-06-02T00:00:00Z",
        "closed_at": None,
    }


def _mock_repo_with_issues(
    full_name: str, gh_id: int, issue_numbers: list[int],
) -> None:
    respx.get(f"{GITHUB_API_BASE}/repos/{full_name}").mock(
        return_value=httpx.Response(200, json=_repo_json(full_name, gh_id=gh_id)),
    )
    respx.get(f"{GITHUB_API_BASE}/repos/{full_name}/issues").mock(
        return_value=httpx.Response(
            200, json=[_issue_json(full_name, n) for n in issue_numbers],
        ),
    )


async def _run_from_target(repo_full_names: list[str]) -> Any:
    """Mock fetch_repos 返回固定列表，invoke from_target。"""
    async with GitHubClient.from_settings() as gh:
        async with session_scope() as s:
            crawler = CrawlerService(s, gh)
            # 直接 monkeypatch crawl_sources.fetch_repos
            import app.services.crawl_sources as cs
            orig = cs.fetch_repos

            async def fake_fetch_repos(source: str, spec: dict) -> list[str]:
                return repo_full_names

            cs.fetch_repos = fake_fetch_repos  # type: ignore[assignment]
            # 同时 patch crawler_service 内部用的引用（局部 import）
            import app.services.crawler_service as csv
            # crawler_service 用 from app.services.crawl_sources import fetch_repos
            # 在函数内部，所以 patch 模块属性就行
            try:
                outcome = await crawler.from_target(
                    target_id=uuid.uuid4(),
                    target_name="test-target",
                    source="github_search",
                    spec={"sort": "stars"},
                )
                return outcome
            finally:
                cs.fetch_repos = orig  # type: ignore[assignment]


@respx.mock
def test_cap_off_no_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """cap=0 → 不限制（旧行为）。"""
    _truncate_db()
    monkeypatch.setenv("DAILY_CRAWL_ISSUE_CAP", "0")

    _mock_repo_with_issues("a/x", 1, [1, 2, 3])
    _mock_repo_with_issues("a/y", 2, [4, 5, 6])

    import asyncio
    outcome = asyncio.run(_run_from_target(["a/x", "a/y"]))
    assert outcome.issues_enqueued == 6
    assert outcome.daily_cap_hit is False
    assert outcome.repos_skipped_by_cap == 0


@respx.mock
def test_cap_within_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """cap=10, 待抓 6 条 → 全插入，未触顶。"""
    _truncate_db()
    monkeypatch.setenv("DAILY_CRAWL_ISSUE_CAP", "10")

    _mock_repo_with_issues("a/x", 1, [1, 2, 3])
    _mock_repo_with_issues("a/y", 2, [4, 5, 6])

    import asyncio
    outcome = asyncio.run(_run_from_target(["a/x", "a/y"]))
    assert outcome.issues_enqueued == 6
    assert outcome.daily_cap_hit is False


@respx.mock
def test_cap_truncates_mid_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    """cap=4, 待抓 6 条（每仓 3）→ 第一仓全 3，第二仓只 1。daily_cap_hit=True。"""
    _truncate_db()
    monkeypatch.setenv("DAILY_CRAWL_ISSUE_CAP", "4")

    _mock_repo_with_issues("a/x", 1, [1, 2, 3])
    _mock_repo_with_issues("a/y", 2, [4, 5, 6])

    import asyncio
    outcome = asyncio.run(_run_from_target(["a/x", "a/y"]))
    assert outcome.issues_enqueued == 4
    assert outcome.daily_cap_hit is True
    # 第二个 repo 处理完了（success），但有 2 条被 cap 跳过
    assert outcome.repos_succeeded == 2
    # 但 budget 在 b 内耗完，没有"跳过第三个 repo"
    assert outcome.repos_skipped_by_cap == 0


@respx.mock
def test_cap_skips_subsequent_repos(monkeypatch: pytest.MonkeyPatch) -> None:
    """cap=2, 3 个 repo → 第一仓填满 2 条，剩下 2 个 repo 不该被 fetch。"""
    _truncate_db()
    monkeypatch.setenv("DAILY_CRAWL_ISSUE_CAP", "2")

    _mock_repo_with_issues("a/x", 1, [1, 2])
    # b 和 c 应该不被请求
    _mock_repo_with_issues("a/y", 2, [3, 4])
    _mock_repo_with_issues("a/z", 3, [5, 6])

    import asyncio
    outcome = asyncio.run(_run_from_target(["a/x", "a/y", "a/z"]))
    assert outcome.issues_enqueued == 2
    assert outcome.daily_cap_hit is True
    # a/y, a/z 被跳过
    assert outcome.repos_skipped_by_cap == 2
    assert outcome.repos_succeeded == 1


@respx.mock
def test_cap_hit_at_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """cap=2, 今日已有 2 条 CRAWL → 第二次 run 直接全跳过，daily_cap_hit=True。"""
    _truncate_db()
    monkeypatch.setenv("DAILY_CRAWL_ISSUE_CAP", "2")

    _mock_repo_with_issues("a/x", 1, [1, 2])
    _mock_repo_with_issues("a/y", 2, [3, 4])

    import asyncio
    # 第一次 run 用满 2 条
    outcome1 = asyncio.run(_run_from_target(["a/x"]))
    assert outcome1.issues_enqueued == 2

    # 第二次 run：cap 已用 2，budget=0，应该全跳过
    outcome2 = asyncio.run(_run_from_target(["a/y"]))
    assert outcome2.issues_enqueued == 0
    assert outcome2.daily_cap_hit is True
    assert outcome2.repos_skipped_by_cap == 1
    # 全部 skipped_by_cap 不算 FAILED：job status 应为 SUCCEEDED
    async def _check_status() -> str:
        from sqlalchemy import select
        from app.models.crawl_job import CrawlJob
        async with session_scope() as s:
            row = (
                await s.execute(
                    select(CrawlJob).order_by(CrawlJob.started_at.desc()).limit(1),
                )
            ).scalar_one()
            return row.status.value
    assert asyncio.run(_check_status()) == "succeeded"
