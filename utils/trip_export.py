"""
行程导出渲染（Web API 与 CLI 共用）

- CSV：输出 UTF-8 BOM，便于 Excel 直接打开中文表头；对以 = + - @ 等开头的
  内容加前导单引号，防止 CSV 公式注入；
- iCalendar（ICS）：全天事件 + 前一天提醒，Web 的行程日历接口与
  `python cli.py trips-export --ics` 共用同一实现。
"""
import csv
import hashlib
import io
import logging
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any

from utils.console import strip_terminal_controls
from utils.json_safe import sanitize_json
from utils.timestamps import chronological_key

logger = logging.getLogger(__name__)


_FORMULA_CHARS = ("=", "+", "-", "@")
# OWASP 把 CR / LF / 制表符同样列为公式注入前缀：表格软件会先剥掉前导
# 空白 / 换行再把后续内容当公式求值
_FORMULA_PREFIXES = _FORMULA_CHARS + ("\t", "\r", "\n")

# 身份日期形态：分隔符兼容历史数据的 /（2026/3/12）、点号与中文写法
# （2026.3.12 / 2026年3月12日 / 12号：与 utils.trip_sort 的面板排序口径
# 一致，否则备份恢复保真的这类日期在 ICS 里不生成事件、HTML 排到最底），
# \d 兼容非 ASCII 数字（int() 会把它们解析成等价数值，输出统一为 ASCII）
_IDENTITY_DATE_RE = re.compile(
    r"(\d{4})[-/.年－／．](\d{1,2})[-/.月－／．](\d{1,2})[日号]?"
)

# X-ALIGO-TRIP-END 携带的原始返程日期上限（导入端同值）：附加属性是回导
# 身份键的唯一载体，超出 100 字字段上限的脏值若不携带，回导会把返程压成
# 出发当日、按新身份重复新增行程（去重键随之改变，trips-dedupe 清不掉）。
# 该属性导入端只忽略、不拒事件，故按 DESCRIPTION 机器段的 2000 字符扫描界。
_MAX_ICS_X_ATTR_CHARS = 2000


def _identity_projection(text: str) -> str:
    """导出清洗的投影（身份键与渲染输出共用同一口径）。

    孤立代理项转义（避免写文件时 UnicodeEncodeError），CRLF / CR 归一为
    LF，U+2028 / U+2029 替换为空格（``str.splitlines`` 会在它们处断行），
    剥离终端控制序列（ESC / OSC 会在终端执行剪贴板写入等操作）。保留
    制表符与换行。

    存储里的行程字段是用户 / 模型输入，不可信；CSV / ICS / HTML 与
    ``--stdout`` 输出、以及全部身份键（存储去重 / 导入预览 / trips-dedupe）
    都必须经过这里——导出会把字段清洗成这个投影，身份若不跟着归一，
    含控制字符 / U+2028 的行程导出再导入会被当成另一条行程重复新增。
    """
    text = str(sanitize_json(text))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace(" ", " ").replace(" ", " ")
    return strip_terminal_controls(text)


def normalize_identity_date(value: Any) -> str:
    """日期归一：YYYY-M-D / YYYY/M/D / YYYY.M.D / YYYY年M月D日 补零为 ISO。

    历史数据可能保留未补零写法（2026-1-5）、斜杠写法（2026/3/12：备份
    恢复按保真优先原样保留）或中文 / 点号写法（2026年3月12日、2026.3.12，
    面板排序本就按这些口径识别），存储去重与导入端都按补零后的 ISO 日期
    比对；导出（CSV / ICS / HTML）也用它——否则这些日期在导出再导入时
    会被严格格式校验整行 / 整事件跳过，造成静默丢行程。非 ASCII 数字日期
    （\\d 匹配）经 int() 归一为等价 ASCII 日期，避免混合字符集绕过去重口径。

    无法识别或范围非法的值（待定 / 2026-13-40）原样返回（已做导出清洗
    投影）；日期身份是否成立由调用方决定。放在本模块供 trip_import 反向
    复用，避免循环导入。

    纯文本函数按输入字符串记忆化：/api/status 每次刷新对最多 5000 条
    行程重复归一同一批日期，`_identity_projection` 的多次 replace +
    控制序列剥离是主成本（5000 条实测约 75ms → 叠加记忆化后个位数 ms）
    """
    return _normalize_identity_date_text(str(value or ""))


