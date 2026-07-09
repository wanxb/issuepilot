"""review_worker — Agent C Celery 任务（里程碑 1.5b）。

输入：issue_id + dev_task_id（由 dev_worker 成功后发出）。

流程：
    Phase 1：load Issue + DevTask + Repository（含 RepoProfile，1.5c 注入；
             1.5b 期间 profile 为 None 时降级为通用规则）
    Phase 2：状态 QUEUED_REVIEW → IN_REVIEW；创建 ReviewTask(RUNNING)
    Phase 3：构造 AgentCInput → AgentC.review()
    Phase 4：APPROVED 路径
                 - 写 review_task 字段（verdict, dimensions, pr_title/body, score）
                 - 状态保持 IN_REVIEW（PR 创建留给 1.5d）
             REJECTED 路径
                 - 写 review_task 字段（rejection_reason）
                 - 写 rejection_reasons 一条（source=agent_c）
                 - 状态 IN_REVIEW → REVIEW_REJECTED

异常：
    - ToolNotCalledError / SchemaValidationError：review_task FAILED，
      issue 转 REVIEW_REJECTED（带合成原因）
    - LLMCallError：Celery autoretry 1 次；仍失败则同上
    - InvalidTransitionError：日志记录，不重试
"""
from __future__ import annotations

import asyncio
import base64
import uuid
from datetime import datetime, timezone
from typing import Any

import structlog
from celery import Task
from sqlalchemy import select

from app.agents.agent_c import (
    AgentC,
    SchemaValidationError,
    ToolNotCalledError,
)
from app.agents.schemas import AgentCInput, AgentCOutput, TestResult
from app.core.config import get_settings
from app.db.database import session_scope
from app.llm.base import LLMCallError
from app.llm.factory import build_client
from app.llm.logging import persist_attempts
from app.models.dev_task import DevTask
from app.models.enums import (
    AgentBAttribution,
    DevTaskStatus,
    AgentKind,
    IssueStatus,
    PROutcomeEventType,
    PullRequestStatus,
    RejectionCategory,
    RejectionDimension,
    RejectionSeverity,
    RejectionSource,
    ReviewTaskStatus,
    ReviewVerdict,
)
from app.models.issue import Issue
from app.models.pr_outcome import PROutcome
from app.models.pull_request import PullRequest
from app.models.rejection_reason import RejectionReason
from app.models.repo_profile import RepoProfile
from app.models.review_task import ReviewTask
from app.services.github_account_service import GitHubAccountService
from app.services.github_service import GitHubService, is_bad_credentials_error
from app.services.issue_service import (
    InvalidTransitionError,
    IssueNotFoundError,
    IssueService,
)
from app.services.pr_service import (
    BranchNotPushedError,
    DuplicatePRError,
    NoDevTokenError,
    PRCreationError,
    PRService,
)
from app.workers.celery_app import celery_app

log = structlog.get_logger(__name__)


@celery_app.task(
    name="app.workers.review_worker.review_dev_task",
    bind=True,
    autoretry_for=(LLMCallError,),
    max_retries=1,
    default_retry_delay=10,
    acks_late=True,
)
def review_dev_task(self: Task, issue_id: str, dev_task_id: str) -> dict[str, object]:
    """Celery 同步包装：内部跑 asyncio.run。"""
    return asyncio.run(
        _review_dev_task_async(uuid.UUID(issue_id), uuid.UUID(dev_task_id))
    )


@celery_app.task(
    name="app.workers.review_worker.retry_submit_pr",
    bind=True,
    acks_late=True,
)
def retry_submit_pr(self: Task, issue_id: str) -> dict[str, object]:
    """对 IN_REVIEW 且已 APPROVED 的 issue 重试 push + PR 创建。

    不重跑 Agent B；复用 dev_tasks.git_diff 与 review_tasks.pr_title/pr_body。
    """
    return asyncio.run(_retry_submit_pr_async(uuid.UUID(issue_id)))


# ---------------------------------------------------------------------------


