"""PDU 改线规划引擎（纯函数，不依赖 FastAPI，便于单元测试）。

业务规则
--------
* 一柜最多 4 台双电源服务器，每台两条电源线，演练中只移动其中一条。
* 双路均分服务器功率：两条线都在位时每根承担 power/2；拔下一路后，
  剩余一路承担全额 power。
* 每个插口最多一根线；每个动作后重新计算全部 PDU 负载，任一 PDU
  超过功率上限即非法。
* 每台服务器至少保留一条得电线路（不允许所有线都不得电导致断电）。
* 移动中的线只允许插入自己的目标插口，或用户指定的那一个空闲中转口。
* 插入失败按“线仍未接上”处理，调用方携带实际接线重新规划。

停送电（停电检修演练）
----------------------
* 每个场景同一时间最多一只 PDU 停电（``off_pdu`` 为其 id，或 None
  表示全部送电）。停送电是显式动作，由 ``check_power_off`` /
  ``check_power_on`` 校验。
* 停电 PDU 上的插口仍按实际接线计占用（插口唯一性与插入口校验照常），
  但该 PDU 不给电：其上的线负载记 0，服务器功率改按**实际得电线路**
  重新分摊（一条线在停电 PDU 上、另一条在供电 PDU 上时，供电侧承担
  全额）。
* 停电当时、停电期间每次拔插之后、恢复送电之后，都必须满足：每台
  服务器至少一条得电线路，且所有 PDU 实际负载不超过上限。
* 所有校验函数都接受 ``off_pdu`` 关键字参数；默认 None 与旧版全送电
  行为完全一致。拒绝信息说明当前处于停电还是送电状态；校验不修改
  传入的状态。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Optional

EPS = 1e-9

# 功率状态标签：用于拒绝信息中说明当前处于停电还是送电状态。
def power_state_label(off_pdu: Optional[str]) -> str:
    if off_pdu is None:
        return "送电状态（全部 PDU 均在供电）"
    return f"停电状态（{off_pdu} 已停电，其余 PDU 正常供电）"


class ValidationError(ValueError):
    """录入数据不合法。"""


@dataclass(frozen=True)
class CordSpec:
    cord_id: str
    server_id: str
    start: str
    target: str
    moving: bool


@dataclass(frozen=True)
class ScenarioSpec:
    pdus: dict[str, float]                 # pdu_id -> 功率上限
    socket_pdu: dict[str, str]             # socket_id -> pdu_id
    server_power: dict[str, float]         # server_id -> 功率
    cords: list[CordSpec]
    transit: Optional[str] = None
    max_servers: int = 4

    # ---- 索引（post_init 构建） ----
    cord_index: dict[str, CordSpec] = field(default_factory=dict, compare=False)
    server_cords: dict[str, list[str]] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        index = {c.cord_id: c for c in self.cords}
        grouped: dict[str, list[str]] = {}
        for c in self.cords:
            grouped.setdefault(c.server_id, []).append(c.cord_id)
        object.__setattr__(self, "cord_index", index)
        object.__setattr__(self, "server_cords", grouped)


# ---------------------------------------------------------------------------
# 录入校验
# ---------------------------------------------------------------------------

def validate_spec(spec: ScenarioSpec) -> None:
    if not spec.pdus:
        raise ValidationError("至少需要一个 PDU。")
    if any(v < 0 for v in spec.pdus.values()):
        raise ValidationError("PDU 功率上限不能为负。")
    if not spec.socket_pdu:
        raise ValidationError("至少需要一个插口。")
    for socket_id, pdu_id in spec.socket_pdu.items():
        if pdu_id not in spec.pdus:
            raise ValidationError(f"插口 {socket_id} 引用了不存在的 PDU {pdu_id}。")
    if not spec.server_power:
        raise ValidationError("至少需要一台服务器。")
    if len(spec.server_power) > spec.max_servers:
        raise ValidationError(f"最多演练 {spec.max_servers} 台服务器，当前 {len(spec.server_power)} 台。")
    if any(v <= 0 for v in spec.server_power.values()):
        raise ValidationError("服务器功率必须为正数。")
    if not spec.cords:
        raise ValidationError("至少需要一条电源线。")

    seen_starts: set[str] = set()
    moving_count: dict[str, int] = {}
    for cord in spec.cords:
        if cord.server_id not in spec.server_power:
            raise ValidationError(f"电源线 {cord.cord_id} 引用了不存在的服务器 {cord.server_id}。")
        for label, socket_id in (("当前插口", cord.start), ("目标插口", cord.target)):
            if socket_id not in spec.socket_pdu:
                raise ValidationError(f"电源线 {cord.cord_id} 的{label} {socket_id} 不存在。")
        if cord.start in seen_starts:
            raise ValidationError(f"插口 {cord.start} 上接了多根线，一个插口只能接一根线。")
        seen_starts.add(cord.start)
        moving_count[cord.server_id] = moving_count.get(cord.server_id, 0) + (1 if cord.moving else 0)

    for server_id, cord_ids in spec.server_cords.items():
        if len(cord_ids) != 2:
            raise ValidationError(f"服务器 {server_id} 必须有且仅有两条电源线，当前 {len(cord_ids)} 条。")
        if moving_count.get(server_id, 0) != 1:
            raise ValidationError(f"服务器 {server_id} 必须恰好有一条待移动的电源线，当前 {moving_count.get(server_id, 0)} 条。")

    if spec.transit is not None:
        if spec.transit not in spec.socket_pdu:
            raise ValidationError(f"中转口 {spec.transit} 不存在。")
        if spec.transit in seen_starts:
            raise ValidationError(f"中转口 {spec.transit} 必须是空闲插口，但当前已有接线。")

    # 初始状态本身必须满足容量约束，否则无解且起点就违规。
    initial = {c.cord_id: c.start for c in spec.cords}
    overloads = _overloaded_pdus(spec, initial, frozenset())
    if overloads:
        detail = "; ".join(f"{pdu} 负载 {load:g} > 上限 {spec.pdus[pdu]:g}" for pdu, load in overloads)
        raise ValidationError(f"初始接线已超出 PDU 上限：{detail}。")


# ---------------------------------------------------------------------------
# 负载计算
# ---------------------------------------------------------------------------

def socket_is_energized(spec: ScenarioSpec, socket_id: Optional[str], off_pdu: Optional[str] = None) -> bool:
    """插口当前是否得电：None（手持）不算；停电 PDU 上的插口不得电。"""
    if socket_id is None:
        return False
    if off_pdu is not None and spec.socket_pdu[socket_id] == off_pdu:
        return False
    return True


def energized_cord_ids(
    spec: ScenarioSpec,
    server_id: str,
    locations: dict[str, str],
    off_pdu: Optional[str] = None,
) -> list[str]:
    """某台服务器当前真正得电的电源线（插在供电 PDU 的插口上）。"""
    return [
        cid
        for cid in spec.server_cords[server_id]
        if socket_is_energized(spec, locations.get(cid), off_pdu)
    ]


def unpowered_servers(
    spec: ScenarioSpec,
    locations: dict[str, str],
    off_pdu: Optional[str] = None,
) -> list[str]:
    """返回当前没有任何得电线路的服务器 id（即会掉电的服务器）。"""
    return [
        server_id
        for server_id in spec.server_power
        if not energized_cord_ids(spec, server_id, locations, off_pdu)
    ]


def cord_contribution(
    spec: ScenarioSpec,
    cord_id: str,
    locations: dict[str, str],
    off_pdu: Optional[str] = None,
) -> float:
    """单根线在当前接线与供电状态下承担的功率。

    功率按该服务器**实际得电**的线路数均分：两根都得电各承担一半；
    只剩一根得电则承担全额；线本身在停电 PDU 上或被拔下时贡献 0。
    """
    cord = spec.cord_index[cord_id]
    socket_id = locations.get(cord_id)
    if not socket_is_energized(spec, socket_id, off_pdu):
        return 0.0
    power = spec.server_power[cord.server_id]
    energized = energized_cord_ids(spec, cord.server_id, locations, off_pdu)
    if not energized:
        return 0.0  # 非法状态，正常动作校验不会到达
    return power / len(energized)


def pdu_loads(
    spec: ScenarioSpec,
    locations: dict[str, str],
    off_pdu: Optional[str] = None,
) -> dict[str, float]:
    """计算每个 PDU 的当前实际供电负载。

    停电 PDU 上的线仍在接线中（占用插口）但不给电，故该 PDU 负载为 0；
    其余 PDU 按实际得电线路分摊。返回所有 PDU 的负载（无负载记 0）。
    """
    loads = {pdu_id: 0.0 for pdu_id in spec.pdus}
    for cord_id, socket_id in locations.items():
        if socket_id is None:
            continue
        pdu_id = spec.socket_pdu[socket_id]
        if off_pdu is not None and pdu_id == off_pdu:
            continue  # 停电 PDU：接线保留、占用保留，但不供电
        loads[pdu_id] += cord_contribution(spec, cord_id, locations, off_pdu)
    return loads


def _overloaded_pdus(
    spec: ScenarioSpec,
    locations: dict[str, str],
    blocked: frozenset[str],
    off_pdu: Optional[str] = None,
):
    """返回超载的 (pdu_id, 实际负载) 列表；blocked 插口不允许插入。"""
    loads = pdu_loads(spec, locations, off_pdu)
    return [
        (pdu_id, load)
        for pdu_id, load in loads.items()
        if load > spec.pdus[pdu_id] + EPS
    ]


def _overload_detail(spec: ScenarioSpec, overloads: list[tuple[str, float]]) -> str:
    return "；".join(
        f"{pdu_id} 实际负载将达到 {load:g}W，超过上限 {spec.pdus[pdu_id]:g}W"
        for pdu_id, load in overloads
    )


def describe_server_wiring(
    spec: ScenarioSpec,
    server_id: str,
    locations: dict[str, str],
    off_pdu: Optional[str] = None,
) -> str:
    """人类可读地描述一台服务器两根线的当前位置与供电归属（用于拒绝信息）。"""
    bits: list[str] = []
    for cid in spec.server_cords[server_id]:
        socket_id = locations.get(cid)
        if socket_id is None:
            bits.append(f"电源线 {cid} 已拔下（手持，未接插口）")
            continue
        pdu_id = spec.socket_pdu[socket_id]
        if off_pdu is not None and pdu_id == off_pdu:
            where = f"插口 {socket_id}（{pdu_id} 已停电，该线不得电）"
        else:
            where = f"插口 {socket_id}（{pdu_id} 供电中）"
        bits.append(f"电源线 {cid} 插在{where}")
    return "；".join(bits)


# ---------------------------------------------------------------------------
# 动作合法性
# ---------------------------------------------------------------------------

def check_unplug(
    spec: ScenarioSpec,
    locations: dict[str, str],
    cord_id: str,
    off_pdu: Optional[str] = None,
) -> Optional[str]:
    """校验拔线动作；返回 None 表示合法，否则返回中文拒绝原因。

    校验基于“动作后的假想状态”：服务器仍须至少有一条得电线路，
    且各 PDU 实际负载不超限。全程不修改 locations。
    """
    cord = spec.cord_index.get(cord_id)
    if cord is None:
        return f"电源线 {cord_id} 不存在。"
    if locations.get(cord_id) is None:
        return f"电源线 {cord_id} 已经处于拔下状态。"

    state_label = power_state_label(off_pdu)
    trial = dict(locations)
    trial[cord_id] = None

    dead = unpowered_servers(spec, trial, off_pdu)
    if cord.server_id in dead:
        return (
            f"当前处于{state_label}；拔下 {cord_id} 后，服务器 {cord.server_id} "
            f"将没有任何得电线路（{describe_server_wiring(spec, cord.server_id, trial, off_pdu)}），"
            "该服务器会掉电（断电）。动作已拒绝，场景接线与供电状态保持不变。"
        )

    overloads = _overloaded_pdus(spec, trial, frozenset(), off_pdu)
    if overloads:
        pdu_id, load = overloads[0]
        if off_pdu is None:
            # 全送电时的经典故障转移措辞（保持与既有诊断/测试兼容）。
            return (
                f"拔下 {cord_id} 后，同机另一路承担全额功率，PDU {pdu_id} "
                f"负载将达到 {load:g}W，超过上限 {spec.pdus[pdu_id]:g}W。"
            )
        return (
            f"当前处于{state_label}；拔下 {cord_id} 后按实际得电线路重新分摊负载，"
            f"{_overload_detail(spec, overloads)}。动作已拒绝，场景接线与停电状态保持不变。"
        )
    return None


def check_plug(
    spec: ScenarioSpec,
    locations: dict[str, str],
    cord_id: str,
    socket_id: str,
    blocked: frozenset[str] = frozenset(),
    off_pdu: Optional[str] = None,
) -> Optional[str]:
    cord = spec.cord_index.get(cord_id)
    if cord is None:
        return f"电源线 {cord_id} 不存在。"
    if locations.get(cord_id) is not None:
        return f"电源线 {cord_id} 仍插在 {locations[cord_id]}，需先拔下才能插入。"
    if socket_id not in spec.socket_pdu:
        return f"插口 {socket_id} 不存在。"
    if socket_id in blocked:
        return f"插口 {socket_id} 此前插入失败被标记为不可用，需先解除标记。"
    if not cord.moving:
        return f"电源线 {cord_id} 不在本次演练的移动范围内。"
    allowed = {cord.target}
    if spec.transit is not None:
        allowed.add(spec.transit)
    if socket_id not in allowed:
        return (
            f"移动中的 {cord_id} 只能插入目标插口 {cord.target}"
            + (f" 或中转口 {spec.transit}。" if spec.transit is not None else "，未配置中转口。")
        )
    # 占用判断按实际接线：停电 PDU 上的插口同样被占用。
    occupant = next((cid for cid, sock in locations.items() if sock == socket_id), None)
    if occupant is not None:
        return f"插口 {socket_id} 已被电源线 {occupant} 占用（停电 PDU 上的插口也按实际接线计占用）。"
    trial = dict(locations)
    trial[cord_id] = socket_id
    overloads = _overloaded_pdus(spec, trial, blocked, off_pdu)
    if overloads:
        if off_pdu is None:
            pdu_id, load = overloads[0]
            return (
                f"将 {cord_id} 插入 {socket_id} 后 PDU {pdu_id} 负载将达到 {load:g}W，"
                f"超过上限 {spec.pdus[pdu_id]:g}W。"
            )
        return (
            f"当前处于{power_state_label(off_pdu)}；将 {cord_id} 插入 {socket_id} 后，"
            f"按实际得电线路分摊负载，{_overload_detail(spec, overloads)}。"
            "动作已拒绝，场景接线与停电状态保持不变。"
        )
    return None


def _legal_actions(
    spec: ScenarioSpec,
    locations: dict[str, str],
    blocked: frozenset[str],
    off_pdu: Optional[str] = None,
):
    """生成合法后继动作，顺序固定以保证结果确定：先拔后插、目标优先于中转。"""
    actions = []
    # 拔：只拔本次待移动的线，按线 ID 排序
    for cord_id in sorted(spec.cord_index):
        cord = spec.cord_index[cord_id]
        if not cord.moving:
            continue
        if locations.get(cord_id) is None:
            continue
        if check_unplug(spec, locations, cord_id, off_pdu) is None:
            actions.append({"type": "unplug", "cord": cord_id})
    # 插：目标插口优先，其次中转口
    for cord_id in sorted(cid for cid, sock in locations.items() if sock is None):
        cord = spec.cord_index[cord_id]
        candidates = [cord.target]
        if spec.transit is not None and spec.transit != cord.target:
            candidates.append(spec.transit)
        for socket_id in candidates:
            if check_plug(spec, locations, cord_id, socket_id, blocked, off_pdu) is None:
                actions.append({"type": "plug", "cord": cord_id, "socket": socket_id})
    return actions


def _apply(locations: dict[str, str], action: dict) -> dict[str, str]:
    nxt = dict(locations)
    if action["type"] == "unplug":
        nxt[action["cord"]] = None
    else:
        nxt[action["cord"]] = action["socket"]
    return nxt


def _is_goal(spec: ScenarioSpec, locations: dict[str, str]) -> bool:
    return all(
        locations[c.cord_id] is not None
        and (not c.moving or locations[c.cord_id] == c.target)
        for c in spec.cords
    )


def _state_key(locations: dict[str, str]) -> tuple:
    return tuple(sorted((cid, sock if sock is not None else "") for cid, sock in locations.items()))


# ---------------------------------------------------------------------------
# BFS 规划与卡点诊断
# ---------------------------------------------------------------------------

def _diagnose(
    spec: ScenarioSpec,
    start: dict[str, str],
    explored: set[tuple],
    blocked: frozenset[str],
    off_pdu: Optional[str] = None,
) -> list[str]:
    """BFS 失败后给出人类可读的卡点说明。"""
    reasons: list[str] = []

    if off_pdu is not None:
        reasons.append(
            f"当前规划在停电状态下生成：PDU {off_pdu} 已停电且不给电，"
            "停电 PDU 上的插口仍按实际接线占用；送电可行性由送电接口单独校验，"
            "也可先送电再按实际接线继续规划。"
        )

    # 1. 初始即被标记不可用的目标插口
    for cord in spec.cords:
        if cord.moving and cord.target in blocked:
            reasons.append(
                f"目标插口 {cord.target}（属于 {cord.cord_id}）此前插入失败被标记不可用，"
                "需先调用解除接口或更换方案。"
            )

    # 2. 拔线侧卡点：从当前实际接线出发，待移动线是否根本无法拔下
    for cord in spec.cords:
        if not cord.moving or start.get(cord.cord_id) is None:
            continue
        err = check_unplug(spec, start, cord.cord_id, off_pdu)
        if err is not None:
            reasons.append(f"电源线 {cord.cord_id} 无法拔下：{err}")

    # 3. 目标插口的可达性探测：在全部已探索状态中，是否出现过可插入目标的状态
    reachable_states = [dict(k) for k in explored]
    for cord in spec.cords:
        if not cord.moving:
            continue
        ever_pluggable = any(
            state.get(cord.cord_id) == cord.target
            for state in reachable_states
        )
        if not ever_pluggable:
            sub: list[str] = []
            # 占用分析
            occupant = next(
                (other.cord_id for other in spec.cords
                 if other.cord_id != cord.cord_id and other.start == cord.target),
                None,
            )
            if occupant is not None:
                sub.append(f"目标插口 {cord.target} 初始被 {occupant} 占用")
            # 容量分析：构造“线已在目标”的假想状态测一次
            trial = {c.cord_id: (c.target if c.moving else c.start) for c in spec.cords}
            overloads = _overloaded_pdus(spec, trial, blocked)
            if overloads:
                pdu_id, load = overloads[0]
                sub.append(
                    f"即使全部就位，PDU {pdu_id} 负载 {load:g}W 仍超过上限 {spec.pdus[pdu_id]:g}W"
                )
            if spec.transit is None and occupant is not None:
                sub.append("未配置空闲中转口，占用插口的线无法临时腾挪")
            if sub:
                reasons.append(f"电源线 {cord.cord_id} 无法到达目标 {cord.target}：" + "；".join(sub) + "。")
            else:
                reasons.append(f"电源线 {cord.cord_id} 无法到达目标 {cord.target}（受容量/占用约束）。")

    # 4. 中转口分析
    if spec.transit is not None:
        transit_used = any(
            sock == spec.transit
            for key in explored
            for _cid, sock in key
        )
        if not transit_used:
            reasons.append(f"中转口 {spec.transit} 在任何合法状态下都无法被使用（可能受 PDU 容量限制）。")
    else:
        reasons.append("未指定空闲中转口：若目标插口被占用且无法直接腾挪，则不存在可行顺序。")

    # 5. 循环死锁提示
    if explored:
        reasons.append(
            f"已穷举 {len(explored)} 个合法接线状态后回到已访问状态，动作构成循环，无法继续推进。"
        )
    return reasons


def make_plan(
    spec: ScenarioSpec,
    current: dict[str, str],
    blocked: frozenset[str] = frozenset(),
    off_pdu: Optional[str] = None,
):
    """从当前实际接线与供电状态出发做 BFS，返回 (步骤列表, 诊断信息)。

    成功时诊断信息为 None；失败时步骤列表为空，诊断信息为中文卡点列表。
    ``off_pdu`` 为当前停电的 PDU（None 表示全送电），规划出的每一步都
    在该供电状态下合法，步骤负载也按实际得电线路计算。
    """
    start = dict(current)
    if _is_goal(spec, start):
        return [], None

    queue = deque([start])
    parents: dict[tuple, Optional[tuple]] = {_state_key(start): None}
    parent_action: dict[tuple, dict] = {}
    explored_count = 0

    while queue:
        state = queue.popleft()
        explored_count += 1
        for action in _legal_actions(spec, state, blocked, off_pdu):
            nxt = _apply(state, action)
            key = _state_key(nxt)
            if key in parents:
                continue
            parents[key] = _state_key(state)
            parent_action[key] = action
            if _is_goal(spec, nxt):
                # 回溯动作序列
                rev_actions: list[dict] = []
                k = key
                while parents[k] is not None:
                    rev_actions.append(parent_action[k])
                    k = parents[k]  # type: ignore[assignment]
                actions = list(reversed(rev_actions))
                steps = _render_steps(spec, start, actions, off_pdu)
                return steps, None
            queue.append(nxt)

    explored = set(parents.keys())
    return [], _diagnose(spec, start, explored, blocked, off_pdu) + [f"共探索 {explored_count} 个状态。"]


def _render_steps(
    spec: ScenarioSpec,
    start: dict[str, str],
    actions: list[dict],
    off_pdu: Optional[str] = None,
) -> list[dict]:
    """把动作序列渲染为带每步 PDU 实际负载的步骤。"""
    state = dict(start)
    steps = []
    for index, action in enumerate(actions, start=1):
        state = _apply(state, action)
        loads = pdu_loads(spec, state, off_pdu)
        cord = spec.cord_index[action["cord"]]
        if action["type"] == "unplug":
            description = f"拔下电源线 {action['cord']}（服务器 {cord.server_id}）"
        else:
            kind = "中转口" if action["socket"] == spec.transit else "目标插口"
            description = (
                f"将电源线 {action['cord']}（服务器 {cord.server_id}）插入{kind} {action['socket']}"
            )
        steps.append(
            {
                "index": index,
                "action": action,
                "description": description,
                "power_state": "powered_off" if off_pdu is not None else "powered_on",
                "powered_off_pdu": off_pdu,
                "pdu_loads_w": {pdu: round(w, 6) for pdu, w in loads.items()},
                "pdu_limits_w": dict(spec.pdus),
                "within_limits": all(
                    loads[pdu] <= spec.pdus[pdu] + EPS for pdu in spec.pdus
                ),
                "all_servers_powered": all(
                    bool(energized_cord_ids(spec, sid, state, off_pdu))
                    for sid in spec.server_power
                ),
                "cord_load_w": round(cord_contribution(spec, action["cord"], state, off_pdu), 6),
                "locations_after": dict(state),
            }
        )
    return steps


# ---------------------------------------------------------------------------
# 停送电动作校验（显式停/送一只 PDU）
# ---------------------------------------------------------------------------

def check_power_off(
    spec: ScenarioSpec,
    locations: dict[str, str],
    off_pdu: Optional[str],
    pdu_id: str,
) -> Optional[str]:
    """校验“停一只 PDU”；None 表示可以停电。不修改任何状态。

    前提是当前全部 PDU 送电（``off_pdu is None``）。停电后该 PDU 插口
    仍按实际接线占用但不给电；要求所有服务器仍有得电线路、所有 PDU
    实际负载不超限。
    """
    if pdu_id not in spec.pdus:
        return f"PDU 标识 {pdu_id} 不存在，无法执行停电；请从场景的 PDU 列表中选择。"
    if off_pdu is not None:
        return (
            f"当前已是停电状态：{off_pdu} 正在停电中。每个场景同一时间只停一只 PDU，"
            f"请先对 {off_pdu} 执行送电，再停其他 PDU。本次停电请求被拒绝，场景保持不变。"
        )

    dead = unpowered_servers(spec, locations, pdu_id)
    if dead:
        details = "；".join(
            f"服务器 {sid}（额定功率 {spec.server_power[sid]:g}W）："
            f"{describe_server_wiring(spec, sid, locations, pdu_id)}"
            for sid in dead
        )
        return (
            f"当前处于送电状态（全部 PDU 均在供电）；若停 {pdu_id}，{details}。"
            f"停电后这些服务器没有任何得电线路，会掉电。停电被拒绝，场景接线与供电状态保持不变。"
        )

    overloads = _overloaded_pdus(spec, locations, frozenset(), pdu_id)
    if overloads:
        return (
            f"当前处于送电状态（全部 PDU 均在供电）；停 {pdu_id} 后，其插口上的线"
            "仍按实际接线占用但不给电，各服务器按实际得电线路重新分摊负载，"
            f"{_overload_detail(spec, overloads)}。停电被拒绝，场景接线与供电状态保持不变。"
        )
    return None


def check_power_on(
    spec: ScenarioSpec,
    locations: dict[str, str],
    off_pdu: Optional[str],
) -> Optional[str]:
    """校验“恢复送电”；None 表示可以送电。不修改任何状态。

    送电后所有 PDU 得电，负载回到按在位线双路/单路分摊的口径，仍须
    满足每台服务器在线、所有 PDU 不超限。
    """
    if off_pdu is None:
        return "当前所有 PDU 均在送电状态，无需重复送电。"

    state_label = power_state_label(off_pdu)
    dead = unpowered_servers(spec, locations, None)
    if dead:
        details = "；".join(
            f"服务器 {sid}：{describe_server_wiring(spec, sid, locations, None)}" for sid in dead
        )
        return (
            f"当前处于{state_label}；若立即恢复供电，{details}，"
            "存在服务器无在线电源线。送电被拒绝，该 PDU 保持停电，场景接线不变。"
        )

    overloads = _overloaded_pdus(spec, locations, frozenset(), None)
    if overloads:
        return (
            f"当前处于{state_label}；立即恢复 {off_pdu} 供电后，"
            "按实际接线恢复双路均分/单路全额分摊，"
            f"{_overload_detail(spec, overloads)}。送电会导致 PDU 超限，已拒绝；"
            f"{off_pdu} 保持停电、接线不变，请先拔插调整接线后再送电。"
        )
    return None
