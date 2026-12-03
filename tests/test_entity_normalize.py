"""实体归一测试（城市名 / 中文日期，纯 Python）。

运行：python tests/test_entity_normalize.py
"""
import os
import sys
from datetime import date

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.entity_normalize import (
    normalize_city,
    normalize_city_display,
    normalize_date,
    normalize_event_data,
)

_BASE = date(2026, 3, 4)  # 周三


def test_city_suffix_and_whitespace():
    assert normalize_city("杭州市") == "杭州"
    assert normalize_city("浙江省") == "浙江"
    assert normalize_city(" 北京市 ") == "北京"
    assert normalize_city("香港特别行政区") == "香港"
    assert normalize_city("") == ""
    assert normalize_city("乌鲁木齐") == "乌鲁木齐"
    print("✓ 城市名去行政后缀 / 空白")


def test_city_two_char_names_with_suffix_preserved():
    """市名本身以「市」结尾的两字地名不能被剥成单字。"""
    for name in ("芒市", "津市", "沙市"):
        assert normalize_city(name) == name, name
    assert normalize_event_data(
        {"origin": "昆明市", "destination": "芒市"}, today=_BASE
    )["destination"] == "芒市"
    print("✓ 两字市名（芒市 / 津市 / 沙市）不被误剥")


def test_date_iso_and_chinese_absolute():
    assert normalize_date("2026-03-04", _BASE) == "2026-03-04"
    assert normalize_date("2026/3/5", _BASE) == "2026-03-05"
    assert normalize_date("3月10日", _BASE) == "2026-03-10"
    assert normalize_date("2026年12月1日", _BASE) == "2026-12-01"
    assert normalize_date("2026-13-01", _BASE) is None
    print("✓ ISO / 中文绝对日期")


def test_date_year_omitted_dot_slash():
    """年份省略的点号 / 斜杠月日与「N月N日」同口径。"""
    assert normalize_date("2.27", _BASE) == "2027-02-27"
    assert normalize_date("3/5", _BASE) == "2026-03-05"
    assert normalize_date("3.4", _BASE) == "2026-03-04"
    assert normalize_date("2.30", _BASE) is None
    assert normalize_date("13.5", _BASE) is None
    assert normalize_date("2.29", date(2028, 2, 20)) == "2028-02-29"
    assert normalize_date("2.29", date(2027, 2, 20)) is None
    print("✓ 无年份点号 / 斜杠日期")


def test_event_range_mixed_explicit_year_anchored():
    """只有一侧带显式年份时，用显式年份锚定另一侧，不逐侧滚动成倒置。"""
    base = date(2026, 11, 30)
    for start, end in (
        ("2026年3月4日", "3月6日"),
        ("3月4日", "2026年3月6日"),
    ):
        result = normalize_event_data(
            {"start_date": start, "end_date": end}, today=base
        )
        assert result["start_date"] == "2026-03-04", (start, end, result)
        assert result["end_date"] == "2026-03-06", (start, end, result)
    for start, end in (
        ("2028年3月4日", "3月6日"),
        ("3月4日", "2028年3月6日"),
    ):
        result = normalize_event_data(
            {"start_date": start, "end_date": end}, today=base
        )
        assert result["start_date"] == "2028-03-04", (start, end, result)
        assert result["end_date"] == "2028-03-06", (start, end, result)
    # 显式年份 + 跨年结束月日
    result = normalize_event_data(
        {"start_date": "2026年12月30日", "end_date": "1月2日"}, today=base
    )
    assert result["start_date"] == "2026-12-30", result
    assert result["end_date"] == "2027-01-02", result
    # 相对日期一侧不做年份锚定，维持逐侧语义
    result = normalize_event_data(
        {"start_date": "2026年3月4日", "end_date": "明天"}, today=base
    )
    assert result["start_date"] == "2026-03-04", result
    assert result["end_date"] == "2026-12-01", result
    print("✓ 混合年份区间以显式年份锚定")