@lru_cache(maxsize=1 << 14)
def _normalize_identity_date_text(text: str) -> str:
    text = _identity_projection(text).strip()
    match = _IDENTITY_DATE_RE.fullmatch(text)
    if not match:
        return text
    year = int(match.group(1))
    month = int(match.group(2))
    day = int(match.group(3))
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return text
    return f"{year:04d}-{month:02d}-{day:02d}"


def normalize_identity_end(end_value: Any, start_value: Any) -> str:
    """身份键里的返程日期：缺失、或 9999 年「返程未定」占位按出发日计算。

    与 utils.trip_conflicts.trip_interval（end.year == 9999 → start）及
    对话编排丢弃 9999 返程的口径一致；存储 / 导出 / ICS 的字面值仍保真，
    只统一去重与导入预览使用的身份键——否则同一趟「返程未定」行程会以
    9999-12-31 与空返程两种身份各插一条，互相报日期重叠且去重命令清不掉。
    """
    start = normalize_identity_date(start_value)
    end = normalize_identity_date(end_value)
    if not end or end.startswith("9999-"):
        return start
    return end


def normalize_identity_text(value: Any) -> str:
    """行程文本字段的身份归一：导出清洗投影 + 城市行政后缀折叠。

    ICS 往返会把换行还原成 LF，而 CSV 与手动录入可能保留 CRLF；导出还会
    剥离控制字符 / 把 U+2028 / U+2029 换成空格。存储去重、导入预览与去重
    命令必须用同一口径，否则同一趟行程因换行 / 控制字符写法不同被当成
    两条记录（导入回导时重复新增，且去重命令清不掉）。

    首尾空白只在身份键上折叠：CSV / 备份按保真保留原文（前后带空格的
    「 上海」是真实存量形态），而 Web / CLI 写入会 strip——身份不 strip
    的话同一趟行程永远不会被存储去重命中、trips-dedupe 也清不掉。

    城市行政后缀（「杭州市」→「杭州」）同样只在身份键上折叠：对话路径
    写前已 normalize_city，面板 / CLI / 导入按原文落库；身份层不归一的话
    同一趟行程经不同入口保存就会重复建档（互报日期重叠、统计拆分）。
    """
    text = _identity_projection(str(value or "")).strip()
    if not text:
        return text
    from utils.entity_normalize import normalize_city

    return normalize_city(text)


def _needs_quote_guard(text: str) -> bool:
    """以公式字符开头，或去掉任意个前导引号 / 前导空白后仍需防护。

    逐字符递归在字段包含上千个前导单引号时会触发 RecursionError（导入 /
    导出都会崩溃），这里改为迭代剥离。前导空白后的公式字符同样危险：
    表格软件会忽略前导空白再求值，而导出清洗会把 U+2028 / CR 变成 LF /
    空格，因此判定必须覆盖 lstrip 后的形态（导入端复用同一判定反解）。
    """
    index = 0
    while index < len(text) and text[index] == "'":
        index += 1
    rest = text[index:]
    if rest.startswith(_FORMULA_PREFIXES):
        return True
    return rest.lstrip().startswith(_FORMULA_CHARS)


def _clean_trip_value(value: object) -> str:
    """渲染前的字段清洗（与身份归一同一投影，见 ``_identity_projection``）。"""
    return _identity_projection(str(value if value is not None else ""))


def _csv_safe(value: object) -> str:
    text = _clean_trip_value(value)
    return "'" + text if _needs_quote_guard(text) else text


def _export_order_key(
    trip: dict[str, Any],
) -> tuple[int, datetime, str, str]:
    """CSV / ICS / HTML 共用的导出排序键：按出发日期倒序。

    可解析日期在前、非法 / 缺失日期置后（中文按字典序排在 ASCII 之后，
    倒序会顶到台账最上方冒充最新行程）；同日按 timestamp 新→旧，与
    面板 / CLI 的 trip_sort_key 同一口径；trip_id 仅作同时间戳兜底
    （历史 id 可能是 ``t-test`` 之类的字符串，不能 int()）。

    出发日期先归一再解析：未补零的历史日期（2026-1-5）按字典序会排到
    2026-01-06 之后。三格式共用本键，避免同一次导出 CSV 与 HTML 行序
    相反。
    """
    text = normalize_identity_date(trip.get("start_date"))
    parsed = None
    if text:
        try:
            parsed = datetime.strptime(text, "%Y-%m-%d")
        except ValueError:
            parsed = None
    return (
        1 if parsed is not None else 0,
        parsed or datetime.min,
        chronological_key(str(trip.get("timestamp") or "")),
        str(trip.get("trip_id") or ""),
    )


