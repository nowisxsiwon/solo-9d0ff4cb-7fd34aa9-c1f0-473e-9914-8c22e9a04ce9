"""停送电（停电检修）功能测试。

覆盖三层：
* 引擎层：停电状态下按“实际得电线路”分摊负载、停/送电校验、停电期 BFS；
* API 层：/power-off、/power-on、/power、/actions、/advance 在停电状态下
  使用同一套规则，拒绝信息说清状态与影响且场景不变；
* 演练脚本：标准“停电→接线→送电”全流程，以及“接线后送电会导致超限”
  的拒绝-纠正-再送电闭环（对应任务要求的自测动作）。

场景数字均由本文件断言锁定，便于回归。
"""

from fastapi.testclient import TestClient

from app.main import app
from app.planner import (
    CordSpec,
    ScenarioSpec,
    check_plug,
    check_power_off,
    check_power_on,
    check_unplug,
    make_plan,
    pdu_loads,
    validate_spec,
)

client = TestClient(app)


# ---------------------------------------------------------------------------
# 场景构造
# ---------------------------------------------------------------------------

def happy_payload():
    """标准停电检修场景：停 PDU-A（柜内改 A1→A2、A3→A4），
    两台服务器的固定线都在 PDU-B 上。初始 A=800/B=800；
    停 A 后 B 故障转移承担 1600（上限 1800）；送电后回到 800/800。"""
    return {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": 1200},
            {"pdu_id": "PDU-B", "limit_w": 1800},
        ],
        "sockets": [
            {"socket_id": "A1", "pdu_id": "PDU-A"},
            {"socket_id": "A2", "pdu_id": "PDU-A"},
            {"socket_id": "A3", "pdu_id": "PDU-A"},
            {"socket_id": "A4", "pdu_id": "PDU-A"},
            {"socket_id": "B1", "pdu_id": "PDU-B"},
            {"socket_id": "B2", "pdu_id": "PDU-B"},
            {"socket_id": "B3", "pdu_id": "PDU-B"},
        ],
        "server_power_w": {"srv1": 1000, "srv2": 600},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "A1", "target": "A2", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "B1", "target": "B1", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "A3", "target": "A4", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B2", "target": "B2", "moving": False},
        ],
        "transit_socket": None,
    }


def trap_payload():
    """送电超限陷阱：两根移动线初始都在 PDU-B，目标都在容量仅 600W 的
    PDU-A（A1/A2）。停 A 时 A 上没有线、B=2000<=3000；停电期间可把两根
    线接到 A 的目标口（A 不得电，期间 B 始终 2000），但接线到位后送电
    会让 A=1000>600 被拒；把 s1-moving 改插到中转口 B5 后再送电，
    A=500、B=1500，恢复安全。"""
    return {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": 600},
            {"pdu_id": "PDU-B", "limit_w": 3000},
        ],
        "sockets": [
            {"socket_id": "A1", "pdu_id": "PDU-A"},
            {"socket_id": "A2", "pdu_id": "PDU-A"},
            {"socket_id": "B1", "pdu_id": "PDU-B"},
            {"socket_id": "B2", "pdu_id": "PDU-B"},
            {"socket_id": "B3", "pdu_id": "PDU-B"},
            {"socket_id": "B4", "pdu_id": "PDU-B"},
            {"socket_id": "B5", "pdu_id": "PDU-B"},
        ],
        "server_power_w": {"srv1": 1000, "srv2": 1000},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "A1", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "B2", "target": "B2", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "B3", "target": "A2", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B4", "target": "B4", "moving": False},
        ],
        "transit_socket": "B5",
    }


def single_pdu_payload():
    """单 PDU 场景：一台服务器两条线都在 PDU-A 上，停 A 必掉电。"""
    return {
        "pdus": [{"pdu_id": "PDU-A", "limit_w": 2000}],
        "sockets": [
            {"socket_id": "A1", "pdu_id": "PDU-A"},
            {"socket_id": "A2", "pdu_id": "PDU-A"},
            {"socket_id": "A3", "pdu_id": "PDU-A"},
        ],
        "server_power_w": {"srv1": 1000},
        "cords": [
            {"cord_id": "c-m", "server_id": "srv1", "start": "A1", "target": "A2", "moving": True},
            {"cord_id": "c-f", "server_id": "srv1", "start": "A3", "target": "A3", "moving": False},
        ],
    }