def test_date_relative_days_and_weeks():
    assert normalize_date("今天", _BASE) == "2026-03-04"
    assert normalize_date("明天", _BASE) == "2026-03-05"
    assert normalize_date("后天", _BASE) == "2026-03-06"
    assert normalize_date("大后天", _BASE) == "2026-03-07"
    assert normalize_date("本周五", _BASE) == "2026-03-06"
    assert normalize_date("下周三", _BASE) == "2026-03-11"
    assert normalize_date("周三", _BASE) == "2026-03-04"
    # 周四问「周三」：今天已过，取下周
    assert normalize_date("周三", date(2026, 3, 5)) == "2026-03-11"
    assert normalize_date("下下周一", _BASE) == "2026-03-16"
    assert normalize_date("下周八", _BASE) is None
    print("✓ 相对日期 / 周表达")


def test_date_month_end_and_next_month():
    assert normalize_date("下个月5号", _BASE) == "2026-04-05"
    assert normalize_date("下个月5号", date(2026, 12, 10)) == "2027-01-05"
    assert normalize_date("月底", date(2026, 2, 10)) == "2026-02-28"
    assert normalize_date("月初", date(2026, 2, 10)) == "2026-02-01"
    print("✓ 下个月 / 月底 / 月初")


def test_normalize_event_data_copy_and_absolute_dates():
    data = {
        "origin": "上海市",
        "destination": "杭州市",
        "start_date": "2026年3月4日",
        "end_date": "2026-03-06",
        "purpose": "出差",
    }
    result = normalize_event_data(data)
    assert result["origin"] == "上海"
    assert result["destination"] == "杭州"
    assert result["start_date"] == "2026-03-04"
    assert result["end_date"] == "2026-03-06"
    assert data["destination"] == "杭州市", "不能修改调用方原字典"
    assert normalize_event_data(None) == {}
    print("✓ 事项数据归一（副本）")


def test_extract_requirements_uses_normalized_event_data():
    from utils.itinerary_validation import extract_requirements

    requirements = extract_requirements(
        "去杭州市玩3天",
        {"destination": "杭州市", "start_date": "2026年3月4日"},
    )
    assert requirements["start_date"] == "2026-03-04"
    assert requirements["duration_days"] == 3
    print("✓ 行程校验需求使用归一后的日期")


def test_date_year_rollover_for_past_month_day():
    """无年份月日已过去时顺延到明年；显式年份不滚动。"""
    base = date(2026, 11, 23)
    assert normalize_date("1月5日", base) == "2027-01-05"
    assert normalize_date("12月1日", base) == "2026-12-01"
    assert normalize_date("11月23日", base) == "2026-11-23"
    assert normalize_date("2027年1月5日", base) == "2027-01-05"
    assert normalize_date("2026年1月5日", base) == "2026-01-05"
    assert normalize_date("2月29日", date(2026, 3, 1)) is None
    print("✓ 无年份日期跨年顺延")


def test_invalid_event_dates_are_dropped():
    """不可能日期不能原样透传成合法需求。"""
    result = normalize_event_data(
        {
            "start_date": "3月32日",
            "end_date": "不是日期",
            "purpose": "出差",
        }
    )
    assert "start_date" not in result
    assert "end_date" not in result
    assert result["purpose"] == "出差"
    print("✓ 非法事项日期丢弃")


def test_extract_requirements_ignores_unparseable_dates():
    """需求提取只接受可解析的 ISO 日期。"""
    from utils.itinerary_validation import extract_requirements

    requirements = extract_requirements(
        "去北京", {"start_date": "3月32日", "end_date": "2026-02-30"}
    )
    assert "start_date" not in requirements
    assert "end_date" not in requirements
    print("✓ 需求层拒绝非法日期")


