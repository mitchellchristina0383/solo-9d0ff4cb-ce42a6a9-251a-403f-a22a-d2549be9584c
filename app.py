"""数据库主从复制 · 断电接管演练台（Flask 入口）。

页面：GET /
JSON API：
  GET  /api/state
  POST /api/reset
  POST /api/writes                       {"value": "x", "replica": "db-2"}
  POST /api/writes/pending/receipt       模拟当前待确认试写的从库落盘回执
  POST /api/writes/<seq>/receipt         对指定试写模拟回执（已作废的成为“迟到回执”）
  POST /api/writes/pending/confirm
  POST /api/writes/pending/abort
  POST /api/servers/<sid>/power-off
  POST /api/servers/<sid>/power-on
  POST /api/servers/<sid>/ready
  POST /api/failover                     {"candidate": "db-2"}

HTML 表单走 /ui/...，flash 后 PRG 重定向。演练状态是单进程内存态，
因此 gunicorn 固定 1 个 worker（多线程足以处理并发）。
"""

from __future__ import annotations

import threading

from flask import (
    Flask,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from replication_model import Drill, DrillError

app = Flask(__name__)
app.secret_key = "replication-drill-local-secret"  # 内网演练工具，无登录态
app.json.ensure_ascii = False  # curl 直接看到中文

_LOCK = threading.RLock()
_STATE: Drill = Drill()


def _reset() -> Drill:
    global _STATE
    _STATE = Drill()
    return _STATE


def _json_error(exc: DrillError):
    return (
        jsonify(
            {
                "ok": False,
                "code": exc.code,
                "error": exc.message,
                "message": exc.message,
                "state": _STATE.view(),
            }
        ),
        exc.status,
    )


# ---------------------------------------------------------------------------
# 页面与健康检查
# ---------------------------------------------------------------------------


@app.get("/")
def index():
    with _LOCK:
        view = _STATE.view()
    return render_template("index.html", v=view)


@app.get("/healthz")
def healthz():
    return "ok", 200


# ---------------------------------------------------------------------------
# JSON API
# ---------------------------------------------------------------------------


@app.get("/api/state")
def api_state():
    with _LOCK:
        return jsonify(_STATE.view())


@app.post("/api/reset")
def api_reset():
    with _LOCK:
        drill = _reset()
        return jsonify({"ok": True, "state": drill.view()})


@app.post("/api/writes")
def api_submit_write():
    data = request.get_json(silent=True) or {}
    replica = data.get("replica") or request.form.get("replica")
    value = data.get("value", request.form.get("value", ""))
    with _LOCK:
        try:
            attempt = _STATE.submit_write(value, replica)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {
                "ok": True,
                "attempt": _STATE.attempt_view(attempt),
                "state": _STATE.view(),
            }
        )


@app.post("/api/writes/pending/receipt")
def api_pending_receipt():
    with _LOCK:
        try:
            attempt = _STATE.simulate_receipt()
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {
                "ok": True,
                "attempt": _STATE.attempt_view(attempt),
                "state": _STATE.view(),
            }
        )


@app.post("/api/writes/<int:seq>/receipt")
def api_receipt_seq(seq: int):
    with _LOCK:
        try:
            attempt = _STATE.simulate_receipt(seq)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {
                "ok": True,
                "attempt": _STATE.attempt_view(attempt),
                "state": _STATE.view(),
            }
        )


@app.post("/api/writes/pending/confirm")
def api_confirm_write():
    with _LOCK:
        try:
            attempt = _STATE.confirm_write()
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {
                "ok": True,
                "attempt": _STATE.attempt_view(attempt),
                "state": _STATE.view(),
            }
        )


@app.post("/api/writes/pending/abort")
def api_abort_write():
    with _LOCK:
        try:
            attempt = _STATE.abort_write()
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {
                "ok": True,
                "attempt": _STATE.attempt_view(attempt),
                "state": _STATE.view(),
            }
        )


@app.post("/api/servers/<server_id>/power-off")
def api_power_off(server_id: str):
    with _LOCK:
        try:
            result = _STATE.power_off(server_id)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {"ok": True, "message": result["message"], "state": _STATE.view()}
        )


@app.post("/api/servers/<server_id>/power-on")
def api_power_on(server_id: str):
    with _LOCK:
        try:
            result = _STATE.power_on(server_id)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {"ok": True, "message": result["message"], "state": _STATE.view()}
        )


