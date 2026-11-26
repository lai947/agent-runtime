# 架构

## 1. 状态机

```
                    claim (BEGIN IMMEDIATE)
      pending ─────────────────────────► running ──ok──────► succeeded
         ▲                                  │
         │                                  ├──fail──────► failed
         │                                  │
         └──────── reclaim ─────────────────┘
              (run 租约过期 / worker 消失)        cancelled ◄── 人工取消
```

- 只有 `pending` 能被 `claim`：靠 `UPDATE tasks SET status='running' WHERE id=? AND status='pending'` 的 `rowcount` 判定，天然互斥
- 只有 `running` 能被 `reclaim` 回 `pending`
- 终态（succeeded/failed/cancelled）不可离开，`models.transition()` 在事务内校验

## 2. 一次执行的生命周期

```
Worker.run_once()
 ├─ claim()                     写 runs(status=running, lease=now+30s)
 ├─ 启动心跳线程（每 lease/3 续租）
 ├─ run_task()
 │   ├─ 载入 task_state（快照）  ← 恢复时先用快照
 │   ├─ replay(events)           ← 再用事件流把游标推到最新
 │   ├─ while cursor < len(plan):
 │   │    ├─ append(step)
 │   │    ├─ tools.call_tool()   ← intent → 执行 → done
 │   │    ├─ append(tool.result)
 │   │    └─ 每 3 步 checkpoint()
 │   └─ append(task.done) + transition(succeeded)
 └─ finish_run(done)
```

崩溃点只有两种，都处理过：

| 崩溃位置 | 后果 | 处理 |
|---|---|---|
| 步与步之间 | 事件已落盘，副作用已完成 | 重放得出游标，从下一步继续 |
| 工具执行中 | 有 intent 无 done | 幂等工具重跑；非幂等工具抛 `NonIdempotentInDoubt` 转人工 |

## 3. 数据模型

| 表 | 作用 | 关键不变量 |
|---|---|---|
| `tasks` | 任务与状态 | 终态不可离开 |
| `runs` | 每次执行尝试 | 同一 task 同时最多一个 `running` |
| `events` | append-only 事件流 | `UNIQUE(task_id, seq)`，seq 严格递增 |
| `tool_calls` | 幂等记录 | `key = hash(task,seq,tool,args)` 唯一 |
| `task_state` | 可变状态快照 | 可随时由 events 重建 |

## 4. 幂等的两级保证

1. **步级**：事件日志保证「同一 `(task, seq)` 只被推进一次」，恢复时游标不回退
2. **调用级**：`tool_calls` 的 `intent → done` 两阶段，保证「同一次工具调用最多产生一次副作用」

对应的失败语义：

| 场景 | 行为 |
|---|---|
| intent + done 存在 | 直接返回缓存结果，不执行 |
| intent 存在、done 缺失、工具幂等 | 删除旧 intent，重跑 |
| intent 存在、done 缺失、工具非幂等 | 抛异常，等人工确认（P5 接审批） |

## 5. 为什么检查点是「每 N 步」而不是每步

| 粒度 | 恢复时间 | 事件表体积 | 复杂度 |
|---|---|---|---|
| 每步 | 最短 | 最大（与步数同阶） | 低 |
| 每 N 步（当前 N=3） | 多丢 0–2 步的重放 | 小 N 倍 | 低 |
| 仅在关键点 | 可能丢很多 | 最小 | 需要定义「关键点」，易错 |

当前单任务 ≤ 50 步、事件几百条，重放成本可忽略，所以选了**每 3 步 + 事件重放兜底**。
若任务规模上升（数千步），应改成「每 N 步 + 增量日志分段」，这也是后续优化点。

## 6. 上下文工程（P3）

每一步执行前都会重新构建一次上下文，并把用量写进事件流（`context` 事件），这样
「token 花在哪」是可回放的，不是猜的。

五个区与默认预算（总 3000）：

