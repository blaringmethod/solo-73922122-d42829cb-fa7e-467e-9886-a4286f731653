"""请求 / 响应的数据模型与录入校验。

音控录入: 原声语种、各译席(输出语种互异、能听懂的语种)、现有接线、要锁定的监听源。
试音接口复用同一套译席与接线格式, 只是每条实接线额外记录一个线号。
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

MAX_BOOTHS = 16


class Booth(BaseModel):
    """一个译席: 输出语种全场互异, 另报自己能听懂的语种。"""

    id: str = Field(min_length=1, max_length=64, description="译席编号")
    output_language: str = Field(min_length=1, max_length=64, description="本席输出语种")
    understands: list[str] = Field(default_factory=list, description="本席能听懂的语种")


class Connection(BaseModel):
    """一条接线: 某译席监听某语种信号(原声语种或某席输出语种)。"""

    booth: str = Field(min_length=1, description="译席编号")
    source: str = Field(min_length=1, description="监听信号所承载的语种")


class ActualConnection(Connection):
    """一条实接线: 沿用 /plan 的译席 + 信号语种格式, 另记本段线号。"""

    wire_id: str = Field(min_length=1, max_length=64, description="实接线线号")


def _validate_booth_roster(floor_language: str, booths: list[Booth]) -> None:
    ids = [b.id for b in booths]
    if len(ids) != len(set(ids)):
        raise ValueError("译席编号重复")

    outputs = [b.output_language for b in booths]
    if len(outputs) != len(set(outputs)):
        raise ValueError("各译席的输出语种必须互异")
    if floor_language in outputs:
        raise ValueError("译席输出语种不能与原声语种相同, 否则信号无法区分")


def _validate_actual_rows(
    connections: list[ActualConnection], known_booth_ids: set[str] | None = None
) -> None:
    booths = [c.booth for c in connections]
    if len(booths) != len(set(booths)):
        raise ValueError("实接表中同一译席出现多次(每席只接一路信号)")

    wires = [c.wire_id for c in connections]
    if len(wires) != len(set(wires)):
        raise ValueError("实接表中线号重复(一条实接线只有一个线号)")

    if known_booth_ids is not None:
        for conn in connections:
            if conn.booth not in known_booth_ids:
                raise ValueError(f"实接线指向了未录入的译席: {conn.booth}")


class PlanRequest(BaseModel):
    floor_language: str = Field(min_length=1, max_length=64, description="原声语种")
    booths: list[Booth] = Field(default_factory=list, max_length=MAX_BOOTHS)
    existing: list[Connection] = Field(default_factory=list, description="现有接线")
    locks: list[Connection] = Field(default_factory=list, description="要锁定的监听源")

    @model_validator(mode="after")
    def _check(self) -> "PlanRequest":
        _validate_booth_roster(self.floor_language, self.booths)

        known = {b.id for b in self.booths}
        for conn in (*self.existing, *self.locks):
            if conn.booth not in known:
                raise ValueError(f"接线指向了未录入的译席: {conn.booth}")

        for label, conns in (("现有接线", self.existing), ("锁定", self.locks)):
            seen = [c.booth for c in conns]
            if len(seen) != len(set(seen)):
                raise ValueError(f"{label}中同一译席出现多次(每席只接一路信号)")
        return self


class SoundcheckStartRequest(BaseModel):
    """开始试音: 固定本场的原声与译席, 同时提交完整实接表。"""

    floor_language: str = Field(min_length=1, max_length=64, description="原声语种")
    booths: list[Booth] = Field(default_factory=list, max_length=MAX_BOOTHS)
    connections: list[ActualConnection] = Field(
        default_factory=list, description="完整实接表; 未列出的译席即未接线"
    )

    @model_validator(mode="after")
    def _check(self) -> "SoundcheckStartRequest":
        _validate_booth_roster(self.floor_language, self.booths)
        _validate_actual_rows(self.connections, {b.id for b in self.booths})
        return self


class SwapConnectionsRequest(BaseModel):
    """换线: 每次提交完整实接表, 未列出的译席即被拆线。"""

    connections: list[ActualConnection] = Field(
        default_factory=list, description="换线后的完整实接表"
    )

    @model_validator(mode="after")
    def _check(self) -> "SwapConnectionsRequest":
        _validate_actual_rows(self.connections)
        return self


class TicketResultRequest(BaseModel):
    """凭试音单回报结果: result 与 passed 二选一; ticket_id 可选, 若给出须与路径一致。"""

    ticket_id: str | None = Field(
        default=None, min_length=1, description="试音单号(可选, 须与路径中的单号一致)"
    )
    result: Literal["pass", "fail", "passed", "failed"] | None = Field(
        default=None, description="回报结果"
    )
    passed: bool | None = Field(default=None, description="true=通过, false=失败")

    @model_validator(mode="after")
    def _check(self) -> "TicketResultRequest":
        if (self.result is None) == (self.passed is None):
            raise ValueError("result 与 passed 必须且只能提供一个")
        return self

    @property
    def effective_result(self) -> str:
        if self.passed is not None:
            return "passed" if self.passed else "failed"
        return "passed" if self.result in ("pass", "passed") else "failed"