@app.post("/api/servers/<server_id>/ready")
def api_mark_ready(server_id: str):
    with _LOCK:
        try:
            result = _STATE.mark_ready(server_id)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify(
            {"ok": True, "message": result["message"], "state": _STATE.view()}
        )


@app.post("/api/failover")
def api_failover():
    data = request.get_json(silent=True) or {}
    candidate = data.get("candidate") or request.form.get("candidate")
    with _LOCK:
        try:
            record = _STATE.failover(candidate)
        except DrillError as exc:
            return _json_error(exc)
        return jsonify({"ok": True, "failover": record, "state": _STATE.view()})


# ---------------------------------------------------------------------------
# HTML 表单路由（无 JS 也能完整演练）
# ---------------------------------------------------------------------------


def _back():
    return redirect(url_for("index") + "#drill-top")


def _act(fn, ok_msg=None):
    """执行一次动作，成功/拒绝都 flash，再 PRG 回页面。"""

    try:
        result = fn()
    except DrillError as exc:
        flash(exc.message, "err")
        return _back()
    message = ok_msg or (result.get("message") if isinstance(result, dict) else None)
    if message:
        flash(message, "ok")
    return _back()


@app.post("/ui/reset")
def ui_reset():
    with _LOCK:
        _reset()
    flash("演练已复位：db-1 为主库，三副本就绪，无待确认试写。", "ok")
    return _back()


@app.post("/ui/writes")
def ui_submit_write():
    value = request.form.get("value", "")
    replica = request.form.get("replica")
    with _LOCK:
        try:
            attempt = _STATE.submit_write(value, replica)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
        flash(
            f"试写 #{attempt.seq}「{attempt.value}」已由主库 {attempt.primary} 落盘，"
            f"等待从库 {attempt.replica} 的落盘回执。",
            "ok",
        )
    return _back()


@app.post("/ui/writes/pending/receipt")
def ui_pending_receipt():
    with _LOCK:
        try:
            attempt = _STATE.simulate_receipt()
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
        flash(
            f"已模拟从库 {attempt.replica} 的落盘回执：试写 #{attempt.seq} 写入其磁盘，"
            f"回执启动编号 #{attempt.receipt_boot}。请核对后确认写入。",
            "ok",
        )
    return _back()


@app.post("/ui/writes/<int:seq>/receipt")
def ui_receipt_seq(seq: int):
    with _LOCK:
        try:
            attempt = _STATE.simulate_receipt(seq)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
        flash(
            f"已模拟试写 #{attempt.seq} 的从库 {attempt.replica} 落盘回执，"
            f"回执启动编号 #{attempt.receipt_boot}。",
            "ok",
        )
    return _back()


@app.post("/ui/writes/pending/confirm")
def ui_confirm_write():
    with _LOCK:
        try:
            attempt = _STATE.confirm_write()
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
        flash(
            f"试写 #{attempt.seq} 已确认：主库 {attempt.primary} 与从库 "
            f"{attempt.replica} 均已落盘。",
            "ok",
        )
    return _back()


@app.post("/ui/writes/pending/abort")
def ui_abort_write():
    with _LOCK:
        try:
            attempt = _STATE.abort_write()
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
        flash(f"试写 #{attempt.seq} 已手动作废；主库上已落盘的记录保留。", "warn")
    return _back()


@app.post("/ui/servers/<server_id>/power-off")
def ui_power_off(server_id: str):
    with _LOCK:
        try:
            result = _STATE.power_off(server_id)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
    flash(result["message"], "warn" if result["voided"] or result["stopped"] else "ok")
    return _back()


@app.post("/ui/servers/<server_id>/power-on")
def ui_power_on(server_id: str):
    with _LOCK:
        try:
            result = _STATE.power_on(server_id)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
    flash(result["message"], "ok")
    return _back()


@app.post("/ui/servers/<server_id>/ready")
def ui_mark_ready(server_id: str):
    with _LOCK:
        try:
            result = _STATE.mark_ready(server_id)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
    flash(result["message"], "ok")
    return _back()


@app.post("/ui/failover")
def ui_failover():
    candidate = request.form.get("candidate")
    with _LOCK:
        try:
            record = _STATE.failover(candidate)
        except DrillError as exc:
            flash(exc.message, "err")
            return _back()
    flash(record["message"], "ok")
    return _back()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, threaded=True)