def test_event_date_range_is_consistent_across_year_boundary():
    """起止月日按区间整体解析：不能一个顺延到来年、另一个留在今年。"""
    base = date(2026, 11, 23)
    result = normalize_event_data(
        {"start_date": "11月20日", "end_date": "11月30日"}, today=base
    )
    assert result["start_date"] == "2026-11-20", result
    assert result["end_date"] == "2026-11-30", result
    result = normalize_event_data(
        {"start_date": "1月5日", "end_date": "1月9日"}, today=base
    )
    assert result["start_date"] == "2027-01-05", result
    assert result["end_date"] == "2027-01-09", result
    result = normalize_event_data(
        {"start_date": "12月28日", "end_date": "1月3日"},
        today=date(2026, 12, 30),
    )
    assert result["start_date"] == "2026-12-28", result
    assert result["end_date"] == "2027-01-03", result
    result = normalize_event_data(
        {"start_date": "2026年3月4日", "end_date": "2026年3月6日"},
        today=base,
    )
    assert result["start_date"] == "2026-03-04", result
    assert result["end_date"] == "2026-03-06", result
    print("✓ 起止日期区间跨年一致")


def test_event_range_containing_today_across_new_year():
    """今天在跨年行程进行中（1 月 1–3 日）时不再被推到约 11 个月后。"""
    from datetime import date

    from utils.entity_normalize import _normalize_event_range

    assert _normalize_event_range(
        "12月28日", "1月3日", date(2027, 1, 2)
    ) == ("2026-12-28", "2027-01-03")
    assert _normalize_event_range(
        "12月28日", "1月3日", date(2027, 1, 1)
    ) == ("2026-12-28", "2027-01-03")
    # 已经结束：仍按最近的未来区间（今年年末到明年初）
    assert _normalize_event_range(
        "12月28日", "1月3日", date(2027, 1, 4)
    ) == ("2027-12-28", "2028-01-03")
    # 非跨年区间的语义不变
    assert _normalize_event_range(
        "3月1日", "3月5日", date(2027, 1, 2)
    ) == ("2027-03-01", "2027-03-05")
    print("✓ 跨年区间「包含今天」优先")


def test_truncated_iso_dates_are_rejected_not_folded():
    """2026-11-100 不能盲截成 2026-11-10（写成 100 日的日期被静默改写）。"""
    from utils.entity_normalize import (
        _parse_iso,
        normalize_date,
        normalize_event_data,
    )

    assert _parse_iso("2026-11-100") is None
    assert _parse_iso("2026-11-10") == "2026-11-10"
    # 带尾注的展示形态仍按日期前缀解析（既有行为不变）
    assert _parse_iso("2026-11-10（周一）") == "2026-11-10"
    # 未补零日号 + 时间：第 11 个字符恰是时间数字，不能被当成多一位日号
    assert _parse_iso("2026-12-1 09:00") == "2026-12-01"
    assert normalize_date("2026-12-1 09:00", date(2026, 12, 2)) == "2026-12-01"
    assert (
        normalize_date("2026年12月1日 09:00", date(2026, 12, 2))
        == "2026-12-01"
    )
    assert _parse_iso("2026-11-100 09:00") is None
    data = normalize_event_data(
        {"start_date": "2026-11-100", "end_date": "2026-11-10"},
        today=date(2026, 11, 1),
    )
    assert "start_date" not in data
    assert data["end_date"] == "2026-11-10"
    print("✓ 截断造成的伪合法日期被拒绝")


def test_normalize_date_defaults_to_request_clock():
    """省略 today 的相对日期与同模块事项归一同一口径（请求时钟）。"""
    from datetime import datetime, timedelta

    import pytest

    from utils import clock

    fixed = datetime.now() + timedelta(days=1, hours=2)
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(clock, "now", lambda: fixed)
        mp.setattr(clock, "today", lambda: fixed.date())
        assert normalize_date("今天") == fixed.date().isoformat()
        assert normalize_date("明天") == (
            fixed.date() + timedelta(days=1)
        ).isoformat()
        assert normalize_date("明天") == normalize_date(
            "明天", fixed.date()
        )
        assert normalize_event_data({"start_date": "明天"})["start_date"] == (
            fixed.date() + timedelta(days=1)
        ).isoformat()
    finally:
        mp.undo()
    print("✓ normalize_date 缺省与请求时钟同口径")