def create(payload):
    resp = client.post("/scenarios", json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 引擎层：负载分摊与停送电校验
# ---------------------------------------------------------------------------

def _happy_spec() -> ScenarioSpec:
    p = happy_payload()
    return ScenarioSpec(
        pdus={x["pdu_id"]: x["limit_w"] for x in p["pdus"]},
        socket_pdu={s["socket_id"]: s["pdu_id"] for s in p["sockets"]},
        server_power=dict(p["server_power_w"]),
        cords=[CordSpec(**c) for c in p["cords"]],
        transit=p["transit_socket"],
    )


def test_loads_with_off_pdu_apportion_by_energized_lines():
    spec = _happy_spec()
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}

    # 全送电：双路均分
    assert pdu_loads(spec, start) == {"PDU-A": 800.0, "PDU-B": 800.0}

    # 停 PDU-A：A 上的线仍在接线但不给电；两台服务器各自只剩 B 侧一条得电线，
    # 固定线承担全额：srv1 1000 + srv2 600 = 1600 全在 B。
    off_loads = pdu_loads(spec, start, "PDU-A")
    assert off_loads == {"PDU-A": 0.0, "PDU-B": 1600.0}


def test_power_off_happy_is_allowed_and_power_on_restores():
    spec = _happy_spec()
    start = {c.cord_id: c.start for c in spec.cords}
    assert check_power_off(spec, start, None, "PDU-A") is None

    # 停 B 会让 A 承担两台全额（1000+600=1600）> A 上限 1200
    err = check_power_off(spec, start, None, "PDU-B")
    assert err is not None
    assert "送电状态" in err and "PDU-B" in err
    assert "PDU-A" in err and "1600" in err and "1200" in err

    # 停电期间把线接到 A 的目标口后，送电校验通过，负载回到均分
    wired = dict(start)
    wired["s1-moving"] = "A2"
    wired["s2-moving"] = "A4"
    assert check_power_on(spec, wired, "PDU-A") is None
    assert pdu_loads(spec, wired, None) == {"PDU-A": 800.0, "PDU-B": 800.0}


def test_power_off_rejects_server_that_loses_all_energized_lines():
    p = single_pdu_payload()
    spec = ScenarioSpec(
        pdus={x["pdu_id"]: x["limit_w"] for x in p["pdus"]},
        socket_pdu={s["socket_id"]: s["pdu_id"] for s in p["sockets"]},
        server_power=dict(p["server_power_w"]),
        cords=[CordSpec(**c) for c in p["cords"]],
    )
    validate_spec(spec)
    start = {c.cord_id: c.start for c in spec.cords}
    err = check_power_off(spec, start, None, "PDU-A")
    assert err is not None
    assert "送电状态" in err
    assert "srv1" in err and "掉电" in err
    assert "c-m" in err and "c-f" in err  # 列出两根线的实际位置


def test_outage_unplug_last_energized_cord_is_rejected_with_state():
    spec = _happy_spec()
    start = {c.cord_id: c.start for c in spec.cords}  # 此时视为 PDU-A 已停

    # s1-fixed 是 srv1 在停电期间唯一得电的线（在 B1）；拔它会掉电
    err = check_unplug(spec, start, "s1-fixed", "PDU-A")
    assert err is not None
    assert "停电状态" in err and "PDU-A" in err
    assert "srv1" in err and ("掉电" in err or "断电" in err)
    # 纯校验不改状态
    assert start["s1-fixed"] == "B1"

    # 拔停电 PDU 上的死线（s1-moving@A1）不影响得电，允许
    assert check_unplug(spec, start, "s1-moving", "PDU-A") is None


