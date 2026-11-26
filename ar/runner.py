"""执行器：把一个 task 从当前游标跑到结束（或跑到失败/暂停）。

关键点：
- 每次执行都以 run_id 为界，事件里记录 run_id，便于区分「哪次尝试做了什么」
- 每 N 步落一次 checkpoint（快照刻意做粗，见 ADR-0001）
- 步骤级幂等由 tools.call_tool 保证：恢复后重放不会重复副作用
"""

from __future__ import annotations

import json
import traceback
from dataclasses import dataclass

from . import context as ctx_mod
from . import db as d
from . import events as ev
from . import models as m
from . import tools
from .planner import Planner, ScriptedPlanner, Step

CHECKPOINT_EVERY = 3          # 每 3 步落一次快照（ADR-0001 有代价分析）
DEFAULT_CONTEXT_BUDGET = 3000  # 单次上下文 token 预算（P3）


@dataclass
class RunOutcome:
    task_id: str
    ok: bool
    steps_executed: int
    cursor: int
    error: str | None = None
    finished: bool = False
    suspended: bool = False       # 等待人工审批（P5）


def run_task(conn, task_id: str, run_id: str, planner: Planner | None = None,
             *, max_steps: int | None = None, stop_after: int | None = None,
             context_budget: int | None = None,
             builder: "ctx_mod.ContextBuilder | None" = None,
             policy=None) -> RunOutcome:
    """执行一个任务。

    stop_after：只执行 N 步就返回（测试崩溃用，模拟「跑到一半被杀」）。
    context_budget：单次上下文的 token 预算；None 用默认值。
    返回值 finished=True 表示任务已进入终态。
    """
    task = m.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"任务不存在: {task_id}")

    state = ev.load_state(conn, task_id)
    plan_dicts = state["plan"]
    if not plan_dicts:
        planner = planner or ScriptedPlanner()
        steps = planner.plan(task.goal, state["ctx"])
        plan_dicts = [s.to_dict() for s in steps]
        with d.immediate_tx(conn):
            conn.execute("UPDATE task_state SET plan=? WHERE task_id=?",
                         (json.dumps(plan_dicts, ensure_ascii=False), task_id))
        ev.append(conn, task_id, run_id, ev.EV_PLAN, {"steps": plan_dicts})

    replayed = ev.replay(conn, task_id)
    cursor = max(state["cursor"], replayed["cursor"])
    steps_executed = 0
    limit = max_steps if max_steps is not None else task.max_steps
    history: list[dict] = list(replayed["steps"])

    builder = builder or ctx_mod.ContextBuilder(
        ctx_mod.Budget(total=context_budget or DEFAULT_CONTEXT_BUDGET))

    ev.append(conn, task_id, run_id, ev.EV_TASK_STARTED,
              {"resume_from": cursor, "plan_len": len(plan_dicts)})

    try:
        while cursor < len(plan_dicts):
            if cursor >= limit:
                msg = f"超过最大步数 {limit}"
                ev.append(conn, task_id, run_id, ev.EV_TASK_FAILED, {"error": msg})
                m.transition(conn, task_id, (d.TASK_RUNNING,), d.TASK_FAILED, error=msg)
                return RunOutcome(task_id, False, steps_executed, cursor, msg, True)

            raw = plan_dicts[cursor]
            step = Step(index=cursor, tool=raw["tool"], args=raw.get("args", {}),
                        note=raw.get("note", ""))

            ev.append(conn, task_id, run_id, ev.EV_STEP,
                      {"index": step.index, "tool": step.tool, "args": step.args})

            outcome = tools.call_tool(conn, task_id, step.index, step.tool, step.args,
                                      policy=policy)

            # P5：高危工具 → 登记审批 + 任务挂起，游标不前进（批准后要重跑这一步）
            if outcome.get("approval_required"):
                from . import approvals as appr
                appr.request(conn, task_id, run_id, step.tool, step.args,
                             outcome["error"] or "需要人工审批")
                ev.append(conn, task_id, run_id,
                          ev.EV_TOOL_RESULT,
                          {"index": step.index, "tool": step.tool, "ok": False,
                           "approval": True, "error": outcome["error"]})
                m.transition(conn, task_id, (d.TASK_RUNNING,), d.TASK_SUSPENDED)
                return RunOutcome(task_id, False, steps_executed, step.index,
                                  outcome["error"], False, suspended=True)

            ev.append(conn, task_id, run_id,
                      ev.EV_TOOL_RESULT,
                      {"index": step.index, "tool": step.tool,
                       "ok": outcome["ok"], "cached": outcome["cached"],
                       "error": outcome["error"],
                       "result": outcome["result"]},
                      tokens=int(outcome.get("tokens", 0) or 0))

            steps_executed += 1
            cursor += 1
            history.append({
                "index": step.index, "tool": step.tool, "args": step.args,
                "ok": outcome["ok"], "result": outcome["result"],
            })
            with d.immediate_tx(conn):
                conn.execute(
                    "UPDATE tasks SET steps_used=?, tokens_used=tokens_used+?, updated_at=?"
                    " WHERE id=?",
                    (cursor, int(outcome.get("tokens", 0) or 0), d.now(), task_id))

            # P3：每一步都重建一次上下文，并把用量写进事件流（供评测与回放）
            bundle = builder.build(task.goal, plan_dicts, cursor, history)
            ev.append(conn, task_id, run_id, ctx_mod.EV_CONTEXT, bundle.to_payload())

            if stop_after is not None and steps_executed >= stop_after:
                # 模拟「执行到一半进程消失」：不落终态、不结束 run
                return RunOutcome(task_id, True, steps_executed, cursor, None, False)

            if steps_executed % CHECKPOINT_EVERY == 0:
                ev.checkpoint(conn, task_id, run_id, cursor,
                              {"last_tool": step.tool})

        result = f"完成 {len(plan_dicts)} 步"
        ev.append(conn, task_id, run_id, ev.EV_TASK_DONE, {"result": result})
        m.transition(conn, task_id, (d.TASK_RUNNING,), d.TASK_SUCCEEDED, result=result)
        return RunOutcome(task_id, True, steps_executed, cursor, None, True)

    except Exception as exc:                      # noqa: BLE001
        detail = f"{type(exc).__name__}: {exc}"
        ev.append(conn, task_id, run_id, ev.EV_TASK_FAILED,
                  {"error": detail, "trace": traceback.format_exc()[:2000]})
        m.transition(conn, task_id, (d.TASK_RUNNING,), d.TASK_FAILED, error=detail)
        return RunOutcome(task_id, False, steps_executed, cursor, detail, True)