async def _review_dev_task_async(
    issue_id: uuid.UUID,
    dev_task_id: uuid.UUID,
) -> dict[str, object]:
    client = build_client("agent_c")
    review_task_id: uuid.UUID | None = None
    try:
        agent = AgentC(client)

        # ---- Phase 1+2: load + 创建 review_task + 转 IN_REVIEW ----
        async with session_scope() as s:
            svc = IssueService(s)
            try:
                issue = await svc.get(issue_id)
            except IssueNotFoundError:
                log.error("review_worker.issue_missing", issue_id=str(issue_id))
                return {"error": "issue_not_found"}

            if issue.status != IssueStatus.QUEUED_REVIEW:
                log.info(
                    "review_worker.skip_not_queued",
                    issue_id=str(issue_id),
                    status=issue.status.value,
                )
                return {"skipped": True, "status": issue.status.value}

            dev_task = await s.get(DevTask, dev_task_id)
            if dev_task is None:
                log.error("review_worker.dev_task_missing", dev_task_id=str(dev_task_id))
                return {"error": "dev_task_not_found"}

            # 计算 attempt_number：同 issue 已有 review_task 数 + 1
            count_stmt = select(ReviewTask).where(ReviewTask.issue_id == issue.id)
            prior_count = len((await s.execute(count_stmt)).scalars().all())

            review_task = ReviewTask(
                issue_id=issue.id,
                dev_task_id=dev_task.id,
                attempt_number=prior_count + 1,
                status=ReviewTaskStatus.RUNNING,
                prompt_version=agent.prompt_version,
                started_at=datetime.now(timezone.utc),
            )
            s.add(review_task)
            await s.flush()
            review_task_id = review_task.id

            await svc.mark_in_review(issue)

            # 1.5c: 拉 repo_profile（缺失时空串注入，prompt 走通用规则）
            repo = issue.repository
            profile_stmt = select(RepoProfile).where(RepoProfile.repo_id == repo.id)
            profile = (await s.execute(profile_stmt)).scalar_one_or_none()
            style_notes = profile.code_style_notes if profile else ""
            contributing_summary = profile.contributing_summary if profile else ""

            # 3.2: scope_check 提示
            scope_warning = ""
            if dev_task.scope_check and dev_task.scope_check.get("suspicious"):
                refs = dev_task.scope_check.get("referenced_in_issue") or []
                files = dev_task.scope_check.get("files_changed") or []
                scope_warning = (
                    f"Suspected scope mismatch: issue / evaluation referenced "
                    f"{refs[:5]} but Agent B changed {files[:5]}. "
                    f"Verify the changes truly address the issue rather than "
                    f"creeping into unrelated areas."
                )

            agent_input_kwargs = {
                "issue_title": issue.title,
                "issue_body": _truncate_body(issue.body),
                "repo_full_name": repo.full_name,
                "repo_language": repo.primary_language,
                "diff_content": _prepare_diff(dev_task.git_diff),
                "diff_summary": dev_task.diff_summary or "",
                "test_result": _build_test_result(dev_task.test_result),
                "files_changed": dev_task.files_changed or [],
                "attempt_number": review_task.attempt_number,
                "previous_rejections": [],  # 2.3 携带历次 rejection
                "repo_style_notes": style_notes,
                "repo_contributing_summary": contributing_summary,
                "scope_warning": scope_warning,
            }
            empty_diff = not agent_input_kwargs["diff_content"].strip()

        # ---- 早期失败：diff 为空 → 直接 REJECTED ----
        if empty_diff:
            log.warning("review_worker.empty_diff", dev_task_id=str(dev_task_id))
            await _write_rejection(
                issue_id=issue_id,
                review_task_id=review_task_id,
                dim=RejectionDimension.CORRECTNESS,
                category=RejectionCategory.OTHER,
                severity=RejectionSeverity.BLOCKER,
                detail="Agent B reported success but produced no diff.",
                raw_text="empty_diff sentinel",
            )
            return {"verdict": "REJECTED", "reason": "empty_diff"}

        # ---- Phase 3: Agent C 调用（不持 DB 锁）----
        agent_input = AgentCInput(**agent_input_kwargs)
        output, llm_resp = await agent.review(agent_input)

        # ---- Phase 4: 写结果 ----
        async with session_scope() as s:
            svc = IssueService(s)
            issue = await svc.get(issue_id)
            review_task = await s.get(ReviewTask, review_task_id)
            if review_task is None:
                log.error(
                    "review_worker.review_task_lost_after_llm",
                    review_task_id=str(review_task_id),
                )
                return {"error": "review_task_missing_after_llm"}

            review_task.finished_at = datetime.now(timezone.utc)
            review_task.status = ReviewTaskStatus.COMPLETED
            review_task.verdict = ReviewVerdict(output.verdict)
            review_task.overall_score = output.overall_score
            review_task.dimensions = {
                k: {
                    "score": v.score,
                    "passed": v.passed,
                    "comment": v.comment,
                }
                for k, v in output.dimensions.items()
            }
            review_task.rejection_reason = output.rejection_reason
            review_task.pr_title = output.pr_title
            review_task.pr_body = output.pr_body
            review_task.overall_comment = output.overall_comment
            review_task.provider = llm_resp.provider
            review_task.model = llm_resp.model
            review_task.input_tokens = llm_resp.final_attempt.input_tokens
            review_task.output_tokens = llm_resp.final_attempt.output_tokens
            review_task.cost_usd = sum(a.cost_usd for a in llm_resp.all_attempts)
            review_task.is_fallback = llm_resp.is_fallback

            await persist_attempts(
                s,
                llm_resp.all_attempts,
                agent_kind=AgentKind.AGENT_C,
                issue_id=issue.id,
                prompt_version=agent.prompt_version,
            )

            retry_ctx: dict[str, Any] | None = None
            if output.verdict == "APPROVED":
                # 收集 PR 创建所需的上下文，session 关闭后调外部 API
                pr_ctx = {
                    "base_repo": issue.repository.full_name,
                    "head_repo": dev_task.forked_repo or issue.repository.full_name,
                    "head_branch": dev_task.branch_name or "",
                    "branch_pushed": dev_task.branch_pushed,
                    "pr_title": output.pr_title or "",
                    "pr_body": output.pr_body or "",
                }
                log.info(
                    "review_worker.approved",
                    issue_id=str(issue_id),
                    review_task_id=str(review_task_id),
                    overall_score=output.overall_score,
                )
            else:
                pr_ctx = None
                # REJECTED → 写 rejection_reasons + 转 REVIEW_REJECTED
                _add_rejection_inline(
                    session=s,
                    issue=issue,
                    review_task=review_task,
                    output=output,
                )
                try:
                    await svc.mark_review_rejected(issue)
                except InvalidTransitionError as e:
                    log.error("review_worker.transition_failed", error=str(e))
                else:
                    # 2.3: 退回循环——决定 retry 还是 archive
                    retry_ctx = await _enqueue_retry_or_archive(
                        session=s,
                        svc=svc,
                        issue=issue,
                        prev_dev_task=dev_task,
                        review_task=review_task,
                        output=output,
                        max_attempts=get_settings().max_review_retry,
                    )

        # ---- Phase 5: APPROVED 时创建 PR（DB session 外，避免持锁等 GitHub）----
        pr_outcome: dict[str, object] = {}
        if pr_ctx is not None:
            pr_outcome = await _create_pr_and_persist(
                issue_id=issue_id,
                review_task_id=review_task_id,
                ctx=pr_ctx,
            )

        # ---- Phase 5b: 退回循环 retry 时入队新 dev_task（commit 后再发，
        # 避免 dev_worker 比 commit 还快读到旧状态）----
        if retry_ctx and retry_ctx.get("action") == "retry":
            celery_app.send_task(
                "app.workers.dev_worker.develop_issue",
                args=[str(issue_id), str(retry_ctx["new_dev_task_id"])],
                queue="dev_queue",
            )
            log.info(
                "review_worker.retry_enqueued",
                issue_id=str(issue_id),
                new_dev_task_id=str(retry_ctx["new_dev_task_id"]),
                new_attempt=retry_ctx["new_attempt"],
            )

        log.info(
            "review_worker.done",
            issue_id=str(issue_id),
            review_task_id=str(review_task_id),
            verdict=output.verdict,
            cost=sum(a.cost_usd for a in llm_resp.all_attempts),
            **pr_outcome,
        )
        return {
            "verdict": output.verdict,
            "overall_score": output.overall_score,
            "review_task_id": str(review_task_id),
            "is_fallback": llm_resp.is_fallback,
            **pr_outcome,
        }

    except (ToolNotCalledError, SchemaValidationError) as e:
        # 模型层面输出问题：review_task FAILED + issue → REVIEW_REJECTED
        await _mark_review_failed(
            issue_id=issue_id,
            review_task_id=review_task_id,
            reason=type(e).__name__,
            detail=str(e)[:500],
        )
        log.error(
            "review_worker.model_output_invalid",
            issue_id=str(issue_id),
            error=str(e)[:300],
        )
        return {"error": "model_output_invalid"}

    except InvalidTransitionError as e:
        log.error("review_worker.invalid_transition", error=str(e))
        return {"error": "invalid_transition"}

    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _retry_submit_pr_async(issue_id: uuid.UUID) -> dict[str, object]:
    """补救 APPROVED 但未成功 push/PR 的卡住项。"""
    async with session_scope() as s:
        svc = IssueService(s)
        try:
            issue = await svc.get(issue_id)
        except IssueNotFoundError:
            return {"error": "issue_not_found"}

        if issue.status != IssueStatus.IN_REVIEW:
            return {"skipped": True, "status": issue.status.value}

        dev_stmt = (
            select(DevTask)
            .where(DevTask.issue_id == issue_id)
            .where(DevTask.status == DevTaskStatus.SUCCEEDED)
            .order_by(DevTask.attempt_number.desc(), DevTask.created_at.desc())
        )
        dev_task = (await s.execute(dev_stmt)).scalars().first()
        if dev_task is None:
            return {"error": "no_succeeded_dev_task"}

        review_stmt = (
            select(ReviewTask)
            .where(ReviewTask.issue_id == issue_id)
            .where(ReviewTask.verdict == ReviewVerdict.APPROVED)
            .order_by(ReviewTask.attempt_number.desc(), ReviewTask.created_at.desc())
        )
        review_task = (await s.execute(review_stmt)).scalars().first()
        if review_task is None:
            return {"error": "no_approved_review_task"}

        await s.refresh(issue, ["repository"])
        base_repo = issue.repository.full_name
        head_branch = dev_task.branch_name or ""
        patch_text = dev_task.git_diff or ""
        image = dev_task.sandbox_image or "agent-sandbox-python:latest"
        pr_title = review_task.pr_title or "IssuePilot automated fix"
        pr_body = review_task.pr_body or "Automated fix generated by IssuePilot."

    if not head_branch:
        return {"error": "no_branch"}
    if not patch_text.strip():
        return {"error": "no_git_diff"}

    token, account_name, account_id = await _pick_dev_token_for_repo(base_repo)
    if not token:
        return {"error": "no_dev_token"}

    try:
        forked_repo = await GitHubService.from_tokens(dev_token=token).fork_repo(base_repo)
    except Exception as e:
        if account_id is not None and is_bad_credentials_error(e):
            await _disable_bad_dev_account(
                account_id,
                reason=f"retry_pr fork {base_repo} failed: {str(e)[:200]}",
            )
            return {
                "error": "bad_credentials",
                "account": account_name,
                "detail": str(e)[:500],
            }
        return {"error": "fork_failed", "account": account_name, "detail": str(e)[:500]}
    push_result = await asyncio.to_thread(
        _push_diff_in_sandbox,
        image=image,
        token=token,
        forked_repo=forked_repo,
        branch=head_branch,
        patch_text=patch_text,
        commit_message=pr_title,
    )
    if not push_result["ok"]:
        log.warning(
            "review_worker.retry_pr_push_failed",
            issue_id=str(issue_id),
            account=account_name,
            error=push_result["error"],
        )
        return {"error": "push_failed", "detail": push_result["error"]}

    async with session_scope() as s:
        dev_task = await s.get(DevTask, dev_task.id)
        if dev_task is not None:
            dev_task.forked_repo = forked_repo
            dev_task.branch_pushed = True
        await s.commit()

    pr_ctx = {
        "base_repo": base_repo,
        "head_repo": forked_repo,
        "head_branch": head_branch,
        "branch_pushed": True,
        "pr_title": pr_title,
        "pr_body": pr_body,
    }
    outcome = await _create_pr_and_persist(
        issue_id=issue_id,
        review_task_id=review_task.id,
        ctx=pr_ctx,
    )
    return {"push": "ok", "forked_repo": forked_repo, **outcome}