def test_date_accepts_fullwidth_separators():
    """输入法全角模式下的日期分隔符（－／．）与半角同口径。"""
    from utils.entity_normalize import normalize_date

    for separator in ("－", "／", "．"):
        text = "２０２６" + separator + "０３" + separator + "１２"
        assert normalize_date(text) == "2026-03-12", text
    assert normalize_date("2026年3月12日") == "2026-03-12"
    print("✓ 全角日期分隔符与半角同口径")


def test_dot_dates_and_long_time_suffix_guard():
    """带年份的点号日期与无年份点号区间；超长 T/空白串不再 O(n²)。"""
    import time

    from utils.entity_normalize import normalize_event_range, strip_clock_suffix

    base = date(2026, 12, 3)
    assert normalize_date("2026.3.4", base) == "2026-03-04"
    assert normalize_date("2026.03.04", base) == "2026-03-04"
    assert normalize_date("2026.3.12 09:00", base) == "2026-03-12"
    assert normalize_date("2026.13.40", base) is None
    assert normalize_date("2026.2.30", base) is None
    # 混合年份区间：显式年份侧与无年份点号侧都要锚定到同一年
    assert normalize_event_range(
        "2026.3.4", "3.6", date(2026, 11, 30)
    ) == ("2026-03-04", "2026-03-06")
    assert normalize_event_range(
        "3.4", "2026.3.6", date(2026, 11, 30)
    ) == ("2026-03-04", "2026-03-06")
    assert normalize_event_data(
        {"start_date": "2026.3.4", "end_date": "3.6"}, date(2026, 11, 30)
    ) == {"start_date": "2026-03-04", "end_date": "2026-03-06"}
    # 合法时间后缀剥离语义不变
    assert strip_clock_suffix("2026-12-1 09:00") == "2026-12-1"
    assert strip_clock_suffix("2026-12-1T09:00") == "2026-12-1"
    # 超长值直接原样返回：旧实现 20000 个 T 约 2-3 秒
    started = time.perf_counter()
    assert strip_clock_suffix("T" * 20000) == "T" * 20000
    assert normalize_date("T" * 20000, base) is None
    assert time.perf_counter() - started < 0.5
    print("✓ 点号日期归一与超长时间后缀护栏")


def test_city_province_prefix_and_autonomous_region_aliases():
    """省 + 市全称与自治区民族名残留折叠成与简称同一身份。"""
    assert normalize_city("浙江省杭州市") == "杭州"
    assert normalize_city("江苏省南京市") == "南京"
    assert normalize_city("广西壮族自治区桂林市") == "桂林"
    # 对话路径旧版本已经落过的半截形态（浙江省杭州）也要折回
    assert normalize_city("浙江省杭州") == "杭州"
    assert normalize_city("新疆维吾尔自治区") == "新疆"
    assert normalize_city("广西壮族自治区") == "广西"
    assert normalize_city("宁夏回族自治区") == "宁夏"
    assert normalize_city("内蒙古自治区") == "内蒙古"
    assert normalize_city("西藏自治区") == "西藏"
    assert normalize_city("香港特别行政区") == "香港"
    # 两字市名守卫不受省级前缀折叠影响
    assert normalize_city("云南省芒市") == "芒市"
    print("✓ 省级前缀与自治区别名折叠")


def test_city_traditional_and_cjk_internal_spaces():
    """繁体写法与汉字之间的空白与简体同一身份（拉丁词空格保留）。"""
    assert normalize_city("香港特別行政區") == "香港"
    assert normalize_city("臺北") == "台北"
    assert normalize_city("烏魯木齊") == "乌鲁木齐"
    assert normalize_city("廈門") == "厦门"
    assert normalize_city("上 海") == "上海"
    assert normalize_city("上\t海") == "上海"
    assert normalize_city("上　海") == "上海"
    assert normalize_city("北京 上海") == "北京上海"
    assert normalize_city("New York") == "New York"
    print("✓ 繁简与 CJK 内部空白折叠")


