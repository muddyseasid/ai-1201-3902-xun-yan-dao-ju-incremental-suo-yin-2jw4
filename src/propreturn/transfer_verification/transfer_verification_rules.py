"""M7 转运核验：把乱序补传的扫描记录还原为每一程并逐程裁决。

补传场景下，扫描负载的排列顺序、全局序号都不可信：同一程的记录可能迟到，
同一物理程的扫描会被重复上传，而二次转运又会让序号从 1 重新计数。本模块按
事件时间把扫描归并成若干「程（leg）」：

* 负载顺序不参与裁决，扫描一律按事件时间归位；序号只在程内作扫描标识，
  不再用全局序号去重或判定矛盾（新一程序号重新计数）。
* 每次离站（``move_states`` 首态，默认 ``dispatch``）开启新一程；与当前程
  离站在重复容差内的同态同仓记录视为同程重复上传，只计一次。
* 迟到记录按事件时间落回所属程；一程的交接链齐备后即闭合，后续迟到或重复
  记录不再重新打开已完成的交接。
* 每程的转运时限从本程离站时间重新起算。
* 封条复检只采纳「本程离站之后、本程到站仓」的记录；早于本程离站的复检
  不能充数；有效完好箱数与 ``expected_bins`` 不齐时拒绝进入可借结果。

裁决以最近一次离站开启的当前程为准：更早的程是已完成的历史交接，其记录
只用于还原与证据，不重新打开、也不掩盖当前程。
"""

from dataclasses import dataclass

from ..model import ContractError, identifier, integer, mapping, sequence, strings
from .contracts import ItemAssessment


@dataclass(frozen=True)
class MovementInstructions:
    latest_delivery: int
    move_states: tuple
    duplicate_grace: int


def settings(raw):
    return MovementInstructions(integer(raw.get('max_transport', 21600), 'max transport', 60, 604800),
                                strings(raw.get('move_states', ['dispatch', 'arrive', 'inspect']), 'states', 8),
                                integer(raw.get('repeat_window', 600), 'repeat tolerance', 0, 3600))


@dataclass(frozen=True, order=True)
class Scan:
    time: int
    ordinal: int
    state: str
    depot: str


@dataclass(frozen=True)
class ChainOutcome:
    depot: str | None
    failure: str
    chain: tuple = ()
    started: int | None = None
    duplicates: int = 0
    redundant: int = 0


@dataclass(frozen=True)
class Leg:
    """一程：一次离站到到站复检（或未完成）的全部归属扫描。"""

    number: int
    assigned: tuple
    chain: tuple
    departure: int | None
    finished: int | None
    depot: str | None
    complete: bool
    failure: str
    duplicates: int
    redundant: int

    def evidence(self):
        return {
            'leg': self.number,
            'depot': self.depot,
            'departure_at': self.departure,
            'finished_at': self.finished,
            'scan_count': len(self.chain),
            'uploaded_count': len(self.assigned),
            'sequences': [scan.ordinal for scan in self.chain],
            'states': [scan.state for scan in self.chain],
            'duplicates': self.duplicates,
            'late_extra': self.redundant,
            'complete': self.complete,
            'failure': self.failure,
        }


@dataclass(frozen=True)
class LegBook:
    legs: tuple
    scans: tuple

    @property
    def latest(self):
        return self.legs[-1] if self.legs else None


def parse_scans(log, at):
    """校验并解析扫描日志；晚于请求时刻的未来扫描不参与当前裁决。"""
    scans = []
    for entry in sequence(log, 'transfer log', 70):
        scan = mapping(entry, 'movement')
        serial = integer(scan.get('sequence'), 'scan order', 1)
        seen = integer(scan.get('timestamp'), 'scan time')
        if seen > at:
            continue
        scans.append(Scan(seen, serial,
                          identifier(scan.get('event'), 'scan state'),
                          identifier(scan.get('depot'), 'depot')))
    return scans