async def _pick_dev_token_for_repo(
    repo_full_name: str,
) -> tuple[str | None, str | None, uuid.UUID | None]:
    fallback = (
        get_settings().github_dev_token.get_secret_value()
        if get_settings().github_dev_token else None
    )
    async with session_scope() as s:
        account = await GitHubAccountService(s).pick(role="dev", sticky_key=repo_full_name)
        if account is not None:
            return account.token, account.name, account.id
    return fallback, None, None


async def _disable_bad_dev_account(account_id: uuid.UUID, *, reason: str) -> None:
    async with session_scope() as s:
        await GitHubAccountService(s).mark_auth_failed(account_id, reason=reason)


def _push_diff_in_sandbox(
    *,
    image: str,
    token: str,
    forked_repo: str,
    branch: str,
    patch_text: str,
    commit_message: str,
) -> dict[str, object]:
    try:
        import docker  # type: ignore[import-untyped]
    except ImportError as e:
        return {"ok": False, "error": f"docker SDK not installed: {e}"}

    safe_message = (commit_message or "IssuePilot automated fix").splitlines()[0][:180]
    env = {
        "GITHUB_TOKEN": token,
        "FORKED_REPO": forked_repo,
        "BRANCH_NAME": branch,
        "PATCH_B64": base64.b64encode(patch_text.encode("utf-8")).decode("ascii"),
        "COMMIT_MESSAGE": safe_message,
    }
    script = r"""
set -euo pipefail
git config --global user.email "agent@issuepilot.local"
git config --global user.name "IssuePilot Agent"
git clone --depth=1 "https://x-token:${GITHUB_TOKEN}@github.com/${FORKED_REPO}.git" /workspace
cd /workspace
git checkout -B "${BRANCH_NAME}"
printf '%s' "${PATCH_B64}" | base64 -d > /tmp/issuepilot.patch
git apply --index /tmp/issuepilot.patch
git diff --cached --quiet && { echo "patch produced no staged changes"; exit 2; }
git commit -m "${COMMIT_MESSAGE}"
git push -f origin "${BRANCH_NAME}"
"""
    client = docker.from_env()
    container = None
    try:
        container = client.containers.run(
            image,
            command=["/bin/bash", "-lc", script],
            environment=env,
            detach=True,
            auto_remove=False,
            mem_limit="1g",
            pids_limit=256,
            network_mode="bridge",
        )
        result = container.wait(timeout=180)
        logs = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")
        code = int(result.get("StatusCode", 1))
        return {"ok": code == 0, "exit_code": code, "error": logs[-1200:]}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass


