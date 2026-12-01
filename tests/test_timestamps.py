"""utils.timestamps 排序工具测试（无需 API Key、不访问网络）。

运行：python tests/test_timestamps.py
"""
import os
import sys
from datetime import datetime, timedelta, timezone

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.timestamps import chronological_key, to_aware


def test_to_aware_parses_naive_and_aware():
    naive = to_aware("2026-11-02T10:00:00")
    assert naive is not None and naive.tzinfo is not None
    aware = to_aware("2026-11-02T07:00:00+00:00")
    assert aware == datetime(2026, 11, 2, 7, 0, tzinfo=timezone.utc)
    assert to_aware("") is None and to_aware(None) is None
    assert to_aware("not-a-date") is None
    print("✓ naive 补齐本机时区，带时区 / 非法输入处理正确")


def test_chronological_key_compares_by_instant():
    # 02:00+09:00 = 前一日 17:00Z，早于 16:00Z；但字符串序恰好相反
    earlier = chronological_key("2026-11-02T02:00:00+09:00")  # 2026-11-01T17:00Z
    later = chronological_key("2026-11-02T16:00:00+00:00")  # 2026-11-02T16:00Z
    raw_earlier = "2026-11-02T02:00:00+09:00"
    raw_later = "2026-11-02T16:00:00+00:00"
    assert raw_earlier < raw_later  # 字符串序把它们排错了方向
    assert earlier < later, "按键应换算成 UTC 后比较"
    assert chronological_key("") == ""
    print("✓ 不同时区表示按真实时刻排序（字符串序不可靠）")


def test_naive_and_aware_same_instant_share_key():
    naive_key = chronological_key("2026-11-02T10:00:00")
    naive_dt = datetime(2026, 11, 2, 10, 0)
    utc_instant = datetime.fromtimestamp(naive_dt.timestamp(), tz=timezone.utc)
    assert naive_key == utc_instant.isoformat(), "naive 键必须等于该墙钟时刻的真实 UTC"
    print("✓ naive 与本机墙钟时刻的真实 UTC 键一致")


def test_z_suffix_accepted():
    """合法 UTC 写法 ...Z（Python 3.10 的 fromisoformat 不支持）也能解析。"""
    assert to_aware("2026-11-02T10:00:00Z") == datetime(
        2026, 11, 2, 10, 0, tzinfo=timezone.utc
    )
    assert to_aware("2026-11-02T10:00:00z") == datetime(
        2026, 11, 2, 10, 0, tzinfo=timezone.utc
    )
    assert chronological_key("2026-11-02T10:00:00Z") == chronological_key(
        "2026-11-02T10:00:00+00:00"
    )
    print("✓ Z 后缀时间戳解析为 UTC")


def test_naive_uses_dst_offset_of_that_moment():
    """夏令时地区：冬季 naive 时间戳按冬季偏移解释，不能用当前（夏季）定值偏移。"""
    if sys.platform == "win32":
        print("✓ 跳过：Windows 没有 tzset（该场景由 Linux CI 覆盖）")
        return
    import time

    old = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()
        winter = to_aware("2026-01-15T12:00:00")
        summer = to_aware("2026-07-15T12:00:00")
        assert winter is not None and winter.utcoffset() == timedelta(hours=1), winter
        assert summer is not None and summer.utcoffset() == timedelta(hours=2), summer
        # 同一真实时刻的 naive 与 Z 写法键一致（冬季 12:00 本地 = 11:00Z）
        assert chronological_key("2026-01-15T12:00:00") == chronological_key(
            "2026-01-15T11:00:00Z"
        )
    finally:
        if old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old
        time.tzset()
    print("✓ naive 时间戳按当日 DST 偏移解释")


def test_chronological_key_extreme_years_do_not_raise():
    """极端年份换算 UTC 越界：返回空键（排在最前），不能抛 OverflowError。"""
    assert chronological_key("0001-01-01T00:00:00+08:00") == ""
    assert chronological_key("9999-12-31T23:59:59-05:00") == ""
    # 正常日期不受影响（+08:00 换算到前一天 16:00Z）
    assert chronological_key("2026-01-01T00:00:00+08:00").startswith("2025-12-31")
    print("✓ 极端年份的排序键安全返回")


def test_iso8601_basic_formats_parse_cross_version():
    """+0800 / +08 偏移与逗号小数（3.11 起才接受）在 3.10 上也应解析。"""
    expected = datetime(2026, 11, 2, 2, 0, tzinfo=timezone.utc)
    assert to_aware("2026-11-02T10:00:00+0800") == expected
    assert to_aware("2026-11-02T10:00:00+08") == expected
    assert to_aware("2026-11-02T10:00:00,5") is not None
    assert to_aware("2026-11-02T10:00:00,5").microsecond == 500000
    assert to_aware("2026-11-02T10:00:00.5") == to_aware(
        "2026-11-02T10:00:00.500000"
    )
    assert chronological_key("2026-11-02T10:00:00+0800") == chronological_key(
        "2026-11-02T10:00:00+08:00"
    )
    assert chronological_key("2026-11-02T10:00:00,5") != ""
    assert chronological_key("2026-11-02T10:00:00,5") == chronological_key(
        "2026-11-02T10:00:00.500000"
    )
    print("✓ 基本格式偏移 / 逗号小数跨运行时一致解析")


