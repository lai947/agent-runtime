"""计划层：把 goal 变成一组可执行步骤。

P4 会把它换成「Planner/Executor/Critic 三角色」，现在先给出两个实现：

- ScriptedPlanner：固定脚本，**测试与压测用**（确定性，便于断言副作用次数）
- LLMPlanner：留出接口，接 OpenAI 兼容 API（DeepSeek/Qwen/GLM 任意）

刻意不在 P1 就接 LLM：调度与恢复的正确性不该被模型的不确定性污染。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class Step:
    index: int
    tool: str
    args: dict
    note: str = ""

    def to_dict(self) -> dict:
        return {"index": self.index, "tool": self.tool, "args": self.args, "note": self.note}


class Planner(Protocol):
    def plan(self, goal: str, ctx: dict) -> list[Step]: ...


class ScriptedPlanner:
    """从外部传入脚本；也支持从 goal 里解析 `steps:` JSON（方便 CLI 演示）。"""

    def __init__(self, script: list[Step] | None = None):
        self._script = script or []

    def plan(self, goal: str, ctx: dict) -> list[Step]:
        if self._script:
            return self._script
        if goal.startswith("steps:"):
            raw = json.loads(goal[len("steps:"):])
            return [Step(index=i, tool=s["tool"], args=s.get("args", {}))
                    for i, s in enumerate(raw)]
        # 默认脚本：3 步，含真实副作用与一次计算
        return [
            Step(0, "append_note", {"text": f"开始处理：{goal[:40]}", "name": "demo"}),
            Step(1, "calc", {"expression": "2*(3+4)"}),
            Step(2, "append_note", {"text": "处理完成", "name": "demo"}),
        ]


class LLMPlanner:
    """P4 再落地。接口先定死，避免以后改调用方。

    预期实现：把 tools 的 JSON Schema + few-shot 给模型，要求返回
    [{"tool": "...", "args": {...}}] 的严格 JSON；用 Pydantic 校验后再转 Step。
    """

    def __init__(self, model: str = "deepseek-chat", api_key_env: str = "DEEPSEEK_API_KEY"):
        self.model = model
        self.api_key = os.environ.get(api_key_env, "")

    def plan(self, goal: str, ctx: dict) -> list[Step]:
        raise NotImplementedError(
            "LLMPlanner 属于 P4 范围；当前阶段请用 ScriptedPlanner 验证调度与恢复")