def _truncate_body(body: str | None, *, head: int = 1500, tail: int = 300) -> str:
    text = body or ""
    if len(text) <= head + tail:
        return text
    return text[:head] + "\n\n[... truncated ...]\n\n" + text[-tail:]


def _prepare_diff(diff: str | None, *, max_chars: int = 60_000) -> str:
    """diff 截断：超过 max_chars 时取头 + 尾，避免 prompt 爆炸。

    60k chars ≈ 20k tokens，给 Agent C 留下评分推理空间。
    """
    text = diff or ""
    if len(text) <= max_chars:
        return text
    head = max_chars * 4 // 5
    tail = max_chars - head
    return text[:head] + "\n\n[... diff truncated ...]\n\n" + text[-tail:]


def _build_test_result(test_result: dict | None) -> TestResult:
    tr = test_result or {}
    return TestResult(
        test_passed=bool(tr.get("test_passed", False)),
        total_tests=int(tr.get("total_tests", 0)),
        failed_tests=int(tr.get("failed_tests", 0)),
        new_tests_added=int(tr.get("new_tests_added", 0)),
        test_output_snippet=str(tr.get("test_output_snippet", "")),
    )


def _add_rejection_inline(
    *,
    session,
    issue: Issue,
    review_task: ReviewTask,
    output: AgentCOutput,
) -> None:
    """Agent C REJECTED 时写 rejection_reasons 一条。"""
    dim, category, severity = _classify_from_dimensions(output)
    rejection = RejectionReason(
        issue_id=issue.id,
        pr_id=None,                # 尚未创建 PR
        review_task_id=review_task.id,
        source=RejectionSource.AGENT_C,
        category=category,
        severity=severity,
        dimension=dim,
        agent_b_attribution=AgentBAttribution.YES,
        detail=(output.rejection_reason or output.overall_comment or "")[:2000],
        raw_text=output.overall_comment,
        classified_by="agent_c",
    )
    session.add(rejection)


