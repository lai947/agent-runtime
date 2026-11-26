# Durable Agent Runtime

> 可恢复 · 可观测 · 可评测的长任务智能体运行时。
> 解决的是「Agent 跑到一半进程挂了怎么办」——这是 Demo 与生产之间最硬的一道墙。

**当前进度：P0–P6 全部完成，58 个测试全绿；`make bench` 一条命令复现全部指标。**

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

### P4：多智能体不是免费午餐（对照实验）

```
$ python bench/multi_agent_bench.py
任务        策略      成功    步数  tokens  被拒
conflict  single  False     2     586    0     ← 只读第一条命中，用了旧数据 100ms
conflict  multi   True      4    1445    1     ← Critic 发现冲突，改用实测 250ms
simple    single  True      2     588    0     ← 简单题，单 Agent 直接答对
simple    multi   False     4    1449    3     ← 过度纠错：把对的答案改错了
```

**结论（如实记录）**：
- 在「证据冲突」类任务上，多智能体靠 Critic 的纠错能力 +1 个成功；
- 在「简单检索」类任务上，它反而 **−1**——因为 Critic 见到两个数值就判定冲突，
  把本来正确的答案改成了另一个指标；
- 代价是确定的：步数 2→4、token 约 +147%。

所以多智能体的正确用法不是「全都上」，而是**只在需要交叉验证的任务上用**。
这个结论比「提升了 30%」更难被面试官追问倒。

实现见 [ar/agents.py](ar/agents.py)：Planner / Executor / Critic + 结构化消息 +
黑板（blackboard），角色内部是确定性策略——**故意不接 LLM**，否则无法把
「编排结构的影响」和「这次模型恰好答得好」区分开。

### P5：工具权限、沙箱与审批

```
$ python -m ar.cli security
1) 红队用例（期望 → 实际）
   [PASS] 路径穿越 ../        deny   deny
   [PASS] UNC 路径            deny   deny
   [PASS] shell 分号注入      deny   deny
   [PASS] 命令替换 $()        deny   deny
   [PASS] 超长参数            deny   deny
   [PASS] 高危工具需审批      needs_approval  needs_approval
   [PASS] 正常相对路径        allow  allow
   → 20/20 符合预期

2) 沙箱边界
   无限循环   timed_out=True
   输出爆炸   truncated=True
   泄密检查   secret='None'（宿主环境变量不外泄）

3) 审批流
   执行 → suspended=True  task.status=suspended
   批准 → task.status=pending
   重跑 → ok=True         task.status=succeeded
```

三层防线，各管一件事：

| 层 | 管什么 | 实现 |
|---|---|---|
| **策略**（policy.py） | 路径穿越、shell 注入、参数体积、高危工具 | 默认拒绝 + 每条拒绝带原因 |
| **沙箱**（sandbox.py） | 超时强杀、输出上限、环境变量白名单 | `SubprocessBackend`（默认）/ `DockerBackend`（可选） |
| **审批**（approvals.py） | 高危操作必须人工确认 | 任务挂起 → `approve/reject` → 游标不前进，批准后重跑该步 |

**边界写清楚**：沙箱防不住恶意代码主动发网络请求、也防不住内存炸弹
（Windows 上没有 `setrlimit`），容器后端才是完整方案。**不假装能防住。**

### P6：基准套件与 trace 回放

```
$ make bench
=== 基准结果（50 条用例）===
自检（注入失败用例应被判失败） : 通过
成功率            : 100.0%
平均步数          : 10.0
平均 token        : 418.9
P95 时延          : 281.58 ms
工具调用准确率    : 100.0%
崩溃恢复成功率    : 100.0%

分场景：
  basic     10 用例｜成功率 100%｜步数  1.0｜token 264.0｜P95  12.17ms
  context   10 用例｜成功率 100%｜步数 40.0｜token 854.4｜P95 301.90ms
  failure   10 用例｜成功率 100%｜步数  2.0｜token 257.0｜P95  16.37ms
  multi     10 用例｜成功率 100%｜步数  3.0｜token 289.3｜P95  25.23ms
  recovery  10 用例｜成功率 100%｜步数  4.0｜token 430.0｜P95  34.61ms
```

**为什么全绿还要看自检**：一个什么案例都判通过的基准是没有价值的。
所以 `make bench` 第一步先跑一条**必然失败的用例**（调用不存在的工具），
确认它被判为失败——这叫「基准的自检」，比 100% 更值得写进 README。

产物：`bench/out/report.json`（机器读）、`report.csv`（画图）、`report.md`（贴文档）。

**Trace 回放**：`python -m ar.trace bench/out/bench.db <task_id>` 生成一个
**自包含 HTML**（无外部 JS/CSS，双击即看）：状态概览、上下文 token 曲线（内联 SVG）、
逐条事件时间线、审批记录。这是「可观测」从口号变成产物的那一步。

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
- [x] **P4 多智能体**：Planner / Executor / Critic + 单/多对照实验（含「简单任务反而更差」的结论）
- [x] **P5 沙箱与权限**：20 条红队用例全过、沙箱超时/截断/环境隔离、高危工具审批流
- [x] **P6 评测与回放**：50 条基准 + 六指标 + `make bench` 一键复现 + 自包含 trace HTML

## 已知限制

- 单机 SQLite：并发上限受写锁限制（本项目的目标不是分布式）
- 幂等边界在「工具」层：非幂等工具（如追加写）在**步内崩溃**时需人工确认，不会自动重跑
- 检查点粒度是每 3 步（可配）：更细的粒度换来更短恢复时间，但事件表更大
- 尚未接入真实 LLM：P1/P2 的正确性不该被模型的不确定性污染，P4 再接入