# 供 Markdown 用户导出复用同一行序（user-export 的「历史行程」全表此前
# 按存储插入序输出，与 CSV / HTML / ICS 的日期倒序相反）
export_order_key = _export_order_key


def render_trips_csv(trips: list[dict[str, Any]]) -> str:
    """把行程列表渲染为带 BOM 的 CSV 文本（含表头，按出发日期倒序）。"""
    buffer = io.StringIO()
    # 固定用 \n 作行结束符：Windows 文本模式写文件时会把 \n 翻译成 \r\n，
    # csv.writer 默认的 \r\n 会被二次翻译成 \r\r\n 并多出空记录
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["出发地", "目的地", "出发日期", "返程日期", "目的"])
    for trip in sorted(trips, key=_export_order_key, reverse=True):
        writer.writerow(
            [
                _csv_safe(trip.get("origin")),
                _csv_safe(trip.get("destination")),
                _csv_safe(normalize_identity_date(trip.get("start_date"))),
                _csv_safe(normalize_identity_date(trip.get("end_date"))),
                _csv_safe(trip.get("purpose")),
            ]
        )
    return "\ufeff" + buffer.getvalue()


def _ics_date(value: str) -> str | None:
    """把 YYYY-MM-DD 转为 iCalendar 日期（YYYYMMDD）；非法值返回 None。

    未补零的历史日期（2026-1-5）先归一：否则整条事件被跳过，导出「少行程」。
    """
    try:
        return datetime.strptime(
            normalize_identity_date(value), "%Y-%m-%d"
        ).strftime("%Y%m%d")
    except (TypeError, ValueError):
        return None


_UID_TOKEN_RE = re.compile(r"[0-9a-f]{16}")
# 本工具导出的完整日历 UID：导入时原样作为 uid_token 保存，重新导出即可
# 逐字复用同一 UID（换机 / 重建库后日历不会把同一行程当新事件）
_CALENDAR_UID_RE = re.compile(r"aligo-[0-9a-f]{16}@aligo\.local")

# 备份恢复的私有标记：该行在备份里没有合法 uid_token（升级前导出的备份）。
# 保存层见到标记不得补发随机 token——恢复备份不是日期 / 路线改写，补发
# 会让整库日历 UID 一次性切换、客户端把全部行程当新事件追加。标记只活在
# 导入 / 保存的中间字典里，落盘前必须 pop。
LEGACY_UID_KEY = "_legacy_uid"


def normalized_uid_token(value: Any) -> str:
    """行程的不可变 UID 标识；非法 / 缺失返回空串。

    合法形态：16 位小写十六进制（本工具发放的 token），或本工具导出的
    完整 UID（``aligo-<16hex>@aligo.local``，从 ICS 导入时原样保存，
    再导出直接复用，避免换机后 UID 变化）。

    日历客户端把 UID 当作事件身份：同一行程编辑日期 / 路线后重新导出
    若换了 UID，客户端会新增一条事件而不是更新原事件。存储层为每条行程
    发放一次 token 并永不改写，导出端据此生成稳定 UID；历史行程没有
    token 时导出仍用旧的内容摘要公式（字节兼容），下一次真正改动日期 /
    路线时由存储层补发。
    """
    text = str(value or "")
    if _UID_TOKEN_RE.fullmatch(text) or _CALENDAR_UID_RE.fullmatch(text):
        return text
    return ""


def is_calendar_uid(value: Any) -> bool:
    """是否本工具导出的完整日历 UID（用于导入端识别与复用）。"""
    return bool(_CALENDAR_UID_RE.fullmatch(str(value or "")))