def decide_retry_or_archive(*, review_attempt: int, max_attempts: int) -> str:
    """纯函数：根据本次 review 的 attempt 序号决定下一步。

    review_attempt = 1: max_attempts=3 时还能 retry 两次 → "retry"
    review_attempt = max_attempts: 已耗尽 → "archive"

    max_attempts < 1: 总是 archive（关掉退回循环 = 单次评审策略）。
    """
    if max_attempts <= 0:
        return "archive"
    return "retry" if review_attempt < max_attempts else "archive"


def build_review_context(output: AgentCOutput, *, attempt_number: int) -> str:
    """把 Agent C 的 REJECTED 输出包成给 Agent B 看的 review_context 文本。

    给 Agent B 看的是：你上次错在哪 + 修哪几行的引用。保留正确的部分。
    """
    lines: list[str] = [
        f"Previous review (attempt {attempt_number}) verdict: REJECTED",
        f"Overall score: {output.overall_score:.2f}",
        "",
    ]

    failed_dims = [
        (name, dim) for name, dim in output.dimensions.items() if not dim.passed
    ]
    if failed_dims:
        lines.append("Failing dimensions (address these first):")
        for name, dim in failed_dims:
            lines.append(f"- {name} (score {dim.score}): {dim.comment}")
        lines.append("")

    if output.rejection_reason:
        lines.append("Reviewer rejection_reason:")
        lines.append(output.rejection_reason)
        lines.append("")

    if output.overall_comment:
        lines.append("Reviewer overall_comment:")
        lines.append(output.overall_comment)
        lines.append("")

    lines.append(
        "Keep the parts of your previous diff that were correct. "
        "Only revise what was flagged above. Do not introduce unrelated changes."
    )
    return "\n".join(lines).strip()


