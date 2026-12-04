"""
行程统计（Web /api/status 与 CLI stats 共用）

与记忆面板同口径：出行天数含首尾两天；到访城市按城市展示键去重（身份
归一 + NFKC / 零宽字符折叠）；进行中 / 即将出行以自然日判断。日期缺失或
非法的行程只计入总行程数。
注意「到访城市」与 statistics.frequent_destinations 分工不同：前者按
trip_interval 的身份口径（斜杠 / 未补零 / 全角数字可识别），后者只累计
严格 ISO 日期的行程（见 _trip_date_is_valid），同一份历史可能前者多、
后者少。
"""
from typing import Any

from utils.clock import today as clock_today
from utils.entity_normalize import normalize_city_display


def summarize_travel(
    trips: list[dict[str, Any]],
    today: Any = None,
    *,
    intervals: dict[int, Any] | None = None,
) -> dict[str, int]:
    """汇总行程统计：总数 / 出行天数 / 城市数 / 进行中 / 即将出行。

    ``intervals`` 可选传入按 ``id(trip)`` 预计算好的日期区间表：调用方在
    同一请求里还要复用这些区间（如 /api/status 的状态判断与冲突视图）时
    避免对同一条行程重复解析日期（上限 5000 条时每次重复约 40-100ms）。
    """
    from utils.trip_conflicts import trip_interval

    # 与 trip_state_label 同口径：未显式传 today 时用请求级时钟（未绑定时
    # 与 datetime.now().date() 逐值相同），回合内所有环节共用冻结的「现在」
    current = today or clock_today()
    cities: set[str] = set()
    active = 0
    upcoming = 0
    intervals_list: list[tuple[Any, Any]] = []
    for trip in trips:
        if not isinstance(trip, dict):
            continue
        if intervals is not None and id(trip) in intervals:
            interval = intervals[id(trip)]
        else:
            interval = trip_interval(trip)
        if interval is None:
            # 日期缺失 / 非法的行程只计入总行程数：常去目的地同样只统计
            # 严格 ISO 日期的行程（见 long_term_memory._trip_date_is_valid），
            # 但到访城市按 trip_interval 的身份口径，两者并非完全同集合
            continue
        # 城市按展示键归一（「浙江省杭州市」→「杭州」、全角 / 零宽变体
        # 折叠）：常去目的地计数在写入侧也按身份口径维护，读取侧只 strip
        # 会把同一城市算成两个 chip，与概览城市数矛盾
        destination = normalize_city_display(trip.get("destination"))
        if destination:
            cities.add(destination)
        start_dt, end_dt = interval
        intervals_list.append((start_dt.date(), end_dt.date()))
        if start_dt.date() <= current <= end_dt.date():
            active += 1
        elif start_dt.date() > current:
            upcoming += 1

    # 出行天数按日期区间并集：重叠 / 重复行程的同一天不能重复计数
    # （长差旅中顺路加一趟、历史重复 id 等场景，面板本来就提供「重叠」徽标）
    intervals_list.sort()
    total_days = 0
    if intervals_list:
        span_start, span_end = intervals_list[0]
        for day_start, day_end in intervals_list[1:]:
            # 用序数比较而不是 span_end + timedelta(days=1)：终点是
            # date.max（9999-12-31，模型常用的「长期 / 未定」占位）时
            # 加一天会 OverflowError，/api/status 与 CLI stats 对该用户
            # 永久 500（trips 接口本身接受该日期）
            if day_start.toordinal() <= span_end.toordinal() + 1:
                if day_end > span_end:
                    span_end = day_end
                continue
            total_days += (span_end - span_start).days + 1
            span_start, span_end = day_start, day_end
        total_days += (span_end - span_start).days + 1
    return {
        "total_trips": len(trips),
        "total_days": total_days,
        "cities": len(cities),
        "active": active,
        "upcoming": upcoming,
    }