def legacy_uid_inputs(trip: dict[str, Any]) -> tuple[str, str, str, str]:
    """旧 UID 公式的四个内容输入（路线与起止日期，含空值占位回退）。

    无 token 行程的 UID 由这些值的原文（``_clean_trip_value`` 投影）哈希
    得到；存储层补发 token 前必须用**同一投影**比较新旧值——身份归一
    （补零 / 斜杠日期）与原文不同，用身份值比较会漏判「2026-1-5 →
    2026-01-05」这类改写（旧公式 UID 已变却不补发）并误判「空出发地 →
    字面量出发地」（旧公式 UID 未变却补发）。
    """
    return (
        _clean_trip_value(trip.get("origin") or "出发地"),
        _clean_trip_value(trip.get("destination") or "目的地"),
        _clean_trip_value(trip.get("start_date") or ""),
        _clean_trip_value(trip.get("end_date") or ""),
    )


def _ics_escape(value: str) -> str:
    """按 RFC 5545 转义文本字段（含孤立的 CR，避免破坏行结构）。"""
    return (
        str(value)
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )


def escape_ics_machine_field(value: str) -> str:
    """DESCRIPTION 机器可读段的字段转义：把会破坏 ``origin → destination，
    start ~ end，purpose`` 结构的分隔符（反斜杠 / 箭头 / 全角逗号）编码成
    ``\\uXXXX`` 文本，导入端再还原。

    例：出发地「北京 → 天津」不再被导入端按第一个箭头误拆成
    origin=北京、destination=天津 → 上海（去重键变化导致重复导入）。
    """
    return (
        str(value)
        .replace("\\", "\\u005c")
        .replace("→", "\\u2192")
        .replace("，", "\\uff0c")
    )


def unescape_ics_machine_field(value: str) -> str:
    """``escape_ics_machine_field`` 的逆操作（先还原箭头 / 逗号，再还原
    反斜杠，避免把 ``\\u005cu2192`` 误还原成箭头）。"""
    return (
        str(value)
        .replace("\\u2192", "→")
        .replace("\\uff0c", "，")
        .replace("\\u005c", "\\")
    )