async def _enqueue_retry_or_archive(
    *,
    session,
    svc: IssueService,
    issue: Issue,
    prev_dev_task: DevTask,
    review_task: ReviewTask,
    output: AgentCOutput,
    max_attempts: int,
) -> dict[str, Any]:
    """REJECTED 路径分叉：retry → 新 DevTask + Issue → QUEUED_DEV；
    超限 → archive → Issue → ARCHIVED。

    返回的 dict 由调用方在 commit 后用于决定是否 send_task。
    """
    action = decide_retry_or_archive(
        review_attempt=review_task.attempt_number,
        max_attempts=max_attempts,
    )
    if action == "archive":
        try:
            await svc.mark_archived(
                issue,
                reason=f"review_retry_exhausted_after_{review_task.attempt_number}_attempts",
            )
        except InvalidTransitionError as e:
            log.error("review_worker.archive_transition_failed", error=str(e))
        return {"action": "archive"}

    # retry：建新 DevTask 携带 review_context，转 REVIEW_REJECTED → QUEUED_DEV
    from app.models.enums import DevTaskStatus

    review_context = build_review_context(
        output, attempt_number=review_task.attempt_number,
    )
    # 任务级 fallback：Agent C 第 2 次起仍 REJECTED → 下次 dev 切 fallback
    use_fallback = review_task.attempt_number >= 2
    new_dev_task = DevTask(
        issue_id=issue.id,
        attempt_number=(prev_dev_task.attempt_number or 1) + 1,
        status=DevTaskStatus.PENDING,
        review_context=review_context,
        use_fallback_provider=use_fallback,
    )
    session.add(new_dev_task)
    await session.flush()

    try:
        await svc.re_queue_dev(issue)
    except InvalidTransitionError as e:
        log.error("review_worker.retry_transition_failed", error=str(e))
        return {"action": "noop"}

    return {
        "action": "retry",
        "new_dev_task_id": new_dev_task.id,
        "new_attempt": new_dev_task.attempt_number,
        "use_fallback_provider": use_fallback,
    }


def _classify_from_dimensions(
    output: AgentCOutput,
) -> tuple[RejectionDimension | None, RejectionCategory, RejectionSeverity]:
    """根据 Agent C 5 维评分的最低未通过维度，推断 rejection category/severity。

    1.5b 简化逻辑；2.3 的 RejectionClassifier 会做更细致的二次分类。
    """
    dims = output.dimensions
    # 按 schema 必有 5 维；按顺序找第一个 passed=False
    priority = ("correctness", "security", "test_coverage", "code_style", "pr_description")
    for name in priority:
        d = dims.get(name)
        if d is None or d.passed:
            continue
        if name == "correctness":
            return (
                RejectionDimension.CORRECTNESS,
                RejectionCategory.WRONG_ROOT_CAUSE,
                RejectionSeverity.BLOCKER,
            )
        if name == "security":
            return (
                RejectionDimension.SECURITY,
                RejectionCategory.SECURITY_CONCERN,
                RejectionSeverity.BLOCKER,
            )
        if name == "test_coverage":
            return (
                RejectionDimension.TEST_COVERAGE,
                RejectionCategory.INCOMPLETE_FIX,
                RejectionSeverity.MAJOR,
            )
        if name == "code_style":
            return (
                RejectionDimension.CODE_STYLE,
                RejectionCategory.STYLE_MISMATCH,
                RejectionSeverity.MAJOR,
            )
        if name == "pr_description":
            return (
                RejectionDimension.PR_DESCRIPTION,
                RejectionCategory.OTHER,
                RejectionSeverity.MINOR,
            )
    # 全部维度 passed=true 但 verdict=REJECTED（不应发生，但保底）
    return (None, RejectionCategory.OTHER, RejectionSeverity.MAJOR)