def test_city_control_projection_and_display_normalization():
    """控制符投影与身份层同口径；展示键额外做 NFKC / 零宽折叠。"""
    assert normalize_city("上海\x01") == "上海"
    assert normalize_city("北京\r\n西城") == "北京\n西城"
    assert normalize_city("﻿杭州市") == "杭州"
    # 存储身份不做 NFKC（PG SQL 投影无法复刻），展示键负责合并 chip
    assert normalize_city("Ｔｏｋｙｏ") == "Ｔｏｋｙｏ"
    assert normalize_city_display("Ｔｏｋｙｏ") == "Tokyo"
    assert normalize_city_display("北​京") == "北京"
    print("✓ 控制符投影与展示键 NFKC 折叠")


def test_date_internal_whitespace_and_day_suffix():
    """空格写法中文日期、未补零数字分隔 + 日/号 与既有写法同口径。"""
    base = date(2026, 1, 1)
    assert normalize_date("3 月 4 日", base) == "2026-03-04"
    assert normalize_date("2026 年 3 月 4 日", base) == "2026-03-04"
    assert normalize_date("3 月4日", base) == "2026-03-04"
    assert normalize_date("2026/3/4号", base) == "2026-03-04"
    assert normalize_date("2026-3-4日", base) == "2026-03-04"
    assert normalize_date("2026.3.4号", base) == "2026-03-04"
    assert normalize_date("3 . 4", base) == "2026-03-04"
    assert normalize_date("下个月 3 号", base) == "2026-02-03"
    # 多写一位日号的错写日期仍不能被静默改写
    assert normalize_date("2026-11-100日", base) is None
    print("✓ 日期内部空白与日/号尾注")


def test_event_range_with_clock_suffix_keeps_year_anchor():
    """区间一侧带时间后缀时仍按整体区间锚定，不逐侧独立滚年。"""
    for base in (date(2026, 1, 1), date(2027, 3, 1)):
        data = {"start_date": "2026年12月30日", "end_date": "1月2日 18:00"}
        assert normalize_event_data(data, base) == {
            "start_date": "2026-12-30",
            "end_date": "2027-01-02",
        }
    assert normalize_event_data(
        {"start_date": "12月30日 18:00", "end_date": "2027年1月2日"},
        date(2027, 3, 1),
    ) == {"start_date": "2026-12-30", "end_date": "2027-01-02"}
    print("✓ 带时间的混合年份区间保持整体锚定")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_city_suffix_and_whitespace()
    test_city_two_char_names_with_suffix_preserved()
    test_date_iso_and_chinese_absolute()
    test_date_year_omitted_dot_slash()
    test_event_range_mixed_explicit_year_anchored()
    test_date_relative_days_and_weeks()
    test_date_month_end_and_next_month()
    test_normalize_event_data_copy_and_absolute_dates()
    test_extract_requirements_uses_normalized_event_data()
    test_date_year_rollover_for_past_month_day()
    test_invalid_event_dates_are_dropped()
    test_extract_requirements_ignores_unparseable_dates()
    test_event_date_range_is_consistent_across_year_boundary()
    test_event_range_containing_today_across_new_year()
    test_truncated_iso_dates_are_rejected_not_folded()
    test_normalize_date_defaults_to_request_clock()
    test_date_accepts_fullwidth_separators()
    test_dot_dates_and_long_time_suffix_guard()
    test_city_province_prefix_and_autonomous_region_aliases()
    test_city_traditional_and_cjk_internal_spaces()
    test_city_control_projection_and_display_normalization()
    test_date_internal_whitespace_and_day_suffix()
    test_event_range_with_clock_suffix_keeps_year_anchor()
    print("\n全部通过")
