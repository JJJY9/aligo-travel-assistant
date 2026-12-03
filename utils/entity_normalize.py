"""实体归一（v2.0）：城市名与中文日期。

用途：事项收集 / 行程校验拿到的城市与日期可能是「杭州市」「2026年3月4日」
「下周三」「月底」等写法；统一归一后再进入调度、求解与校验，避免同一实体
在不同环节被当成不同值。
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from typing import Any

from utils.console import strip_terminal_controls

_CITY_SUFFIXES = ("特别行政区", "自治区", "省", "市")

# 省级全称前缀：城市身份按「浙江省杭州市 → 杭州」折叠省名，与「杭州」同一
# 身份（对话 / 导入常给全称，面板与历史多为简称）。按长度降序排列，避免
# 「广西」之类短名抢先匹配到更长的自治区全称。
_PROVINCE_PREFIXES = (
    "新疆维吾尔自治区",
    "广西壮族自治区",
    "宁夏回族自治区",
    "香港特别行政区",
    "澳门特别行政区",
    "内蒙古自治区",
    "西藏自治区",
    "黑龙江省",
    "河北省",
    "山西省",
    "辽宁省",
    "吉林省",
    "江苏省",
    "浙江省",
    "安徽省",
    "福建省",
    "江西省",
    "山东省",
    "河南省",
    "湖北省",
    "湖南省",
    "广东省",
    "海南省",
    "四川省",
    "贵州省",
    "云南省",
    "陕西省",
    "甘肃省",
    "青海省",
    "台湾省",
    "北京市",
    "天津市",
    "上海市",
    "重庆市",
)
_PROVINCE_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(map(re.escape, _PROVINCE_PREFIXES)) + r")(.{2,})$",
    re.S,
)

# 自治区全称剥掉「自治区」后仍残留民族名（「广西壮族」/「新疆维吾尔」/
# 「宁夏回族」），与简称不是同一身份；自治州 / 地区按显式白名单折叠，
# 不做通用「X族」剥离（克孜勒苏柯尔克孜、巴音郭楞蒙古这类名字没有「族」
# 字，通用规则反而会截错）。
_CITY_ALIASES = {
    "新疆维吾尔": "新疆",
    "广西壮族": "广西",
    "宁夏回族": "宁夏",
    "恩施土家族苗族自治州": "恩施",
    "延边朝鲜族自治州": "延边",
    "大理白族自治州": "大理",
    "阿里地区": "阿里",
}

# 常见地名的繁体字 → 简体字（只收无歧义的地名用字）。不引入完整繁简
# 转换：字符级逐字映射足以覆盖「香港特別行政區」「臺北」「烏魯木齊」。
_TRAD_FROM = "臺灣區別門東廣寧縣蓮義園興陽慶貴雲陝遼蘇贛閩粵瓊濟島莊爾齊鶴崗嶽蘭銀烏魯鄭開漢長廈龍濱連瀋內"
_TRAD_TO = "台湾区别门东广宁县莲义园兴阳庆贵云陕辽苏赣闽粤琼济岛庄尔齐鹤岗岳兰银乌鲁郑开汉长厦龙滨连沈内"
_TRAD_TO_SIMP = str.maketrans(_TRAD_FROM, _TRAD_TO)

# CJK 汉字之间的空白（普通空格、制表符、NBSP、全角空格与 U+2000 区）在
# 城市身份里折叠：「上 海」「上　海」与「上海」是同一城市；拉丁词之间的
# 空格必须保留（New York）。SQL 投影用同一字符类镜像。
_CJK_CLASS = "㐀-䶿一-鿿豈-﫿"
_CJK_SPACE_CLASS = " \t 　 - "
_CJK_GAP_RE = re.compile(
    "([" + _CJK_CLASS + "])[" + _CJK_SPACE_CLASS + "]+([" + _CJK_CLASS + "])"
)


def _collapse_cjk_spaces(text: str) -> str:
    """折叠 CJK 之间的空白；循环到稳定覆盖「上 海 市」这类连续间隙。

    与 PG SQL 投影的全局 regexp_replace 同语义（SQL 不支持后行断言，需要
    多遍）：每遍替换不重叠的「汉字 空白 汉字」，最多城市名长度几遍即稳定。
    """
    while True:
        collapsed = _CJK_GAP_RE.sub(r"\1\2", text)
        if collapsed == text:
            return text
        text = collapsed


_CN_WEEKDAYS = {
    "一": 0,
    "二": 1,
    "三": 2,
    "四": 3,
    "五": 4,
    "六": 5,
    "日": 6,
    "天": 6,
}
_RELATIVE_DAYS = {
    "今天": 0,
    "今日": 0,
    "明天": 1,
    "明日": 1,
    "后天": 2,
    "大后天": 3,
}
_WEEK_PREFIX_OFFSET = {
    "下下周": 14,
    "下周": 7,
    "本周": 0,
    "这周": 0,
    "周": 0,
    "星期": 0,
}


def _city_projection(text: str) -> str:
    """城市身份的文本投影：与行程身份层（utils/trip_export）同序清洗。

    CRLF / CR → LF、U+2028 / U+2029 → 空格、剥终端控制字符与 BOM。身份层
    先做同一投影再调本模块；统计 / 展示侧直接调用本函数时也要同口径，
    否则「上海\\x01」这类控制符变体在同一面板会被算成两座城市。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(" ", " ").replace(" ", " ")
    return strip_terminal_controls(text).replace("﻿", "")


