"""时间戳归一与排序工具。

存储层可能同时存在两种时间戳：JSON 后端写入的 naive 本地时间
（``datetime.now().isoformat()``）与 PostgreSQL 读回的带时区 ISO。直接按
字符串比较会把不同偏移的同一时刻排错（例如 ``10:00+00:00`` 与
``12:00+08:00`` 是同一时刻，但字符串序不同），这里统一换算成 UTC 再比较。

naive 时间戳按「该时刻」的本机时区解释（含夏令时）：不能用
``datetime.now().astimezone().tzinfo``——那是一个定值偏移，夏令时地区在
7 月运行时会用 +02:00 解释 1 月的墙钟时间，排序相差一小时。
"""
import functools
import re
import time
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

# 「未来时间戳」容差：备份恢复 / 导入允许保留超前时间戳（年份上限 2100），
# 存储层「最近 N 条」窗口以 now + 该容差为上界把它们当异常数据排除；会话
# 列表 / CLI / 合集导出的「最近更新」必须用同一口径，否则一条 2030 年的
# 导入消息会让会话永久置顶、前端按未来日期显示「今天」。
FUTURE_SKEW = timedelta(hours=1)

# ISO 8601 基本格式（``+0800`` / ``+08``）与逗号小数只在 3.11 起被
# ``datetime.fromisoformat`` 接受；项目支持 3.10，同一份备份在 3.10 上
# 解析失败（排序键为空、导入丢时间），3.12 上却正常。这里在解析前做一次
# 受控归一：偏移统一成 ``±HH:MM``、小数统一成点号且补齐 6 位，
# 只改写「整串是带时分秒的本地时间 + 偏移」/「小数后紧跟偏移或结尾」的形态，
# date-only 与 naive 时间戳不受影响。
_OFFSET_DT = re.compile(
    r"^(?P<base>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:[.,]\d*)?)?)"
    r"(?P<off>[+-]\d{2}(?::?\d{2})?)$"
)
_FRACTION = re.compile(r"\.(\d+)(?=[+-]\d{2}|$)")


_BASIC_ISO = re.compile(
    r"^(?P<y>\d{4})(?P<mo>\d{2})(?P<d>\d{2})"
    r"(?:[T ](?P<h>\d{2})(?P<mi>\d{2})?(?P<s>\d{2})?"
    r"(?P<frac>[.,]\d+)?(?P<off>Z|[+-]\d{2}(?::?\d{2})?)?)?$"
)


def _expand_basic_iso(text: str) -> str:
    """把 ISO 8601 基本格式（20261128T100000+0800）展开为扩展格式。

    3.11 起 ``fromisoformat`` 才接受无分隔符写法；同一份备份在 3.10 上
    会解析失败（排序键为空、导入丢时间、恢复时时间戳被替换）。只展开
    整串都是 4+2+2 位日期（可选时间/偏移）的形态，避免误伤 10 位 epoch
    数字串与已经是扩展格式的文本。
    """
    match = _BASIC_ISO.fullmatch(text)
    if match is None:
        return text
    expanded = f"{match.group('y')}-{match.group('mo')}-{match.group('d')}"
    hour = match.group("h")
    if hour is not None:
        expanded += f"T{hour}:{match.group('mi') or '00'}"
        if match.group("s") is not None:
            expanded += f":{match.group('s')}"
        if match.group("frac") is not None:
            expanded += match.group("frac")
        if match.group("off") is not None:
            expanded += match.group("off")
    return expanded


def _normalize_iso(text: str) -> str:
    """把 3.11+ 才接受的 ISO 8601 写法归一到 3.10 也能解析的形式。"""
    # 逗号小数 → 点小数（只替换数字之间的逗号，避免误伤任意文本）
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    text = _expand_basic_iso(text)
    match = _OFFSET_DT.match(text)
    if match is not None:
        offset = match.group("off")
        sign, digits = offset[0], offset[1:].replace(":", "")
        hours = digits[:2]
        minutes = digits[2:4] if len(digits) >= 4 else "00"
        text = f"{match.group('base')}{sign}{hours}:{minutes}"
    # 3.10 的 fromisoformat 只接受 3 或 6 位小数：高位截断到 6 位后再补齐
    text = _FRACTION.sub(
        lambda found: "." + found.group(1)[:6].ljust(6, "0"), text
    )
    return text


