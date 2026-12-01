"""行程序列去重（CLI ``trips-dedupe`` 与 Web ``/api/trips/dedupe`` 共用）。

判定口径与存储层「同路线 + 同起止日期」去重一致：历史未补零日期先归一，
否则同一行程的两种写法（2026-1-5 / 2026-01-05）不会被识别为重复。

安全约束（与 CLI 原有实现保持）：
- 同路线 + 同起止日期为一组，保留最早写入的一条，删除其余；
- 删除前重新读取：保留项已被并发删除的组整组跳过，避免把仅剩副本也删掉；
- 同一 trip_id 出现在多条不同行程里时不自动处理（``delete_trip`` 按 id
  删最早一条，可能删错行），由调用方提示人工清理；
- 同 id 副本（旧版本给两条行程生成过同一个 trip_id）用
  ``delete_duplicate_trip`` 删除最后插入的一条。
"""
import re
from typing import Any

import logging

from utils.trip_import import (
    dedupe_identity,
    normalize_identity_date,
    normalize_identity_end,
    normalize_identity_text,
    trip_identity,
)

logger = logging.getLogger(__name__)

# 与 utils/user_import._MAX_TRIP_ID_DIGITS 同口径：导入端只接受 ≤18 位的
# trip_<n> 编号，存储层的水位扫描也必须设同一上限。Python 3.11+ 对超过
# 4300 位的整数字符串转换抛 ValueError——直接 int(match.group(1)) 会让
# 一份合法存档在加载 / 写入时被当成损坏，或把行程写路径永久卡住。
MAX_TRIP_ID_DIGITS = 18


def trip_id_text(value: object) -> str:
    """trip_id 文本归一：None（缺键 / null）视为空串，0 等合法 falsy 值保留。

    ``str(None)`` 得到 "None"，会让无 id 的历史行进入去重分组、报出假歧义，
    或被 ``trip-delete ... None`` 当成可定位行删除。
    """
    return "" if value is None else str(value)


def trip_id_number(value: object) -> int | None:
    """解析 ``trip_<n>`` 编号；非法或超过 18 位返回 None。

    超长编号不参与编号水位（与导入端的位数上限一致），也绝不让
    ``int()`` 的位数异常升级成整份存档的加载失败。
    """
    match = re.fullmatch(r"trip_(\d+)", trip_id_text(value))
    if match is None:
        return None
    digits = match.group(1)
    if len(digits) > MAX_TRIP_ID_DIGITS:
        return None
    try:
        return int(digits)
    except ValueError:  # 防御性：正常位数远低于解释器的 4300 位上限
        return None


def _identity(trip: dict[str, Any]) -> tuple[str, str, str, str] | None:
    """与存储层去重同一口径的行程身份；缺出发日期返回 None。"""
    start_date = normalize_identity_date(trip.get("start_date"))
    if not start_date:
        return None
    return (
        normalize_identity_text(trip.get("origin")),
        normalize_identity_text(trip.get("destination")),
        start_date,
        normalize_identity_end(trip.get("end_date"), start_date),
    )


def _entry(trip_id: str, by_id: dict[str, dict[str, Any]]) -> dict[str, str]:
    trip = by_id.get(trip_id, {})
    return {
        "trip_id": trip_id,
        "origin": str(trip.get("origin") or ""),
        "destination": str(trip.get("destination") or ""),
        "start_date": str(trip.get("start_date") or ""),
        "end_date": str(trip.get("end_date") or ""),
    }


