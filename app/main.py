"""PDU 改线本地演练 FastAPI 服务。

启动后访问 http://localhost:8000/docs 即可在 Swagger UI 中演示完整改线流程：
创建场景 -> 查看规划 -> 逐步执行（可回报插入失败）-> 系统按实际接线重排。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .planner import (
    CordSpec,
    ScenarioSpec,
    ValidationError,
    check_plug,
    check_power_off,
    check_power_on,
    check_unplug,
    cord_contribution,
    energized_cord_ids,
    make_plan,
    pdu_loads,
    validate_spec,
)

app = FastAPI(
    title="机柜双电源改线演练 API（含停送电检修）",
    version="1.1.0",
    description=(
        "录入 PDU 功率上限、服务器功率、当前接线与目标插口（可选一个空闲中转口），"
        "获取逐步拔插顺序及每步 PDU 负载；支持逐步回报成败，插入失败后按实际接线重新规划。\n\n"
        "停送电检修流程：先用 `POST /scenarios/{id}/power-off` 停一只 PDU（同一时间只停一只；"
        "停电 PDU 插口仍按实际接线占用但不给电，负载按实际得电线路分摊），"
        "停电期间用 `advance` 或 `/actions` 接线，再用 `POST /scenarios/{id}/power-on` 送电；"
        "停电、每次拔插后与送电后都强制所有服务器有电、所有 PDU 不超限，"
        "拒绝信息会说明当前停电/送电状态以及哪台掉电或哪只 PDU 超载。"
    ),
)


# ---------------------------------------------------------------------------
# 请求 / 响应模型
# ---------------------------------------------------------------------------

class PDUIn(BaseModel):
    pdu_id: str = Field(..., description="PDU 标识", examples=["PDU-A"])
    limit_w: float = Field(..., gt=0, description="功率上限（瓦）", examples=[3000])


class SocketIn(BaseModel):
    socket_id: str = Field(..., description="插口标识（全局唯一）", examples=["A1"])
    pdu_id: str = Field(..., description="所属 PDU", examples=["PDU-A"])


class CordIn(BaseModel):
    cord_id: str = Field(..., description="电源线标识", examples=["s1-moving"])
    server_id: str = Field(..., description="所属服务器", examples=["srv1"])
    start: str = Field(..., description="当前插口", examples=["A1"])
    target: str = Field(..., description="目标插口（不移动的线填与当前相同）", examples=["B2"])
    moving: bool = Field(..., description="本次演练是否移动该线；每台服务器恰好一条为 true")


class ScenarioIn(BaseModel):
    pdus: list[PDUIn] = Field(..., min_length=1)
    sockets: list[SocketIn] = Field(..., min_length=1)
    server_power_w: dict[str, float] = Field(
        ..., description="服务器功率（瓦），双路均分；最多 4 台", examples=[{"srv1": 2000, "srv2": 2000}]
    )
    cords: list[CordIn] = Field(..., min_length=1)
    transit_socket: Optional[str] = Field(
        None, description="可选的空闲中转口，移动中的线可临时插入", examples=["A3"]
    )


class ActionIn(BaseModel):
    type: str = Field(..., description="动作类型", pattern="^(unplug|plug)$", examples=["plug"])
    cord: str = Field(..., description="电源线标识", examples=["s1-moving"])
    socket: Optional[str] = Field(None, description="插入动作的目标插口；拔线动作留空", examples=["B2"])


class AdvanceIn(BaseModel):
    success: bool = Field(
        ..., description="现场执行结果。false 表示插入失败（线仍未接上）或拔线失败（线仍在原位）"
    )
    note: Optional[str] = Field(None, description="可选备注", examples=["插口簧片松动，插不进去"])


class ClearBlockIn(BaseModel):
    socket_id: str = Field(..., description="解除不可用标记的插口", examples=["B2"])


class PowerOffIn(BaseModel):
    pdu_id: str = Field(..., description="要停电的 PDU 标识；每个场景同一时间只停一只", examples=["PDU-A"])
    note: Optional[str] = Field(None, description="可选备注（如检修票号）", examples=["检修票 PDM-01"])


class PowerOnIn(BaseModel):
    note: Optional[str] = Field(None, description="可选备注", examples=["接线完成，恢复供电"])


class PowerActionIn(BaseModel):
    """通用停送电入口（/power）的请求体；与 /power-off、/power-on 等价。"""

    action: str = Field(
        ...,
        description="停送电动作：off/stop/power_off=停电，on/start/power_on/restore=送电",
        examples=["off"],
    )
    pdu_id: Optional[str] = Field(None, description="停电时必填的 PDU 标识；送电可留空", examples=["PDU-A"])
    note: Optional[str] = Field(None, description="可选备注")


# ---------------------------------------------------------------------------
# 内存存储（本地演练单进程足够；带异步锁防并发写）
# ---------------------------------------------------------------------------

class ScenarioStore:
    def __init__(self) -> None:
        self._data: dict[str, dict] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def lock_for(self, scenario_id: str) -> asyncio.Lock:
        if scenario_id not in self._locks:
            self._locks[scenario_id] = asyncio.Lock()
        return self._locks[scenario_id]

    def put(self, scenario_id: str, record: dict) -> None:
        self._data[scenario_id] = record

    def get(self, scenario_id: str) -> dict:
        record = self._data.get(scenario_id)
        if record is None:
            raise HTTPException(status_code=404, detail=f"场景 {scenario_id} 不存在。")
        return record


store = ScenarioStore()


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def _build_spec(payload: ScenarioIn) -> ScenarioSpec:
    pdu_ids = [p.pdu_id for p in payload.pdus]
    if len(set(pdu_ids)) != len(pdu_ids):
        raise ValidationError("PDU 标识重复。")
    socket_ids = [s.socket_id for s in payload.sockets]
    if len(set(socket_ids)) != len(socket_ids):
        raise ValidationError("插口标识重复。")
    cord_ids = [c.cord_id for c in payload.cords]
    if len(set(cord_ids)) != len(cord_ids):
        raise ValidationError("电源线标识重复。")

    spec = ScenarioSpec(
        pdus={p.pdu_id: p.limit_w for p in payload.pdus},
        socket_pdu={s.socket_id: s.pdu_id for s in payload.sockets},
        server_power=dict(payload.server_power_w),
        cords=[
            CordSpec(
                cord_id=c.cord_id,
                server_id=c.server_id,
                start=c.start,
                target=c.target,
                moving=c.moving,
            )
            for c in payload.cords
        ],
        transit=payload.transit_socket,
    )
    validate_spec(spec)
    return spec


def _server_status(spec: ScenarioSpec, record: dict) -> list[dict]:
    """每台服务器的实际得电情况（停电 PDU 上的线不计入得电线路）。"""
    locations = record["locations"]
    off_pdu = record.get("off_pdu")
    statuses = []
    for server_id, power in spec.server_power.items():
        energized = energized_cord_ids(spec, server_id, locations, off_pdu)
        supplied = sum(
            cord_contribution(spec, cid, locations, off_pdu)
            for cid in spec.server_cords[server_id]
        )
        supply_pdus = sorted({spec.socket_pdu[locations[cid]] for cid in energized})
        statuses.append(
            {
                "server_id": server_id,
                "power_w": power,
                "powered": bool(energized),
                "energized_cords": energized,
                "de_energized_cords": [
                    cid for cid in spec.server_cords[server_id] if cid not in energized
                ],
                "supply_pdu_ids": supply_pdus,
                "supplied_load_w": round(supplied, 6),
            }
        )
    return statuses


def _snapshot(record: dict) -> dict:
    spec: ScenarioSpec = record["spec"]
    locations = record["locations"]
    off_pdu = record.get("off_pdu")
    loads = pdu_loads(spec, locations, off_pdu)
    servers = _server_status(spec, record)
    return {
        "scenario_id": record["id"],
        # 供电状态：powered_on=全部送电；powered_off=有一只 PDU 停电
        "power_state": "powered_off" if off_pdu is not None else "powered_on",
        "off_pdu": off_pdu,
        "powered_off_pdu": off_pdu,  # 语义化别名
        "powered_pdu_ids": [pdu_id for pdu_id in spec.pdus if pdu_id != off_pdu],
        "all_servers_powered": all(s["powered"] for s in servers),
        "servers": servers,
        "transit_socket": spec.transit,
        "blocked_sockets": sorted(record["blocked"]),
        "locations": dict(locations),
        "pdu_loads_w": {pdu: round(w, 6) for pdu, w in loads.items()},
        "pdu_limits_w": dict(spec.pdus),
        "within_limits": all(loads[p] <= spec.pdus[p] + 1e-9 for p in spec.pdus),
        "goal_reached": all(
            locations[c.cord_id] is not None and (not c.moving or locations[c.cord_id] == c.target)
            for c in spec.cords
        ),
        "history": list(record["history"]),
    }


def _replan(record: dict) -> dict:
    spec: ScenarioSpec = record["spec"]
    blocked = frozenset(record["blocked"])
    off_pdu = record.get("off_pdu")
    steps, blockers = make_plan(spec, record["locations"], blocked, off_pdu)
    record["plan"] = steps
    record["blockers"] = blockers
    return {
        "solvable": blockers is None,
        "plan": steps,
        "blockers": blockers or [],
        "state": _snapshot(record),
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@app.post("/scenarios", status_code=201, tags=["场景"])
def create_scenario(payload: ScenarioIn):
    """录入演练场景并立即给出首次规划。"""
    try:
        spec = _build_spec(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    scenario_id = uuid.uuid4().hex[:12]
    locations = {c.cord_id: c.start for c in spec.cords}
    record = {
        "id": scenario_id,
        "spec": spec,
        "locations": locations,
        "blocked": set(),
        "off_pdu": None,  # 当前停电的 PDU；None 表示全部送电，同一时间至多一只
        "history": [],
        "plan": [],
        "blockers": None,
    }
    store.put(scenario_id, record)
    result = _replan(record)
    result["scenario_id"] = scenario_id
    return result


@app.get("/scenarios/{scenario_id}", tags=["场景"])
def get_scenario(scenario_id: str):
    """查看当前实际接线、PDU 负载与执行历史。"""
    return _snapshot(store.get(scenario_id))


@app.get("/scenarios/{scenario_id}/plan", tags=["规划"])
def get_plan(scenario_id: str):
    """查看当前规划（若此前插入失败，已是重排后的方案）。"""
    record = store.get(scenario_id)
    return {
        "solvable": record["blockers"] is None,
        "plan": record["plan"],
        "blockers": record["blockers"] or [],
    }


@app.post("/scenarios/{scenario_id}/replan", tags=["规划"])
async def replan(scenario_id: str):
    """按当前实际接线与插口标记重新规划。"""
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        return _replan(record)


@app.post("/scenarios/{scenario_id}/advance", tags=["逐步执行"])
async def advance(scenario_id: str, payload: AdvanceIn):
    """执行规划中的下一步并回报成败。

    * success=true：应用该动作，推进到下一步。
    * success=false 且下一步是插入：线保持拔下状态，目标插口标记为不可用，
      按实际接线重新规划。
    * success=false 且下一步是拔线：接线不变，直接重新规划。
    """
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        plan = record["plan"]
        if record["blockers"] is not None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "当前规划已受阻（无可行顺序），advance 不再执行首步；"
                    "但仍可调用 /actions 手动执行安全拔插、/power-off 或 /power-on 切换供电状态、"
                    "或 /clear-block 解除插口标记，系统会按实际状态重新校验与规划。"
                ),
            )
        if not plan:
            raise HTTPException(status_code=409, detail="规划已全部执行完毕，没有下一步。")

        step = plan[0]
        action = step["action"]
        spec: ScenarioSpec = record["spec"]
        off_pdu = record.get("off_pdu")

        if payload.success:
            if action["type"] == "unplug":
                err = check_unplug(spec, record["locations"], action["cord"], off_pdu)
            else:
                err = check_plug(
                    spec,
                    record["locations"],
                    action["cord"],
                    action["socket"],
                    frozenset(record["blocked"]),
                    off_pdu,
                )
            if err is not None:
                raise HTTPException(status_code=409, detail=f"动作已不再合法（接线或供电状态可能已被手动改动）：{err}")
            if action["type"] == "unplug":
                record["locations"][action["cord"]] = None
            else:
                record["locations"][action["cord"]] = action["socket"]
            record["history"].append(
                {
                    "index": len(record["history"]) + 1,
                    "action": action,
                    "result": "success",
                    "note": payload.note,
                    "pdu_loads_w": {
                        pdu: round(w, 6) for pdu, w in pdu_loads(spec, record["locations"], record.get("off_pdu")).items()
                    },
                }
            )
            replan_result = _replan(record)
            replan_result["executed"] = record["history"][-1]
            return replan_result

        # ---- 失败回报 ----
        if action["type"] == "plug":
            # 线仍未接上：locations 中本来就是 None，保持不变；标记插口
            record["blocked"].add(action["socket"])
            fail_record = {
                "index": len(record["history"]) + 1,
                "action": action,
                "result": "failed_plug",
                "note": payload.note or "插入失败，线保持拔下状态",
                "pdu_loads_w": {
                    pdu: round(w, 6) for pdu, w in pdu_loads(spec, record["locations"], record.get("off_pdu")).items()
                },
            }
        else:
            # 拔线失败：线仍在原插口，接线不变
            fail_record = {
                "index": len(record["history"]) + 1,
                "action": action,
                "result": "failed_unplug",
                "note": payload.note or "拔线失败，线保持原位",
                "pdu_loads_w": {
                    pdu: round(w, 6) for pdu, w in pdu_loads(spec, record["locations"], record.get("off_pdu")).items()
                },
            }
        record["history"].append(fail_record)
        replan_result = _replan(record)
        replan_result["executed"] = fail_record
        return replan_result


@app.post("/scenarios/{scenario_id}/actions", tags=["手动操作"])
async def manual_action(scenario_id: str, payload: ActionIn):
    """手动施加一个拔/插动作（便于模拟现场偏离），随后自动重排。"""
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        spec: ScenarioSpec = record["spec"]
        blocked = frozenset(record["blocked"])
        off_pdu = record.get("off_pdu")
        if payload.type == "unplug":
            err = check_unplug(spec, record["locations"], payload.cord, off_pdu)
        else:
            if not payload.socket:
                raise HTTPException(status_code=422, detail="插入动作必须提供 socket。")
            err = check_plug(
                spec, record["locations"], payload.cord, payload.socket, blocked, off_pdu
            )
        if err is not None:
            # 拒绝时状态不做任何修改：check_* 只在假想状态上计算。
            raise HTTPException(status_code=409, detail=err)

        if payload.type == "unplug":
            record["locations"][payload.cord] = None
        else:
            record["locations"][payload.cord] = payload.socket  # type: ignore[assignment]
        record["history"].append(
            {
                "index": len(record["history"]) + 1,
                "action": payload.model_dump(exclude_none=True),
                "result": "manual",
                "pdu_loads_w": {
                    pdu: round(w, 6) for pdu, w in pdu_loads(spec, record["locations"], record.get("off_pdu")).items()
                },
            }
        )
        return _replan(record)


@app.post("/scenarios/{scenario_id}/clear-block", tags=["故障管理"])
async def clear_block(scenario_id: str, payload: ClearBlockIn):
    """解除某插口的插入失败标记，然后重新规划。"""
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        if payload.socket_id not in record["blocked"]:
            raise HTTPException(status_code=404, detail=f"插口 {payload.socket_id} 没有不可用标记。")
        record["blocked"].discard(payload.socket_id)
        return _replan(record)


# ---------------------------------------------------------------------------
# 停送电（停电检修）
# ---------------------------------------------------------------------------

def _record_power_event(record: dict, action: dict, result: str, note: str) -> dict:
    """把一次停/送电记入历史，并附动作后实际供电负载。"""
    spec: ScenarioSpec = record["spec"]
    event = {
        "index": len(record["history"]) + 1,
        "action": action,
        "result": result,
        "note": note,
        "pdu_loads_w": {
            pdu: round(w, 6)
            for pdu, w in pdu_loads(spec, record["locations"], record.get("off_pdu")).items()
        },
    }
    record["history"].append(event)
    return event


def _do_power_off(record: dict, pdu_id: str, note: Optional[str]) -> dict:
    """在已持锁的前提下执行停电；校验失败抛 409 且不改动场景。"""
    spec: ScenarioSpec = record["spec"]
    err = check_power_off(spec, record["locations"], record.get("off_pdu"), pdu_id)
    if err is not None:
        raise HTTPException(status_code=409, detail=err)
    record["off_pdu"] = pdu_id
    event = _record_power_event(
        record,
        {"type": "power_off", "pdu_id": pdu_id},
        "success",
        note or f"停 {pdu_id}，进入停电检修状态（插口仍按实际接线占用）",
    )
    result = _replan(record)  # 按停电状态重排，保证计划步骤在当前供电下合法
    result["power_event"] = event
    return result


def _do_power_on(record: dict, note: Optional[str]) -> dict:
    """在已持锁的前提下恢复送电；校验失败抛 409 且保持停电状态。"""
    off_pdu = record.get("off_pdu")
    spec: ScenarioSpec = record["spec"]
    err = check_power_on(spec, record["locations"], off_pdu)
    if err is not None:
        raise HTTPException(status_code=409, detail=err)
    record["off_pdu"] = None
    event = _record_power_event(
        record,
        {"type": "power_on", "pdu_id": off_pdu},
        "success",
        note or f"{off_pdu} 接线完成，恢复送电",
    )
    result = _replan(record)  # 送电后按实际接线继续规划改线
    result["power_event"] = event
    return result


@app.post("/scenarios/{scenario_id}/power-off", tags=["停送电"], summary="停一只 PDU，开始停电检修")
async def power_off(scenario_id: str, payload: PowerOffIn):
    """停掉指定的一只 PDU（每个场景同一时间只停一只）。

    停电后该 PDU 的插口仍按实际接线占用，但不给电；负载按各服务器
    **实际得电线路**分摊。若停电会导致某台服务器掉电、或某只供电 PDU
    超载，返回 409 并说明原因，场景原样不变。成功后按停电状态重排计划。
    """
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        return _do_power_off(record, payload.pdu_id, payload.note)


@app.post("/scenarios/{scenario_id}/power-on", tags=["停送电"], summary="恢复送电，随后按实际接线继续改线")
async def power_on(scenario_id: str, payload: Optional[PowerOnIn] = None):
    """恢复此前停电 PDU 的供电。

    送电后按实际接线重算负载；若恢复供电会使某只 PDU 超限，返回 409
    并给出超载 PDU 与负载，PDU 保持停电、接线不变，可继续手动调整后重试。
    """
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        return _do_power_on(record, payload.note if payload is not None else None)


@app.post("/scenarios/{scenario_id}/power", tags=["停送电"], summary="通用停送电入口（action=off/on）")
async def power_action(scenario_id: str, payload: PowerActionIn):
    """与 /power-off、/power-on 等价的通用入口，便于脚本统一调用。"""
    record = store.get(scenario_id)
    async with store.lock_for(scenario_id):
        action = payload.action.lower()
        if action in {"off", "stop", "power_off", "poweroff"}:
            if not payload.pdu_id:
                raise HTTPException(status_code=422, detail="停电动作必须在 pdu_id 中指定要停的 PDU。")
            return _do_power_off(record, payload.pdu_id, payload.note)
        if action in {"on", "start", "power_on", "poweron", "restore"}:
            return _do_power_on(record, payload.note)
        raise HTTPException(status_code=422, detail=f"未知停送电动作 {payload.action!r}，应为 off 或 on。")


@app.get("/health", tags=["运维"])
def health():
    return {"status": "ok"}
