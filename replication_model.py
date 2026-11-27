"""数据库主从复制 + 断电接管演练模型（不依赖 Flask）。

演练规则：
* 集群固定三副本 db-1 / db-2 / db-3，初始由 db-1 担任主库，三副本均就绪。
* 一笔试写只能提交给“当前主库 + 一个就绪从库”；主库先把记录落到自己的盘上，
  值班员再单独模拟所选从库的落盘回执。回执到达后仍要值班员点“确认写入”。
* 同一时刻最多一笔“待确认”试写。确认条件（全部满足才确认）：
    1. 主库仍在线、仍处于可写状态；
    2. 所选从库仍在线且仍就绪；
    3. 从库回执存在，且回执记录的启动编号 == 从库当前启动编号。
* 模拟掉电只改变供电/就绪状态，**不删除任何已落盘记录**。
* 主库掉电立即停写；当时尚未确认的试写在那一瞬间作废，之后补来的“迟到回执”
  只做记录，永远不能把该笔改成已确认。
* 停写后可由值班员选择一个“在线且就绪”的副本接管。候选副本的落盘记录必须
  包含**全部已确认试写**；缺少任何一笔（哪怕它持有最后一笔）都拒绝接管、
  列出缺失编号并继续停写。接管成功后新主库恢复接收试写。
* 已作废试写可能仍留在某些副本的磁盘上（它确实曾落盘），但它不计入
  “已确认写入”，不参与接管时的完整性判断。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set

SERVER_ORDER = ("db-1", "db-2", "db-3")
INITIAL_PRIMARY = "db-1"

STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
STATUS_VOID = "void"

STATUS_LABELS = {
    STATUS_PENDING: "待确认",
    STATUS_CONFIRMED: "已确认",
    STATUS_VOID: "已作废",
}

VOID_LABELS = {
    "primary_power_loss": "主库掉电，试写作废",
    "primary_unavailable": "主库不可用，试写作废",
    "replica_unavailable": "所选从库不再就绪，试写作废",
    "stale_receipt": "回执启动编号失效，试写作废",
    "operator_abort": "值班员手动作废",
}

LOG_LABELS = {
    "power_off": "掉电",
    "power_on": "复电",
    "ready": "就绪",
    "write_submit": "提交试写",
    "receipt": "落盘回执",
    "late_receipt": "迟到回执",
    "confirm": "确认写入",
    "void": "试写作废",
    "abort": "手动作废",
    "failover_ok": "接管成功",
    "failover_rejected": "拒绝接管",
    "reset": "复位",
}

CMD_SUBMIT = "submit"
CMD_RECEIPT = "receipt"
CMD_CONFIRM = "confirm"
CMD_VOID = "void"
CMD_LATE_RECEIPT = "late_receipt"

HISTORY_LIMIT = 60


def _now() -> str:
    return time.strftime("%H:%M:%S")


def _ids(values) -> str:
    return "、".join(f"#{v}" for v in sorted(values)) if values else "无"


class DrillError(Exception):
    """演练规则拒绝某次操作；带稳定的错误码，路由层据此返回 HTTP 状态。"""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Server:
    id: str
    powered: bool = True
    boot_no: int = 1
    ready: bool = True
    # 已落盘试写编号集合；掉电不清空。
    disk: Set[int] = field(default_factory=set)


@dataclass
class Attempt:
    """一笔试写的完整生命周期。seq 同时作为落盘记录编号。"""

    seq: int
    value: str
    primary: str
    primary_epoch: int
    replica: str
    replica_boot: int  # 提交时从库的启动编号（用于展示比对）
    created_at: str
    status: str = STATUS_PENDING
    receipt_boot: Optional[int] = None
    receipt_at: Optional[str] = None
    confirmed_at: Optional[str] = None
    void_at: Optional[str] = None
    void_reason: Optional[str] = None
    void_detail: Optional[str] = None
    late_receipt_boot: Optional[int] = None
    late_receipt_at: Optional[str] = None
    cmd: Optional[str] = None  # 本笔试写产生的最后一次状态命令


class Drill:
    """一次演练的全部可变状态；路由层用锁包住所有公开方法。"""

    def __init__(self):
        self.servers: Dict[str, Server] = {sid: Server(sid) for sid in SERVER_ORDER}
        self.server_order: List[str] = list(SERVER_ORDER)

        self.primary: str = INITIAL_PRIMARY
        self.epoch: int = 1
        self.writes_stopped: bool = False
        self.stop_reason: Optional[str] = None

        self.attempts: List[Attempt] = []
        self.pending: Optional[Attempt] = None
        self.failovers: List[dict] = []
        self.log: List[dict] = []
        self._seq = 0

        self._log(
            "reset",
            "演练开始：db-1 为主库，db-2 / db-3 为就绪从库，均可接收试写。",
        )

    # ------------------------------------------------------------------
    # 基础查询
    # ------------------------------------------------------------------

    def _server(self, server_id: str) -> Server:
        if server_id not in self.servers:
            raise DrillError("unknown_server", f"未知副本：{server_id}", status=404)
        return self.servers[server_id]

    def confirmed_ids(self) -> Set[int]:
        return {a.seq for a in self.attempts if a.status == STATUS_CONFIRMED}

    def ready_replicas(self) -> List[str]:
        return [
            sid
            for sid in self.server_order
            if sid != self.primary
            and self.servers[sid].powered
            and self.servers[sid].ready
        ]

    def writes_open(self) -> bool:
        return (not self.writes_stopped) and self.servers[self.primary].powered

    def _log(self, kind: str, message: str) -> None:
        self.log.insert(
            0,
            {
                "at": _now(),
                "kind": kind,
                "label": LOG_LABELS.get(kind, kind),
                "message": message,
            },
        )
        del self.log[HISTORY_LIMIT:]

    # ------------------------------------------------------------------
    # 试写：提交 -> 回执 -> 确认 / 作废
    # ------------------------------------------------------------------

    def submit_write(self, value: str, replica_id: str) -> Attempt:
        if self.writes_stopped:
            raise DrillError(
                "writes_stopped",
                "主库已掉电停写，必须先选择就绪副本接管，不能提交试写。",
            )
        primary = self.servers[self.primary]
        if not primary.powered:
            raise DrillError(
                "primary_unavailable",
                f"主库 {self.primary} 当前没有供电，不能提交试写。",
            )
        if self.pending is not None:
            raise DrillError(
                "pending_exists",
                f"已有待确认试写 #{self.pending.seq}，一次只允许一笔待确认写入。",
            )

        value = (value or "").strip()
        if not value:
            raise DrillError("invalid_value", "试写内容不能为空。", status=400)
        if len(value) > 200:
            raise DrillError("invalid_value", "试写内容最长 200 个字符。", status=400)

        if not replica_id:
            raise DrillError("invalid_replica", "请选择一个就绪从库。", status=400)
        replica = self._server(replica_id)
        if replica.id == self.primary:
            raise DrillError("invalid_replica", "所选副本就是主库，请选择一个就绪从库。")
        if not replica.powered:
            raise DrillError("replica_unavailable", f"从库 {replica.id} 当前掉电，不能选择。")
        if not replica.ready:
            raise DrillError("replica_unavailable", f"从库 {replica.id} 当前未就绪，不能选择。")

        self._seq += 1
        attempt = Attempt(
            seq=self._seq,
            value=value,
            primary=self.primary,
            primary_epoch=self.epoch,
            replica=replica.id,
            replica_boot=replica.boot_no,
            created_at=_now(),
        )
        # 主库先落盘：即使最终未确认，记录也已经写到主库磁盘上。
        primary.disk.add(attempt.seq)
        self.attempts.append(attempt)
        attempt.cmd = CMD_SUBMIT
        self.pending = attempt
        self._log(
            "write_submit",
            f"试写 #{attempt.seq}「{value}」已由主库 {primary.id} 落盘，"
            f"等待从库 {replica.id} 的落盘回执（从库启动编号 #{replica.boot_no}）。",
        )
        return attempt

    def simulate_receipt(self, seq: Optional[int] = None) -> Attempt:
        """模拟从库落盘回执。

        seq 为空时作用于当前待确认试写；显式指定已作废试写时，回执只做记录，
        不能把它改成已确认（用于演示“迟到回执”）。
        """

        if seq is not None:
            attempt = next((a for a in self.attempts if a.seq == seq), None)
            if attempt is None:
                raise DrillError("unknown_attempt", f"未知试写编号：#{seq}", status=404)
        else:
            attempt = self.pending
            if attempt is None:
                raise DrillError(
                    "no_pending", "当前没有待确认试写，无法模拟落盘回执。"
                )

        replica = self.servers[attempt.replica]

        if attempt.status != STATUS_PENDING:
            # 迟到回执：只记录、只落盘，绝不允许改状态。
            if attempt.receipt_boot is not None or attempt.late_receipt_at is not None:
                raise DrillError(
                    "receipt_exists",
                    f"试写 #{attempt.seq} 已有回执记录，不能重复模拟。",
                )
            if not replica.powered:
                raise DrillError(
                    "replica_unavailable",
                    f"从库 {replica.id} 当前掉电，无法产生落盘回执。",
                )
            attempt.late_receipt_boot = replica.boot_no
            attempt.late_receipt_at = _now()
            attempt.cmd = CMD_LATE_RECEIPT
            replica.disk.add(attempt.seq)
            reason = VOID_LABELS.get(attempt.void_reason or "", "已作废")
            msg = (
                f"收到试写 #{attempt.seq} 的迟到回执（{replica.id} 启动编号 "
                f"#{replica.boot_no}）。该试写已因“{reason}”作废，回执只能留痕，"
                "不能据此确认写入。"
            )
            self._log("late_receipt", msg)
            raise DrillError("late_receipt", msg)

        if attempt.receipt_boot is not None:
            raise DrillError(
                "receipt_exists",
                f"试写 #{attempt.seq} 已有回执（启动编号 #{attempt.receipt_boot}），"
                "不能重复模拟。",
            )
        if not replica.powered:
            raise DrillError(
                "replica_unavailable",
                f"从库 {replica.id} 当前掉电，无法产生落盘回执；试写仍待确认。",
            )

        attempt.receipt_boot = replica.boot_no
        attempt.receipt_at = _now()
        attempt.cmd = CMD_RECEIPT
        replica.disk.add(attempt.seq)
        self._log(
            "receipt",
            f"已模拟从库 {replica.id} 的落盘回执：试写 #{attempt.seq} 写入 "
            f"{replica.id} 磁盘，回执携带启动编号 #{replica.boot_no}。",
        )
        return attempt

    def confirm_write(self) -> Attempt:
        attempt = self.pending
        if attempt is None:
            raise DrillError(
                "no_pending", "当前没有待确认试写；已作废或已确认的试写不能再次确认。"
            )

        primary = self.servers[attempt.primary]
        if attempt.primary != self.primary or self.writes_stopped or not primary.powered:
            detail = (
                f"主库 {attempt.primary} 已停写/掉电，试写 #{attempt.seq} "
                "在停写瞬间已作废，不能确认。"
            )
            self._void(attempt, "primary_unavailable", detail)
            raise DrillError("primary_unavailable", detail)

        if attempt.receipt_boot is None:
            raise DrillError(
                "no_receipt",
                f"试写 #{attempt.seq} 尚无落盘回执，请先模拟从库 "
                f"{attempt.replica} 的落盘回执。",
            )

        replica = self.servers[attempt.replica]
        if not replica.powered or not replica.ready:
            state = "掉电" if not replica.powered else "未就绪"
            detail = (
                f"所选从库 {replica.id} 当前{state}，不满足“仍就绪”条件，"
                f"试写 #{attempt.seq} 作废。"
            )
            self._void(attempt, "replica_unavailable", detail)
            raise DrillError("replica_unavailable", detail)

        if attempt.receipt_boot != replica.boot_no:
            detail = (
                f"回执对应启动编号 #{attempt.receipt_boot}，而 {replica.id} 当前启动"
                f"编号为 #{replica.boot_no}，回执已失效，试写 #{attempt.seq} 作废。"
            )
            self._void(attempt, "stale_receipt", detail)
            raise DrillError("stale_receipt", detail)

        attempt.status = STATUS_CONFIRMED
        attempt.confirmed_at = _now()
        attempt.cmd = CMD_CONFIRM
        self.pending = None
        self._log(
            "confirm",
            f"试写 #{attempt.seq} 已确认：主库 {attempt.primary} 与从库 "
            f"{attempt.replica} 均已落盘，从库启动编号 #{replica.boot_no} 校验通过。",
        )
        return attempt

    def abort_write(self) -> Attempt:
        attempt = self.pending
        if attempt is None:
            raise DrillError("no_pending", "当前没有待确认试写可作废。")
        return self._void(
            attempt,
            "operator_abort",
            f"值班员手动作废试写 #{attempt.seq}；主库上已落盘的记录保留，但不计入已确认写入。",
        )

    def _void(self, attempt: Attempt, reason: str, detail: str) -> Attempt:
        attempt.status = STATUS_VOID
        attempt.cmd = CMD_VOID
        attempt.void_reason = reason
        attempt.void_detail = detail
        attempt.void_at = _now()
        if self.pending is attempt:
            self.pending = None
        self._log("void", detail)
        return attempt

    # ------------------------------------------------------------------
    # 供电与就绪
    # ------------------------------------------------------------------

    def power_off(self, server_id: str) -> dict:
        server = self._server(server_id)
        if not server.powered:
            raise DrillError("already_off", f"{server.id} 已经处于掉电状态。")

        server.powered = False
        server.ready = False
        msg = f"已模拟 {server.id} 掉电；该副本已落盘的记录全部保留。"
        stopped_now = False
        voided: Optional[Attempt] = None

        if server.id == self.primary:
            if not self.writes_stopped:
                self.writes_stopped = True
                self.stop_reason = (
                    f"主库 {server.id} 掉电，已停止接收试写；"
                    "请选择一个在线且就绪的副本接管。"
                )
                stopped_now = True
                msg += " 主库立即停写。"
            if self.pending is not None:
                voided = self._void(
                    self.pending,
                    "primary_power_loss",
                    f"主库 {server.id} 掉电时试写 #{self.pending.seq} 尚未确认，"
                    "已在停写瞬间作废；迟到的回执不能确认它。",
                )
                msg += f" 待确认试写 #{voided.seq} 作废。"

        self._log("power_off", msg)
        return {"server": server, "stopped": stopped_now, "voided": voided, "message": msg}

    def power_on(self, server_id: str) -> dict:
        server = self._server(server_id)
        if server.powered:
            raise DrillError("already_on", f"{server.id} 已经处于供电状态。")
        server.powered = True
        server.boot_no += 1
        server.ready = False
        msg = (
            f"{server.id} 恢复供电，启动编号变为 #{server.boot_no}，"
            "需重新标记就绪。已落盘记录仍然保留。"
        )
        if server.id == self.primary:
            # 不论是否已停写，复电都不会自动恢复写：掉电即停写是粘性的。
            if not self.writes_stopped:
                self.writes_stopped = True
                self.stop_reason = (
                    f"主库 {server.id} 曾掉电，写入保持停止；"
                    "请选择一个在线且就绪的副本接管。"
                )
            msg += " 主库仍处于停写状态，必须由就绪副本接管后才恢复试写。"
        self._log("power_on", msg)
        return {"server": server, "message": msg}

    def mark_ready(self, server_id: str) -> dict:
        server = self._server(server_id)
        if not server.powered:
            raise DrillError("unpowered", f"{server.id} 当前掉电，不能标记就绪。")
        if server.id == self.primary:
            raise DrillError("primary_ready", "当前主库无需标记为从库就绪。")
        if server.ready:
            raise DrillError("already_ready", f"{server.id} 已经处于就绪状态。")
        server.ready = True
        msg = f"{server.id} 已标记就绪（启动编号 #{server.boot_no}）。"
        self._log("ready", msg)
        return {"server": server, "message": msg}

    # ------------------------------------------------------------------
    # 接管
    # ------------------------------------------------------------------

    def failover(self, candidate_id: str) -> dict:
        if not self.writes_stopped:
            raise DrillError(
                "not_stopped", "当前主库没有停写，不需要执行接管。"
            )
        if not candidate_id:
            raise DrillError("invalid_candidate", "请选择一个候选副本接管。", status=400)
        candidate = self._server(candidate_id)
        if candidate.id == self.primary:
            raise DrillError(
                "candidate_is_primary", "不能选择当前主库自己接管，请选择一个从库。"
            )
        if not candidate.powered:
            raise DrillError(
                "candidate_unavailable", f"候选副本 {candidate.id} 当前掉电，不能接管。"
            )
        if not candidate.ready:
            raise DrillError(
                "candidate_unavailable",
                f"候选副本 {candidate.id} 当前未就绪，不能接管。",
            )

        confirmed = sorted(self.confirmed_ids())
        missing = sorted(set(confirmed) - candidate.disk)
        ok = not missing

        if ok:
            message = (
                f"{candidate.id} 已持有全部 {len(confirmed)} 笔已确认写入"
                f"（{_ids(confirmed)}），接管成功，成为新主库；试写恢复。"
            )
        else:
            holds_last = bool(confirmed) and confirmed[-1] in candidate.disk
            hint = (
                "即使它持有最后一笔"
                if holds_last
                else "无论它持有哪一笔"
            )
            message = (
                f"拒绝 {candidate.id} 接管：缺少已确认写入 {_ids(missing)}。"
                f"{hint}，都必须先列出缺失编号并补齐；集群继续停写。"
            )

        record = {
            "at": _now(),
            "candidate": candidate.id,
            "old_primary": self.primary,
            "confirmed": confirmed,
            "missing": missing,
            "ok": ok,
            "message": message,
        }
        self.failovers.insert(0, record)

        if not ok:
            self._log("failover_rejected", message)
            raise DrillError("missing_writes", message)

        self.primary = candidate.id
        self.writes_stopped = False
        self.stop_reason = None
        self.epoch += 1
        self._log("failover_ok", message)
        return record

    # ------------------------------------------------------------------
    # 视图
    # ------------------------------------------------------------------

    def server_view(self, server_id: str) -> dict:
        server = self.servers[server_id]
        is_primary = server_id == self.primary
        if is_primary:
            role = "主库"
            if not server.powered:
                role = "主库（已掉电）"
            elif self.writes_stopped:
                role = "主库（已停写）"
        else:
            role = "从库"

        by_id = {a.seq: a for a in self.attempts}
        disk = [
            {
                "id": rec,
                "confirmed": by_id.get(rec) is not None
                and by_id[rec].status == STATUS_CONFIRMED,
            }
            for rec in sorted(server.disk)
        ]

        return {
            "id": server.id,
            "powered": server.powered,
            "boot_no": server.boot_no,
            "ready": server.ready,
            "is_primary": is_primary,
            "role": role,
            "disk": disk,
            "can_power_off": server.powered,
            "can_power_on": not server.powered,
            "can_mark_ready": server.powered and not is_primary and not server.ready,
            "eligible_candidate": (
                not is_primary and server.powered and server.ready
            ),
        }

    def attempt_view(self, attempt: Optional[Attempt]) -> Optional[dict]:
        if attempt is None:
            return None
        replica = self.servers[attempt.replica]
        return {
            "seq": attempt.seq,
            "value": attempt.value,
            "primary": attempt.primary,
            "primary_epoch": attempt.primary_epoch,
            "replica": attempt.replica,
            "replica_boot": attempt.replica_boot,
            "status": attempt.status,
            "status_label": STATUS_LABELS.get(attempt.status, attempt.status),
            "created_at": attempt.created_at,
            "receipt_boot": attempt.receipt_boot,
            "receipt_at": attempt.receipt_at,
            "confirmed_at": attempt.confirmed_at,
            "void_at": attempt.void_at,
            "void_reason": attempt.void_reason,
            "void_label": VOID_LABELS.get(attempt.void_reason or "", ""),
            "void_detail": attempt.void_detail,
            "late_receipt_boot": attempt.late_receipt_boot,
            "late_receipt_at": attempt.late_receipt_at,
            "last_cmd": attempt.cmd,
            "on_primary_disk": attempt.seq in self.servers[attempt.primary].disk,
            "on_replica_disk": attempt.seq in replica.disk,
            "can_receipt": (
                attempt.status == STATUS_PENDING
                and attempt.receipt_boot is None
                and replica.powered
            ),
            "can_confirm": (
                attempt.status == STATUS_PENDING and attempt.receipt_boot is not None
            ),
            "can_late_receipt": (
                attempt.status != STATUS_PENDING
                and attempt.receipt_boot is None
                and attempt.late_receipt_at is None
                and replica.powered
            ),
        }

    def view(self) -> dict:
        confirmed = sorted(self.confirmed_ids())
        ready = self.ready_replicas()
        pending_view = self.attempt_view(self.pending)
        primary_server = self.servers[self.primary]
        return {
            "primary": self.primary,
            "primary_powered": primary_server.powered,
            "primary_boot_no": primary_server.boot_no,
            "epoch": self.epoch,
            "servers": [self.server_view(sid) for sid in self.server_order],
            "writes": {
                "open": self.writes_open(),
                "stopped": self.writes_stopped,
                "stop_reason": self.stop_reason,
                "pending": pending_view,
                "confirmed_ids": confirmed,
                "confirmed_count": len(confirmed),
                "ready_replicas": ready,
                "can_submit": (
                    self.writes_open()
                    and self.pending is None
                    and bool(ready)
                ),
            },
            "attempts": [self.attempt_view(a) for a in reversed(self.attempts)],
            "failovers": list(self.failovers),
            "log": list(self.log),
            "cluster": {
                "primary": self.primary,
                "primary_powered": primary_server.powered,
                "writes_open": self.writes_open(),
                "writes_stopped": self.writes_stopped,
                "confirmed_ids": confirmed,
                "confirmed_count": len(confirmed),
                "ready_replicas": ready,
                "pending_seq": self.pending.seq if self.pending else None,
                "can_failover": self.writes_stopped and bool(ready),
            },
        }
