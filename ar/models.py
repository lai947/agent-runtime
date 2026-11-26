"""领域模型：Task / Run 的数据结构与状态迁移规则。

状态机（docs/architecture.md 有图）：

    pending ──claim──► running ──ok──► succeeded
       ▲                  │
       │                  └──fail──► failed
       │                  │
       └──reclaim─────────┘  (run 租约过期 / worker 消失)

约束：
- 只有 pending 能被领取（UPDATE ... WHERE status='pending' 原子生效）
- 只有 running 能被回收成 pending
- 终态（succeeded/failed/cancelled）不再变化
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import db as d

TERMINAL = {d.TASK_SUCCEEDED, d.TASK_FAILED, d.TASK_CANCELLED}


class InvalidTransition(RuntimeError):
    pass


@dataclass
class Task:
    id: str
    goal: str
    status: str
    max_steps: int
    token_budget: int
    steps_used: int
    tokens_used: int
    created_at: float
    updated_at: float
    deadline_at: float | None = None
    result: str | None = None
    error: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> "Task":
        return cls(
            id=row["id"], goal=row["goal"], status=row["status"],
            max_steps=row["max_steps"], token_budget=row["token_budget"],
            steps_used=row["steps_used"], tokens_used=row["tokens_used"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            deadline_at=row["deadline_at"], result=row["result"], error=row["error"],
        )


@dataclass
class Run:
    id: str
    task_id: str
    worker_id: str
    status: str
    lease_expires_at: float
    heartbeat_at: float
    started_at: float
    ended_at: float | None = None

    @classmethod
    def from_row(cls, row: Any) -> "Run":
        return cls(
            id=row["id"], task_id=row["task_id"], worker_id=row["worker_id"],
            status=row["status"], lease_expires_at=row["lease_expires_at"],
            heartbeat_at=row["heartbeat_at"], started_at=row["started_at"],
            ended_at=row["ended_at"],
        )


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


# ------------------------------------------------------------------ 写入

def create_task(conn, goal: str, *, max_steps: int = 20, token_budget: int = 100_000,
                deadline_at: float | None = None, plan: list[dict] | None = None,
                task_id: str | None = None) -> str:
    tid = task_id or new_id("task")
    ts = d.now()
    with d.immediate_tx(conn):
        conn.execute(
            "INSERT INTO tasks(id, goal, status, max_steps, token_budget, deadline_at,"
            " created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (tid, goal, d.TASK_PENDING, max_steps, token_budget, deadline_at, ts, ts),
        )
        conn.execute(
            "INSERT INTO task_state(task_id, plan, cursor, ctx, updated_at) VALUES(?,?,?,?,?)",
            (tid, json.dumps(plan or [], ensure_ascii=False), 0, "{}", ts),
        )
    return tid


def transition(conn, task_id: str, expected: tuple[str, ...], new_status: str, **fields) -> bool:
    """带前置状态校验的迁移；返回是否真的迁移成功（并发下可能为 False）。

    终态不可离开：succeeded / failed / cancelled 之后任何迁移都返回 False。
    整个「读-判-写」在一个 IMMEDIATE 事务里完成，避免并发下的丢更新。
    """
    with d.immediate_tx(conn):
        row = conn.execute("SELECT status, id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return False
        current = row["status"]
        if current in TERMINAL or current not in expected:
            return False
        sets = ["status=?", "updated_at=?"]
        args: list[Any] = [new_status, d.now()]
        for k, v in fields.items():
            sets.append(f"{k}=?")
            args.append(v)
        args.extend([task_id, current])
        cur = conn.execute(
            f"UPDATE tasks SET {','.join(sets)} WHERE id=? AND status=?", args)
        return cur.rowcount == 1


def get_task(conn, task_id: str) -> Task | None:
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return Task.from_row(row) if row else None


def list_tasks(conn, status: str | None = None, limit: int = 100) -> list[Task]:
    if status:
        rows = conn.execute(
            "SELECT * FROM tasks WHERE status=? ORDER BY created_at DESC LIMIT ?",
            (status, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    return [Task.from_row(r) for r in rows]