def test_outage_plan_steps_are_state_legal_and_report_outage_loads():
    spec = _happy_spec()
    start = {c.cord_id: c.start for c in spec.cords}
    steps, blockers = make_plan(spec, start, frozenset(), "PDU-A")
    assert blockers is None
    assert len(steps) == 4
    for step in steps:
        assert step["power_state"] == "powered_off"
        assert step["powered_off_pdu"] == "PDU-A"
        assert step["within_limits"] is True
        assert step["all_servers_powered"] is True
        assert step["pdu_loads_w"] == {"PDU-A": 0.0, "PDU-B": 1600.0}


def test_check_plug_outage_overload_message_names_state_and_pdu():
    """三只 PDU：停 A；c1 的目标/中转在 B。停电时把 c1 插入中转 B2
    会把 srv1 的 500W 从 C 侧挪到 B，使 B 达 1000W > 600W 被拒。"""
    spec = ScenarioSpec(
        pdus={"PDU-A": 5000.0, "PDU-B": 600.0, "PDU-C": 5000.0},
        socket_pdu={
            "A1": "PDU-A", "A2": "PDU-A",
            "B1": "PDU-B", "B2": "PDU-B",
            "C1": "PDU-C", "C2": "PDU-C",
        },
        server_power={"srv1": 1000.0, "srv2": 1000.0},
        cords=[
            CordSpec("c1", "srv1", "A1", "A2", True),
            CordSpec("c2", "srv1", "C1", "C1", False),
            CordSpec("d1", "srv2", "B1", "B2", True),
            CordSpec("d2", "srv2", "C2", "C2", False),
        ],
        transit="B2",
    )
    validate_spec(spec)
    locations = {c.cord_id: c.start for c in spec.cords}
    assert check_power_off(spec, locations, None, "PDU-A") is None

    # 先拔下停电 PDU 上的 c1（死线）
    locations["c1"] = None
    err = check_plug(spec, locations, "c1", "B2", frozenset(), "PDU-A")
    assert err is not None
    assert "停电状态" in err and "PDU-A" in err
    assert "PDU-B" in err and "1000" in err and "600" in err

    # 同一动作在全送电口径下给出旧版（不带停电前缀）超载信息
    err_on = check_plug(spec, locations, "c1", "B2", frozenset(), None)
    assert err_on is not None and "PDU-B" in err_on and "超过上限" in err_on


def test_off_pdu_sockets_still_count_as_occupied():
    """停电 PDU 上的插口仍按实际接线占用：插入口占用校验不看供电状态。"""
    spec = _happy_spec()
    # 给 happy 场景加一个空闲中转 A5（属停电 PDU-A），人为让 s1-moving 占上，
    # s2-moving 手持后想插同一中转口，必须因占用被拒。
    spec = ScenarioSpec(
        pdus=dict(spec.pdus),
        socket_pdu={**spec.socket_pdu, "A5": "PDU-A"},
        server_power=dict(spec.server_power),
        cords=list(spec.cords),
        transit="A5",
    )
    validate_spec(spec)
    locations = {c.cord_id: c.start for c in spec.cords}
    locations["s1-moving"] = "A5"  # 占用停电 PDU 的中转口
    locations["s2-moving"] = None
    err = check_plug(spec, locations, "s2-moving", "A5", frozenset(), "PDU-A")
    assert err is not None and "占用" in err and "A5" in err


