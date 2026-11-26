"""数据库层：SQLite 连接、schema、迁移。

设计约束（见 docs/adr/0003-sqlite.md）：
- 只用标准库 sqlite3，零外部依赖，保证任何机器 `python -m ar.cli` 都能跑起来
- WAL 模式：允许「读」与「写」并发，配合 BEGIN IMMEDIATE 做原子领取
- 不用 ORM：本项目要讲清「租约/心跳/超时回收」的 SQL 语义，ORM 会把它藏起来
"""

from __future__ import annotations

import os
import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator

# ---------------------------------------------------------------- 常量

#: 任务状态机。除 AR_RUNNING/AR_PENDING 的回收边外，状态只前进不回退。
TASK_PENDING = "pending"
TASK_RUNNING = "running"
TASK_SUSPENDED = "suspended"   # 等待人工审批（P5）
TASK_SUCCEEDED = "succeeded"
TASK_FAILED = "failed"
TASK_CANCELLED = "cancelled"

#: 一次执行尝试（同一任务可多次 run：崩溃后重跑）。
RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_ORPHANED = "orphaned"

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS tasks (
    id            TEXT PRIMARY KEY,
    goal          TEXT NOT NULL,
    status        TEXT NOT NULL,
    max_steps     INTEGER NOT NULL DEFAULT 20,
    token_budget  INTEGER NOT NULL DEFAULT 100000,
    steps_used    INTEGER NOT NULL DEFAULT 0,
    tokens_used   INTEGER NOT NULL DEFAULT 0,
    deadline_at   REAL,
    result        TEXT,
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id               TEXT PRIMARY KEY,
    task_id          TEXT NOT NULL REFERENCES tasks(id),
    worker_id        TEXT NOT NULL,
    status           TEXT NOT NULL,
    lease_expires_at REAL NOT NULL,
    heartbeat_at     REAL NOT NULL,
    started_at       REAL NOT NULL,
    ended_at         REAL
);

CREATE INDEX IF NOT EXISTS idx_runs_lease ON runs(status, lease_expires_at);
CREATE INDEX IF NOT EXISTS idx_runs_task  ON runs(task_id, started_at);

-- 只追加的事件日志（event sourcing）。任务状态由它重放得出。
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id  TEXT NOT NULL,
    run_id   TEXT NOT NULL,
    seq      INTEGER NOT NULL,
    type     TEXT NOT NULL,
    payload  TEXT NOT NULL,
    tokens   INTEGER NOT NULL DEFAULT 0,
    ts       REAL NOT NULL,
    UNIQUE(task_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq);

-- 幂等表：同一次工具调用只允许产生一次副作用。
-- status: intent(已声明) -> done(已落结果)
CREATE TABLE IF NOT EXISTS tool_calls (
    key        TEXT PRIMARY KEY,
    task_id    TEXT NOT NULL,
    step_seq   INTEGER NOT NULL,
    tool       TEXT NOT NULL,
    status     TEXT NOT NULL,
    result     TEXT,
    ts         REAL NOT NULL
);

-- 任务级可变状态（计划、游标、上下文），可随时由事件日志重建。
CREATE TABLE IF NOT EXISTS task_state (
    task_id  TEXT PRIMARY KEY,
    plan     TEXT NOT NULL,
    cursor   INTEGER NOT NULL DEFAULT 0,
    ctx      TEXT NOT NULL DEFAULT '{}',
    updated_at REAL NOT NULL
);

-- 人工审批（P5）：高危工具在执行前挂起，等人确认后才放行。
CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    tool        TEXT NOT NULL,
    args        TEXT NOT NULL,
    status      TEXT NOT NULL,          -- pending | approved | rejected
    reason      TEXT,
    created_at  REAL NOT NULL,
    decided_at  REAL,
    decided_by  TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
"""


def default_db_path() -> str:
    return os.environ.get("AR_DB", os.path.join(os.getcwd(), "ar.db"))


def connect(path: str | None = None) -> sqlite3.Connection:
    """打开连接。`isolation_level=None` 让我们显式控制事务。"""
    p = path or default_db_path()
    conn = sqlite3.connect(p, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(path: str | None = None) -> str:
    p = path or default_db_path()
    conn = connect(p)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
    return p


@contextmanager
def immediate_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE：拿写锁，保证「查-改」原子（领取任务必须用它）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def now() -> float:
    return time.time()


def bootstrap(path: str | None = None) -> sqlite3.Connection:
    """建库并返回连接，测试与 CLI 共用。"""
    p = init_db(path)
    return connect(p)