def normalize_city(value: object) -> str:
    """把城市名归一为身份/统计键（「浙江省杭州市」「杭州市」→「杭州」）。

    处理顺序：控制符投影 → 繁简 → CJK 内部空白 → 省级全称前缀 → 单层
    行政后缀 → 自治区 / 自治州别名。剥后缀后至少保留两个字：「芒市」
    「津市」「沙市」这类市名本身含「市」的合法地名不能被归一成单字（与
    utils/weather.py 的城名变体守卫同一口径）。

    该结果是存储去重、行程身份与统计键的共用口径（utils/trip_export
    ``normalize_identity_text`` 直接委托本函数）；任何改动都必须与
    ``context/postgres_long_term_memory`` 的 SQL 投影保持同口径。
    """
    text = _city_projection(str(value or "")).strip()
    if not text:
        return ""
    text = text.translate(_TRAD_TO_SIMP)
    text = _collapse_cjk_spaces(text)
    # 省级前缀先折叠再剥后缀：「云南省芒市」先变「芒市」才能保住两字守卫
    # （先剥后缀会得到「云南省芒」）；「浙江省杭州市」→「杭州市」→「杭州」
    text = _PROVINCE_PREFIX_RE.sub(r"\1", text)
    for suffix in _CITY_SUFFIXES:
        if text.endswith(suffix) and len(text) - len(suffix) >= 2:
            text = text[: -len(suffix)]
            break
    text = text.strip()
    text = _CITY_ALIASES.get(text, text)
    return text.strip()


def normalize_city_display(value: object) -> str:
    """展示层城市键：在身份归一之上再做 NFKC 与不可见格式符剥离。

    全角 / 兼容字符（``Ｔｏｋｙｏ``）与零宽字符变体不参与存储身份（PG 的
    SQL 投影无法复刻 NFKC，改身份会破坏双后端候选匹配），但面板的到访
    城市与常去目的地按展示键聚合，避免同一城市显示成两个 chip。
    """
    from utils.invisible_text import strip_invisible_format

    text = unicodedata.normalize("NFKC", strip_invisible_format(str(value or "")))
    return normalize_city(text)


_CLOCK_SUFFIX_RE = re.compile(
    r"[T\s]+\d{1,2}[:：]\d{2}(?::\d{2}(?:[.,]\d+)?)?"
    r"(?:Z|[+-]\d{2}:?\d{2})?$"
)