def _trip_ics_event_lines(trip: dict[str, Any], user_id: str) -> list[str] | None:
    """单条行程的 VEVENT 行；缺少出发日期时返回 None。"""
    start = _ics_date(trip.get("start_date") or "")
    if not start:
        return None
    raw_end = trip.get("end_date")
    end = _ics_date(raw_end or "")
    if raw_end and not end:
        # 与「结束早于出发」一致留下告警：否则多日行程静默截成单日，
        # 用户把文件导入日历后才发现少了一天
        logger.warning(
            "行程 %s 的返程日期无法解析（%r），日历按单日导出",
            trip.get("trip_id"),
            raw_end,
        )
        end = start
    if not end:
        end = start
    if end < start:
        logger.warning("行程结束日期早于出发日期，按单日处理: %s", trip.get("trip_id"))
        end = start
    end_dt = datetime.strptime(end, "%Y%m%d")
    try:
        # ICS 的 DTEND 是排他的；9999-12-31 无法再加一天
        end_exclusive = (end_dt + timedelta(days=1)).strftime("%Y%m%d")
    except OverflowError:
        end_exclusive = end

    origin = _clean_trip_value(trip.get("origin") or "出发地")
    destination = _clean_trip_value(trip.get("destination") or "目的地")
    purpose = _clean_trip_value(trip.get("purpose") or "出行")
    summary = f"{origin} → {destination}（{purpose}）"
    # DESCRIPTION 是 trips-import 的机器可读来源：必须用原始值（占位符只
    # 出现在给人看的 SUMMARY 里），否则空出发地在往返后会变成字面量「出发地」，
    # 去重键随之改变并重复新增行程。日期：出发用 DTSTART 的解析结果；返程
    # 优先保留可解析的原始日期（含倒置日期，回导后身份不变），只有无法解析
    # 时才写 DTEND 实际使用的单日日期——否则导入端正则失配回退 SUMMARY，
    # 路线 / 目的被改写并按新身份重复新增
    start_iso = f"{start[:4]}-{start[4:6]}-{start[6:8]}"
    end_identity = normalize_identity_date(
        trip.get("end_date") or trip.get("start_date")
    )
    # 机器段只能写 YYYY-MM-DD：无法解析的返程日期（待定 / 旧格式 / 不存在的
    # 日历日期）在这里被改写成单日日期，原值改由 X-ALIGO-TRIP-END 属性
    # 携带——否则回导时身份键的 end 变成出发日，同一账号重复新增一条行程
    # （README 承诺重复导入幂等）。X- 属性按 RFC 5545 是合法 x-name，外部
    # 日历客户端与不认识的解析器都会忽略；旧版导入器行为与今天完全一致。
    restored_end = ""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", end_identity):
        end_identity = f"{end[:4]}-{end[4:6]}-{end[6:8]}"
    if raw_end and _ics_date(str(raw_end)) is None:
        normalized_raw_end = normalize_identity_date(
            _clean_trip_value(raw_end)
        )
        # 上限与导入端同值（_MAX_ICS_X_ATTR_CHARS）：导入端对超长属性只
        # 忽略、不拒事件，放宽到机器段扫描界可保证带值回导时身份键不变
        if normalized_raw_end and len(normalized_raw_end) <= _MAX_ICS_X_ATTR_CHARS:
            restored_end = normalized_raw_end
    description = (
        f"Aligo 行程：{escape_ics_machine_field(_clean_trip_value(trip.get('origin')))} → "
        f"{escape_ics_machine_field(_clean_trip_value(trip.get('destination')))}，"
        f"{start_iso} ~ {end_identity}，"
        f"{_clean_trip_value(trip.get('purpose'))}"
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # UID 是日历客户端识别「同一条事件」的身份，必须对同一行程持久稳定：
    # 存储层为每条行程发放一次不可变的 uid_token，编辑日期 / 路线后重新
    # 导出仍是同一个 UID（客户端更新事件而不是新增）。历史行程没有 token
    # 时退回旧的内容摘要公式：既有导出字节与 UID 完全不变（升级不会让
    # 已加入日历的事件重复）；下次真正改动日期 / 路线时存储层补发 token。
    token = normalized_uid_token(trip.get("uid_token"))
    if is_calendar_uid(token):
        # 从 ICS 导入的完整 UID（换机 / 重建库后同一行程）：逐字复用，
        # 日历客户端按原 UID 更新事件而不是新增
        uid = token
    else:
        if token:
            uid_source = ":".join(
                [
                    _clean_trip_value(user_id),
                    _clean_trip_value(trip.get("trip_id") or "trip"),
                    token,
                ]
            )
        else:
            # 旧公式：同时包含行程内容（删除最新行程后 id 可能被复用，
            # 仅用 trip_id 会让新行程覆盖日历里已存在的旧事件）。
            # legacy_uid_inputs 与存储层补发 token 的判据共用同一投影
            legacy_origin, legacy_destination, legacy_start, legacy_end = (
                legacy_uid_inputs(trip)
            )
            uid_source = ":".join(
                [
                    # 全部经 _clean_trip_value：历史脏数据里的孤立代理项会让
                    # uid_source.encode("utf-8") 抛 UnicodeEncodeError（整个导出 500）
                    _clean_trip_value(user_id),
                    _clean_trip_value(trip.get("trip_id") or "trip"),
                    # 只用于摘要：转义后的值保证不会把换行带进 UID 行
                    _ics_escape(legacy_origin),
                    _ics_escape(legacy_destination),
                    legacy_start,
                    legacy_end,
                ]
            )
        uid_digest = hashlib.sha1(uid_source.encode("utf-8")).hexdigest()[:16]
        uid = f"aligo-{uid_digest}@aligo.local"

    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{stamp}",
        f"DTSTART;VALUE=DATE:{start}",
    ]
    # RFC 5545 §3.8.2.2：DTEND 必须晚于 DTSTART。9999-12-31 各加一天会
    # 溢出，此前写出的 DTEND==DTSTART 是非法零长度事件；单日时按 §3.6.1
    # 省略 DTEND 表示一天，多日时 DTEND=99991231 本身合法（最后一天因
    # 4 位年份上限不可表示，与既有行为一致）
    if end_exclusive > start:
        lines.append(f"DTEND;VALUE=DATE:{end_exclusive}")
    lines.extend(
        [
            f"SUMMARY:{_ics_escape(summary)}",
            f"DESCRIPTION:{_ics_escape(description)}",
        ]
    )
    if restored_end:
        lines.append(
            "X-ALIGO-TRIP-END:"
            + _ics_escape(escape_ics_machine_field(restored_end))
        )
    lines.extend(
        [
            # 全天事件的 DTSTART 是出发日 00:00，提前 15 小时即前一天 09:00 提醒
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_ics_escape(f'出行提醒：明天 {origin} → {destination}')}",
            "TRIGGER:-PT15H",
            "END:VALARM",
            "END:VEVENT",
        ]
    )
    return lines