async def _write_rejection(
    *,
    issue_id: uuid.UUID,
    review_task_id: uuid.UUID | None,
    dim: RejectionDimension | None,
    category: RejectionCategory,
    severity: RejectionSeverity,
    detail: str,
    raw_text: str | None,
) -> None:
    """独立事务写 rejection + 转 issue REVIEW_REJECTED + review_task FAILED→COMPLETED 合成。"""
    async with session_scope() as s:
        svc = IssueService(s)
        try:
            issue = await svc.get(issue_id)
        except IssueNotFoundError:
            return

        rejection = RejectionReason(
            issue_id=issue.id,
            pr_id=None,
            review_task_id=review_task_id,
            source=RejectionSource.AGENT_C,
            category=category,
            severity=severity,
            dimension=dim,
            agent_b_attribution=AgentBAttribution.YES,
            detail=detail[:2000],
            raw_text=raw_text,
            classified_by="agent_c",
        )
        s.add(rejection)

        if review_task_id is not None:
            review_task = await s.get(ReviewTask, review_task_id)
            if review_task is not None:
                review_task.finished_at = datetime.now(timezone.utc)
                review_task.status = ReviewTaskStatus.COMPLETED
                review_task.verdict = ReviewVerdict.REJECTED
                review_task.rejection_reason = detail

        if issue.status == IssueStatus.IN_REVIEW:
            try:
                await svc.mark_review_rejected(issue)
            except InvalidTransitionError as e:
                log.error("review_worker.transition_failed", error=str(e))