def test_restore_overload_trap_engine_gate():
    p = trap_payload()
    spec = ScenarioSpec(
        pdus={x["pdu_id"]: x["limit_w"] for x in p["pdus"]},
        socket_pdu={s["socket_id"]: s["pdu_id"] for s in p["sockets"]},
        server_power=dict(p["server_power_w"]),
        cords=[CordSpec(**c) for c in p["cords"]],
        transit=p["transit_socket"],
    )
    validate_spec(spec)
    wired = {c.cord_id: c.start for c in spec.cords}
    wired["s1-moving"] = "A1"
    wired["s2-moving"] = "A2"
    # 停电期间这套接线合法（A 不得电，B=2000）
    assert pdu_loads(spec, wired, "PDU-A") == {"PDU-A": 0.0, "PDU-B": 2000.0}
    # 但立即送电会让 A=1000 > 600
    err = check_power_on(spec, wired, "PDU-A")
    assert err is not None
    assert "停电状态" in err and "PDU-A" in err
    assert "1000" in err and "600" in err
    # 纠正：s1-moving 改插中转 B5 后送电安全
    wired["s1-moving"] = "B5"
    assert check_power_on(spec, wired, "PDU-A") is None
    assert pdu_loads(spec, wired, None) == {"PDU-A": 500.0, "PDU-B": 1500.0}


# ---------------------------------------------------------------------------
# API 层：完整演练闭环
# ---------------------------------------------------------------------------

def test_openapi_exposes_power_endpoints():
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    assert "/scenarios/{scenario_id}/power-off" in paths
    assert "/scenarios/{scenario_id}/power-on" in paths
    assert "/scenarios/{scenario_id}/power" in paths


def test_happy_power_off_wiring_and_power_on_via_api():
    data = create(happy_payload())
    sid = data["scenario_id"]
    st = client.get(f"/scenarios/{sid}").json()
    assert st["power_state"] == "powered_on" and st["off_pdu"] is None
    assert st["pdu_loads_w"] == {"PDU-A": 800.0, "PDU-B": 800.0}

    # 1) 停 PDU-A
    resp = client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-A", "note": "检修票-1"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["state"]["power_state"] == "powered_off"
    assert body["state"]["off_pdu"] == "PDU-A"
    assert body["state"]["pdu_loads_w"] == {"PDU-A": 0.0, "PDU-B": 1600.0}
    assert body["state"]["all_servers_powered"] is True
    assert body["power_event"]["action"] == {"type": "power_off", "pdu_id": "PDU-A"}
    # 停电后重排的计划每步都在停电规则下合法
    assert len(body["plan"]) == 4
    for step in body["plan"]:
        assert step["within_limits"] and step["all_servers_powered"]

    # 2) 按计划逐步执行停电期间接线（advance 与手动规则一致）
    executed = 0
    while not client.get(f"/scenarios/{sid}").json()["goal_reached"]:
        r = client.post(f"/scenarios/{sid}/advance", json={"success": True})
        assert r.status_code == 200, r.text
        b = r.json()
        assert b["state"]["within_limits"] is True
        assert b["state"]["all_servers_powered"] is True
        assert b["state"]["pdu_loads_w"] == {"PDU-A": 0.0, "PDU-B": 1600.0}
        executed += 1
        assert executed <= 4
    assert executed == 4

    st = client.get(f"/scenarios/{sid}").json()
    assert st["locations"] == {
        "s1-moving": "A2", "s1-fixed": "B1", "s2-moving": "A4", "s2-fixed": "B2",
    }

    # 3) 送电：恢复后不超限，负载回到 800/800
    resp = client.post(f"/scenarios/{sid}/power-on")  # 无请求体也应可用
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["power_event"]["action"] == {"type": "power_on", "pdu_id": "PDU-A"}
    st = body["state"]
    assert st["power_state"] == "powered_on" and st["off_pdu"] is None
    assert st["pdu_loads_w"] == {"PDU-A": 800.0, "PDU-B": 800.0}
    assert st["within_limits"] is True and st["goal_reached"] is True

    # 历史包含停/送电事件
    actions = [h["action"] for h in st["history"]]
    assert {"type": "power_off", "pdu_id": "PDU-A"} in actions
    assert {"type": "power_on", "pdu_id": "PDU-A"} in actions

    # 重复送电被拒
    r = client.post(f"/scenarios/{sid}/power-on", json={})
    assert r.status_code == 409 and "无需重复送电" in r.json()["detail"]