def strip_clock_suffix(text: str) -> str:
    """剥离日期末尾的时间段（``2026-12-1 09:00`` → ``2026-12-1``）。

    未补零日号 + 时间时第 11 个字符恰是时间数字（``2026-12-1 09:00`` 的
    下标 10 是 ``'0'``），会被「多一位日号」守卫误判为非法日期而整字段
    丢弃；带时间的日期本应按日期归一（与 ``_trip_date`` 文档口径一致）。
    """
    if not isinstance(text, str):
        return text
    # 合法日期 + 时间串远短于 64 字符；超长值不可能是日期，直接原样返回，
    # 避免 _CLOCK_SUFFIX_RE 的 [T\s]+ 在长 T / 空白串上逐位回溯成 O(n²)
    if len(text) > 64:
        return text
    return _CLOCK_SUFFIX_RE.sub("", text)


def _parse_iso(text: str) -> str | None:
    text = strip_clock_suffix(text)
    # 未补零数字分隔日期带「日 / 号」尾注时整串不足 10 字符（``2026/3/4号``
    # 只有 9 字），text[:10] 会把尾注带上而失配；补零形态却能通过。先剥
    # 一个尾注再走原有的「多一位日号」守卫（2026-11-100日 仍被拒绝）。
    if text.endswith(("日", "号")):
        text = text[:-1].rstrip()
    # 末尾紧跟数字的串（2026-11-100）是写错位的日期，不能盲截前 10 位
    # 当成合法日期：那会把「100 日」静默改写成 10 号。
    if len(text) > 10 and text[10].isdigit():
        return None
    match = re.fullmatch(
        r"(\d{4})[-/.－／．](\d{1,2})[-/.－／．](\d{1,2})", text[:10]
    )
    if not match:
        return None
    try:
        return date(
            int(match.group(1)), int(match.group(2)), int(match.group(3))
        ).isoformat()
    except ValueError:
        return None