def _ics_fold(line: str) -> str:
    """按 RFC 5545 把超过 75 字节的行折行（续行以单个空格开头）。

    折行位置不能劈开 UTF-8 字符：回退到完整字符边界。中文 SUMMARY 等
    长文本不折行会被部分日历客户端拒收或截断。按下标推进而不是每折一次
    复制剩余字节：备份恢复不限制字段长度，单条超长字段的反复拷贝是
    O(n²)，日历导出会卡死数分钟。
    """
    data = line.encode("utf-8")
    if len(data) <= 75:
        return line
    chunks: list[bytes] = []
    start = 0
    limit = 75
    while len(data) - start > limit:
        cut = start + limit
        while cut > start and (data[cut] & 0xC0) == 0x80:
            cut -= 1
        chunks.append(data[start:cut])
        start = cut
        limit = 74  # 续行开头的空格占 1 字节
    chunks.append(data[start:])
    return "\r\n ".join(chunk.decode("utf-8") for chunk in chunks)


def _ics_calendar(events: list[list[str]]) -> str:
    """把若干 VEVENT 行组合为完整的 iCalendar 文本。"""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Aligo//Travel Assistant//CN",
        "CALSCALE:GREGORIAN",
    ]
    for event in events:
        lines.extend(event)
    if not events:
        # RFC 5545 §3.6：iCalendar 对象 MUST 至少含一个组件（component = 1*）。
        # 保持既有 200 / exit 0 的空导出语义，输出一个客户端必须忽略的
        # 扩展组件（x-comp 是 component 的合法取值；不能只写 BEGIN/END
        # 两行，x-comp 的 ABNF 要求至少一条内容行）
        lines.extend(
            [
                "BEGIN:X-ALIGO-EMPTY",
                "X-ALIGO-EMPTY:1",
                "END:X-ALIGO-EMPTY",
            ]
        )
    lines.extend(["END:VCALENDAR", ""])
    return "\r\n".join(_ics_fold(line) for line in lines)


def render_trip_ics(trip: dict[str, Any], user_id: str) -> str | None:
    """把一条行程渲染为全天事件的 iCalendar 文本；缺少出发日期时返回 None。"""
    event = _trip_ics_event_lines(trip, user_id)
    if event is None:
        return None
    return _ics_calendar([event])


def render_trips_html(trips: list[dict[str, Any]], user_id: str) -> str:
    """把行程列表渲染为可打印 / 分享的独立 HTML 报销台账。

    与 CSV / ICS 同一数据口径（全部行程，按出发日期倒序），所有动态文本
    经 ``html.escape`` 转义；缺少出发日期的行程按「日期未记录」展示。
    """
    import html as _html

    def esc(value: object) -> str:
        return _html.escape(_clean_trip_value(value))

    ordered = sorted(trips, key=_export_order_key, reverse=True)
    rows: list[str] = []
    for trip in ordered:
        start = normalize_identity_date(trip.get("start_date")) or "日期未记录"
        end = normalize_identity_date(trip.get("end_date"))
        period = start if not end or end == start else f"{start} ~ {end}"
        rows.append(
            "<tr>"
            f"<td>{esc(trip.get('origin') or '—')}</td>"
            f"<td>{esc(trip.get('destination') or '—')}</td>"
            f"<td>{esc(period)}</td>"
            f"<td>{esc(trip.get('purpose') or '—')}</td>"
            "</tr>"
        )
    table = (
        "<table><thead><tr><th>出发地</th><th>目的地</th><th>日期</th>"
        "<th>目的</th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        if rows
        else '<p class="empty">（暂无行程记录）</p>'
    )
    # 导出时间带偏移（容器常以 UTC 运行）：naive 串在分享给他人看时
    # 无法判断是哪个时区的「导出于」
    exported_at = datetime.now().astimezone().isoformat(timespec="seconds")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Aligo 行程台账</title>
