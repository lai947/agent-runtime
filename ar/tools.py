"""工具层：注册表 + 参数校验 + 幂等执行。

幂等是 P2 的核心，这里先把它做成通用能力：

每个工具调用先落一条 intent（声明要做），执行完落 done（结果）。
恢复时：
- intent + done  → 直接返回结果，**不重复执行**（副作用只发生一次）
- intent 无 done → 说明上次死在执行中：
    - 工具标记 idempotent=True  → 安全重跑
    - 工具标记 idempotent=False → 拒绝自动重跑，转人工确认（P5 的审批入口）
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import db as d


class ToolError(RuntimeError):
    """工具执行失败（可回灌给模型重试）。"""


class NonIdempotentInDoubt(ToolError):
    """非幂等工具在「已声明未完成」状态下被恢复：必须人工确认，不能自动重跑。"""


@dataclass
class Tool:
    name: str
    description: str
    handler: Callable[[dict], dict]
    schema: dict
    idempotent: bool = True
    risk: str = "low"          # low | medium | high
    needs_approval: bool = False


REGISTRY: dict[str, Tool] = {}


def register(tool: Tool) -> Tool:
    REGISTRY[tool.name] = tool
    return tool


def get(name: str) -> Tool:
    if name not in REGISTRY:
        raise ToolError(f"未知工具: {name}")
    return REGISTRY[name]


def canonical_args(args: dict) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def idem_key(task_id: str, seq: int, tool: str, args: dict) -> str:
    raw = f"{task_id}|{seq}|{tool}|{canonical_args(args)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def validate(tool: Tool, args: dict) -> None:
    """极简 JSON Schema 校验：type / required / enum，够用且好讲。"""
    schema = tool.schema or {}
    required = schema.get("required", [])
    props = schema.get("properties", {})
    for key in required:
        if key not in args:
            raise ToolError(f"缺少必填参数: {key}")
    py_types = {"string": str, "number": (int, float), "integer": int,
                "boolean": bool, "object": dict, "array": list}
    for key, spec in props.items():
        if key not in args:
            continue
        want = spec.get("type")
        if want in py_types and not isinstance(args[key], py_types[want]):
            raise ToolError(
                f"参数 {key} 类型错误：期望 {want}，收到 {type(args[key]).__name__}")
        if "enum" in spec and args[key] not in spec["enum"]:
            raise ToolError(f"参数 {key} 取值不在枚举内: {args[key]}")


def call_tool(conn, task_id: str, seq: int, tool_name: str, args: dict,
              policy=None) -> dict:
    """带幂等的工具调用。返回 {"ok", "result", "error", "cached", "approval_required"}

    policy：可选。传入时先做安全检查（P5）；命中高危则返回 approval_required=True，
    由调用方（runner）把任务挂起并登记审批。
    """
    tool = get(tool_name)
    validate(tool, args)
    key = idem_key(task_id, seq, tool_name, args)

    row = conn.execute("SELECT * FROM tool_calls WHERE key=?", (key,)).fetchone()
    if row is not None and row["status"] == "done":
        cached = json.loads(row["result"])
        if isinstance(cached, dict) and "__denied__" in cached:
            needs_approval = bool(cached.get("__approval__"))
            if needs_approval:
                from . import approvals as appr
                if appr.find_approved(conn, task_id, tool_name, args):
                    # 已批准：删掉这条"拒绝"记录，继续走正常执行
                    with d.immediate_tx(conn):
                        conn.execute("DELETE FROM tool_calls WHERE key=?", (key,))
                else:
                    return {"ok": False, "result": None, "error": cached["__denied__"],
                            "cached": True, "approval_required": True}
            else:
                return {"ok": False, "result": None, "error": cached["__denied__"],
                        "cached": True, "approval_required": False}
        else:
            return {"ok": True, "result": cached, "error": None, "cached": True,
                    "approval_required": False}
    elif row is not None:
        # 已声明但未完成：上次死在执行中间
        if not tool.idempotent:
            raise NonIdempotentInDoubt(
                f"工具 {tool_name} 非幂等且执行状态未知，需人工确认（key={key}）")
        with d.immediate_tx(conn):
            conn.execute("DELETE FROM tool_calls WHERE key=?", (key,))

    # ---- P5：策略检查（在 intent 之前）
    if policy is not None:
        from . import approvals as appr
        from . import policy as pol
        decision = policy.check(tool, args)
        if decision.action == pol.DENY:
            payload = {"__denied__": decision.reason}
            with d.immediate_tx(conn):
                conn.execute(
                    "INSERT INTO tool_calls(key, task_id, step_seq, tool, status, result, ts)"
                    " VALUES(?,?,?,?,?,?,?)",
                    (key, task_id, seq, tool_name, "done",
                     json.dumps(payload, ensure_ascii=False), d.now()))
            return {"ok": False, "result": None, "error": f"策略拒绝: {decision.reason}",
                    "cached": False, "approval_required": False}

        if decision.action == pol.APPROVE:
            if not appr.find_approved(conn, task_id, tool_name, args):
                payload = {"__denied__": decision.reason, "__approval__": True}
                with d.immediate_tx(conn):
                    conn.execute(
                        "INSERT INTO tool_calls(key, task_id, step_seq, tool, status, result, ts)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (key, task_id, seq, tool_name, "done",
                         json.dumps(payload, ensure_ascii=False), d.now()))
                return {"ok": False, "result": None,
                        "error": f"需要人工审批: {decision.reason}",
                        "cached": False, "approval_required": True}

    with d.immediate_tx(conn):
        conn.execute(
            "INSERT INTO tool_calls(key, task_id, step_seq, tool, status, ts)"
            " VALUES(?,?,?,?,?,?)",
            (key, task_id, seq, tool_name, "intent", d.now()))

    try:
        result = tool.handler(args)
    except Exception as exc:                      # noqa: BLE001 —— 工具异常要能被回灌
        with d.immediate_tx(conn):
            conn.execute(
                "UPDATE tool_calls SET status='done', result=?, ts=? WHERE key=?",
                (json.dumps({"__error__": str(exc)}, ensure_ascii=False), d.now(), key))
        return {"ok": False, "result": None, "error": str(exc), "cached": False,
                "approval_required": False}

    with d.immediate_tx(conn):
        conn.execute(
            "UPDATE tool_calls SET status='done', result=?, ts=? WHERE key=?",
            (json.dumps(result, ensure_ascii=False, default=str), d.now(), key))
    return {"ok": True, "result": result, "error": None, "cached": False,
            "approval_required": False}


# ------------------------------------------------------------------ 内置工具
#
# 这些工具刻意做成「有真实副作用」的，这样幂等测试才有意义。

def _note_path(args: dict) -> str:
    base = os.environ.get("AR_NOTE_DIR", os.path.join(os.getcwd(), ".ar_notes"))
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, args.get("name", "default") + ".log")


def _append_note(args: dict) -> dict:
    path = _note_path(args)
    with open(path, "a", encoding="utf-8") as f:
        f.write(str(args["text"]) + "\n")
    with open(path, encoding="utf-8") as f:
        lines = sum(1 for _ in f)
    return {"path": path, "lines": lines}


def _read_note(args: dict) -> dict:
    path = _note_path(args)
    if not os.path.exists(path):
        return {"path": path, "text": ""}
    with open(path, encoding="utf-8") as f:
        return {"path": path, "text": f.read()}


def _calc(args: dict) -> dict:
    expr = str(args["expression"])
    allowed = set("0123456789+-*/(). %")
    if not set(expr) <= allowed:
        raise ToolError("表达式包含非法字符")
    return {"value": eval(expr, {"__builtins__": {}}, {})}   # noqa: S307 —— 已白名单


def _sleep_ms(args: dict) -> dict:
    ms = int(args["ms"])
    time.sleep(ms / 1000.0)
    return {"slept_ms": ms}


def _flaky(args: dict) -> dict:
    """按概率失败，用来测试错误回灌与重试计数。"""
    if args.get("fail", True):
        raise ToolError("模拟的外部服务失败")
    return {"ok": True}


register(Tool(
    name="append_note",
    description="向指定名字的日志文件追加一行文本（有副作用）",
    handler=_append_note,
    schema={"type": "object",
            "required": ["text"],
            "properties": {"text": {"type": "string"},
                           "name": {"type": "string"}}},
    # 追加写不是幂等操作：步与步之间崩溃可由事件日志避免重复；
    # 但「声明后未完成」的步内崩溃必须转人工，不能自动重跑（见 P5 审批）。
    idempotent=False,
    risk="medium",
    needs_approval=False,
))

register(Tool(
    name="read_note",
    description="读取日志文件内容（只读）",
    handler=_read_note,
    schema={"type": "object", "properties": {"name": {"type": "string"}}},
    idempotent=True,
))

register(Tool(
    name="calc",
    description="四则运算表达式求值",
    handler=_calc,
    schema={"type": "object", "required": ["expression"],
            "properties": {"expression": {"type": "string"}}},
    idempotent=True,
))

register(Tool(
    name="sleep_ms",
    description="休眠指定毫秒（用于模拟长任务）",
    handler=_sleep_ms,
    schema={"type": "object", "required": ["ms"],
            "properties": {"ms": {"type": "integer"}}},
    idempotent=True,
))

register(Tool(
    name="flaky_service",
    description="模拟一个会失败的外部服务",
    handler=_flaky,
    schema={"type": "object", "properties": {"fail": {"type": "boolean"}}},
    idempotent=True,
))