def normalize_date(
    value: object, today: date | None = None
) -> str | None:
    """把常见中文 / ISO 日期归一为 ``YYYY-MM-DD``；无法解析返回 None。

    支持：ISO（含斜杠）、``3月4日`` / ``2026年3月4日``、今天 / 明天 /
    后天 / 大后天、本周 / 下周 / 下下周 / 周X / 星期X、下个月N号、月底。
    未写年份的日期按 ``today`` 所在年、已过去的月日顺延到明年；
    ``周X`` 未指明周次时取未来最近一天。
    """
    if today is None:
        # 与同模块 normalize_event_range / normalize_event_data 的缺省同一
        # 口径：Web 请求已绑定浏览器时区，省略 today 的调用（如自定义技能
        # 复用本函数）不能按服务器日期解析「明天」，否则跨日时整体早一天
        from utils.clock import today as clock_today

        base = clock_today()
    else:
        base = today
    text = str(value or "").strip()
    if not text:
        return None
    # 带时间的日期先剥离时间段：中文 / 未补零日号 + 时间都要按日期归一
    text = strip_clock_suffix(text)

    iso = _parse_iso(text)
    if iso:
        return iso

    # 年份省略的点号 / 斜杠月日（prompt 明确允许「2.27」「3/5」）：与
    # 「N月N日」同口径，已过去则顺延到明年
    match = re.fullmatch(r"(\d{1,2})\s*[./．／]\s*(\d{1,2})", text)
    if match:
        try:
            parsed = date(base.year, int(match.group(1)), int(match.group(2)))
        except ValueError:
            return None
        if parsed < base:
            try:
                parsed = parsed.replace(year=base.year + 1)
            except ValueError:  # 2月29日落到非闰年
                return None
        return parsed.isoformat()

    if text in _RELATIVE_DAYS:
        return (base + timedelta(days=_RELATIVE_DAYS[text])).isoformat()

    match = re.fullmatch(
        r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]?", text
    )
    if match:
        explicit_year = match.group(1)
        year = int(explicit_year) if explicit_year else base.year
        try:
            parsed = date(year, int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
        # 无年份的月日已过去时按明年算（11 月说「1月5日」指的是明年），
        # 与上面「周X 取未来最近一天」一致；跨年输出过去日期会让规划 /
        # 校验拿到早已结束的行程
        if explicit_year is None and parsed < base:
            try:
                parsed = parsed.replace(year=year + 1)
            except ValueError:  # 2月29日落到非闰年
                return None
        return parsed.isoformat()

    match = re.fullmatch(
        r"(下下周|下周|本周|这周|周|星期)([一二三四五六日天])", text
    )
    if match:
        prefix, weekday_text = match.group(1), match.group(2)
        monday = base - timedelta(days=base.weekday())
        target = monday + timedelta(
            days=_WEEK_PREFIX_OFFSET[prefix] + _CN_WEEKDAYS[weekday_text]
        )
        # 「周三」未指明周次：今天已过则取下周
        if prefix in ("周", "星期") and target < base:
            target += timedelta(days=7)
        return target.isoformat()

    match = re.fullmatch(r"下个?月\s*(\d{1,2})\s*[日号]?", text)
    if match:
        if base.month == 12:
            year, month = base.year + 1, 1
        else:
            year, month = base.year, base.month + 1
        try:
            return date(year, month, int(match.group(1))).isoformat()
        except ValueError:
            return None

    if text in ("月底", "月末"):
        if base.month == 12:
            first_next = date(base.year + 1, 1, 1)
        else:
            first_next = date(base.year, base.month + 1, 1)
        return (first_next - timedelta(days=1)).isoformat()
    if text == "月初":
        return date(base.year, base.month, 1).isoformat()
    return None


_MONTH_DAY_RE = re.compile(
    r"^\s*(?:(?P<month_cn>\d{1,2})\s*月\s*(?P<day_cn>\d{1,2})\s*[日号]?"
    r"|(?P<month_num>\d{1,2})\s*[./．／]\s*(?P<day_num>\d{1,2}))\s*$"
)


def _month_day(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = _MONTH_DAY_RE.fullmatch(value)
    if not match:
        return None
    month = int(match.group("month_cn") or match.group("month_num"))
    day = int(match.group("day_cn") or match.group("day_num"))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    return month, day


def _normalize_event_range(
    start_raw: str, end_raw: str, base: date
) -> tuple[str, str] | None:
    """把无年份的月日区间作为整体解析，避免起止分别顺延导致区间倒置。

    选择顺序：包含今天的区间（行程进行中）→ 最近的未来区间 → 今年区间。
    """
    start_md = _month_day(start_raw)
    end_md = _month_day(end_raw)
    if start_md is None or end_md is None:
        return None
    candidates: list[tuple[date, date]] = []
    # 跨年区间（12月28日–1月3日）若今天落在 1 月 1 日到结束日之间，
    # 「包含今天的区间」要从上一年起算；只生成今年/明年会把进行中的行程
    # 推到约 11 个月后。非跨年区间不加上一年候选，避免 2 月 29 日之类
    # 边界把「今年区间」兜底成过去的日期。
    start_years: tuple[int, ...] = (base.year, base.year + 1)
    if end_md < start_md:
        start_years = (base.year - 1, base.year, base.year + 1)
    for start_year in start_years:
        try:
            start = date(start_year, *start_md)
            end_year = start_year if end_md >= start_md else start_year + 1
            end = date(end_year, *end_md)
        except ValueError:
            continue
        candidates.append((start, end))
    if not candidates:
        return None
    for start, end in candidates:
        if start <= base <= end:
            return start.isoformat(), end.isoformat()
    future = [pair for pair in candidates if pair[0] >= base]
    if future:
        start, end = min(future, key=lambda pair: pair[0])
        return start.isoformat(), end.isoformat()
    start, end = candidates[0]
    return start.isoformat(), end.isoformat()


def _explicit_year(value: object) -> int | None:
    """取出显式年份（``2026年…`` / ``2026-…`` / ``2026/…``），无则 None。"""
    if not isinstance(value, str):
        return None
    match = re.match(r"^\s*(\d{4})\s*(?:年|[-/.－／．])", value)
    if not match:
        return None
    return int(match.group(1))


def _normalize_mixed_year_range(
    start_raw: str, end_raw: str, base: date
) -> tuple[str, str] | None:
    """起止只有一侧带年份时，用显式年份锚定另一侧的月日。

    逐侧调用 normalize_date 会让无年份一侧按「已过去就顺延」独立滚动，
    「2026年3月4日 – 3月6日」被拆成 2026-03-04 / 2027-03-06。这里以显式
    年份为锚：结束月日早于起始月日时视为跨年。
    """
    start_year = _explicit_year(start_raw)
    end_year = _explicit_year(end_raw)
    if (start_year is None) == (end_year is None):
        return None
    if start_year is not None:
        start_iso = normalize_date(start_raw, base)
        end_md = _month_day(end_raw)
        if start_iso is None or end_md is None:
            return None
        start = date.fromisoformat(start_iso)
        end_anchor = start.year if end_md >= (start.month, start.day) else start.year + 1
        try:
            end = date(end_anchor, *end_md)
        except ValueError:
            return None
        return start.isoformat(), end.isoformat()
    end_iso = normalize_date(end_raw, base)
    start_md = _month_day(start_raw)
    if end_iso is None or start_md is None:
        return None
    end = date.fromisoformat(end_iso)
    start_anchor = end.year if start_md <= (end.month, end.day) else end.year - 1
    try:
        start = date(start_anchor, *start_md)
    except ValueError:
        return None
    return start.isoformat(), end.isoformat()


def normalize_event_range(
    start: object, end: object, today: date | None = None
) -> tuple[str, str] | None:
    """把起止日期作为整体归一为 ISO 区间；无法整体解析返回 None。

    优先处理双方都无年份的月日区间（含今天 / 最近的未来区间），其次
    处理只有一侧带显式年份的混合区间；其它形态交给调用方逐字段处理。
    """
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    # 带时间的日期按日期参与区间整体解析（normalize_date 已确立的口径）：
    # 不先剥时间段时，_MONTH_DAY_RE 失配，混合年份区间会逐侧独立滚年，
    # 「2026年12月30日 – 1月2日 18:00」被算成 2027-01-02 或倒置。
    start_text, end_text = strip_clock_suffix(start.strip()), strip_clock_suffix(
        end.strip()
    )
    if not start_text or not end_text:
        return None
    base = today
    if base is None:
        from utils.clock import today as clock_today

        base = clock_today()
    pair = _normalize_event_range(start_text, end_text, base)
    if pair is not None:
        return pair
    return _normalize_mixed_year_range(start_text, end_text, base)


def normalize_event_data(
    data: object, today: date | None = None
) -> dict[str, Any]:
    """归一事项收集结果里的 origin / destination / 起止日期（副本）。"""
    if today is None:
        from utils.clock import today as clock_today

        base = clock_today()
    else:
        base = today
    if not isinstance(data, dict):
        return {}
    result = dict(data)
    for key in ("origin", "destination"):
        if key in result:
            result[key] = normalize_city(result[key])
    # 起止日期作为整体解析：双方无年份时避免逐条顺延把进行中的区间
    # 反转成明年；只有一侧带年份时用显式年份锚定另一侧的月日
    planned: dict[str, str] = {}
    start_raw = result.get("start_date")
    end_raw = result.get("end_date")
    if isinstance(start_raw, str) and isinstance(end_raw, str):
        pair = normalize_event_range(start_raw, end_raw, base)
        if pair is not None:
            planned = {"start_date": pair[0], "end_date": pair[1]}
    for key in ("start_date", "end_date"):
        if key in planned:
            result[key] = planned[key]
            continue
        if key in result:
            raw = result[key]
            normalized = normalize_date(raw, base)
            if normalized:
                result[key] = normalized
            elif isinstance(raw, str) and raw.strip():
                # 非法 / 不可能日期（非闰年 2月29日、3月32日）不能原样
                # 透传：下游会把任何非空字符串当成合法日期需求
                result.pop(key, None)
    return result