def test_power_off_server_drop_rejection_leaves_scenario_unchanged():
    sid = create(single_pdu_payload())["scenario_id"]
    before = client.get(f"/scenarios/{sid}").json()

    r = client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-A"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "送电状态" in detail and "srv1" in detail and "掉电" in detail

    after = client.get(f"/scenarios/{sid}").json()
    assert after["power_state"] == "powered_on" and after["off_pdu"] is None
    assert after["locations"] == before["locations"]
    assert after["pdu_loads_w"] == before["pdu_loads_w"]
    assert len(after["history"]) == 0  # 被拒动作不写历史


def test_power_off_overload_rejection_names_pdu_and_state():
    sid = create(happy_payload())["scenario_id"]
    r = client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-B"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "送电状态" in detail
    assert "PDU-A" in detail and "1600" in detail and "1200" in detail
    # 场景照旧：仍全部送电、接线不变
    st = client.get(f"/scenarios/{sid}").json()
    assert st["off_pdu"] is None and st["power_state"] == "powered_on"
    assert st["locations"]["s1-moving"] == "A1"


def test_only_one_pdu_off_at_a_time():
    sid = create(happy_payload())["scenario_id"]
    assert client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-A"}).status_code == 200
    r = client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-B"})
    assert r.status_code == 409
    assert "PDU-A" in r.json()["detail"] and "只停一只" in r.json()["detail"]
    st = client.get(f"/scenarios/{sid}").json()
    assert st["off_pdu"] == "PDU-A"  # 没有切换到 B


