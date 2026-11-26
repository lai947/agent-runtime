# Durable Agent Runtime

> 可恢复 · 可观测 · 可评测的长任务智能体运行时。
> 解决的是「Agent 跑到一半进程挂了怎么办」——这是 Demo 与生产之间最硬的一道墙。

**当前进度：P0 + P1 + P2 + P3 已实现并通过测试（27/27），P4–P6 按路线图推进。**

---

## 它解决什么问题

一个多步 Agent 任务，可能跑几十步、几分钟到几小时。中间会遇到：

- worker 被 `kill -9`、容器被驱逐、机器重启
- 工具执行到一半网络断了，不知道副作用到底发生没有
- 上下文越跑越长，最后爆掉
- 出事之后，没有任何记录能说明「它到底做了什么」

本项目把这几件事分别做成了四个可验证的机制：

| 问题 | 机制 | 本项目怎么证明 |
|---|---|---|
| 进程挂了 | 租约 + 心跳 + 超时回收 | 随机 kill 后任务被接管，10/10 完成 |
| 不知道做到哪 | 事件溯源（append-only）+ 快照 | 恢复后游标来自事件重放，不从头重跑 |
| 副作用重复 | 幂等键 + intent/done 两阶段写 | 5 步任务中断重启后，副作用恰好 5 次 |
| 出事查不清 | 每条 step / tool.result 都落事件 | `python -m ar.cli crash` 直接打印事件流 |

## 快速开始

```bash
# 无需安装任何依赖（纯标准库）
python -m unittest discover -s tests -t . -v     # 17 个测试
python -m ar.cli demo                             # 正常跑 1 个任务
python -m ar.cli crash                            # 崩溃 → 回收 → 恢复的完整演示
python -m ar.cli report                           # 任务与 run 统计
```

`crash` 的实际输出（节选）：

```
1) worker-A 领取任务 task_3710… / run run_d770…
2) 执行 2 步后模拟 kill -9（不结束 run、不续租）
   task.status = running
3) 租约到期 → 回收：['task_3710…']
   task.status = pending
4) worker-B 接管并完成：ok=True steps=3 cursor=5
   task.status = succeeded
5) 副作用检查：crash.log 共 5 行（期望 5 行，每步恰好一次）
```

### P3：上下文预算的实测效果

```
$ python bench/context_bench.py
预算 (tokens/次)      : 1500
步数                  : 60
不做预算 · 第 60 步    : 3203 tokens      ← 线性增长
做预算   · 峰值        : 1131 tokens      ← 恒定，不随步数增长
首次溢出预算的步数     : 28               ← 不做预算时第 28 步就炸
峰值节省              : 64.7%
```

机制：上下文分五个区（system / plan / working / recall / reserve），按比例分配预算；
历史步骤按 L1 原文 → L2 摘要 → L3 结构化一行逐级压缩，另外从更早的步骤里
做一次相关性召回，避免压缩把线索丢干净。详见 [ar/context.py](ar/context.py)。

## 架构

```
API/CLI ──► Scheduler (claim/heartbeat/reclaim) ──► Worker ──► Runner
                │                                              │
                │                                   ┌──────────┴─────────┐
                │                                   ▼                    ▼
                │                              Tool Layer          Event Log
                │                          (幂等 / 校验)     (append-only + 快照)
                ▼
            SQLite(WAL): tasks / runs / events / tool_calls / task_state
```

详见 [docs/architecture.md](docs/architecture.md)。

## 三个关键设计决策

1. **自研调度，不用 Redis/Celery**（[ADR-0002](docs/adr/0002-self-hosted-scheduler.md)）
   核心考点是「谁持有任务、持有者死了怎么办」。交给框架，面试就问不出细节了。

2. **事件溯源，而不是只存最终状态**（[ADR-0001](docs/adr/0001-event-sourcing.md)）
   恢复、回放、审计三件事共用同一份数据，代价是事件表会变大。

3. **SQLite + 显式事务，不用 ORM**（[ADR-0003](docs/adr/0003-sqlite.md)）
   领取任务的原子性靠 `BEGIN IMMEDIATE` + `UPDATE … WHERE status='pending'`，
   ORM 会把这层藏起来，而这层正是要讲的东西。

## 目录

```
ar/
  db.py          # schema、连接、事务原语
  models.py      # Task / Run 状态机（终态不可离开）
  events.py      # 事件日志、重放、快照
  tools.py       # 工具注册表、参数校验、幂等执行
  planner.py     # ScriptedPlanner（测试用）/ LLMPlanner（P4）
  runner.py      # 执行循环：游标、步骤、checkpoint
  scheduler.py   # claim / heartbeat / reclaim / Worker
  cli.py         # demo / crash / report
tests/           # 17 个用例：状态机、租约、幂等、崩溃恢复
docs/            # 架构与 ADR
```

## 待办（按路线图）

- [x] **P1/P2 调度与恢复**：租约、心跳、回收、事件溯源、幂等、崩溃续跑
- [x] **P3 上下文工程**：分层上下文（system/plan/working/recall/reserve）+ token 预算 + 三级压缩 + 相关性召回
- [ ] **P4 多智能体**：Planner / Executor / Critic + 对照实验（multi vs single）
- [ ] **P5 沙箱与权限**：Docker 执行、工具白名单、危险操作审批、20 条红队用例
- [ ] **P6 评测与回放**：40–60 条基准、`make bench` 一键复现、trace viewer

## 已知限制

- 单机 SQLite：并发上限受写锁限制（本项目的目标不是分布式）
- 幂等边界在「工具」层：非幂等工具（如追加写）在**步内崩溃**时需人工确认，不会自动重跑
- 检查点粒度是每 3 步（可配）：更细的粒度换来更短恢复时间，但事件表更大
- 尚未接入真实 LLM：P1/P2 的正确性不该被模型的不确定性污染，P4 再接入