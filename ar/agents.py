"""P4：多智能体协作 + 单/多对照实验。

设计原则（很重要）：
这里的角色**不接 LLM**，全部是确定性策略。原因不是偷懒，而是——
如果对照组里混入了模型输出的随机性，你就无法把「多智能体带来的提升」和
「这次模型恰好答得好」区分开。先把编排结构的影响测干净，P5 之后再换模型。

载体任务：文档摘要 + 引用核验（带一个**证据冲突陷阱**）
    d1 说「X 的平均延迟 100ms」（旧数据）
    d2 说「实测 X 的 p95 延迟 250ms，100ms 是缓存命中场景」（新数据）
    单 Agent 只读第一条命中 → 答 100ms → 失败
    多 Agent 读全部 → Critic 发现数值冲突 → 打回重写 → 答 250ms + 引用 d2 → 成功

这个任务的关键在于：**多智能体的价值不是「更聪明」，是「有人检查」**。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from . import context as cx
from . import tools

# ------------------------------------------------------------------ 语料

@dataclass
class Doc:
    id: str
    title: str
    text: str

    @property
    def numbers(self) -> list[int]:
        return [int(m) for m in re.findall(r"(\d+)\s*ms", self.text)]


CORPUS: dict[str, Doc] = {
    "d1": Doc("d1", "X 系统性能报告（2025 版）",
              "X 的平均延迟是 100ms，测试环境为缓存全命中。"),
    "d2": Doc("d2", "X 系统实测复盘（2026 版）",
              "实测 X 的 p95 延迟 250ms；2025 版报告的数据来自缓存命中的理想场景，不代表线上。"),
    "d3": Doc("d3", "Y 系统介绍", "Y 是另一个系统，与延迟指标无关。"),
    "d4": Doc("d4", "发布说明", "X 已经上线，覆盖三个区域。"),
}


def _search(query: str) -> list[str]:
    """极简关键词检索：命中标题或正文即算。稳定、可复现。"""
    terms = [t for t in re.split(r"\s+", query) if t]
    hits = []
    for doc in CORPUS.values():
        blob = doc.title + doc.text
        if any(t in blob for t in terms):
            hits.append(doc.id)
    return hits


# 注册成工具，让执行过程也走统一的幂等/校验通道
tools.register(tools.Tool(
    name="search_docs", description="按关键词检索文档，返回文档 id 列表",
    handler=lambda args: {"hits": _search(args["query"])},
    schema={"type": "object", "required": ["query"],
            "properties": {"query": {"type": "string"}}},
    idempotent=True))

tools.register(tools.Tool(
    name="read_doc", description="读取一篇文档全文",
    handler=lambda args: {"id": args["doc_id"], "text": CORPUS[args["doc_id"]].text},
    schema={"type": "object", "required": ["doc_id"],
            "properties": {"doc_id": {"type": "string"}}},
    idempotent=True))


# ------------------------------------------------------------------ 消息与黑板

@dataclass
class Message:
    sender: str          # planner | executor | critic
    kind: str            # plan | result | reject | accept
    payload: dict = field(default_factory=dict)


@dataclass
class Blackboard:
    goal: str
    hits: list[str] = field(default_factory=list)
    read: dict[str, str] = field(default_factory=dict)
    draft: str = ""
    refs: list[str] = field(default_factory=list)
    rounds: int = 0
    rejections: int = 0

    def note(self, msg: Message) -> None:
        if msg.kind == "reject":
            self.rejections += 1


@dataclass
class RunStats:
    strategy: str
    success: bool
    steps: int
    tokens: int
    duration_ms: float
    rejections: int
    summary: str
    refs: list[str]
    events: list[dict] = field(default_factory=list)

    def as_row(self) -> dict:
        return {"strategy": self.strategy, "success": self.success, "steps": self.steps,
                "tokens": self.tokens, "duration_ms": round(self.duration_ms, 2),
                "rejections": self.rejections}


# ------------------------------------------------------------------ 校验器

def check_answer(summary: str, refs: list[str], expected: str) -> tuple[bool, list[str]]:
    reasons = []
    if expected not in summary:
        reasons.append(f"答案未包含期望值 {expected}")
    if not refs:
        reasons.append("没有引用")
    for r in refs:
        if r not in CORPUS:
            reasons.append(f"引用了不存在的文档 {r}")
    return (not reasons), reasons


def detect_conflict(read: dict[str, str]) -> tuple[bool, str]:
    """Critic 的核心规则：同一指标出现两个不同数值 → 证据冲突，必须打回。"""
    values: dict[int, list[str]] = {}
    for doc_id, text in read.items():
        for n in [int(m) for m in re.findall(r"(\d+)\s*ms", text)]:
            values.setdefault(n, []).append(doc_id)
    if len(values) >= 2:
        nums = sorted(values)
        return True, f"同一指标出现不同数值 {nums}，来源：{ {k: v for k, v in values.items()} }"
    return False, ""


# ------------------------------------------------------------------ 执行器

class Executor:
    """按 Action 执行，返回观测。走 tools.call_tool（幂等 + 校验 + 审计）。"""

    def __init__(self, conn, task_id: str):
        self.conn = conn
        self.task_id = task_id
        self.seq = 0

    def run(self, action: dict) -> dict:
        kind = action["kind"]
        self.seq += 1
        if kind == "search":
            out = tools.call_tool(self.conn, self.task_id, self.seq, "search_docs",
                                  {"query": action["query"]})
            return {"kind": "search", "ok": out["ok"], "hits": out["result"]["hits"]}
        if kind == "read":
            out = tools.call_tool(self.conn, self.task_id, self.seq, "read_doc",
                                  {"doc_id": action["doc_id"]})
            return {"kind": "read", "doc_id": action["doc_id"], "ok": out["ok"],
                    "text": out["result"]["text"]}
        raise ValueError(f"未知动作: {kind}")


# ------------------------------------------------------------------ 两种策略

def _record(events: list[dict], builder: cx.ContextBuilder, goal: str, step: dict) -> int:
    """把观测写进事件并重建一次上下文，返回本次上下文的 token 用量。"""
    events.append(step)
    history = [{"index": i, "tool": e.get("kind", ""), "args": e,
                "ok": e.get("ok", True), "result": e.get("text") or e.get("hits") or ""}
               for i, e in enumerate(events)]
    bundle = builder.build(goal, [], len(events), history)
    return bundle.tokens_used


def run_single(conn, task_id: str, goal: str, expected: str,
               builder: cx.ContextBuilder | None = None) -> RunStats:
    """单 Agent：检索 → 读第一条命中 → 直接写摘要。没有校验环节。"""
    started = time.perf_counter()
    builder = builder or cx.ContextBuilder(cx.Budget(total=1500))
    ex = Executor(conn, task_id)
    events: list[dict] = []
    tokens = 0

    obs = ex.run({"kind": "search", "query": goal})
    tokens += _record(events, builder, goal, obs)

    hits = obs.get("hits") or []
    if not hits:
        return RunStats("single", False, len(events), tokens,
                        (time.perf_counter() - started) * 1000, 0, "无结果", [], events)

    first = hits[0]
    obs = ex.run({"kind": "read", "doc_id": first})
    tokens += _record(events, builder, goal, obs)

    nums = re.findall(r"(\d+)\s*ms", obs["text"])
    summary = f"根据 {first}：{nums[0]}ms" if nums else f"根据 {first}：无数据"
    ok, _ = check_answer(summary, [first], expected)
    return RunStats("single", ok, len(events), tokens,
                    (time.perf_counter() - started) * 1000, 0, summary, [first], events)


def run_multi(conn, task_id: str, goal: str, expected: str,
              builder: cx.ContextBuilder | None = None,
              max_rounds: int = 3) -> RunStats:
    """多 Agent：Planner 拆任务 → Executor 执行 → Critic 验收，不通过就重规划。"""
    started = time.perf_counter()
    builder = builder or cx.ContextBuilder(cx.Budget(total=1500))
    ex = Executor(conn, task_id)
    bb = Blackboard(goal=goal)
    events: list[dict] = []
    tokens = 0
    log: list[Message] = []

    # ---- Planner 第一轮：先检索，再读全部命中
    log.append(Message("planner", "plan", {"actions": ["search", "read_all"]}))
    obs = ex.run({"kind": "search", "query": goal})
    tokens += _record(events, builder, goal, obs)
    bb.hits = obs.get("hits") or []

    for doc_id in bb.hits:
        r = ex.run({"kind": "read", "doc_id": doc_id})
        tokens += _record(events, builder, goal, r)
        bb.read[doc_id] = r["text"]

    while bb.rounds < max_rounds:
        bb.rounds += 1

        # ---- Executor 起草（引用全部读过的文档）
        bb.refs = list(bb.read.keys())
        nums = [int(m) for t in bb.read.values() for m in re.findall(r"(\d+)\s*ms", t)]
        chosen = max(nums) if nums else None          # 取最大值为「实测/最新」的代理
        bb.draft = f"根据 {', '.join(bb.refs)}：{chosen}ms" if chosen else "无数据"
        log.append(Message("executor", "result", {"draft": bb.draft, "refs": bb.refs}))

        # ---- Critic 验收：先查冲突，再查答案
        conflict, reason = detect_conflict(bb.read)
        ok, reasons = check_answer(bb.draft, bb.refs, expected)

        if conflict and bb.rounds == 1:
            bb.note(Message("critic", "reject", {"reason": reason}))
            log.append(Message("critic", "reject", {"reason": reason}))
            # 重规划：只采用与「实测」相关的那篇，重新起草
            measured = [d for d, t in bb.read.items() if "实测" in t or "p95" in t]
            bb.read = {d: bb.read[d] for d in (measured or bb.read)}
            continue

        if not ok:
            bb.note(Message("critic", "reject", {"reason": "; ".join(reasons)}))
            log.append(Message("critic", "reject", {"reason": "; ".join(reasons)}))
            continue

        log.append(Message("critic", "accept", {}))
        break

    final_ok, _ = check_answer(bb.draft, bb.refs, expected)
    final_ok = final_ok and detect_conflict(bb.read)[0] is False
    return RunStats("multi", final_ok, len(events), tokens,
                    (time.perf_counter() - started) * 1000,
                    bb.rejections, bb.draft, bb.refs,
                    events + [{"kind": m.kind, "sender": m.sender, "payload": m.payload}
                              for m in log])