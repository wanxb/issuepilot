"""POST /api/v1/issues/{id}/decide + operational action schemas。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

DecideAction = Literal["ignore", "start_dev"]
PRClosedAction = Literal["restart_dev", "archive"]
StalledAction = Literal["restart_dev", "retry_pr", "archive"]


class DecideRequest(BaseModel):
    action: DecideAction


class PRClosedDecideRequest(BaseModel):
    """2.3：maintainer 关掉我们的 PR 后人工决定下一步。"""
    action: PRClosedAction


class StalledDecideRequest(BaseModel):
    """4.x：人工处理 DEV_FAILED / IN_REVIEW 卡住项。"""
    action: StalledAction
