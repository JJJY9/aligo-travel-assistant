"""行程统计（utils/travel_stats.py）测试（无需 API Key）。"""
import os
import sys
from datetime import date, datetime

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.travel_stats import summarize_travel


def test_summarize_mixed_trips():
    """天数含首尾、城市去重；无日期行程只计入总行程数。"""
    trips = [
        {"destination": "上海", "start_date": "2099-01-01", "end_date": "2099-01-03"},
        {"destination": "杭州", "start_date": "2099-02-01", "end_date": "2099-02-01"},
        {"destination": "上海", "start_date": "2099-03-01", "end_date": "2099-03-02"},
        {"destination": "无日期"},
        "not-a-dict",
    ]
    summary = summarize_travel(trips, today=date(2026, 11, 6))
    assert summary == {
        "total_trips": 5,
        "total_days": 6,
        "cities": 2,
        "active": 0,
        "upcoming": 3,
    }
    print("✓ 行程统计（天数含首尾 / 城市去重 / 无日期只计总数）")


def test_summarize_active_and_past():
    today = date(2026, 11, 6)
    trips = [
        {"destination": "北京", "start_date": "2026-11-05", "end_date": "2026-11-07"},
        {"destination": "上海", "start_date": "2026-11-06", "end_date": "2026-11-06"},
        {"destination": "广州", "start_date": "2026-10-01", "end_date": "2026-10-02"},
        {"destination": "深圳", "start_date": "2026-12-01", "end_date": "2026-12-02"},
    ]
    summary = summarize_travel(trips, today=today)
    assert summary["active"] == 2, "进行中：跨今天 + 当天往返"
    assert summary["upcoming"] == 1
    assert summary["total_days"] == 3 + 2 + 2, "重叠日只计一次"
    print("✓ 进行中 / 已结束 / 即将出行判断")


def test_summarize_overlapping_days_counted_once():
    """重叠行程的同一天不能重复计入出行天数。"""
    trips = [
        {"destination": "上海", "start_date": "2026-01-01", "end_date": "2026-01-10"},
        {"destination": "北京", "start_date": "2026-01-05", "end_date": "2026-01-06"},
        {"destination": "杭州", "start_date": "2026-01-10", "end_date": "2026-01-11"},
    ]
    summary = summarize_travel(trips, today=date(2026, 1, 7))
    assert summary["total_days"] == 11, summary
    print("✓ 重叠行程按日期并集计天数")


def test_summarize_empty_and_invalid():
    assert summarize_travel([]) == {
        "total_trips": 0,
        "total_days": 0,
        "cities": 0,
        "active": 0,
        "upcoming": 0,
    }
    assert summarize_travel([{"start_date": "not-a-date", "destination": "上海"}])[
        "total_trips"
    ] == 1
    print("✓ 空列表 / 非法日期")


def test_summarize_tolerates_date_max_end():
    """终点 9999-12-31 按「返程未定」占位处理（与写入路径同口径）。

    占位值不再当真实区间：单日行程不会把出行天数放大到数百万天，也不会
    因 date.max 触发 OverflowError（面板 / CLI 永久 500）。
    """
    long_trip = {
        "destination": "上海",
        "start_date": "2020-01-01",
        "end_date": "9999-12-31",
    }
    trips = [
        long_trip,
        {"destination": "杭州", "start_date": "2026-03-01", "end_date": "2026-03-05"},
    ]
    summary = summarize_travel(trips, today=date(2026, 11, 6))
    assert summary["total_trips"] == 2
    assert summary["total_days"] == 6, summary
    assert summary["active"] == 0, summary
    assert summary["upcoming"] == 0, summary

    single = summarize_travel([long_trip], today=date(2026, 11, 6))
    assert single["total_days"] == 1, single
    print("✓ 9999-12-31 占位返程按出发当日计入统计")


def test_summarize_reuses_precomputed_intervals():
    """/api/status 在同一请求内复用按 id(trip) 预计算的日期区间表。"""
    trip = {"destination": "上海", "start_date": "2026-01-01", "end_date": "2026-01-03"}
    pinned = {id(trip): (datetime(2026, 1, 1), datetime(2026, 1, 5))}
    summary = summarize_travel([trip], today=date(2026, 1, 4), intervals=pinned)
    assert summary["active"] == 1, "应使用外部传入的区间（原始区间已结束）"
    assert summary["total_days"] == 5
    # 不传区间表时按行程原始日期计算（既有语义不变）
    original = summarize_travel([trip], today=date(2026, 1, 4))
    assert original["active"] == 0
    assert original["total_days"] == 3
    print("✓ 统计复用单请求内的预计算区间")


def test_summarize_merges_city_suffix_variants():
    """「杭州」与「杭州市」按身份口径合并，到访城市数不重复。"""
    trips = [
        {"destination": "杭州", "start_date": "2026-01-05"},
        {"destination": "杭州市", "start_date": "2026-02-05"},
        {"destination": " 上海 ", "start_date": "2026-03-05"},
        {"destination": "上海", "start_date": "2026-04-05"},
    ]
    summary = summarize_travel(trips, today=date(2026, 1, 1))
    assert summary["cities"] == 2, summary
    print("✓ 到访城市按身份口径合并后缀变体")


def test_summarize_merges_display_variants():
    """到访城市按展示键合并全角 / 零宽 / 省级前缀 / 控制符变体。"""
    trips = [
        {"destination": "浙江省杭州市", "start_date": "2099-01-01", "end_date": "2099-01-01"},
        {"destination": "杭州", "start_date": "2099-01-02", "end_date": "2099-01-02"},
        {"destination": "Ｔｏｋｙｏ", "start_date": "2099-02-01", "end_date": "2099-02-01"},
        {"destination": "Tokyo", "start_date": "2099-02-02", "end_date": "2099-02-02"},
        {"destination": "北​京", "start_date": "2099-03-01", "end_date": "2099-03-01"},
        {"destination": "北京\x01", "start_date": "2099-03-02", "end_date": "2099-03-02"},
    ]
    summary = summarize_travel(trips, today=date(2026, 1, 1))
    assert summary["cities"] == 3, summary
    print("✓ 到访城市按展示键合并全角 / 零宽 / 省级前缀变体")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_summarize_mixed_trips()
    test_summarize_active_and_past()
    test_summarize_overlapping_days_counted_once()
    test_summarize_empty_and_invalid()
    test_summarize_tolerates_date_max_end()
    test_summarize_reuses_precomputed_intervals()
    test_summarize_merges_city_suffix_variants()
    test_summarize_merges_display_variants()
    print("\n全部通过")