<style>
  body {{ margin: 0; background: #f2f5f4; color: #14262e;
    font: 15px/1.6 "PingFang SC", "Microsoft YaHei", system-ui, sans-serif; }}
  .page {{ max-width: 860px; margin: 24px auto; padding: 28px 32px;
    background: #fff; border-radius: 14px; box-shadow: 0 10px 32px rgba(15,36,42,.08); }}
  h1 {{ font-size: 20px; margin: 0 0 4px; }}
  .meta {{ color: #7b8d93; font-size: 12.5px; margin-bottom: 16px; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #e2e9e8;
    overflow-wrap: anywhere; word-break: break-word; }}
  th {{ font-size: 12.5px; color: #7b8d93; font-weight: 600; }}
  .empty {{ color: #7b8d93; }}
  @media print {{
    body {{ background: #fff; }}
    .page {{ margin: 0; padding: 0; box-shadow: none; }}
  }}
</style>
</head>
<body>
<div class="page">
<h1>Aligo 行程台账</h1>
<div class="meta">用户 {esc(user_id)} · 共 {len(ordered)} 条 · 导出于 {esc(exported_at)}</div>
{table}
</div>
</body>
</html>
"""


def render_trips_ics(trips: list[dict[str, Any]], user_id: str) -> str:
    """把全部行程渲染为一个 iCalendar 文件（按出发日期倒序，缺日期跳过）。"""
    ordered = sorted(trips, key=_export_order_key, reverse=True)
    events = [
        event
        for event in (_trip_ics_event_lines(trip, user_id) for trip in ordered)
        if event is not None
    ]
    return _ics_calendar(events)


def count_ics_events(text: str) -> int:
    """统计 iCalendar 文本里的真实事件数。

    必须先按 RFC 5545 展开折行（续行以单个空格开头）再按整行匹配：字段
    内容折行后可能恰好产生续行 `` BEGIN:VEVENT``，``splitlines`` +
    ``strip()`` 会把它算成第二个事件，导出条数被凭空放大、跳过提示被吞掉。
    """
    unfolded = text.replace("\r\n ", "")
    # 只按真实换行切分：``str.splitlines`` 还会在 U+2028 / U+2029 处断行，
    # 字段里残留的行分隔符会被算成额外事件、跳过提示被吞
    return sum(
        1
        for line in unfolded.split("\n")
        if line.strip() == "BEGIN:VEVENT"
    )


def trip_ics_end_unparsable(trip: dict[str, Any]) -> bool:
    """返程日期存在但无法解析：ICS 会按单日导出，CLI 需要提示用户。

    出发日期也不可解析的行程根本不会生成事件（``_trip_ics_event_lines``
    返回 None），不能再计入该统计——否则「跳过缺少出发日期」与「返程
    日期无法解析，按单日导出」同时提示，而后者描述的事件并不存在。
    """
    if _ics_date(trip.get("start_date") or "") is None:
        return False
    raw_end = trip.get("end_date")
    return bool(raw_end) and _ics_date(str(raw_end)) is None


def trip_ics_start_unparsable(trip: dict[str, Any]) -> bool:
    """出发日期存在但无法解析。

    与「缺少出发日期」是两种数据问题（备份恢复允许 ``2026-02-30`` 落库）：
    提示必须区分，用户才知道该去补日期还是改掉非法日期。
    """
    raw_start = str(trip.get("start_date") or "").strip()
    return bool(raw_start) and _ics_date(raw_start) is None


def trip_ics_end_before_start(trip: dict[str, Any]) -> bool:
    """起止日期均可解析但返程早于出发：ICS 会静默按单日导出。"""
    start = _ics_date(trip.get("start_date") or "")
    raw_end = str(trip.get("end_date") or "").strip()
    if not start or not raw_end:
        return False
    end = _ics_date(raw_end)
    return end is not None and end < start


def duplicate_ics_uids(text: str) -> int:
    """统计 iCalendar 文本里重复出现的 UID 个数（只读，不改导出字节）。

    RFC 5545 §3.8.4.7 要求 UID 在同一日历对象内唯一；历史重复行程（同
    trip_id、同路线日期的副本行）按旧公式会得到同一 UID，日历客户端会
    按「同一事件的新版本」合并、其中一条行程丢失。导出端不擅自去重
    （会改变既有事件数与 UID 冻结契约），只告警并建议先运行
    trips-dedupe。先按 RFC 5545 展开折行再统计。
    """
    unfolded = text.replace("\r\n ", "")
    counts: Counter[str] = Counter()
    for line in unfolded.split("\n"):
        line = line.strip()
        if line.startswith("UID:"):
            counts[line[4:]] += 1
    return sum(1 for count in counts.values() if count > 1)
