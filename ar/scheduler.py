"""调度器：租约（lease）+ 心跳（heartbeat）+ 超时回收（reclaim）。

为什么不用 Redis / Celery（ADR-0002）：
本项目的核心考点就是「任务被谁持有、持有者死了怎么办」，把这一步交给现成框架，
面试时你答不出「租约多长、心跳多频、脑裂怎么处理」。所以这三件套自己写，SQL 只有几十行。

不变量：
1. 同一时刻，一个 task 最多只有一个 run 处于 running（由 claim 的原子 UPDATE 保证）
2. run 的租约到期未续 → 视为持有者已死 → run 置 orphaned，task 回 pending
3. 回收本身是幂等的：重复 reclaim 不会产生第二条 orphaned 事件
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass

from . import db as d
from . import events as ev
from . import models as m
from .planner import Planner
from .runner import RunOutcome, run_task

DEFAULT_LEASE_SECONDS = 30.0
DEFAULT_HEARTBEAT_RATIO = 3.0          # 每 lease/3 秒心跳一次


@dataclass
class Claim:
    task_id: str
    run_id: str
    run_no: int


# ------------------------------------------------------------------ 原语

def claim(conn, worker_id: str, lease_seconds: float = DEFAULT_LEASE_SECONDS,
          planner: Planner | None = None) -> Claim | None:
    """原子领取一个 pending 任务。拿不到返回 None。"""
    ts = d.now()
    with d.immediate_tx(conn):
        row = conn.execute(
            "SELECT id FROM tasks WHERE status=? AND (deadline_at IS NULL OR deadline_at>?)"
            " ORDER BY created_at LIMIT 1", (d.TASK_PENDING, ts)).fetchone()
        if row is None:
            return None
        task_id = row["id"]
        updated = conn.execute(
            "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
            (d.TASK_RUNNING, ts, task_id, d.TASK_PENDING))
        if updated.rowcount != 1:            # 被别的 worker 抢走了
            return None
        run_no = int(conn.execute(
            "SELECT COUNT(*) c FROM runs WHERE task_id=?", (task_id,)).fetchone()["c"]) + 1
        run_id = m.new_id("run")
        conn.execute(
            "INSERT INTO runs(id, task_id, worker_id, status, lease_expires_at,"
            " heartbeat_at, started_at) VALUES(?,?,?,?,?,?,?)",
            (run_id, task_id, worker_id, d.RUN_RUNNING, ts + lease_seconds, ts, ts))
    ev.append(conn, task_id, run_id, ev.EV_TASK_STARTED,
              {"worker": worker_id, "run_no": run_no, "lease": lease_seconds})
    return Claim(task_id=task_id, run_id=run_id, run_no=run_no)


def heartbeat(conn, run_id: str, lease_seconds: float = DEFAULT_LEASE_SECONDS) -> bool:
    """续租。返回 False 表示 run 已不是 running（被回收了）。"""
    ts = d.now()
    cur = conn.execute(
        "UPDATE runs SET lease_expires_at=?, heartbeat_at=? WHERE id=? AND status=?",
        (ts + lease_seconds, ts, run_id, d.RUN_RUNNING))
    return cur.rowcount == 1


def finish_run(conn, run_id: str, status: str = d.RUN_DONE) -> bool:
    cur = conn.execute(
        "UPDATE runs SET status=?, ended_at=? WHERE id=? AND status=?",
        (status, d.now(), run_id, d.RUN_RUNNING))
    return cur.rowcount == 1


def reclaim_expired(conn) -> list[str]:
    """回收所有租约过期的 run，把对应 task 打回 pending。返回被回收的 task_id 列表。"""
    ts = d.now()
    dead = conn.execute(
        "SELECT id, task_id FROM runs WHERE status=? AND lease_expires_at<?",
        (d.RUN_RUNNING, ts)).fetchall()
    reclaimed: list[str] = []
    for row in dead:
        with d.immediate_tx(conn):
            cur = conn.execute(
                "UPDATE runs SET status=?, ended_at=? WHERE id=? AND status=?",
                (d.RUN_ORPHANED, ts, row["id"], d.RUN_RUNNING))
            if cur.rowcount != 1:            # 已被别处回收，幂等
                continue
            conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=? AND status=?",
                (d.TASK_PENDING, ts, row["task_id"], d.TASK_RUNNING))
        ev.append(conn, row["task_id"], row["id"], ev.EV_RECLAIMED,
                  {"worker_lost": True})
        reclaimed.append(row["task_id"])
    return reclaimed


def claim_by_run(conn, run_id: str) -> Claim | None:
    row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        return None
    run_no = int(conn.execute(
        "SELECT COUNT(*) c FROM runs WHERE task_id=?", (row["task_id"],)).fetchone()["c"])
    return Claim(task_id=row["task_id"], run_id=run_id, run_no=run_no)


# ------------------------------------------------------------------ Worker

class Worker:
    """一个可独立部署的执行单元。

    run_once()：领取 → 执行（期间心跳线程续租）→ 结束 run。
    """

    def __init__(self, conn, worker_id: str, *, lease_seconds: float = DEFAULT_LEASE_SECONDS,
                 planner: Planner | None = None, policy=None,
                 context_budget: int | None = None):
        self.conn = conn
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.planner = planner
        self.policy = policy
        self.context_budget = context_budget

    def _start_heartbeat(self, run_id: str) -> tuple[threading.Event, threading.Thread]:
        stop = threading.Event()
        interval = max(0.02, self.lease_seconds / DEFAULT_HEARTBEAT_RATIO)

        def beat() -> None:
            while not stop.wait(interval):
                try:
                    heartbeat(self.conn, run_id, self.lease_seconds)
                except Exception:            # noqa: BLE001 —— 心跳失败不该杀死 worker
                    pass

        t = threading.Thread(target=beat, name=f"hb-{run_id[:8]}", daemon=True)
        t.start()
        return stop, t

    def run_once(self) -> RunOutcome | None:
        claim_obj = claim(self.conn, self.worker_id, self.lease_seconds, self.planner)
        if claim_obj is None:
            return None
        stop, thread = self._start_heartbeat(claim_obj.run_id)
        try:
            outcome = run_task(self.conn, claim_obj.task_id, claim_obj.run_id,
                               self.planner, policy=self.policy,
                               context_budget=self.context_budget)
        finally:
            stop.set()
            thread.join(timeout=1.0)
        finish_run(self.conn, claim_obj.run_id,
                   d.RUN_DONE if outcome.finished else d.RUN_ORPHANED)
        return outcome

    def run_until_empty(self, max_tasks: int = 100) -> list[RunOutcome]:
        done: list[RunOutcome] = []
        for _ in range(max_tasks):
            outcome = self.run_once()
            if outcome is None:
                break
            done.append(outcome)
        return done


def simulate_crash(conn, task_id: str, run_id: str, steps_before_crash: int,
                   planner: Planner | None = None) -> RunOutcome:
    """模拟「执行到第 N 步，进程被 kill -9」：不结束 run、不落终态、不续租。"""
    return run_task(conn, task_id, run_id, planner, stop_after=steps_before_crash)


def force_expire(conn, run_id: str) -> None:
    """把某个 run 的租约直接置为过期（测试用，免去 sleep 一个完整租约）。"""
    with d.immediate_tx(conn):
        conn.execute("UPDATE runs SET lease_expires_at=? WHERE id=?", (d.now() - 1, run_id))