# ADR-0002：自研调度（租约 + 心跳 + 回收），不引入 Redis / Celery

- 状态：已采纳
- 日期：2026-11-26

## 背景

任务需要「被某个 worker 独占执行」，且 worker 可能随时消失。

## 决策

用 **SQLite 单表 + BEGIN IMMEDIATE** 实现：

- `claim`：事务内 `SELECT … WHERE status='pending'` 后 `UPDATE … WHERE status='pending'`，靠 `rowcount==1` 保证只被一个人领到
- `heartbeat`：每 `lease/3` 秒续租
- `reclaim`：`lease_expires_at < now` 的 run 置 `orphaned`，task 回 `pending`

## 理由

- 本项目要讲清的能力就是这一层；用框架等于把要证明的东西外包了
- 零依赖：任何机器 `python -m ar.cli` 就能跑，不需要起 Redis
- SQL 语义可被审计：出问题能直接看行锁与事务

## 代价与边界

- 写锁是全局的：并发写高时是瓶颈（单机演示完全够用）
- 脑裂场景需要额外处理：租约到期但原 worker 其实还活着。当前做法是
  「租约到期即视为死亡」——这对演示足够，但生产里需要引入 fencing token
  （把 run_id 作为写操作的 token，旧 worker 的写入会被拒绝）。已列入 TODO。
- 不支持多机：扩展需换成 Postgres `SELECT … FOR UPDATE SKIP LOCKED`

## 何时应该推翻这个决策

当单机吞吐不够、或需要多机部署时。届时把 `scheduler.py` 的三个函数换成 PG 实现即可，
上层 `runner` 无需改动——这是当初把它们拆成独立原语的原因。