def test_date_only_and_naive_unchanged_by_normalization():
    """归一不误伤 date-only（当日 00:00 本地）与普通 naive 时间戳。"""
    date_only = to_aware("2026-11-08")
    assert date_only is not None
    assert (date_only.year, date_only.month, date_only.day) == (2026, 11, 8)
    assert date_only.hour == 0 and date_only.minute == 0
    assert to_aware("2026-11-02T10:00:00") == datetime(
        2026, 11, 2, 10, 0, tzinfo=to_aware("2026-11-02T10:00:00").tzinfo
    )
    assert to_aware("2026-11-02T10:00:00+08:00") == datetime(
        2026, 11, 2, 2, 0, tzinfo=timezone.utc
    )
    print("✓ date-only / naive / 冒号偏移语义不变")


def test_iso8601_no_separator_forms_parse_cross_version():
    """ISO 8601 基本格式（无分隔符）在 3.10 上也应解析为同一时刻。"""
    expected = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
    assert to_aware("20261128T100000Z") == expected
    assert to_aware("20261128T100000+0800") == to_aware(
        "2026-11-28T10:00:00+0800"
    )
    assert to_aware("20261128") == to_aware("2026-11-28")
    assert chronological_key("20261128T100000Z") == chronological_key(
        "2026-11-28T10:00:00Z"
    )
    # 10 位 epoch 数字串不能被当成日期展开
    assert to_aware("1764331200") is None
    print("✓ 无分隔符 ISO 基本格式跨运行时解析一致")


def test_display_local_timestamp_converts_and_keeps_invalid():
    """导出展示换算到本机时区；非法值保留原文。"""
    from utils.timestamps import display_local_timestamp

    aware = to_aware("2026-11-27T17:00:00+00:00")
    assert display_local_timestamp("2026-11-27T17:00:00+00:00") == (
        aware.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    )
    # naive 本地时间换算后墙钟不变
    assert display_local_timestamp("2026-11-05T10:01:00") == (
        "2026-11-05 10:01:00"
    )
    assert display_local_timestamp("t1") == "t1"
    assert display_local_timestamp("") == ""
    print("✓ 展示时间戳换算本地时区且非法值保留原文")


def test_clock_request_timezone_binding():
    """请求时区绑定后 clock.now/today 按该时区解释，重置后回退本地。"""
    from datetime import timedelta

    from utils import clock

    zone = timezone(timedelta(hours=9))
    token = clock.use_timezone(zone)
    try:
        assert clock.now().utcoffset() == timedelta(hours=9)
        assert clock.today() == clock.now().date()
    finally:
        clock.reset(token)
    assert clock.current_timezone() is None
    # 未绑定回退进程本地时间（naive，与既有 datetime.now() 同口径）
    assert clock.now().tzinfo is None
    assert clock.today() == datetime.now().date()
    print("✓ 请求时区绑定与重置")


def test_clock_freezes_request_instant():
    """绑定时冻结「现在」：同回合跨午夜各阶段对「明天」解析出同一日期。"""
    import time as time_module

    from utils import clock

    token = clock.use_timezone(None)
    try:
        frozen = clock.now()
        time_module.sleep(0.05)
        assert clock.now() == frozen, "同一请求内多次取时钟必须返回同一时刻"
        assert clock.today() == frozen.date()
    finally:
        clock.reset(token)
    time_module.sleep(0.05)
    assert clock.now() != frozen, "重置后恢复读取系统时钟"
    print("✓ 请求时刻冻结（跨午夜回合同一口径）")


def test_future_cutoff_key_excludes_future_timestamps():
    """未来上界 = 现在 + 1 小时（UTC 排序键），与存储层最近 N 条同口径。"""
    from utils.timestamps import future_cutoff_key

    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    cutoff = future_cutoff_key(now)
    assert cutoff == "2026-12-01T01:00:00+00:00"
    assert chronological_key("2026-12-01T00:59:59+00:00") <= cutoff
    assert chronological_key("2026-12-01T01:00:01+00:00") > cutoff
    assert chronological_key("2030-01-01T00:00:00+08:00") > cutoff
    # 缺省用当前时钟：一年后的时间戳必然是未来
    assert chronological_key("2099-01-01T00:00:00+08:00") > (
        future_cutoff_key()
    )
    print("✓ 未来时间戳上界（now + 1 小时）")


def test_display_local_timestamp_explicit_zone():
    """显式时区参数按该时区换算；缺省与进程本地行为一致。"""
    from zoneinfo import ZoneInfo

    from utils.timestamps import display_local_timestamp

    value = "2026-11-30T16:30:00+00:00"
    assert display_local_timestamp(
        value, tz=ZoneInfo("Asia/Shanghai")
    ) == "2026-12-01 00:30:00"
    assert display_local_timestamp(value, tz=ZoneInfo("UTC")) == (
        "2026-11-30 16:30:00"
    )
    assert display_local_timestamp(value) == to_aware(value).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    print("✓ 展示时间戳支持显式时区（Web 导出接浏览器时区）")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_to_aware_parses_naive_and_aware()
    test_chronological_key_compares_by_instant()
    test_naive_and_aware_same_instant_share_key()
    test_z_suffix_accepted()
    test_iso8601_basic_formats_parse_cross_version()
    test_date_only_and_naive_unchanged_by_normalization()
    test_naive_uses_dst_offset_of_that_moment()
    test_chronological_key_extreme_years_do_not_raise()
    test_iso8601_no_separator_forms_parse_cross_version()
    test_display_local_timestamp_converts_and_keeps_invalid()
    test_clock_request_timezone_binding()
    test_clock_freezes_request_instant()
    test_future_cutoff_key_excludes_future_timestamps()
    test_display_local_timestamp_explicit_zone()
    print("\n全部通过")
