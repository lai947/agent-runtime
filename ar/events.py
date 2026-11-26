"""事件日志与快照：任务状态的唯一真相来源。

为什么用 append-only：
- 恢复：只要重放事件，就能还原「执行到第几步、计划是什么、工具返回过什么」
- 回放：trace viewer 直接读事件流，不需要额外埋点
- 审计：任何一次工具调用都有 intent 记录，事后可查

不变量：同一 task 的 seq 严格递增且唯一（DB 层 UNIQUE(task_id, seq) 兜底）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable

from . import db as d

# 事件类型
EV_TASK_STARTED = "task.started"
EV_PLAN = "plan"
EV_STEP = "step"
EV_TOOL_INTENT = "tool.intent"
EV_TOOL_RESULT = "tool.result"
EV_CHECKPOINT = "checkpoint"
EV_TASK_DONE = "task.done"
EV_TASK_FAILED = "task.failed"
EV_RECLAIMED = "task.reclaimed"


@dataclass
class Event:
    id: int
    task_id: str
    run_id: str
    seq: int
    type: str
    payload: dict
    tokens: int
    ts: float


def append(conn, task_id: str, run_id: str, ev_type: str, payload: dict,
           tokens: int = 0) -> int:
    """追加一条事件，返回 seq。seq 在事务内取 max+1，保证连续。"""
    with d.immediate_tx(conn):
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), -1) + 1 AS next FROM events WHERE task_id=?",
            (task_id,)).fetchone()
        seq = int(row["next"])
        conn.execute(
            "INSERT INTO events(task_id, run_id, seq, type, payload, tokens, ts)"
            " VALUES(?,?,?,?,?,?,?)",
            (task_id, run_id, seq, ev_type, json.dumps(payload, ensure_ascii=False),
             tokens, d.now()),
        )
    return seq


def read(conn, task_id: str, after_seq: int = -1) -> list[Event]:
    rows = conn.execute(
        "SELECT * FROM events WHERE task_id=? AND seq>? ORDER BY seq",
        (task_id, after_seq)).fetchall()
    return [
        Event(id=r["id"], task_id=r["task_id"], run_id=r["run_id"], seq=r["seq"],
              type=r["type"], payload=json.loads(r["payload"]), tokens=r["tokens"],
              ts=r["ts"])
        for r in rows
    ]


def replay(conn, task_id: str) -> dict:
    """重放事件，得到任务的可恢复状态。

    返回 {cursor, tokens_used, steps, done, result}：
    - cursor：下一个待执行的步骤序号
    - steps：已执行步骤的观测（供上下文重建）
    """
    evs = read(conn, task_id)
    state: dict[str, Any] = {"cursor": 0, "tokens_used": 0, "steps": [],
                             "done": False, "result": None, "failures": 0}
    for e in evs:
        state["tokens_used"] += e.tokens
        if e.type == EV_STEP:
            state["steps"].append(e.payload)
        elif e.type == EV_TOOL_RESULT:
            idx = e.payload.get("index")
            for step in reversed(state["steps"]):
                if step.get("index") == idx and "ok" not in step:
                    step["ok"] = e.payload.get("ok")
                    step["result"] = e.payload.get("result")
                    step["cached"] = e.payload.get("cached", False)
                    break
            if e.payload.get("ok") is False:
                state["failures"] += 1
            # 需要人工审批的调用不算「这一步已完成」，游标不能前进，
            # 否则批准后会把这一步直接跳过。
            if not e.payload.get("approval"):
                state["cursor"] = max(state["cursor"], int(idx or 0) + 1)
        elif e.type == EV_TASK_DONE:
            state["done"] = True
            state["result"] = e.payload.get("result")
        elif e.type == EV_TASK_FAILED:
            state["done"] = True
            state["result"] = e.payload.get("error")
    return state


def checkpoint(conn, task_id: str, run_id: str, cursor: int, ctx: dict) -> None:
    """落快照：把可变状态写进 task_state（恢复时先用它，再增量重放）。"""
    with d.immediate_tx(conn):
        conn.execute(
            "UPDATE task_state SET cursor=?, ctx=?, updated_at=? WHERE task_id=?",
            (cursor, json.dumps(ctx, ensure_ascii=False), d.now(), task_id))
    append(conn, task_id, run_id, EV_CHECKPOINT, {"cursor": cursor})


def load_state(conn, task_id: str) -> dict:
    row = conn.execute("SELECT * FROM task_state WHERE task_id=?", (task_id,)).fetchone()
    if not row:
        return {"plan": [], "cursor": 0, "ctx": {}}
    return {"plan": json.loads(row["plan"]), "cursor": row["cursor"],
            "ctx": json.loads(row["ctx"])}


def count(conn, task_id: str) -> int:
    return int(conn.execute(
        "SELECT COUNT(*) c FROM events WHERE task_id=?", (task_id,)).fetchone()["c"])


def tail(conn, task_id: str, n: int = 20) -> Iterable[Event]:
    evs = read(conn, task_id)
    return evs[-n:]