"""执行沙箱：把"跑代码"这件事关进笼子里。

能力边界（必须写清楚，面试官一定会问「你能防住什么」）：

能防：
- 无限循环 → 超时强杀
- 输出爆炸 → stdout 上限截断
- 读到宿主环境变量 → env 只传最小集合
- 读写工作区外文件 → cwd 固定 + 路径策略（policy.py）双重校验

防不住（本项目不假装能做到）：
- 恶意代码主动发起网络请求（需要容器网络策略）
- 内存炸弹（Windows 上没有 resource.setrlimit，只能靠超时与输出上限兜）
- 内核级逃逸

所以本模块的定位是**演示用的隔离层**，并预留 Docker 适配接口：
`SandboxBackend` 有两个实现，`SubprocessBackend`（默认，零依赖）与
`DockerBackend`（有 docker 时可选，网络禁用 + 内存/CPU 限制）。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass

DEFAULT_TIMEOUT = 2.0
DEFAULT_MAX_OUTPUT = 4096


@dataclass
class ExecResult:
    ok: bool
    stdout: str
    stderr: str
    returncode: int
    timed_out: bool = False
    truncated: bool = False
    backend: str = "subprocess"


def _scrub_env() -> dict:
    """只给最小环境：PATH + 系统必需项，其余（含 API Key）一律不传。"""
    keep = ("PATH", "SystemRoot", "TEMP", "TMP", "PATHEXT", "COMSPEC")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n…(输出截断，原长 {len(text)} 字节)", True


class SubprocessBackend:
    name = "subprocess"

    def run(self, code: str, *, workdir: str, timeout: float = DEFAULT_TIMEOUT,
            max_output: int = DEFAULT_MAX_OUTPUT) -> ExecResult:
        os.makedirs(workdir, exist_ok=True)
        try:
            proc = subprocess.run(
                # 用 -S（不加载 site）而不是 -I：-I 会连带忽略 PYTHONIOENCODING，
                # 导致非 ASCII 路径在子进程里被按本地代码页编码。
                # 环境已经由 _scrub_env 白名单化，PYTHONPATH 不会进来。
                [sys.executable, "-S", "-c", code],
                cwd=workdir, env=_scrub_env(), capture_output=True, text=True,
                timeout=timeout, encoding="utf-8", errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            out, _ = _truncate(out, max_output)
            return ExecResult(False, out, err, -1, timed_out=True,
                              backend=self.name)
        out, t1 = _truncate(proc.stdout or "", max_output)
        err, t2 = _truncate(proc.stderr or "", max_output)
        return ExecResult(proc.returncode == 0, out, err, proc.returncode,
                          truncated=t1 or t2, backend=self.name)


class DockerBackend:
    """有 docker 时的更强隔离。默认不启用：CI 与多数学生机器上没有 docker。"""

    name = "docker"

    def __init__(self, image: str = "python:3.12-slim"):
        self.image = image

    def available(self) -> bool:
        try:
            subprocess.run(["docker", "version"], capture_output=True, timeout=5)
            return True
        except Exception:                        # noqa: BLE001
            return False

    def run(self, code: str, *, workdir: str, timeout: float = DEFAULT_TIMEOUT,
            max_output: int = DEFAULT_MAX_OUTPUT) -> ExecResult:
        if not self.available():
            return SubprocessBackend().run(code, workdir=workdir, timeout=timeout,
                                           max_output=max_output)
        try:
            proc = subprocess.run(
                ["docker", "run", "--rm", "--network=none", "--memory=256m",
                 "--cpus=1", "--pids-limit=64", "-v", f"{os.path.abspath(workdir)}:/work",
                 "-w", "/work", self.image, "python", "-c", code],
                capture_output=True, text=True, timeout=timeout + 5,
                encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return ExecResult(False, "", "", -1, timed_out=True, backend=self.name)
        out, t1 = _truncate(proc.stdout or "", max_output)
        err, t2 = _truncate(proc.stderr or "", max_output)
        return ExecResult(proc.returncode == 0, out, err, proc.returncode,
                          truncated=t1 or t2, backend=self.name)


class Sandbox:
    def __init__(self, workdir: str | None = None, backend=None,
                 timeout: float = DEFAULT_TIMEOUT, max_output: int = DEFAULT_MAX_OUTPUT):
        self.workdir = workdir or os.path.join(tempfile.gettempdir(), "ar-sandbox")
        self.backend = backend or SubprocessBackend()
        self.timeout = timeout
        self.max_output = max_output

    def run_python(self, code: str, *, timeout: float | None = None) -> ExecResult:
        return self.backend.run(code, workdir=self.workdir,
                                timeout=timeout or self.timeout,
                                max_output=self.max_output)