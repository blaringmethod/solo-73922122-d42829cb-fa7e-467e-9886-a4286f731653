"""单进程试音状态机: 实接表校验、试音单、线路变更失效与可交付清单。

口径(与音控确认):
- 本场原声与译席固定; 开始试音、换线都提交**完整实接表**, 未列出的译席视为未接线;
- 每条实接线 = 译席 + 监听信号语种 + 线号; 监听语种须是该席听得懂的语种,
  且从原声数起最多经过两席(直取原声为一级, 听一级译声为二级);
- 已接线译席领一张试音单, 凭单回报通过/失败;
- 从原声到该席的任一段接线若拆除、换源或换线号, 该席的旧单作废、需重测;
  换回原线也一样(作废是事件性的, 不因复原而复活); 其余译席的单据与结果照用;
- 只有本席与沿途上游译席都已通过, 该席输出语种才可交付;
- 上游改判失败立即撤下下游语种, 但下游的通过记录保留; 上游复测通过后直接恢复交付。

状态只保存在本进程内存中, 因此必须单进程(单 worker、单实例)运行。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .models import ActualConnection, Booth

STATE_LABELS = {
    "not_wired": "未接线",
    "pending": "待测",
    "passed": "通过",
    "failed": "失败",
}

RESULT_LABELS = {"pending": "待测", "passed": "通过", "failed": "失败", "void": "作废"}


# --------------------------------------------------------------------------- #
# 接线校验
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Violation:
    booth: str
    code: str
    message: str

    def as_dict(self) -> dict:
        return {"booth": self.booth, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class Path:
    """从原声到某译席的一条完整信号路径; hops[0] 是本席自己那一段。"""

    depth: int
    hops: tuple[tuple[str, str, str], ...]  # (译席, 监听源语种, 线号)


def validate_wiring(
    floor_language: str,
    booths: tuple[Booth, ...],
    connections: list[ActualConnection],
) -> tuple[dict[str, Path], dict[str, ActualConnection], list[Violation]]:
    """校验完整实接表; 返回 (路径, 接线, 违规清单)。有违规时不得改状态。"""
    by_id = {b.id: b for b in booths}
    by_output = {b.output_language: b.id for b in booths}
    wires = {c.booth: c for c in connections}
    violations: list[Violation] = []
    paths: dict[str, Path] = {}
    failed: set[str] = set()
    visiting: set[str] = set()

    def fail(booth_id: str, code: str, message: str) -> None:
        if booth_id in failed:
            return
        failed.add(booth_id)
        violations.append(Violation(booth_id, code, message))

    for conn in connections:
        if conn.booth not in by_id:
            violations.append(
                Violation(conn.booth, "unknown_booth", f"接线指向了未录入的译席: {conn.booth}")
            )
            failed.add(conn.booth)

    def resolve(booth_id: str) -> Path | None:
        if booth_id in paths:
            return paths[booth_id]
        if booth_id in failed:
            return None
        if booth_id in visiting:
            fail(booth_id, "relay_cycle", f"译席 {booth_id} 的接线形成环路, 无法回溯到原声")
            return None

        visiting.add(booth_id)
        booth = by_id[booth_id]
        wire = wires[booth_id]
        hop = (booth_id, wire.source, wire.wire_id)
        result: Path | None = None

        if wire.source == floor_language:
            if floor_language not in booth.understands:
                fail(
                    booth_id,
                    "cannot_understand_floor",
                    f"译席 {booth_id} 听不懂原声 {floor_language}, 不能接原声",
                )
            else:
                result = Path(depth=1, hops=(hop,))
        else:
            source_booth_id = by_output.get(wire.source)
            if source_booth_id is None:
                fail(
                    booth_id,
                    "source_not_found",
                    f"译席 {booth_id} 监听的 {wire.source} 既不是原声, 也没有译席输出该语种",
                )
            elif source_booth_id == booth_id:
                fail(
                    booth_id,
                    "cannot_monitor_own_output",
                    f"译席 {booth_id} 不能监听自己的输出 {wire.source}",
                )
            elif wire.source not in booth.understands:
                fail(
                    booth_id,
                    "cannot_understand_source",
                    f"译席 {booth_id} 听不懂监听源 {wire.source}",
                )
            elif source_booth_id not in wires:
                fail(
                    booth_id,
                    "relay_source_not_wired",
                    f"译席 {booth_id} 监听的上游译席 {source_booth_id} 未接线",
                )
            else:
                upstream = resolve(source_booth_id)
                if upstream is None:
                    fail(
                        booth_id,
                        "relay_source_invalid",
                        f"译席 {booth_id} 的上游译席 {source_booth_id} 接线不成立",
                    )
                elif upstream.depth != 1:
                    fail(
                        booth_id,
                        "relay_depth_exceeded",
                        f"译席 {booth_id} 监听的上游译席 {source_booth_id} 已处二级, "
                        f"再供 {booth_id} 就超过两席",
                    )
                else:
                    result = Path(depth=2, hops=(hop,) + upstream.hops)

        visiting.discard(booth_id)
        if result is not None:
            paths[booth_id] = result
        return result

    for booth_id in wires:
        if booth_id in by_id and booth_id not in failed:
            resolve(booth_id)

    # 同一席只能有一条实接线, 线号全场互异: 由请求模型保证; 这里再兜底一次。
    if len({c.booth for c in connections}) != len(connections):
        violations.append(Violation("-", "duplicate_booth", "实接表中同一译席出现多次"))
    if len({c.wire_id for c in connections}) != len(connections):
        violations.append(Violation("-", "duplicate_wire_id", "实接表中线号重复"))

    return paths, wires, violations


# --------------------------------------------------------------------------- #
# 试音单与会话
# --------------------------------------------------------------------------- #
@dataclass
class Ticket:
    id: str
    booth: str
    path: tuple[tuple[str, str, str], ...]
    status: str = "pending"  # pending | passed | failed
    voided: bool = False
    void_reason: str | None = None
    replaced_by: str | None = None


@dataclass
class Session:
    floor_language: str
    booths: tuple[Booth, ...]
    started_at: str
    wires: dict[str, ActualConnection] = field(default_factory=dict)
    signatures: dict[str, tuple[tuple[str, str, str], ...]] = field(default_factory=dict)
    current: dict[str, Ticket] = field(default_factory=dict)
    tickets: dict[str, Ticket] = field(default_factory=dict)
    sequence: int = 0


# --------------------------------------------------------------------------- #
# 错误
# --------------------------------------------------------------------------- #
class SoundcheckError(Exception):
    status_code = 409
    code = "soundcheck_error"
    message = "试音操作被拒绝"

    def __init__(self, message: str | None = None, **extra):
        self.message = message or self.message
        self.extra = extra
        super().__init__(self.message)

    def detail(self) -> dict:
        return {
            "status": "rejected",
            "code": self.code,
            "message": self.message,
            **self.extra,
        }


class NoActiveSession(SoundcheckError):
    status_code = 409
    code = "no_active_session"
    message = "当前没有进行中的试音, 请先开始试音"


class SessionAlreadyActive(SoundcheckError):
    status_code = 409
    code = "session_already_active"
    message = "已有进行中的试音; 如需重新开始, 先结束本场试音"


class WiringRejected(SoundcheckError):
    status_code = 409
    code = "wiring_rejected"

    def __init__(self, violations: list[Violation]):
        self.violations = violations
        super().__init__(
            f"实接表不符合监听语种或两级接力规则({len(violations)} 处), 未改动现有线路",
            violations=[v.as_dict() for v in violations],
        )


class TicketNotFound(SoundcheckError):
    status_code = 404
    code = "ticket_not_found"
    message = "试音单不存在"


class TicketVoided(SoundcheckError):
    status_code = 409
    code = "ticket_voided"
    message = "试音单已作废, 请用当前试音单回报"


# --------------------------------------------------------------------------- #
# 服务
# --------------------------------------------------------------------------- #
class SoundcheckService:
    def __init__(self) -> None:
        self._session: Session | None = None
        self._lock = threading.RLock()

    # -- 生命周期 ---------------------------------------------------------- #
    def start(
        self, floor_language: str, booths: list[Booth], connections: list[ActualConnection]
    ) -> dict:
        with self._lock:
            if self._session is not None:
                raise SessionAlreadyActive()
            roster = tuple(booths)
            paths, wires, violations = validate_wiring(floor_language, roster, connections)
            if violations:
                raise WiringRejected(violations)

            session = Session(
                floor_language=floor_language,
                booths=roster,
                started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            )
            session.wires = dict(wires)
            session.signatures = {bid: path.hops for bid, path in paths.items()}
            self._session = session
            issued = [self._issue(session, bid) for bid in self._ordered_wired(session)]
            payload = self._state_payload(session)
            return {
                "status": "ok",
                "issued_tickets": [self._ticket_view(session, t) for t in issued],
                **payload,
            }

    def end(self) -> dict:
        with self._lock:
            ended = self._session is not None
            self._session = None
            return {"status": "ok", "ended": ended}

    def reset(self) -> None:
        """测试辅助: 清空所有单进程状态。"""
        with self._lock:
            self._session = None

    # -- 换线 -------------------------------------------------------------- #
    def swap(self, connections: list[ActualConnection]) -> dict:
        with self._lock:
            session = self._require_session()
            old_deliverable = self._deliverable_set(session)
            old_signatures = dict(session.signatures)
            old_current = dict(session.current)

            paths, wires, violations = validate_wiring(
                session.floor_language, session.booths, connections
            )
            if violations:
                # 校验在任何状态写入之前完成: 被拒时原线路与试音状态原样保留。
                raise WiringRejected(violations)

            new_signatures = {bid: path.hops for bid, path in paths.items()}
            retained: list[str] = []
            invalidated: list[str] = []
            newly_wired: list[str] = []
            unwired: list[str] = []
            voided: list[Ticket] = []
            to_issue: list[tuple[str, str | None]] = []  # (译席, 被替换的旧单号)

            # 第一阶段: 只做判定与作废, 不写新状态。
            for booth in session.booths:
                bid = booth.id
                old_sig = old_signatures.get(bid)
                new_sig = new_signatures.get(bid)
                current = old_current.get(bid)

                if new_sig is None:
                    if old_sig is not None:
                        if current is not None:
                            self._void(current, "接线已拆除, 原试音单作废")
                            voided.append(current)
                        unwired.append(bid)
                    continue

                if old_sig == new_sig and current is not None and not current.voided:
                    retained.append(bid)
                else:
                    if old_sig is None:
                        newly_wired.append(bid)
                    else:
                        invalidated.append(bid)
                    if current is not None:
                        self._void(
                            current,
                            "从原声到该席的接线有变动(拆除/换源/换线号), 原试音单作废, 需重测",
                        )
                        voided.append(current)
                    to_issue.append((bid, current.id if current is not None else None))

            # 第二阶段: 线路与路径签名一并落盘, 再按新路径发单。
            session.wires = dict(wires)
            session.signatures = new_signatures
            for bid in list(session.current):
                if bid not in new_signatures:
                    session.current.pop(bid, None)

            depth = {bid: len(hops) for bid, hops in new_signatures.items()}
            to_issue.sort(key=lambda item: (depth[item[0]], item[0]))  # 上游先发票
            issued = [
                self._issue(session, bid, supersedes=previous)
                for bid, previous in to_issue
            ]

            new_deliverable = self._deliverable_set(session)
            payload = self._state_payload(session)
            return {
                "status": "ok",
                "accepted": True,
                "retained_booths": retained,
                "invalidated_booths": invalidated,
                "newly_wired_booths": newly_wired,
                "unwired_booths": unwired,
                "issued_tickets": [self._ticket_view(session, t) for t in issued],
                "voided_tickets": [self._ticket_view(session, t) for t in voided],
                "deliverable_before": sorted(old_deliverable),
                "deliverable_after": sorted(new_deliverable),
                "withdrawn_languages": sorted(old_deliverable - new_deliverable),
                "restored_languages": sorted(new_deliverable - old_deliverable),
                **payload,
            }

    # -- 查询 -------------------------------------------------------------- #
    def status(self) -> dict:
        with self._lock:
            session = self._require_session()
            return {"status": "ok", **self._state_payload(session)}

    def get_ticket(self, ticket_id: str) -> dict:
        with self._lock:
            session = self._require_session()
            ticket = session.tickets.get(ticket_id)
            if ticket is None:
                raise TicketNotFound(f"试音单 {ticket_id} 不存在")
            current = session.current.get(ticket.booth)
            return {
                "status": "ok",
                "ticket": self._ticket_view(session, ticket),
                "is_current": current is ticket,
                "booth": self._booth_view(session, ticket.booth),
            }

    # -- 回报结果 ---------------------------------------------------------- #
    def record_result(self, ticket_id: str, passed: bool) -> dict:
        with self._lock:
            session = self._require_session()
            ticket = session.tickets.get(ticket_id)
            if ticket is None:
                raise TicketNotFound(f"试音单 {ticket_id} 不存在")
            if ticket.voided or session.current.get(ticket.booth) is not ticket:
                raise TicketVoided(
                    f"试音单 {ticket_id} 已作废, 该席需用当前试音单重新回报",
                    ticket_id=ticket_id,
                    booth=ticket.booth,
                    replaced_by=ticket.replaced_by,
                    current_ticket_id=(
                        session.current[ticket.booth].id
                        if ticket.booth in session.current
                        else None
                    ),
                )

            before = self._deliverable_set(session)
            previous_state = ticket.status
            ticket.status = "passed" if passed else "failed"
            after = self._deliverable_set(session)

            view = self._booth_view(session, ticket.booth)
            return {
                "status": "ok",
                "ticket": self._ticket_view(session, ticket),
                "booth": view,
                "previous_state": previous_state,
                "state": ticket.status,
                "changed": previous_state != ticket.status,
                "deliverable_before": sorted(before),
                "deliverable_after": sorted(after),
                "withdrawn_languages": sorted(before - after),
                "restored_languages": sorted(after - before),
                **self._state_payload(session),
            }

    # -- 内部 -------------------------------------------------------------- #
    def _require_session(self) -> Session:
        if self._session is None:
            raise NoActiveSession()
        return self._session

    @staticmethod
    def _ordered_wired(session: Session) -> list[str]:
        # 上游先发票, 便于阅读; 顺序不影响语义。
        depth = {bid: len(hops) for bid, hops in session.signatures.items()}
        return sorted(session.signatures, key=lambda bid: (depth[bid], bid))

    def _issue(self, session: Session, booth_id: str, supersedes: str | None = None) -> Ticket:
        session.sequence += 1
        ticket = Ticket(
            id=f"SC-{session.sequence:04d}",
            booth=booth_id,
            path=session.signatures[booth_id],
        )
        session.tickets[ticket.id] = ticket
        session.current[booth_id] = ticket
        if supersedes is not None:
            old = session.tickets[supersedes]
            old.replaced_by = ticket.id
        return ticket

    @staticmethod
    def _void(ticket: Ticket, reason: str) -> None:
        ticket.voided = True
        ticket.void_reason = reason

    def _ticket_state(self, ticket: Ticket) -> str:
        return "void" if ticket.voided else ticket.status

    def _ticket_view(self, session: Session, ticket: Ticket) -> dict:
        state = self._ticket_state(ticket)
        return {
            "ticket_id": ticket.id,
            "booth": ticket.booth,
            "state": state,
            "state_label": RESULT_LABELS[state],
            "result": None if ticket.voided or ticket.status == "pending" else ticket.status,
            "voided": ticket.voided,
            "void_reason": ticket.void_reason,
            "replaced_by": ticket.replaced_by,
            "path": self._path_view(ticket.path),
        }

    @staticmethod
    def _path_view(hops: tuple[tuple[str, str, str], ...]) -> list[dict]:
        return [{"booth": b, "source": s, "wire_id": w} for b, s, w in hops]

    def _upstream_ids(self, session: Session, booth_id: str) -> list[str]:
        signature = session.signatures.get(booth_id)
        if not signature:
            return []
        return [b for b, _source, _wire in signature[1:]]

    def _booth_view(self, session: Session, booth_id: str) -> dict:
        booth = next(b for b in session.booths if b.id == booth_id)
        by_output = {b.output_language: b.id for b in session.booths}
        wire = session.wires.get(booth_id)
        ticket = session.current.get(booth_id)
        signature = session.signatures.get(booth_id, ())

        if wire is None:
            state = "not_wired"
        elif ticket is not None and not ticket.voided:
            state = ticket.status
        else:
            # 已接线却没有有效试音单不应出现; 兜底按待测处理, 不会误判为可交付。
            state = "pending"

        upstream: list[dict] = []
        for up_id in self._upstream_ids(session, booth_id):
            up_ticket = session.current.get(up_id)
            if up_ticket is None or up_ticket.voided:
                up_state = "pending" if session.wires.get(up_id) is not None else "not_wired"
            else:
                up_state = up_ticket.status
            upstream.append(
                {
                    "booth": up_id,
                    "output_language": next(
                        b.output_language for b in session.booths if b.id == up_id
                    ),
                    "state": up_state,
                    "state_label": STATE_LABELS.get(up_state, up_state),
                    "ticket_id": up_ticket.id if up_ticket is not None else None,
                    "passed": up_state == "passed",
                }
            )

        upstream_all_passed = all(u["passed"] for u in upstream)
        deliverable = bool(wire is not None and state == "passed" and upstream_all_passed)

        if deliverable:
            blocked_reason = None
        elif wire is None:
            blocked_reason = "not_wired"
        elif state == "pending":
            blocked_reason = "ticket_pending"
        elif state == "failed":
            blocked_reason = "ticket_failed"
        else:
            blocked_reason = "upstream_not_passed"

        source_booth = None
        source_kind = None
        if wire is not None:
            source_kind = "floor" if wire.source == session.floor_language else "booth"
            source_booth = by_output.get(wire.source)
            if source_kind == "floor":
                source_booth = None

        return {
            "booth": booth_id,
            "output_language": booth.output_language,
            "state": state,
            "state_label": STATE_LABELS.get(state, state),
            "connection": None
            if wire is None
            else {
                "source": wire.source,
                "source_kind": source_kind,
                "source_booth": source_booth,
                "wire_id": wire.wire_id,
                "depth": len(signature),
            },
            "ticket_id": ticket.id if ticket is not None else None,
            "ticket_state": self._ticket_state(ticket) if ticket is not None else None,
            "upstream": upstream,
            "upstream_all_passed": upstream_all_passed,
            "deliverable": deliverable,
            "blocked_reason": blocked_reason,
        }

    def _is_deliverable(self, session: Session, booth_id: str) -> bool:
        ticket = session.current.get(booth_id)
        if session.wires.get(booth_id) is None or ticket is None or ticket.voided:
            return False
        if ticket.status != "passed":
            return False
        for up_id in self._upstream_ids(session, booth_id):
            up_ticket = session.current.get(up_id)
            if up_ticket is None or up_ticket.voided or up_ticket.status != "passed":
                return False
        return True

    def _deliverable_set(self, session: Session) -> set[str]:
        return {
            booth.output_language
            for booth in session.booths
            if self._is_deliverable(session, booth.id)
        }

    def _state_payload(self, session: Session) -> dict:
        views = [self._booth_view(session, b.id) for b in session.booths]
        deliverable = [v for v in views if v["deliverable"]]
        withheld = [
            {
                "language": v["output_language"],
                "booth": v["booth"],
                "state": v["state"],
                "reason": v["blocked_reason"],
            }
            for v in views
            if not v["deliverable"]
        ]
        counts = {key: 0 for key in STATE_LABELS}
        for view in views:
            counts[view["state"]] = counts.get(view["state"], 0) + 1

        return {
            "session": {
                "floor_language": session.floor_language,
                "started_at": session.started_at,
                "booth_count": len(session.booths),
                "wired_booths": len(session.wires),
            },
            "booths": views,
            "deliverable_languages": sorted(v["output_language"] for v in deliverable),
            "withheld_languages": sorted(withheld, key=lambda item: item["language"]),
            "summary": {
                "booths": len(views),
                "deliverable": len(deliverable),
                **counts,
            },
        }


service = SoundcheckService()
