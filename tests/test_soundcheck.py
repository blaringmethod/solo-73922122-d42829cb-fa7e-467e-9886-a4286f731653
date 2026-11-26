"""试音会话的关键情形: 实接校验、发单、失效重测、可交付清单与上下游联动。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.soundcheck import service

client = TestClient(app)


@pytest.fixture(autouse=True)
def _clean_state():
    service.reset()
    yield
    service.reset()


FLOOR = "ja"
# A、C、D 直取原声(一级); B 听 A 的英语(二级)。
BOOTHS = [
    {"id": "A", "output_language": "en", "understands": ["ja"]},
    {"id": "B", "output_language": "fr", "understands": ["en", "de"]},
    {"id": "C", "output_language": "de", "understands": ["ja", "fr"]},
    {"id": "D", "output_language": "ko", "understands": ["ja"]},
]


def wire(booth, source, wire_id):
    return {"booth": booth, "source": source, "wire_id": wire_id}


BASE_WIRES = [wire("A", "ja", "w1"), wire("B", "en", "w2"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]


def start(connections=None, booths=None):
    return client.post(
        "/soundcheck/start",
        json={"floor_language": FLOOR, "booths": booths or BOOTHS, "connections": connections or []},
    )


def swap(connections):
    return client.post("/soundcheck/swap", json={"connections": connections})


def report(ticket_id, passed):
    return client.post(
        f"/soundcheck/tickets/{ticket_id}/result", json={"ticket_id": ticket_id, "passed": passed}
    )


def by_booth(payload):
    return {item["booth"]: item for item in payload["booths"]}


def ticket_for(payload, booth_id):
    return by_booth(payload)[booth_id]["ticket_id"]


def pass_all(body):
    for item in body["booths"]:
        if item["ticket_id"] is not None:
            resp = report(item["ticket_id"], True)
            assert resp.status_code == 200
            body = resp.json()
    return body


def test_start_issues_ticket_only_for_wired_booths():
    resp = start(BASE_WIRES)
    assert resp.status_code == 201
    body = resp.json()
    views = by_booth(body)
    assert views["A"]["state"] == "pending" and views["A"]["state_label"] == "待测"
    assert views["B"]["state"] == "pending"
    assert {t["booth"] for t in body["issued_tickets"]} == {"A", "B", "C", "D"}
    # 上游先发票, 便于阅读
    assert [t["booth"] for t in body["issued_tickets"]] == ["A", "C", "D", "B"]
    assert body["deliverable_languages"] == []


def test_unwired_booth_is_not_wired_and_gets_no_ticket():
    body = start([wire("A", "ja", "w1")]).json()
    views = by_booth(body)
    assert views["A"]["state"] == "pending"
    assert views["C"]["state"] == "not_wired"
    assert views["C"]["state_label"] == "未接线"
    assert views["C"]["ticket_id"] is None
    assert views["C"]["deliverable"] is False


def test_full_pass_makes_all_languages_deliverable():
    body = pass_all(start(BASE_WIRES).json())
    assert body["deliverable_languages"] == ["de", "en", "fr", "ko"]
    assert body["withheld_languages"] == []
    assert body["summary"] == {
        "booths": 4,
        "deliverable": 4,
        "not_wired": 0,
        "pending": 0,
        "passed": 4,
        "failed": 0,
    }


def test_downstream_not_deliverable_until_upstream_passes():
    body = start(BASE_WIRES).json()
    body = report(ticket_for(body, "B"), True).json()
    view_b = by_booth(body)["B"]
    assert view_b["deliverable"] is False
    assert view_b["blocked_reason"] == "upstream_not_passed"
    assert [u["booth"] for u in view_b["upstream"]] == ["A"]
    assert body["deliverable_languages"] == []

    body = pass_all(body)
    assert by_booth(body)["B"]["deliverable"] is True
    assert body["deliverable_languages"] == ["de", "en", "fr", "ko"]


def test_upstream_failure_withdraws_downstream_then_restores_on_retest():
    body = pass_all(start(BASE_WIRES).json())
    assert set(body["deliverable_languages"]) == {"en", "fr", "de", "ko"}

    ticket_a = ticket_for(body, "A")
    body = report(ticket_a, False).json()
    assert body["withdrawn_languages"] == ["en", "fr"]
    assert body["deliverable_languages"] == ["de", "ko"]
    # 下游 B 的通过记录仍有效, 只是被上游失败压住
    assert by_booth(body)["B"]["state"] == "passed"
    assert by_booth(body)["B"]["ticket_id"] == ticket_for(body, "B")
    assert by_booth(body)["B"]["blocked_reason"] == "upstream_not_passed"
    assert by_booth(body)["B"]["deliverable"] is False

    body = report(ticket_a, True).json()
    assert body["restored_languages"] == ["en", "fr"]
    assert body["deliverable_languages"] == ["de", "en", "fr", "ko"]


def test_wire_id_change_invalidates_that_booth_and_downstream_only():
    body = pass_all(start(BASE_WIRES).json())

    changed = [wire("A", "ja", "w9"), wire("B", "en", "w2"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]
    resp = swap(changed)
    assert resp.status_code == 200
    body = resp.json()
    assert body["retained_booths"] == ["C", "D"]
    assert body["invalidated_booths"] == ["A", "B"]
    assert {t["booth"] for t in body["issued_tickets"]} == {"A", "B"}
    assert {t["booth"] for t in body["voided_tickets"]} == {"A", "B"}
    assert all(t["voided"] and t["void_reason"] for t in body["voided_tickets"])
    # 旧单作废后该席回到待测; 新单尚未回报 -> 两个语种撤下
    assert body["withdrawn_languages"] == ["en", "fr"]
    assert by_booth(body)["A"]["state"] == "pending"
    assert by_booth(body)["B"]["state"] == "pending"
    assert by_booth(body)["C"]["state"] == "passed"  # 其余译席结果照用
    assert by_booth(body)["D"]["state"] == "passed"


def test_restoring_original_wire_still_requires_retest():
    body = pass_all(start(BASE_WIRES).json())

    changed = [wire("A", "ja", "w5"), wire("B", "en", "w2"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]
    body = swap(changed).json()
    assert body["invalidated_booths"] == ["A", "B"]

    body = swap(BASE_WIRES).json()  # 插回原线, 包括原来的线号
    assert body["invalidated_booths"] == ["A", "B"]
    assert body["retained_booths"] == ["C", "D"]
    views = by_booth(body)
    assert views["A"]["state"] == "pending"
    assert views["B"]["state"] == "pending"
    assert views["C"]["state"] == "passed"


def test_change_of_source_invalidates_that_booth_only():
    body = pass_all(start(BASE_WIRES).json())
    # B 从听 A 的英语改为听 C 的德语(同为一级信号), 线号不变、只是换源 -> B 需重测
    changed = [wire("A", "ja", "w1"), wire("B", "de", "w2"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]
    body = swap(changed).json()
    assert body["invalidated_booths"] == ["B"]
    assert by_booth(body)["B"]["state"] == "pending"
    assert by_booth(body)["B"]["connection"]["source_booth"] == "C"
    assert by_booth(body)["A"]["state"] == "passed"
    assert body["withdrawn_languages"] == ["fr"]
    # 新试音单记的是换线后的路径, 不是旧路径
    new_ticket = body["issued_tickets"][0]
    assert new_ticket["booth"] == "B"
    assert new_ticket["path"] == [
        {"booth": "B", "source": "de", "wire_id": "w2"},
        {"booth": "C", "source": "ja", "wire_id": "w3"},
    ]


def test_start_ticket_path_records_full_upstream_chain():
    body = start(BASE_WIRES).json()
    ticket_b = next(t for t in body["issued_tickets"] if t["booth"] == "B")
    assert ticket_b["path"] == [
        {"booth": "B", "source": "en", "wire_id": "w2"},
        {"booth": "A", "source": "ja", "wire_id": "w1"},
    ]
    assert ticket_b["state"] == "pending" and ticket_b["state_label"] == "待测"
    assert by_booth(body)["B"]["connection"]["depth"] == 2


def test_unwiring_booth_voids_ticket_and_withdraws_language():
    body = pass_all(start(BASE_WIRES).json())

    body = swap([wire("A", "ja", "w1"), wire("B", "en", "w2"), wire("C", "ja", "w3")]).json()
    assert body["unwired_booths"] == ["D"]
    assert by_booth(body)["D"]["state"] == "not_wired"
    assert by_booth(body)["D"]["ticket_id"] is None
    assert body["withdrawn_languages"] == ["ko"]
    assert body["deliverable_languages"] == ["de", "en", "fr"]


def test_unwiring_upstream_forces_downstream_off_the_wire():
    # B 监听 A; 拆 A 时 B 仍接英语 -> 实接表不成立, 整次换线被拒
    body = pass_all(start(BASE_WIRES).json())
    resp = swap([wire("B", "en", "w2"), wire("C", "ja", "w3"), wire("D", "ja", "w4")])
    assert resp.status_code == 409
    codes = {v["code"] for v in resp.json()["detail"]["violations"]}
    assert codes == {"relay_source_not_wired"}
    status = client.get("/soundcheck/status").json()
    for key in ("booths", "deliverable_languages", "withheld_languages", "summary"):
        assert status[key] == body[key]


def test_rejected_swap_keeps_original_wiring_and_state():
    body = start(BASE_WIRES).json()
    body = report(ticket_for(body, "A"), True).json()
    ticket_b = ticket_for(body, "B")
    body = report(ticket_b, True).json()
    before = client.get("/soundcheck/status").json()

    bad = [wire("A", "ja", "w1"), wire("B", "en", "w2"), wire("C", "en", "w3"), wire("D", "ja", "w4")]  # C 听不懂 en
    resp = swap(bad)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["status"] == "rejected"
    assert detail["code"] == "wiring_rejected"
    assert detail["violations"][0]["code"] == "cannot_understand_source"

    after = client.get("/soundcheck/status").json()
    assert after == before  # 原线路、试音状态、试音单全部保留


def test_rejected_swap_does_not_void_ticket_for_other_reason():
    body = start(BASE_WIRES).json()
    ticket_c = ticket_for(body, "C")
    body = report(ticket_c, True).json()

    # 三级接力: B 监听 A(一级), 再让 C 监听 B 就超两席 -> 拒绝
    bad = [
        wire("A", "ja", "w1"),
        wire("B", "en", "w2"),
        wire("C", "fr", "w3"),
        wire("D", "ja", "w4"),
    ]
    resp = swap(bad)
    assert resp.status_code == 409
    assert "relay_depth_exceeded" in {v["code"] for v in resp.json()["detail"]["violations"]}
    status = client.get("/soundcheck/status").json()
    assert by_booth(status)["C"]["state"] == "passed"
    assert by_booth(status)["C"]["ticket_id"] == ticket_c


def test_old_ticket_rejected_after_invalidation():
    body = start(BASE_WIRES).json()
    old_b = ticket_for(body, "B")
    changed = [wire("A", "ja", "w1"), wire("B", "en", "w7"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]
    swap(changed)
    resp = report(old_b, True)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "ticket_voided"
    assert resp.json()["detail"]["current_ticket_id"] != old_b


def test_ticket_detail_marks_voided_and_replaced():
    body = start(BASE_WIRES).json()
    old_b = ticket_for(body, "B")
    changed = [wire("A", "ja", "w1"), wire("B", "en", "w8"), wire("C", "ja", "w3"), wire("D", "ja", "w4")]
    new_b = swap(changed).json()["issued_tickets"][0]["ticket_id"]
    detail = client.get(f"/soundcheck/tickets/{old_b}").json()
    assert detail["ticket"]["voided"] is True
    assert detail["ticket"]["replaced_by"] == new_b
    assert detail["is_current"] is False


def test_start_requires_no_active_session_and_can_restart_after_end():
    assert start(BASE_WIRES).status_code == 201
    assert start(BASE_WIRES).status_code == 409
    assert client.post("/soundcheck/end").json()["ended"] is True
    assert start(BASE_WIRES).status_code == 201


def test_status_without_session_409():
    assert client.get("/soundcheck/status").status_code == 409
    assert client.post("/soundcheck/swap", json={"connections": []}).status_code == 409
    assert report("SC-0001", True).status_code == 409


def test_start_rejects_invalid_wiring():
    resp = start([wire("A", "en", "w1")])  # A 监听自己的输出
    assert resp.status_code == 409
    codes = {v["code"] for v in resp.json()["detail"]["violations"]}
    assert "cannot_monitor_own_output" in codes
    assert client.get("/soundcheck/status").status_code == 409  # 未建立会话


def test_start_rejects_unwired_upstream_and_unknown_source():
    resp = start([wire("B", "en", "w2")])
    assert resp.status_code == 409
    codes = {v["code"] for v in resp.json()["detail"]["violations"]}
    assert "relay_source_not_wired" in codes

    resp = start([wire("A", "zz", "w1")])
    assert resp.status_code == 409
    assert {v["code"] for v in resp.json()["detail"]["violations"]} == {"source_not_found"}


def test_floor_wiring_requires_understanding_floor():
    booths = [
        {"id": "A", "output_language": "en", "understands": ["fr"]},
        {"id": "B", "output_language": "fr", "understands": ["ja"]},
    ]
    resp = start([wire("A", "ja", "w1"), wire("B", "ja", "w2")], booths=booths)
    assert resp.status_code == 409
    assert {v["code"] for v in resp.json()["detail"]["violations"]} == {"cannot_understand_floor"}


def test_duplicate_wire_id_422():
    resp = start([wire("A", "ja", "w1"), wire("C", "ja", "w1")])
    assert resp.status_code == 422


def test_duplicate_connection_for_same_booth_422():
    resp = start([wire("A", "ja", "w1"), wire("A", "ja", "w2")])
    assert resp.status_code == 422


def test_result_field_validation_and_alias():
    body = start(BASE_WIRES).json()
    ticket_a = ticket_for(body, "A")
    assert client.post(f"/soundcheck/tickets/{ticket_a}/result", json={"ticket_id": ticket_a}).status_code == 422
    assert (
        client.post(
            f"/soundcheck/tickets/{ticket_a}/result",
            json={"ticket_id": ticket_a, "result": "pass", "passed": True},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/soundcheck/tickets/{ticket_a}/result", json={"ticket_id": ticket_a, "result": "fail"}
        ).status_code
        == 200
    )
    assert by_booth(client.get("/soundcheck/status").json())["A"]["state"] == "failed"


def test_ticket_id_in_body_must_match_path():
    body = start(BASE_WIRES).json()
    ticket_a = ticket_for(body, "A")
    resp = client.post(
        f"/soundcheck/tickets/{ticket_a}/result", json={"ticket_id": "SC-9999", "passed": True}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "ticket_id_mismatch"
    # 单号一致则正常
    resp = client.post(
        f"/soundcheck/tickets/{ticket_a}/result", json={"ticket_id": ticket_a, "passed": True}
    )
    assert resp.status_code == 200


def test_swap_rejects_connection_for_unknown_booth():
    start(BASE_WIRES)
    resp = swap(BASE_WIRES + [wire("ZZ", "ja", "w9")])
    assert resp.status_code == 409
    assert "unknown_booth" in {v["code"] for v in resp.json()["detail"]["violations"]}
    assert client.get("/soundcheck/status").json()["session"]["wired_booths"] == 4


def test_swap_duplicate_wire_id_422():
    start(BASE_WIRES)
    assert swap([wire("A", "ja", "w1"), wire("C", "ja", "w1")]).status_code == 422


def test_unknown_ticket_404():
    start(BASE_WIRES)
    assert client.get("/soundcheck/tickets/SC-9999").status_code == 404
    assert report("SC-9999", True).status_code == 404


def test_cycle_is_rejected():
    booths = [
        {"id": "A", "output_language": "en", "understands": ["fr"]},
        {"id": "B", "output_language": "fr", "understands": ["en", "de"]},
    ]
    resp = start([wire("A", "fr", "w1"), wire("B", "en", "w2")], booths=booths)
    assert resp.status_code == 409
    assert "relay_cycle" in {v["code"] for v in resp.json()["detail"]["violations"]}


def test_identical_swap_keeps_every_ticket_and_state():
    body = pass_all(start(BASE_WIRES).json())
    before = client.get("/soundcheck/status").json()
    resp = swap(list(reversed(BASE_WIRES)))  # 顺序不同, 线路未变
    assert resp.status_code == 200
    after = resp.json()
    assert after["retained_booths"] == ["A", "B", "C", "D"]
    assert after["invalidated_booths"] == [] and after["issued_tickets"] == []
    assert after["voided_tickets"] == [] and after["withdrawn_languages"] == []
    assert after["booths"] == before["booths"]


def test_booth_wired_after_start_gets_first_ticket():
    body = start([wire("A", "ja", "w1"), wire("C", "ja", "w3")]).json()
    assert by_booth(body)["B"]["state"] == "not_wired"
    body = swap(BASE_WIRES).json()
    assert body["newly_wired_booths"] == ["B", "D"]
    assert body["invalidated_booths"] == []
    assert {t["booth"] for t in body["issued_tickets"]} == {"B", "D"}
    assert by_booth(body)["B"]["state"] == "pending"
    body = pass_all(body)
    assert body["deliverable_languages"] == ["de", "en", "fr", "ko"]


def test_withheld_reasons_cover_all_blocked_states():
    body = start([wire("A", "ja", "w1"), wire("B", "en", "w2")]).json()
    body = report(ticket_for(body, "A"), True).json()
    body = report(ticket_for(body, "B"), False).json()
    reasons = {item["language"]: item["reason"] for item in body["withheld_languages"]}
    assert reasons == {
        "fr": "ticket_failed",
        "de": "not_wired",  # C/D 未接线
        "ko": "not_wired",
    }
    assert body["deliverable_languages"] == ["en"]


def test_reset_endpoint():
    start(BASE_WIRES)
    assert client.delete("/soundcheck").status_code == 204
    assert client.get("/soundcheck/status").status_code == 409