def movements(log, at):
    """归一化后的顺时扫描流：去除整单重复上传，按事件时间排序。

    旧实现按全局序号去重并要求序号与时间单调；序号在二次转运中重新计数，
    该前提不再成立。现在只做字段校验、未来裁剪、完全重复折叠与时序归位。
    """
    parsed = parse_scans(log, at)
    return tuple(sorted(dict.fromkeys(parsed)))


def _segment_groups(ordered, required, duplicate_grace):
    """把顺时扫描流切分为程的原始归属组。

    首态（离站）扫描默认开启新程；但若它与当前组最后一条扫描同态同仓且
    落在重复容差内，则是同一程离站扫描的重复上传，归回当前程。
    """
    start_state = required[0] if required else 'dispatch'
    groups = []
    group = []
    for scan in ordered:
        if group and scan.state == start_state:
            previous = group[-1]
            near_duplicate_departure = (
                previous.state == start_state
                and previous.depot == scan.depot
                and 0 <= scan.time - previous.time <= duplicate_grace
            )
            if not near_duplicate_departure:
                groups.append(tuple(group))
                group = []
        group.append(scan)
    if group:
        groups.append(tuple(group))
    return groups


def verify_chain(scans, required, maximum, duplicate_grace):
    """核验一程内的状态链；每程时限从本程离站重新起算。

    返回 :class:`ChainOutcome`。链完整后不再回绕状态机——已完成的交接不会
    被迟到/多余扫描重新打开；容差内的同态同仓扫描按重复上传只计一次。
    """
    index = 0
    depot = None
    started = None
    last = None
    chain = []
    duplicates = 0
    redundant = 0
    for event in scans:
        if (last is not None and event.state == last.state and event.depot == last.depot
                and 0 <= event.time - last.time <= duplicate_grace):
            duplicates += 1
            continue
        if index >= len(required):
            # 本程交接链已经齐备：闭合，不再打开。
            redundant += 1
            continue
        if event.state != required[index]:
            return ChainOutcome(depot, 'UNEXPECTED_CUSTODY_SCAN', tuple(chain),
                                started, duplicates, redundant)
        if index == 0:
            started = event.time
        if event.time - started > maximum:
            return ChainOutcome(depot, 'TRANSFER_OVERDUE', tuple(chain),
                                started, duplicates, redundant)
        last = event
        chain.append(event)
        depot = event.depot
        index += 1
    if index != len(required):
        return ChainOutcome(depot, 'INCOMPLETE_TRANSFER', tuple(chain),
                            started, duplicates, redundant)
    return ChainOutcome(depot, '', tuple(chain), started, duplicates, redundant)


def custody(scans, required, maximum, duplicate_grace):
    """兼容旧入口的 (depot, failure) 返回。"""
    outcome = verify_chain(scans, required, maximum, duplicate_grace)
    return outcome.depot, outcome.failure


def build_leg(number, group, required, maximum, duplicate_grace):
    outcome = verify_chain(group, required, maximum, duplicate_grace)
    complete = not outcome.failure
    departure = outcome.started
    finished = outcome.chain[-1].time if complete and outcome.chain else None
    return Leg(number=number, assigned=tuple(group), chain=outcome.chain,
               departure=departure, finished=finished, depot=outcome.depot,
               complete=complete, failure=outcome.failure,
               duplicates=outcome.duplicates, redundant=outcome.redundant)


def reconstruct_legs(log, at, rule):
    """还原日志中的每一程，返回按离站先后排序的 :class:`LegBook`。"""
    ordered = movements(log, at)
    required = tuple(rule.move_states)
    groups = _segment_groups(ordered, required, rule.duplicate_grace)
    legs = tuple(build_leg(number, group, required, rule.latest_delivery,
                           rule.duplicate_grace)
                 for number, group in enumerate(groups, start=1))
    return LegBook(legs=legs, scans=ordered)


# 语义别名：便于按领域词汇直接引用分组入口。
group_legs = reconstruct_legs
build_book = reconstruct_legs