def parse_iso_datetime(value: Any) -> "datetime | None":
    """解析 ISO 8601 时间戳；非法 / 缺失返回 None。

    Python 3.10 的 ``datetime.fromisoformat`` 不接受 ``Z`` 后缀、
    ``+0800`` / ``+08`` 偏移与逗号小数（3.11 起才支持），而它们都是
    合法的 ISO 8601 写法。先归一（见 :func:`_normalize_iso`）再解析，
    保证同一份数据在受支持的 3.10–3.12 上结果一致。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    text = _normalize_iso(text)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def localize_naive(parsed: datetime) -> datetime:
    """给 naive 本地墙钟时间补上该时刻的本机 UTC 偏移（按当日 DST 规则）。

    ``datetime.timestamp()`` 用 mktime 语义把 naive 视为本地时间，夏令时
    切换日之前的墙钟时间会得到当时的偏移；再用「本地墙钟 - UTC 墙钟」
    求出该时刻的实际偏移。极端日期（Windows 上早于 1970）回退到当前偏移。
    """
    try:
        epoch = parsed.timestamp()
        local_wall = datetime.fromtimestamp(epoch)
        utc_wall = datetime.fromtimestamp(epoch, tz=timezone.utc).replace(
            tzinfo=None
        )
        return parsed.replace(tzinfo=timezone(local_wall - utc_wall))
    except (OSError, OverflowError, ValueError):
        return parsed.replace(tzinfo=datetime.now().astimezone().tzinfo)


def to_aware(value: Any) -> "datetime | None":
    """解析为带时区 datetime；naive 按本机时区解释，非法 / 缺失返回 None。"""
    parsed = parse_iso_datetime(value)
    if parsed is not None and parsed.tzinfo is None:
        parsed = localize_naive(parsed)
    return parsed


def display_local_timestamp(
    value: Any,
    fmt: str = "%Y-%m-%d %H:%M:%S",
    tz: tzinfo | None = None,
) -> str:
    """时间戳的本地展示文本（导出 / 列表同一口径）。

    PostgreSQL 读回带时区的 UTC、JSON 后端存 naive 本地时间：原样输出会让
    东八区用户在导出的 Markdown 里看到前一天的 UTC 钟点。这里统一换算到
    本机时区展示；非法 / 缺失值保留原文（不丢数据）。

    ``tz`` 显式给出时按该时区换算（Web 导出接浏览器上报时区：容器 TZ=UTC
    部署下进程本地等于 UTC，无参调用会整体早 8 小时、可落到前一天）；
    ``tz=None`` 与 ``astimezone()`` 等价，即进程本地时区。
    """
    text = str(value if value is not None else "")
    aware = to_aware(text)
    if aware is None:
        return text
    try:
        return aware.astimezone(tz).strftime(fmt)
    except (OverflowError, OSError, ValueError):
        # 极端年份（0001/9999 带偏移）换算本地时区会越界：保留原文
        return text


def chronological_key(value: Any) -> str:
    """可比较的排序键：换算成 UTC 的 ISO 文本；非法 / 缺失排在最前。"""
    aware = to_aware(value)
    if aware is None:
        return ""
    try:
        return aware.astimezone(timezone.utc).isoformat()
    except (OverflowError, ValueError, OSError):
        # 极端年份（如 0001-01-01+08:00）换算 UTC 会越出 datetime 范围：
        # 与解析失败同一口径排在最前，不能让排序键把整份导出 / 导入打崩
        return ""


# 备份导入对同一条时间戳串至少解析三遍（预检 prepare、写入 prepare、
# 合并排序各一次），每遍都走完整 ISO 解析与时区换算。只在导入链路的
# 纯函数入口记忆化：键含时区世代，进程内切换时区后旧值不再命中；导入
# 结束（utils/user_import.import_user_data）清空，避免大备份长期占用
# 进程内存。缓存只接受字符串键——chronological_key 的调用方还可能传入
# datetime / None 等不可哈希值，那些走原函数。
def _tz_epoch() -> tuple[int, int, int, tuple[str, str]]:
    return (time.timezone, time.altzone, time.daylight, time.tzname)


@functools.lru_cache(maxsize=1 << 17)
def _cached_import_chronological_key(
    tz_epoch: tuple[int, int, int, tuple[str, str]], value: str
) -> str:
    return chronological_key(value)


def import_chronological_key(value: Any) -> str:
    """导入链路专用：与 :func:`chronological_key` 同口径、按字符串记忆化。"""
    if isinstance(value, str):
        return _cached_import_chronological_key(_tz_epoch(), value)
    return chronological_key(value)


def clear_import_chronological_cache() -> None:
    """清空导入链路的排序键缓存（导入结束 / 测试隔离用）。"""
    _cached_import_chronological_key.cache_clear()


def future_cutoff_key(now: "datetime | None" = None) -> str:
    """「最近更新」允许的最大时间戳排序键（现在 + :data:`FUTURE_SKEW`）。

    与 :func:`chronological_key` 同形，调用方直接比较：
    ``chronological_key(ts) > future_cutoff_key()`` 即视为未来异常数据。
    ``now`` 缺省取当前 UTC 时刻；仅供测试注入，naive 值按 UTC 解释。
    """
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    try:
        return (moment + FUTURE_SKEW).astimezone(timezone.utc).isoformat()
    except (OverflowError, ValueError, OSError):
        # 极端年份无法加容差（系统时钟已接近 9999 年）：等价于不排除任何值，
        # 返回最大可比较键而不是空串（空串会把所有时间戳都判成未来）
        return "9999-12-31T23:59:59.999999+00:00"