def test_outage_manual_last_energized_unplug_rejected_but_other_safe_action_ok():
    sid = create(happy_payload())["scenario_id"]
    client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-A"})

    # 拔唯一得电的固定线 s1-fixed -> 409，说明停电状态 + srv1 掉电
    r = client.post(f"/scenarios/{sid}/actions", json={"type": "unplug", "cord": "s1-fixed"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "停电状态" in detail and "srv1" in detail
    assert "掉电" in detail or "断电" in detail
    st = client.get(f"/scenarios/{sid}").json()
    assert st["locations"]["s1-fixed"] == "B1" and st["off_pdu"] == "PDU-A"

    # 同一场景下别的安全手动动作（拔停电 PDU 上的死线）仍可执行
    r = client.post(f"/scenarios/{sid}/actions", json={"type": "unplug", "cord": "s1-moving"})
    assert r.status_code == 200, r.text
    assert r.json()["state"]["locations"]["s1-moving"] is None


def test_restore_overload_action_is_rejected_then_corrected_and_restored():
    """任务要求的自测：停电期间把线接到目标口后，送电会导致 PDU-A 超限。"""
    sid = create(trap_payload())["scenario_id"]
    assert client.post(f"/scenarios/{sid}/power-off", json={"pdu_id": "PDU-A"}).status_code == 200

    # 停电期间的四次手动拔插（与停电 BFS 计划同一路径）
    for action in [
        {"type": "unplug", "cord": "s1-moving"},
        {"type": "plug", "cord": "s1-moving", "socket": "A1"},
        {"type": "unplug", "cord": "s2-moving"},
        {"type": "plug", "cord": "s2-moving", "socket": "A2"},
    ]:
        r = client.post(f"/scenarios/{sid}/actions", json=action)
        assert r.status_code == 200, r.text
        assert r.json()["state"]["all_servers_powered"] is True

    st = client.get(f"/scenarios/{sid}").json()
    assert st["goal_reached"] is True
    assert st["pdu_loads_w"] == {"PDU-A": 0.0, "PDU-B": 2000.0}

    # 送电超限被拒：说清停电状态、哪只 PDU、实际/上限负载，且保持停电
    r = client.post(f"/scenarios/{sid}/power-on", json={})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "停电状态" in detail and "PDU-A" in detail
    assert "1000" in detail and "600" in detail
    st = client.get(f"/scenarios/{sid}").json()
    assert st["power_state"] == "powered_off" and st["off_pdu"] == "PDU-A"
    assert st["locations"]["s1-moving"] == "A1"

    # 纠正：把 s1-moving 从 A1 拔下，改插中转口 B5（停电期间合法）
    assert client.post(
        f"/scenarios/{sid}/actions", json={"type": "unplug", "cord": "s1-moving"}
    ).status_code == 200
    r = client.post(
        f"/scenarios/{sid}/actions", json={"type": "plug", "cord": "s1-moving", "socket": "B5"}
    )
    assert r.status_code == 200, r.text

    # 再次送电成功，负载安全
    r = client.post(f"/scenarios/{sid}/power-on", json={"note": "调整后送电"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["power_event"]["result"] == "success"
    st = body["state"]
    assert st["power_state"] == "powered_on" and st["off_pdu"] is None
    assert st["pdu_loads_w"] == {"PDU-A": 500.0, "PDU-B": 1500.0}
    assert st["within_limits"] is True and st["all_servers_powered"] is True
    assert st["locations"]["s1-moving"] == "B5"


def test_generic_power_endpoint_matches_named_endpoints():
    sid = create(happy_payload())["scenario_id"]
    r = client.post(f"/scenarios/{sid}/power", json={"action": "off", "pdu_id": "PDU-A"})
    assert r.status_code == 200 and r.json()["state"]["off_pdu"] == "PDU-A"
    r = client.post(f"/scenarios/{sid}/power", json={"action": "restore"})
    assert r.status_code == 200 and r.json()["state"]["power_state"] == "powered_on"

    r = client.post(f"/scenarios/{sid}/power", json={"action": "bogus"})
    assert r.status_code == 422 or r.status_code == 409


def test_power_endpoints_unknown_scenario_404():
    assert client.post("/scenarios/nope/power-off", json={"pdu_id": "PDU-A"}).status_code == 404
    assert client.post("/scenarios/nope/power-on", json={}).status_code == 404


def test_blocked_plan_first_step_still_allows_manual_safe_action():
    """原有关卡规则：场景无解时 advance 被拒，但手动安全动作不受影响。
    使用无中转的经典场景：初始即无可行规划；手动拔 s1-moving 合法。"""
    payload = {
        "pdus": [
            {"pdu_id": "PDU-A", "limit_w": 1000},
            {"pdu_id": "PDU-B", "limit_w": 1250},
        ],
        "sockets": [
            {"socket_id": "A1", "pdu_id": "PDU-A"},
            {"socket_id": "A2", "pdu_id": "PDU-A"},
            {"socket_id": "B1", "pdu_id": "PDU-B"},
            {"socket_id": "B2", "pdu_id": "PDU-B"},
            {"socket_id": "B3", "pdu_id": "PDU-B"},
            {"socket_id": "B4", "pdu_id": "PDU-B"},
        ],
        "server_power_w": {"srv1": 1000, "srv2": 500},
        "cords": [
            {"cord_id": "s1-moving", "server_id": "srv1", "start": "B1", "target": "B2", "moving": True},
            {"cord_id": "s1-fixed", "server_id": "srv1", "start": "B3", "target": "B3", "moving": False},
            {"cord_id": "s2-moving", "server_id": "srv2", "start": "A1", "target": "A2", "moving": True},
            {"cord_id": "s2-fixed", "server_id": "srv2", "start": "B4", "target": "B4", "moving": False},
        ],
        "transit_socket": None,
    }
    sid = create(payload)["scenario_id"]
    plan = client.get(f"/scenarios/{sid}/plan").json()
    assert plan["solvable"] is False

    # 计划首步都没有，advance 拒绝并提示可手动操作
    r = client.post(f"/scenarios/{sid}/advance", json={"success": True})
    assert r.status_code == 409 and "/actions" in r.json()["detail"]

    # 手动拔 s1-moving（B 故障转移后 B=750<=1250）安全，接受并重排
    r = client.post(f"/scenarios/{sid}/actions", json={"type": "unplug", "cord": "s1-moving"})
    assert r.status_code == 200, r.text
    assert r.json()["state"]["locations"]["s1-moving"] is None
    assert r.json()["state"]["within_limits"] is True