| 区 | 比例 | 内容 | 超预算时 |
|---|---|---|---|
| system | 10% | 角色、约束、目标 | 截断 |
| plan | 10% | 剩余步骤 | 截断（保留前面的步骤） |
| working | 50% | 最近 K 步原文 + 更早步骤的摘要 | L1→L2→L3 逐级压缩 |
| recall | 20% | 从更早步骤按相关性召回 | 只取 top-N |
| reserve | 10% | 留给模型输出 | — |

三级压缩的定义：

- **L1** `#3 calc args={...} [ok] result=...`：完整原文，只给最近 5 步
- **L2** `#3 calc(expression=2*3) [ok] → 6`：压成一行摘要
- **L3** `#3 calc ok`：只留编号与成败，兜底用

实测（`bench/context_bench.py`，60 步、预算 1500）：不预算时第 28 步就溢出，
第 60 步 3203 tokens；做预算后峰值恒定在 1131 tokens，峰值节省 64.7%。

## 7. 多智能体（P4）

三个角色 + 一块黑板：

```
Planner ──plan──► Executor ──result──► Blackboard ◄──review── Critic
   ▲                                        │                    │
   └──────────── reject / 重规划 ◄───────────┴────────────────────┘
```

| 角色 | 职责 | 当前实现（确定性，不接 LLM） |
|---|---|---|
| Planner | 拆任务、决定读哪些文档 | 「检索 → 读全部命中 → 起草」 |
| Executor | 执行动作、写黑板 | 走 `tools.call_tool`（幂等 + 校验 + 审计） |
| Critic | 验收：冲突检测 + 答案检查 | 同一指标出现两个数值 → 判定冲突、打回 |

**为什么故意不接 LLM**：接了就变成「模型效果对比」，无法归因到编排结构。
先把结构的影响测干净，P5 再换模型。

**对照实验结论（bench/multi_agent_bench.py）**：

| 任务类型 | 单 Agent | 多 Agent | 说明 |
|---|---|---|---|
| 证据冲突 | ❌ 用了旧值 | ✅ 改用实测值 | 多智能体的价值来源：有人检查 |
| 简单检索 | ✅ 直接答对 | ❌ 过度纠错 | Critic 见到两个数就判冲突，把对的改错 |
| 代价 | 2 步 / 586 tokens | 4 步 / 1445 tokens | +147% token |

结论写进 README，也写进测试（`test_multi_over_corrects_on_simple_lookup`）——
**能被测试复现的缺点，比吹出来的优点可信。**

## 8. 权限与沙箱（P5）

三层防线，顺序不能反：

```
工具调用
  └─① policy.check()      默认拒绝：路径 / shell 元字符 / 体积 / 高危标记
       ├─ deny           → 记 denied，返回错误（可回灌给模型）
       ├─ needs_approval → 记 pending 审批，task → suspended，游标不前进
       └─ allow          → ② 沙箱执行
                            └─③ 审计：tool_calls + events + approvals
```

**为什么游标不前进**：审批中的步骤没有真正完成，若游标前进，批准后会被直接跳过。
所以 `replay` 只在「有 tool.result 且不带 approval 标记」时推进游标——
这条不变量有专门的测试（`test_step_without_result_does_not_advance_cursor`）。

沙箱能力边界：

| 能防 | 防不住 |
|---|---|
| 无限循环（超时强杀） | 恶意代码主动发起网络请求 |
| 输出爆炸（上限截断） | 内存炸弹（Windows 无 `setrlimit`） |
| 宿主环境变量泄漏（白名单 env） | 内核级逃逸 |
| 工作区外文件读写（cwd + 路径策略） | — |

因此本模块定位是**演示级隔离**，并预留 `DockerBackend`（`--network=none`、
`--memory=256m`、`--cpus=1`、`--pids-limit=64`）。有 docker 时自动切换。

## 9. 下一步的挂载点

- **P3**：`runner.run_task` 里增加 `ContextBuilder`，按预算裁剪 working set
- **P4**：`planner.py` 落地 Planner/Executor/Critic，`runner` 支持多角色循环
- **P5**：`tools.call_tool` 在 intent 前插入 `policy.check()`，命中高危 → task 置 `suspended`
- **P6**：`events` 已经是完整 trace，直接喂给 viewer 与 benchmark harness