def plan_trip_dedupe(store: Any) -> dict[str, Any]:
    """读取全部行程并生成去重计划（只读，不处理任何记录）。

    Returns:
        ``total_trips`` / ``duplicates``（待删除条目的展示字段）/
        ``duplicate_entries``（(保留 id, 删除 id) 对，供执行）/
        ``ambiguous_ids``（同 id 多行程，需人工处理）。

    Raises:
        Exception: 读取行程失败（调用方负责映射为 503 / 退出码）。
    """
    trips = store.get_trip_history(limit=None)
    # 缺失键 / null 归一为空串（与 PG 后端一致）：str(None) 会得到 "None"，
    # 让无 id 的历史行进入分组，报出假歧义甚至被当重复删除
    trip_ids = [trip_id_text(trip.get("trip_id")) for trip in trips]
    # 每行身份只算一次：5000 行时分组 / 歧义 / 无日期 / 复核四处各算一遍
    # 是 4 倍的身份投影开销（实测约 0.4s 纯重复计算）
    identities = [_identity(trip) for trip in trips]
    groups: dict[tuple[str, str, str, str], list[str]] = {}
    for trip, trip_id, key in zip(trips, trip_ids, identities):
        if not trip_id:
            # 空 trip_id（显式 ""）的行无法被任何删除接口定位：不参与分组，
            # 保证计划里的重复数 / dry-run 与实际可删除数一致
            continue
        if key is None or not trip.get("destination"):
            # 与存储层写入去重同口径：缺出发日期或目的地为空的行不参与
            # 去重（JSON _find_same_trip / PG _key 同样要求 destination
            # 真值），否则会把存储层认为「不同」的行当作重复删除
            continue
        origin, destination, start_date, end_date = key
        # 组键在存储身份上再折叠路线大小写：备份保真保留的「 上海」/
        # 「Shanghai」与面板后写的同一路线只差首尾空白 / 大小写，存储
        # 写入去重按原文比对永远命中不了，只有去重命令能清理
        groups.setdefault(
            (
                origin.casefold(),
                destination.casefold(),
                start_date,
                end_date,
            ),
            [],
        ).append(trip_id)
    by_id: dict[str, dict[str, Any]] = {}
    identity_by_id: dict[str, tuple[str, str, str, str] | None] = {}
    for trip, trip_id, key in zip(trips, trip_ids, identities):
        by_id[trip_id] = trip
        identity_by_id[trip_id] = key

    # 同一 trip_id 出现在多条不同行程里时，delete_trip 可能删错行：
    # 这类 id 不自动处理，提示人工清理。缺出发日期的行无法按身份归组：
    # 同 id 且内容完全相同（同路线 / 返程）的裸重复行按同一条处理（可
    # 自动清理，见下方 dateless_groups），内容不同才算歧义——与存储层
    # 按行数判断歧义的口径一致。歧义标记保持原始身份（不折叠大小写）：
    # 只差大小写的同 id 行仍交给人工，不自动删改用户写法不同的数据
    id_groups: dict[str, set[Any]] = {}
    for trip, trip_id, trip_key in zip(trips, trip_ids, identities):
        if not trip_id:
            # 空 id 的行不参与歧义判定：两条内容不同的无 id 行不能报成
            # 同一伪 id 的歧义（README：空 trip_id 不进入计划）
            continue
        marker: Any = (
            trip_key
            if trip_key is not None
            else ("dateless", *trip_identity(trip))
        )
        id_groups.setdefault(trip_id, set()).add(marker)
    ambiguous = {trip_id for trip_id, keys in id_groups.items() if len(keys) > 1}

    # 缺出发日期的同 id 裸重复：旧版本编号复用（删除后按长度重算 id）会
    # 产生内容完全相同的两行，delete_duplicate_trip 按行数可安全删除后插入
    # 的一条，不能让它们卡在「歧义」死角（所有按 id 的操作都会 409）
    dateless_groups: dict[str, dict[tuple[str, str, str, str], list[int]]] = {}
    for index, (trip, trip_id, key) in enumerate(zip(trips, trip_ids, identities)):
        if key is not None or not trip_id:
            continue
        dateless_groups.setdefault(trip_id, {}).setdefault(
            trip_identity(trip), []
        ).append(index)

    # 没有任何候选组时不必整份重载存储（JSON 后端的 reload 会把包括
    # 最多 20 万条聊天历史在内的记忆文件重新解析一遍）：没有候选就没有
    # 可过滤的条目，fresh_ids 在本分支用不到
    has_candidates = any(len(group) > 1 for group in groups.values()) or any(
        len(indices) > 1
        for by_content in dateless_groups.values()
        for indices in by_content.values()
    )
    fresh_ids: set[str] = set()
    if has_candidates:
        # 删除前重新读取：若某组保留的那条已被并发删除，跳过该组，避免把
        # 仅剩的副本也删掉。JSON 后端的 get_trip_history 返回进程启动时的
        # 快照，必须先 reload，否则复核永远是「未变化」
        reload = getattr(store, "reload", None)
        if callable(reload):
            reload()
        fresh_ids = {
            trip_id_text(trip.get("trip_id"))
            for trip in store.get_trip_history(limit=None)
        }

    # 空 trip_id（显式 ""）的行无法被任何删除接口定位：计划侧就跳过，
    # 保证 dry-run 的 would_remove / duplicates 与执行端删除数一致，
    # 不再出现「计划 N 条、执行删 0 条却报成功」的假象
    duplicate_entries: list[tuple[str, str]] = []
    if has_candidates:
        duplicate_entries = [
            (group[0], trip_id)
            for group in groups.values()
            for trip_id in group[1:]
            if group[0]
            and trip_id
            and group[0] in fresh_ids
            and trip_id not in ambiguous
        ]
        for trip_id, by_content in dateless_groups.items():
            if not trip_id or trip_id in ambiguous or trip_id not in fresh_ids:
                continue
            for indices in by_content.values():
                if len(indices) > 1:
                    duplicate_entries.extend([(trip_id, trip_id)] * (len(indices) - 1))

    # 执行时按「计划时的身份」复核：计划生成后条目被编辑成别的行程
    # （或保留项被删除）时不能再按 id 盲删
    verify: list[dict[str, str]] = []
    for kept_id, trip_id in duplicate_entries:
        trip_row = by_id.get(trip_id) or {}
        ident = identity_by_id.get(trip_id)
        if ident is not None:
            origin, destination, start_date, end_date = ident
        else:
            destination, origin, start_date, end_date = trip_identity(trip_row)
        verify.append(
            {
                "kept_id": kept_id,
                "trip_id": trip_id,
                "origin": origin,
                "destination": destination,
                "start_date": start_date,
                "end_date": end_date,
            }
        )
    dateless_duplicate_groups = sum(
        1
        for by_content in dateless_groups.values()
        for indices in by_content.values()
        if len(indices) > 1
    )
    return {
        "total_trips": len(trips),
        "groups_with_duplicates": sum(
            1 for group in groups.values() if len(group) > 1
        )
        + dateless_duplicate_groups,
        "duplicates": [
            _entry(trip_id, by_id) for _, trip_id in duplicate_entries
        ],
        "duplicate_entries": duplicate_entries,
        "verify": verify,
        "ambiguous_ids": sorted(ambiguous),
    }