def packing_status(properties, target, epoch, since=None):
    """核对封条/箱数。

    ``target`` 可以是当前 :class:`Leg`（按该程到站仓与离站时间过滤），也可以
    是旧签名的到站仓字符串（此时不设离站下界，保持历史行为）。

    只统计 ``site == 到站仓``、``since <= inspected_at <= epoch`` 的复检；
    早于本程离站的复检不能为本程充数。同一封条保留最新一次复检，同刻冲突时
    以破损为准。
    """
    if isinstance(target, Leg):
        depot = target.depot
        lower = target.departure if since is None else since
    else:
        depot = target
        lower = since if since is not None else 0
    checkpoints = properties.get('containers')
    if checkpoints is None:
        return {'loaded_bins': 0, 'inspected_bins': 0, 'pending': 0}
    container_list = sequence(checkpoints, 'transport containers', 40)
    tracked = {}
    for value in container_list:
        box = mapping(value, 'transport container')
        key = identifier(box.get('seal'), 'seal number')
        site = identifier(box.get('depot'), 'inspection depot')
        inspected = integer(box.get('inspected_at'), 'inspection time')
        if inspected > epoch or site != depot:
            continue
        if lower is not None and inspected < lower:
            # 早于这程离站的到站仓复检属于更早的程，不能充数。
            continue
        good = box.get('condition') == 'intact'
        if key not in tracked or inspected > tracked[key][0]:
            tracked[key] = (inspected, good)
        elif inspected == tracked[key][0] and not good:
            tracked[key] = (inspected, False)
    expected = integer(properties.get('expected_bins', 0), 'number of bins', 0, 40)
    clean = sum(ok for _, ok in tracked.values())
    return {'loaded_bins': expected, 'inspected_bins': clean,
            'pending': max(0, expected - clean),
            'faulty_bins': len(tracked) - clean}


def transport_clock(scans, seen, depot):
    carriers = [(entry.ordinal, entry.time) for entry in scans if entry.depot == depot]
    if not carriers:
        return None
    scan, finish = carriers[-1]
    return {'source': scan, 'age_seconds': seen - finish, 'depot_events': len(carriers)}


def verify_packing(properties, leg, epoch):
    """箱数裁决：完好复检箱数必须与申报箱数齐整，且不得存在破损封条。"""
    condition = packing_status(properties, leg, epoch)
    mismatched = (condition['pending'] > 0
                  or condition['inspected_bins'] != condition['loaded_bins']
                  or condition.get('faulty_bins', 0) > 0)
    return condition, mismatched


def check(row, request, rule, route):
    source = row['attributes'].get('custody_scans')
    if source is None:
        return ItemAssessment(details={'transfer': 'no_pending_movement'})
    book = reconstruct_legs(source, request.at, rule)
    if not book.legs or not rule.move_states:
        return ItemAssessment.refuse('AWAITING_FIRST_SCAN')
    # 当前可借状态由最近一次离站开启的这程决定；更早的程已完成交接，不再打开。
    active = book.latest
    if active.failure:
        return ItemAssessment.refuse(active.failure)
    depot = active.depot
    requested = request.facets.get('depot')
    if requested and depot != requested:
        return ItemAssessment.refuse('PICKUP_DEPOT_MISMATCH')
    condition, bin_mismatch = verify_packing(row['attributes'], active, request.at)
    if bin_mismatch:
        return ItemAssessment.refuse('CONTAINER_INSPECTION_INCOMPLETE')
    clock = transport_clock(active.chain, request.at, depot)
    quality = 1 - min(.16, (clock['age_seconds'] / rule.latest_delivery) * .12) if clock else 1
    details = {'verified_depot': depot,
               'latest_scan': active.chain[-1].ordinal if active.chain else None,
               'packing': condition,
               'custody_clock': clock,
               'leg_count': len(book.legs),
               'active_leg': active.number,
               'legs': [leg.evidence() for leg in book.legs]}
    return ItemAssessment(quality, details)
