"""行程按出发日期排序的共享口径（MemoryManager / memory-query 技能共用）。

两个后端的 ``get_trip_history`` 都按插入序返回，而备份恢复会把旧行程追加
到表尾：直接取尾部会把真实近期行程挤出窗口（跨会话总结与记忆查询都会
把用户描述成近期都在旧年份出行）。
"""
import functools
import re
import time
from datetime import date

from utils.timestamps import chronological_key
from utils.trip_export import normalize_identity_date

# 与 utils.trip_export 的身份日期形态完全同口径：分隔符兼容 /、点号与中文，
# 允许结尾「日 / 号」。此前用前缀匹配会把 "2026-03-12T10:00:00" 截成日期，
# 而状态筛选 / 统计 / 日历走 normalize_identity_date 的 fullmatch 视其为
# 无日期——同一批行程在「最近 5 条」与状态徽标里互相矛盾。
# 只做形态守卫；实际的归一复用 normalize_identity_date 的身份投影
# （剥终端控制符 / CR 归一），排序与状态 / 统计对含控制符的日期同口径。
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _tz_epoch() -> tuple[int, int, int, tuple[str, str]]:
    return (time.timezone, time.altzone, time.daylight, time.tzname)


@functools.lru_cache(maxsize=1 << 14)
def _cached_chronological_key(
    tz_epoch: tuple[int, int, int, tuple[str, str]], value: str
) -> str:
    """``chronological_key`` 的进程内记忆化（时区世代进键）。

    naive 时间戳按进程本地时区解释：tzset 切换后旧结果必须整体不命中
    （与 webapp/server 的同名缓存同一口径）。纯函数，输出逐字节不变。
    """
    return chronological_key(value)


@functools.lru_cache(maxsize=1 << 14)
def _normalized_date_key_text(text: str) -> str:
    normalized = normalize_identity_date(text)
    if not _ISO_DATE_RE.fullmatch(normalized):
        return ""
    try:
        return date.fromisoformat(normalized).isoformat()
    except ValueError:
        return ""


def normalized_date_key(value: object) -> str:
    """把常见历史日期写法（ISO / 未补零 / 斜杠 / 中文）归一成可比字符串。

    无法解析返回空串（排最前）：备份恢复允许原样保留旧格式日期，直接按
    字符串比较会把 3 月排到 12 月之后、斜杠日期排到最后。

    纯文本函数按输入字符串记忆化：/api/status 每次刷新对最多 5000 条
    行程重复归一同一批日期，记忆化后这部分从数十 ms 降到个位数 ms。
    """
    return _normalized_date_key_text(str(value or "").strip())


def trip_sort_key(trip: dict) -> tuple[str, str, str]:
    """按出发日期排序（缺失 / 非法日期排最前），最近行程取窗口尾部。

    第二键用归一后的时间序：JSON 后端实时写入 naive 本地时间，备份恢复 /
    同身份更新写入带偏移的 aware 串，两种格式混存时原始字符串的字典序
    不是时间序，同日行程的入选与提示词顺序会错。
    """
    return (
        normalized_date_key(trip.get("start_date")),
        _cached_chronological_key(
            _tz_epoch(), str(trip.get("timestamp") or "")
        ),
        str(trip.get("trip_id") or ""),
    )
