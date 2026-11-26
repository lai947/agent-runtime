"""Trace viewer：把事件流渲染成一页可读的时间线。

产物是**单个自包含 HTML**（无外部 JS/CSS），双击就能看，也可以直接贴进 PR 或
仓库的 docs/ 里当截图来源。

展示四块：
1. 概览：状态、步数、事件数、token 曲线（内联 SVG）
2. 时间线：每条 step / tool.result / checkpoint / approval
3. 上下文用量：每一步的 tokens（能直观看到预算把曲线压平）
4. 审批记录
"""

from __future__ import annotations

import html
import json
import os

from . import context as cx
from . import db as d
from . import events as ev
from . import models as m


def _sparkline(values: list[int], width: int = 480, height: int = 80) -> str:
    if not values:
        return "<p>（无上下文事件）</p>"
    vmax = max(values) or 1
    step = width / max(1, len(values) - 1)
    pts = " ".join(
        f"{i * step:.1f},{height - (v / vmax) * (height - 8) - 4:.1f}"
        for i, v in enumerate(values))
    return (f'<svg width="{width}" height="{height}" role="img" '
            f'aria-label="每步上下文 token 用量">'
            f'<polyline fill="none" stroke="#2f6feb" stroke-width="2" points="{pts}"/>'
            f'<line x1="0" y1="{height - 4}" x2="{width}" y2="{height - 4}" '
            f'stroke="#d0d7de"/></svg>')


def render(conn, task_id: str, out_path: str) -> str:
    task = m.get_task(conn, task_id)
    if task is None:
        raise ValueError(f"任务不存在: {task_id}")
    evs = ev.read(conn, task_id)
    ctx_tokens = [e.payload.get("tokens", 0) for e in evs if e.type == cx.EV_CONTEXT]
    approvals = conn.execute(
        "SELECT * FROM approvals WHERE task_id=? ORDER BY created_at", (task_id,)).fetchall()

    rows = []
    for e in evs:
        payload = json.dumps(e.payload, ensure_ascii=False)
        if len(payload) > 400:
            payload = payload[:400] + "…"
        rows.append(
            f"<tr><td>{e.seq}</td><td>{html.escape(e.type)}</td>"
            f"<td>{html.escape(e.run_id[:14])}</td>"
            f"<td><code>{html.escape(payload)}</code></td></tr>")

    appr_rows = "".join(
        f"<tr><td>{html.escape(a['tool'])}</td><td>{html.escape(a['status'])}</td>"
        f"<td>{html.escape(a['reason'] or '')}</td>"
        f"<td>{html.escape(a['decided_by'] or '')}</td></tr>" for a in approvals) \
        or "<tr><td colspan='4'>无</td></tr>"

    doc = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>trace {html.escape(task_id)}</title>
<style>
 body{{font-family:-apple-system,"Segoe UI",Roboto,"Microsoft YaHei",sans-serif;
   margin:32px;color:#1f2328;line-height:1.55;max-width:1100px}}
 h1{{font-size:20px}} h2{{font-size:16px;margin-top:28px;border-left:4px solid #2f6feb;padding-left:8px}}
 table{{border-collapse:collapse;width:100%;font-size:13px}}
 th,td{{border:1px solid #d0d7de;padding:6px 8px;text-align:left;vertical-align:top}}
 th{{background:#f6f8fa}} code{{font-size:12px;word-break:break-all}}
 .kv{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:8px 24px}}
 .kv div{{font-size:13px}} .badge{{padding:2px 8px;border-radius:10px;font-size:12px}}
 .ok{{background:#dafbe1}} .bad{{background:#ffebe9}} .warn{{background:#fff8c5}}
</style></head><body>
<h1>Trace · {html.escape(task_id)}</h1>
<div class="kv">
  <div>目标：{html.escape(task.goal)}</div>
  <div>状态：<span class="badge {'ok' if task.status == 'succeeded' else 'bad'}">{html.escape(task.status)}</span></div>
  <div>步数：{task.steps_used}</div>
  <div>事件数：{len(evs)}</div>
  <div>上下文事件：{len(ctx_tokens)}</div>
</div>

<h2>上下文 token 曲线</h2>
{_sparkline(ctx_tokens)}
<p>峰值 {max(ctx_tokens) if ctx_tokens else 0} tokens</p>

<h2>时间线（共 {len(evs)} 条）</h2>
<table><thead><tr><th>seq</th><th>type</th><th>run</th><th>payload</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>

<h2>审批</h2>
<table><thead><tr><th>工具</th><th>状态</th><th>原因</th><th>审批人</th></tr></thead>
<tbody>{appr_rows}</tbody></table>
</body></html>"""

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(doc)
    return out_path


def render_demo(db_path: str, task_id: str, out_path: str) -> str:
    conn = d.connect(db_path)
    try:
        return render(conn, task_id, out_path)
    finally:
        conn.close()


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("用法: python -m ar.trace <db> <task_id> [out.html]")
        raise SystemExit(2)
    out = sys.argv[3] if len(sys.argv) > 3 else f"trace-{sys.argv[2]}.html"
    print(render_demo(sys.argv[1], sys.argv[2], out))