async def _create_pr_and_persist(
    *,
    issue_id: uuid.UUID,
    review_task_id: uuid.UUID | None,
    ctx: dict,
) -> dict[str, object]:
    """APPROVED 后的 PR 创建链路：

    - 校验 head_repo != base_repo（必须有 fork）
    - 校验 branch_pushed 不为 False
    - 调 PRService 创建 PR
    - 写 pull_requests + pr_outcomes(submitted)
    - 转 Issue: IN_REVIEW → PR_SUBMITTED

    任何失败（无 dev_token / 未 push / API 422）：日志记录，Issue 保持 IN_REVIEW。
    """
    base_repo: str = ctx["base_repo"]
    head_repo: str = ctx["head_repo"]
    head_branch: str = ctx["head_branch"]
    branch_pushed = ctx["branch_pushed"]
    pr_title: str = ctx["pr_title"]
    pr_body: str = ctx["pr_body"]

    if not head_branch:
        log.warning("review_worker.pr_skip_no_branch", issue_id=str(issue_id))
        return {"pr_skipped": "no_branch"}

    if head_repo == base_repo:
        log.warning(
            "review_worker.pr_skip_no_fork",
            issue_id=str(issue_id),
            head_repo=head_repo,
        )
        return {"pr_skipped": "no_fork"}

    if branch_pushed is False:
        log.warning(
            "review_worker.pr_skip_not_pushed",
            issue_id=str(issue_id),
        )
        return {"pr_skipped": "not_pushed"}

    # 调 GitHub API。优先用 3.3 dev 账号池，并按 base_repo sticky 到同一账号；
    # dev_worker 也用同样 sticky_key，避免 fork/push/PR 三步使用不同账号。
    fallback_dev_token = (
        get_settings().github_dev_token.get_secret_value()
        if get_settings().github_dev_token else None
    )
    dev_token = fallback_dev_token
    dev_account_id: uuid.UUID | None = None
    dev_account_name: str | None = None
    async with session_scope() as s:
        account = await GitHubAccountService(s).pick(role="dev", sticky_key=base_repo)
        if account is not None:
            dev_token = account.token
            dev_account_id = account.id
            dev_account_name = account.name
            log.info(
                "review_worker.github_account_selected",
                issue_id=str(issue_id),
                account=account.name,
                username=account.username,
                repo=base_repo,
            )

    svc = PRService.from_token(dev_token)
    base_owner, _ = base_repo.split("/", 1)
    base_name = base_repo.split("/", 1)[1]
    try:
        base_branch = await svc.get_default_branch(base_owner, base_name)
        created = await svc.create_pr(
            base_repo=base_repo,
            base_branch=base_branch,
            head_repo=head_repo,
            head_branch=head_branch,
            title=pr_title,
            body=pr_body,
        )
    except NoDevTokenError as e:
        log.warning("review_worker.pr_no_dev_token", issue_id=str(issue_id), error=str(e))
        return {"pr_skipped": "no_dev_token"}
    except BranchNotPushedError as e:
        log.error("review_worker.pr_branch_missing", issue_id=str(issue_id), error=str(e))
        return {"pr_skipped": "branch_missing"}
    except DuplicatePRError as e:
        log.warning(
            "review_worker.pr_duplicate",
            issue_id=str(issue_id),
            error=str(e),
            existing_url=e.existing_url,
        )
        return {"pr_skipped": "duplicate", "existing_url": e.existing_url}
    except PRCreationError as e:
        if dev_account_id is not None and e.status_code == 401:
            await _disable_bad_dev_account(
                dev_account_id,
                reason=f"create PR {base_repo} failed: {str(e)[:200]}",
            )
            return {
                "pr_skipped": "bad_credentials",
                "account": dev_account_name,
                "status_code": e.status_code,
            }
        log.error(
            "review_worker.pr_creation_failed",
            issue_id=str(issue_id),
            status_code=e.status_code,
            error=str(e),
        )
        return {"pr_skipped": "creation_failed", "status_code": e.status_code}

    # 写 DB
    async with session_scope() as s:
        issvc = IssueService(s)
        try:
            issue = await issvc.get(issue_id)
        except IssueNotFoundError:
            log.error("review_worker.issue_missing_at_pr_persist", issue_id=str(issue_id))
            return {"pr_skipped": "issue_missing"}

        pr_row = PullRequest(
            issue_id=issue.id,
            review_task_id=review_task_id,
            github_pr_number=created.number,
            github_pr_url=created.url,
            title=created.title,
            body=created.body,
            head_repo=head_repo,
            head_branch=head_branch,
            base_repo=base_repo,
            base_branch=created.base_branch,
            status=PullRequestStatus.OPEN,
            submitted_at=created.submitted_at,
        )
        s.add(pr_row)
        await s.flush()

        outcome = PROutcome(
            pr_id=pr_row.id,
            event_type=PROutcomeEventType.SUBMITTED,
            actor=head_repo.split("/", 1)[0],
            payload={
                "pr_url": created.url,
                "title": created.title,
                "base_branch": created.base_branch,
                "head_branch": head_branch,
            },
            occurred_at=created.submitted_at,
        )
        s.add(outcome)

        try:
            await issvc.mark_pr_submitted(issue)
        except InvalidTransitionError as e:
            log.error("review_worker.pr_transition_failed", error=str(e))
            return {
                "pr_url": created.url,
                "pr_number": created.number,
                "transition_failed": True,
            }

    log.info(
        "review_worker.pr_submitted",
        issue_id=str(issue_id),
        pr_url=created.url,
        pr_number=created.number,
    )
    return {"pr_url": created.url, "pr_number": created.number}


async def _mark_review_failed(
    *,
    issue_id: uuid.UUID,
    review_task_id: uuid.UUID | None,
    reason: str,
    detail: str,
) -> None:
    """review_task 标 FAILED + issue 转 REVIEW_REJECTED（如可转）。"""
    async with session_scope() as s:
        svc = IssueService(s)
        try:
            issue = await svc.get(issue_id)
        except IssueNotFoundError:
            return

        if review_task_id is not None:
            review_task = await s.get(ReviewTask, review_task_id)
            if review_task is not None:
                review_task.finished_at = datetime.now(timezone.utc)
                review_task.status = ReviewTaskStatus.FAILED
                review_task.failure_reason = reason[:100]
                review_task.failure_detail = detail

        if issue.status == IssueStatus.IN_REVIEW:
            try:
                await svc.mark_review_rejected(issue)
            except InvalidTransitionError as e:
                log.error("review_worker.transition_failed_failed_branch", error=str(e))