def apply_trip_dedupe(
    store: Any,
    duplicate_entries: list[tuple[str, str]],
    verify: list[dict[str, str]] | None = None,
) -> tuple[int, str | None]:
    """执行去重计划，返回 ``(已删除数, 失败原因或 None)``。

    部分删除后失败要如实返回已删除数（数据已部分变更，调用方不能谎报
    完全失败）。

    ``verify``（来自 ``plan_trip_dedupe()["verify"]``）非空时，删除前逐条
    重新读取并把「保留项」与「待删项」的身份（路线 + 起止日期）与计划时
    比对：计划生成后被编辑成别的行程、或保留项已被删除的条目跳过不删。
    否则计划与执行之间的编辑会被按 id 盲删（Web 与 CLI 不共享用户锁，
    窗口可达秒级）。
    """
    expected_by_target: dict[str, tuple[str, str, str, str]] = {}
    if verify:
        for item in verify:
            trip_id = trip_id_text(item.get("trip_id"))
            if not trip_id:
                continue
            expected_by_target[trip_id] = (
                str(item.get("origin") or ""),
                str(item.get("destination") or ""),
                str(item.get("start_date") or ""),
                str(item.get("end_date") or ""),
            )
    # 存储层支持批量复核删除时优先走批量：一次重载 + 一次落盘，复核与
    # 删除在同一把写锁内完成（逐条 delete_trip 是 O(重复数 × 文件大小)
    # 的全量写回，且 verify 与 delete 之间的窗口里被编辑的行程仍会被删）
    batch_delete = getattr(store, "delete_trips_verified", None)
    if callable(batch_delete) and verify and duplicate_entries:
        targets: list[dict[str, Any]] = []
        for kept_id, trip_id in duplicate_entries:
            if not trip_id:
                continue
            expected = expected_by_target.get(trip_id)
            if expected is None:
                continue
            origin, destination, start_date, end_date = expected
            targets.append(
                {
                    "trip_id": trip_id,
                    "kept_id": kept_id,
                    "prefer_last": trip_id == kept_id,
                    "origin": origin,
                    "destination": destination,
                    "start_date": start_date,
                    "end_date": end_date,
                }
            )
        try:
            return batch_delete(targets)
        except Exception as exc:  # noqa: BLE001 - 部分删除后失败要如实报告
            return 0, str(exc)
    removed = 0
    try:
        for kept_id, trip_id in duplicate_entries:
            if not trip_id:
                continue
            expected = expected_by_target.get(trip_id)
            if expected is not None:
                reload = getattr(store, "reload", None)
                if callable(reload):
                    reload()
                expected_identity = dedupe_identity(
                    {
                        "origin": expected[0],
                        "destination": expected[1],
                        "start_date": expected[2],
                        "end_date": expected[3],
                    }
                )
                fresh = {
                    trip_id_text(trip.get("trip_id")): trip
                    for trip in store.get_trip_history(limit=None)
                }
                kept_row = fresh.get(kept_id)
                target_row = fresh.get(trip_id)
                if (
                    kept_row is None
                    or target_row is None
                    or dedupe_identity(kept_row) != expected_identity
                    or dedupe_identity(target_row) != expected_identity
                ):
                    logger.warning(
                        "去重跳过 %s：计划生成后行程已变更或保留项已删除",
                        trip_id,
                    )
                    continue
            # 与组内保留项同 id 的副本：delete_trip 删最早一条，会把要保留
            # 的记录删掉、留下后来的重复行——同 id 时必须删除最后插入的一条
            deleter = (
                store.delete_duplicate_trip
                if trip_id == kept_id and hasattr(store, "delete_duplicate_trip")
                else store.delete_trip
            )
            if deleter(trip_id):
                removed += 1
    except Exception as exc:  # noqa: BLE001 - 部分删除后失败要如实报告
        return removed, str(exc)
    return removed, None
