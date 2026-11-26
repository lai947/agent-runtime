"""人工审批：高危工具的「刹车」。

流程：

    runner 执行到高危工具
        └─ policy 判定 needs_approval
            ├─ tool_calls 记一条 denied(needs_approval)
            ├─ approvals 插入 pending
            └─ task: running → suspended（事件流里留痕）

    approve(approval_id)
        ├─ approvals.status = approved
        └─ task: suspended → pending（可被 worker 重新领取）

重新执行到同一次调用时，`tools.call_tool` 会先查 approvals，
命中 approved 就放行——这样审批结果本身也是可审计、可重放的。
"""

from __future__ import annotations

import json

from . import db as d
from . import events as ev
from . import models as m

EV_APPROVAL_REQUESTED = "approval.requested"
EV_APPROVAL_DECIDED = "approval.decided"


def request(conn, task_id: str, run_id: str, tool: str, args: dict,
            reason: str) -> str:
    aid = m.new_id("appr")
    with d.immediate_tx(conn):
        conn.execute(
            "INSERT INTO approvals(id, task_id, run_id, tool, args, status, reason,"
            " created_at) VALUES(?,?,?,?,?,?,?,?)",
            (aid, task_id, run_id, tool, json.dumps(args, ensure_ascii=False),
             "pending", reason, d.now()))
    ev.append(conn, task_id, run_id, EV_APPROVAL_REQUESTED,
              {"approval_id": aid, "tool": tool, "args": args, "reason": reason})
    return aid


def find_approved(conn, task_id: str, tool: str, args: dict) -> bool:
    """同任务、同工具、同参数是否已被批准过。"""
    raw = json.dumps(args, ensure_ascii=False)
    row = conn.execute(
        "SELECT 1 FROM approvals WHERE task_id=? AND tool=? AND args=? AND status=?",
        (task_id, tool, raw, "approved")).fetchone()
    return row is not None


def list_pending(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM approvals WHERE status='pending' ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def decide(conn, approval_id: str, *, approved: bool, by: str = "human") -> str | None:
    """审批结果落库，并把挂起的任务放回 pending。返回 task_id。"""
    row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None or row["status"] != "pending":
        return None
    status = "approved" if approved else "rejected"
    with d.immediate_tx(conn):
        conn.execute(
            "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
            (status, d.now(), by, approval_id))
    task_id = row["task_id"]
    if approved:
        m.transition(conn, task_id, (d.TASK_SUSPENDED,), d.TASK_PENDING)
    else:
        m.transition(conn, task_id, (d.TASK_SUSPENDED,), d.TASK_FAILED,
                     error="人工审批被拒绝")
    ev.append(conn, task_id, row["run_id"], EV_APPROVAL_DECIDED,
              {"approval_id": approval_id, "approved": approved, "by": by})
    return task_id