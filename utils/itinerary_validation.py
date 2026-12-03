"""行程约束校验（v2.0）。

职责：
1. 从用户需求 / 事项收集结果里提取可校验的约束：天数、预算、必去项；
2. 对 LLM 生成的行程做五项检查：天数、时间冲突、预算、必去项、费用复核；
3. 输出结构化问题列表，供编排层展示或带原因重新生成。

只做确定性校验，不调用模型。
"""

from __future__ import annotations

import math
import re
from datetime import date as _date
from typing import Any, Iterable, Sequence

from utils.entity_normalize import normalize_event_data

_MUST_SEE_TRIGGERS = (
    "必去|一定要去|必须去|想去|打卡|别错过|不能错过|非去不可"
)
# 后置触发词里不重复 _MUST_SEE_TRIGGERS 已覆盖的「必须去 / 一定要去 /
# 不能错过 / 非去不可」：这些在捕获的终止 lookahead 里已有分支
_MUST_SEE_SUFFIX_TRIGGERS = (
    "必须都要去|都必须去|都要去|都得去|都去"
    # 「灵隐寺也要去 / 都想去 / 还得去」：不带「都」的「也/还」口语变体
    "|也要去|也想去|还想去|都想去|也得去|还得去"
)
# 必去项条目边界：括注（括弧 / 冒号 / 方括号 / 破折号）同样是边界，
# 否则「想去西湖（杭州）」在标点处既不能终止也不能被捕获，整项静默丢失
_MUST_SEE_BOUND = r"[。！？；;\n（()：:【】—–]"
_MUST_SEE_LEFT_BOUND = r"[。！？；;\n，,（(：:【】]"
_MUST_SEE_RIGHT_BOUND = r"[。！？；;\n，,）)：:】]"
_BUDGET_RE = re.compile(
    r"(?P<kind>预算|总预算|花费|费用)"
    # 冒号后必须紧跟金额（「费用：交通500」是分项不是总预算）；
    # 无冒号时允许「预算大约是」等短填充，但不能跨越顿号 / 逗号 / 句号；
    # 「预算3人分摊5000元」里的数量词是填充，不是总预算
    r"(?:[：:]\s*(?:约为|约莫|大约|大概|预计|差不多|将近|近|约|大致)?\s*"
    r"|\d+\s*(?:人|位)(?:共|均|分摊|平摊|左右)?[^\d。！？；;，,、：:\n]{0,4}"
    r"|[^\d。！？；;，,、：:\n]{0,8}?)"
    # 金额支持千分位与小数、科学计数法（1e4）与中文数字（一万 / 三千 / 五千元）
    r"(?P<amount>(?:\d{1,3}(?:[,， ]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:[eE][+-]?\d+)?|[一二两三四五六七八九十百千万零]+)"
    r"\s*(?P<unit>万元|万|千元|千|[kK](?![A-Za-z])|[wW](?![A-Za-z])|元|块)?"
    # 「1万5 / 2万3 / 1万5千」与「1万2000 / 1万零500」的尾数：单数字
    # 尾数后不能再接数字（「1万50」保持原值）；3~4 位混写余数按元面值
    # 累加，与 _cn_number 的「一万五 = 15000 / 一万零五百 = 10500」同口径
    r"(?:(?<=[万千kKwW])(?P<tail>[0-9])(?P<tail_unit>千|百)?(?![0-9])"
    r"|(?<=[万千kKwW])(?P<tail_mixed>零[0-9]{1,4}|[0-9]{3,4})(?![0-9]))?"
    # 区间「5000-8000 元」按上限理解（用户可接受到更高一档）
    r"(?:\s*[-~—–至到]\s*"
    r"(?P<amount2>(?:\d{1,3}(?:[,， ]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:[eE][+-]?\d+)?|[一二两三四五六七八九十百千万零]+)"
    r"\s*(?P<unit2>万元|万|千元|千|[kK](?![A-Za-z])|[wW](?![A-Za-z])|元|块)?"
    r"(?:(?<=[万千kKwW])(?P<tail2>[0-9])(?P<tail_unit2>千|百)?(?![0-9])"
    r"|(?<=[万千kKwW])(?P<tail2_mixed>零[0-9]{1,4}|[0-9]{3,4})(?![0-9]))?"
    r")?"
    # 「花费2小时」「预算3天」「预算一个月」不是金额
    r"(?!\s*(?:个?(?:半)?(?:小时|钟头)|分钟|天|日|个?周|个?(?:星期|礼拜|月)))"
)
# 分项开销不是整趟预算：被这些名词修饰的「花费 / 费用」只参与分项费用
# 复核，不能当作总预算上限——否则正常行程会被误判 budget_exceeded 并触发
# 带错误原因的重生成
_ITEM_COST_PREFIXES = (
    "机票", "车票", "火车", "高铁", "航班", "酒店", "住宿", "宾馆", "民宿",
    "交通", "打车", "出租", "地铁", "公交", "租车", "油费", "燃油",
    "门票", "餐饮", "伙食", "餐费", "吃饭", "人均", "每人",
)
# 「机票费预算 / 住宿费用预算」与「机票预算」同口径：名词后的 费/费用
# 仍是分项开销修饰语
_ITEM_COST_PREFIX_RE = re.compile(
    "(?:" + "|".join(_ITEM_COST_PREFIXES) + r")(?:费用?)?\s*$"
)
# 人均口径：金额后的「/人、每人、一人」与夹在预算与金额之间的「每人」
# 都不是整趟总预算（与前置「人均预算800」同口径按分项处理）
_BUDGET_PER_PERSON_SUFFIX_RE = re.compile(
    r"\s*(?:左右|上下|以内)?\s*(?:[/／]\s*(?:人|位)|每个人|每位|每人|一人|人均|一位"
    # 「一人500 / 一位500 / 一个人500」：人/位 后紧跟另一笔金额时按人均
    # 口径跳过（要求后随数字，避免「预算一千人民币」被「人」误伤）
    r"|个?(?:人|位)(?=\s*(?:\d|[一二两三四五六七八九十百千万零])))"
)
_BUDGET_PER_PERSON_MIDDLE_RE = re.compile(r"(?:每个人|每人|每位|人均|一人)")
# 按天口径（每天 / 每日 / 日均 / 按天 / 每晚）也不是整趟总预算：与人均
# 同口径跳过，否则多日行程的合理日均花费会被误判 budget_exceeded
_BUDGET_PER_DAY_PREFIX_RE = re.compile(r"(?:每天|每日|日均|按天|每晚|一晚)\s*$")
_BUDGET_PER_DAY_MIDDLE_RE = re.compile(r"(?:每天|每日|日均|按天|每晚|一晚)")
_BUDGET_PER_DAY_SUFFIX_RE = re.compile(
    r"\s*(?:左右|上下|以内)?\s*(?:[/／]\s*(?:天|日)|每天|每日|日均|每晚|一晚|按天)"
)
_MUST_SEE_RE = re.compile(
    r"(?:" + _MUST_SEE_TRIGGERS + r")[：:\s]*"
    # 捕获串允许顿号 / 逗号分隔符（交给 _split_must_see 拆分），但惰性
    # 截到下一个触发词 / 句末为止——不能让一个触发词的捕获吞掉下一句
    # 触发词（否则否定语境会连带把后面的正常必去项一起丢掉）。分句连接
    # 词（也不 / 还 / 再…）也作为边界，避免把「西湖也不」这类残句带进
    # 必去项。没有边界的长列表退回分隔符截断，绝不保存半个名字
    r"("
    r"[一-鿿A-Za-z0-9·、，,；;/ ]{2,200}?"
    r"(?=(?:也不|也都|还|也|就|再|顺便|然后|接着)?"
    r"(?:(?:" + _MUST_SEE_SUFFIX_TRIGGERS + r")|"
    r"(?:" + _MUST_SEE_TRIGGERS + r"))|" + _MUST_SEE_BOUND + r"|$)"
    r"|"
    r"[一-鿿A-Za-z0-9·、，,；;/ ]{2,24}(?=[、，,；;/ ]|" + _MUST_SEE_BOUND + r"|$)"
    r")"
)
# 24 字兜底在枚举分隔符处截断后，继续取同一枚举的剩余项到句末 / 下一个
# 触发词，避免超过 200 字符的必去项列表被静默丢弃
_MUST_SEE_ENUM_TAIL_RE = re.compile(
    r"[一-鿿A-Za-z0-9·、，,；;/ ]{2,}?"
    r"(?=(?:也不|也都|还|也|就|再|顺便|然后|接着)?"
    r"(?:(?:" + _MUST_SEE_SUFFIX_TRIGGERS + r")|"
    r"(?:" + _MUST_SEE_TRIGGERS + r"))|" + _MUST_SEE_BOUND + r"|$)"
)
# 后置触发词：「西湖、灵隐寺都要去 / 故宫必须去 / 外滩不能错过」
_MUST_SEE_SUFFIX_RE = re.compile(
    r"(?:^|" + _MUST_SEE_LEFT_BOUND + r")\s*([一-鿿A-Za-z0-9·、；;/ ]{2,48}?)"
    r"\s*(?:必须都要去|都必须去|必须去|必打卡|必去|都要去|都得去|都去"
    r"|一定要去|不能错过|非去不可"
    r"|也要去|也想去|还想去|都想去|也得去|还得去)"
    r"(?:看看|逛逛|玩)?"
    r"(?=" + _MUST_SEE_RIGHT_BOUND + r"|$)"
)
# 否定语境（不想去 / 不太想去 / 不一定要去 / 不必去 / 无需去）：触发词
# 前 6 个字里出现否定词、且否定词与触发词之间最多隔 2 个字时不算必去项。
# 「别」须是独立否定词（特别 / 分别 / 别人 / 个别 / 级别 / 告别 不是），
# 「不」前面是「迫 / 得」时是肯定（迫不及待 / 不得不）
_MUST_SEE_NEGATION_RE = re.compile(
    # 「不但 / 不光 / 不单 / 不止 / 不仅 / 不只」是 not-only 肯定连词，
    # 不是否定；真正的否定由后续「不」（不仅不想去）等命中
    r"(?:(?<![迫得])不(?!仅|但|只|单|光|止)|无需|无须|不用|不要|不必|未必"
    r"|(?<![特分个告级类性别派区识])别(?!人|的|处))"
    r"[^，。！？；\n]{0,2}$"
)
# 「不得不 / 不得已 / 迫不得已」是肯定复合词：先在否定窗口里整体剔除，
# 否则「我不得不」会把紧邻触发词前的「不」判成否定
_MUST_SEE_AFFIRMATIVE_RE = re.compile(r"(?:迫不得已|不得已|不得不)")
# 费用字段的数值：千分位组（逗号后恰好三位）整体匹配，支持万 / 千 / k / w
# 单位与科学计数法（5e3 元）
_NUMBER_RE = re.compile(
    r"((?<![\d.])-?(?:\d{1,3}(?:[,， ]\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?)"
    r"\s*(万元|万|千元|千|[kK](?![A-Za-z])|[wW](?![A-Za-z])|元|块)?"
)
# 城市名的行政后缀：目的地「杭州市」与必去项「杭州市西湖」按「杭州」比较
_ADMIN_SUFFIXES = ("特别行政区", "自治区", "自治州", "地区", "市", "省", "区", "县")
# 「3月4日」里的「4日」是日期不是行程天数：匹配后再看数字前是否紧邻「月」
# 小数天数（1.5 天）整体捕获，不能只取小数点后的尾数
_DURATION_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?|[一二两三四五六七八九十百千万零]+)\s*(?:天|日)"
)
# 「一周 / 两周 / 3 个星期」：周单位换算成 7 天
_WEEK_DURATION_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?|[一二两三四五六七八九十百千万零]+)\s*(?:周|个?星期|个?礼拜)"
)
# 「住 3 晚」是住宿晚数：纯晚数表达按 N 晚 = N+1 个日历日（4 天 3 晚），
# 与写入层 _trip_duration_days 同口径；「今晚 / 明晚 / 晚餐 / 最后一晚」
# 等由前缀与后缀守卫排除
_NIGHT_DURATION_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?|[一二两三四五六七八九十百千万零]+)\s*晚"
)
# 「一个月 / 一年」时长：与写入层同口径按 30 / 365 天近似；「三个半月」
# 的「半」直接捕获，「一个月半」的「半」在匹配后由后缀识别
_MONTH_YEAR_DURATION_RE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?|[一二两三四五六七八九十百千万零]+)"
    r"\s*个?\s*(?P<half>半)?\s*(?P<unit>月|年)"
)
# 裸「N日」消歧（20日左右出发 / 我5日出发 vs 去杭州5日 / 往返5日）：
# 前缀剥掉代词与计划类填充词后落在句首 / 句读边界、后缀剥掉模糊词后以
# 日期动词开头，日号才按日期语义跳过而不是计为行程天数
_DATE_FILLERS = (
    "我们", "你们", "他们", "大家", "本人",
    "预计", "计划", "打算", "准备", "安排",
    "大约", "大概", "约", "就", "于", "在",
    "我", "你", "您", "他", "她",
)
_DATE_FUZZY_SUFFIXES = ("左右", "前后", "上下", "大约", "大概", "约")
_DATE_VERB_PREFIXES = (
    "返回", "回程", "返程", "回到", "回来", "回",
    "出发", "抵达", "到", "至", "去", "飞", "离",
    "开始", "入住",
)


def _bare_day_is_date(prefix: str, suffix: str) -> bool:
    """无「N月」前置的裸「N日」是否出现在日期位置。

    「20日左右出发」「我5日出发去杭州」的日号是日期；「去杭州5日」
    「往返5日」「出差5日回北京」的前缀不是句读边界，按行程天数处理。
    """
    head = prefix
    changed = True
    while changed:
        changed = False
        for word in _DATE_FILLERS:
            if head.endswith(word):
                head = head[: -len(word)].rstrip()
                changed = True
                break
    if head and head[-1] not in "，,、；;。. \t\n和与及":
        return False
    tail = suffix
    for word in _DATE_FUZZY_SUFFIXES:
        if tail.startswith(word):
            tail = tail[len(word):].lstrip()
            break
    return tail.startswith(_DATE_VERB_PREFIXES)

# 必去项里混入的天数 / 预算片段：截断后再清洗动词后缀
_MUST_SEE_DURATION_RE = re.compile(
    r"(?:\d+(?:\.\d+)?|[0-9一二两三四五六七八九十]+)\s*[天日].*$"
)
_MUST_SEE_BUDGET_RE = re.compile(r"(?:预算|花费|费用|人均|总价|左右|以内).*$")
# 「和 / 与 / 及 / 或」既可能是并列连接词，也可能是地名的一部分（颐和园、
# 和平饭店）：只在两侧都像完整名称时才拆
_MUST_SEE_CONNECTOR_RE = re.compile(r"(?:或者|以及|或|和|与|及)")
_MUST_SEE_GENERIC = frozenset(
    {
        "景点",
        "景区",
        "地方",
        "城市",
        "路线",
        "行程",
        "酒店",
        "美食",
        "旅游",
        "旅行",
        "好玩",
        # 后置触发词的捕获段常见主语 / 时间词，不是地名
        "我们",
        "你们",
        "他们",
        "她们",
        "大家",
        "咱们",
        "自己",
        "这次",
        "下次",
        "到时候",
        "今天",
        "明天",
        "后天",
        "周末",
        "假期",
        # 「必须去故宫，别的随意」：收尾短语不是地名
        "随意",
        "都行",
        "都可以",
        "也行",
        "就好",
        "即可",
        "就行",
        "别的",
        "其他",
        "其它",
    }
)
_TIME_RANGE_RE = re.compile(
    # 连接符兼容半角 / 全角 / en dash；end 前可带「次日 / 翌日」跨午夜标记
    r"(\d{1,2})\s*[:：]\s*(\d{2})\s*(?:-|–|~|～|—|－|至|到)\s*"
    r"(?:(次日|翌日|第二天)\s*)?(\d{1,2})\s*[:：]\s*(\d{2})"
)
_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNIT_VALUES = {"万": 10000, "千": 1000, "百": 100, "十": 10}
# 超长数字串不是天数或预算：float 溢出成 inf（math.ceil 抛 OverflowError）、
# int 在 >4300 位抛 ValueError、中文数字递归过深会 RecursionError
_MAX_NUMBER_TEXT = 32


def _cn_number(value: str) -> int | None:
    """中文数字转整数（十 / 百 / 千 / 万 组合；「一百零五」「三千」「两千五」）。

    ``两千五`` 按位值读作 2500（单位后的尾随数字取下一级位权），而不是
    2005；``一万五`` 读作 15000。没有单位的纯数字串（``三五``）保持旧的
    逐字拼接语义。
    """
    text = str(value or "").strip()
    # 超长数字串（粘贴的编号 / 连击数字）不是天数或预算：int() 在 >4300
    # 位时抛 ValueError，中文数字的递归解析也没有深度上限（RecursionError）
    if not text or len(text) > _MAX_NUMBER_TEXT:
        return None
    if text.isdigit():
        return int(text)
    if not any(char in _CN_UNIT_VALUES for char in text):
        digits = [_CN_DIGITS.get(char) for char in text]
        if all(number is not None for number in digits):
            return int("".join(str(number) for number in digits))
        return None
    total = section = number = 0
    pending = 0
    zero_seen = False
    for char in text:
        if char == "零":
            zero_seen = True
            continue
        if char in _CN_DIGITS:
            number = _CN_DIGITS[char]
            continue
        unit = _CN_UNIT_VALUES.get(char)
        if unit is None:
            return None
        if unit == 10000:
            total += (section + number) * unit
            section = 0
        else:
            section += (number or 1) * unit
        pending, number, zero_seen = unit, 0, False
    if number:
        # 单位后的尾随数字取下一级位权：两千五→500、一万五→5000；
        # 「三千零五十」的零之后是实位，按个位累加
        section += number if zero_seen else number * max(1, pending // 10)
    return total + section


def _strip_admin_suffix(value: str) -> str:
    """去掉城市名末尾的行政后缀（杭州市 → 杭州），太短的保持原样。"""
    text = str(value or "").strip()
    for suffix in _ADMIN_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix) + 1:
            return text[: -len(suffix)]
    return text


def _strip_leading_admin_suffix(value: str) -> str:
    """去掉「市 / 省」等被前缀剥离后残留在开头的一个行政后缀字。"""
    text = str(value or "").strip()
    for suffix in ("市", "省", "区", "县"):
        if text.startswith(suffix) and len(text) > len(suffix) + 1:
            return text[len(suffix) :].strip()
    return text


def _split_connected(part: str) -> list[str]:
    """递归按连接词拆分：取第一个两侧都 ≥2 字的连接点。"""
    connectors = [
        match
        for match in _MUST_SEE_CONNECTOR_RE.finditer(part)
        if 0 < match.start() < len(part) - 1
    ]
    for match in connectors:
        left = part[: match.start()].strip()
        right = part[match.end() :].strip()
        if len(left) >= 2 and len(right) >= 2:
            return [left] + _split_connected(right)
    return [part]


def _split_must_see(value: str) -> list[str]:
    """按顿号 / 逗号与「和 / 与 / 及」拆分必去项，保护地名里的连接字。

    例：「西湖和灵隐寺」→ 西湖 / 灵隐寺；「颐和园」「和平饭店」保持完整
    （连接字两侧不是两个完整名称时不拆）；「颐和园和圆明园」能跳过
    园名里的「和」在后面的连接点拆分。
    """
    parts = [
        part.strip()
        for part in re.split(
            r"[、，,；;/\s]+",
            # 千分位逗号不是枚举分隔符（10,000 不能被拆成「10」「000元」）
            re.sub(r"(?<=\d)[,，](?=\d{3}(?:\D|$))", "", str(value or "")),
        )
        if part.strip()
    ]
    names: list[str] = []
    for part in parts:
        names.extend(_split_connected(part))
    return names


def _clean_must_see(value: str) -> list[str]:
    """把「西湖和灵隐寺」拆成多个必去项，并去掉尾随动词 / 助词。"""
    parts = _split_must_see(value)
    trailing = (
        # 后置触发词若被前置触发词的捕获段粘住（「灵隐寺都要去」），按
        # 后缀剥离；长词在前，避免先剥「都去」留下「灵隐寺都」
        "必须都要去",
        "都必须去",
        "都要去",
        "都得去",
        "都去",
        # 「X也是必去」经后缀触发时捕获段以「也是」结尾
        "也是",
        # 枚举收尾词（「必去西湖、灵隐寺等」）：不是地名的一部分。
        # 「等」放最后，先剥「等等 / 等地 / 等著名」再剥裸「等」
        "等等",
        "之类",
        "这些",
        "那些",
        "等地",
        "等著名",
        "等知名",
        "等热门",
        "等",
        "逛逛",
        "看看",
        "玩一玩",
        "玩",
        "打卡",
        "参观",
        "游览",
        "旅游",
        "旅行",
        "游玩",
        "出差",
        "好玩",
        "有哪些",
        "有什么",
        "哪些",
        "什么",
        "哪个",
        "哪里",
        "地点",
        "地方",
        "景点",
        "景区",
        "转转",
        "游",
        "的",
        "了",
        "一下",
        # 「西湖也不想去灵隐寺」的残句 / 「别的随意」的收尾
        "也不",
        "也都",
        "也",
        "随意",
        "都行",
        "都可以",
        "也行",
        "就好",
        "即可",
        "就行",
        # 「必去外滩看夜景」：动作不是地名的一部分
        "看夜景",
        "看升旗",
        "看日出",
        "看日落",
        "看表演",
        "看演出",
        "看灯光秀",
        "看展览",
        "吃火锅",
        "吃小吃",
        "吃美食",
        # 纯活动诉求（想去爬山 / 泡温泉 / 逛街 / 滑雪 / 听演唱会）不是
        # 具体景点：作为尾随后缀剥离，整词命中时剥成空后丢弃
        "爬山",
        "登山",
        "徒步",
        "露营",
        "滑雪",
        "泡温泉",
        "逛街",
        "购物",
        "听演唱会",
        "看演唱会",
    )
    names: list[str] = []
    for part in parts:
        name = part.strip().strip("。.!！?？ ")
        # 触发词后面的前置助词 / 疑问词不是地名的一部分（「西湖的哪些景点」）
        name = re.sub(
            r"^(?:的|了|哪些|什么|哪个|哪儿|哪里|地点|地方|景点|还有|大概|大约)+",
            "",
            name,
        ).strip()
        # 分句连接词 / 副词起头（「顺便去故宫」「再去灵隐寺」「别的随意」）；
        # 单剥「还 / 再 / 也 / 就」会破坏「还剑湖」这类真实地名，必须带动作词
        name = re.sub(
            r"^(?:(?:顺便|然后|接着|之后|另外|并且|还有)+(?:想|要|去|到|来|逛|看|玩|参观|游览|打卡)?"
            r"|(?:再|也|就|还)+(?:想|要|去|到|来|逛|看|玩|参观|游览|打卡)+"
            r"|(?:必去|一定要去|必须去|想去|打卡|别错过|不能错过|非去不可)+"
            r"|(?:别的|其它的|其他|剩下的)(?:地方|景点|行程|安排)?)",
            "",
            name,
        ).strip()
        # 「西湖玩3天」「故宫预算5000」：先截掉混入的天数 / 预算片段
        name = _MUST_SEE_DURATION_RE.sub("", name)
        name = _MUST_SEE_BUDGET_RE.sub("", name)
        changed = True
        while changed and name:
            changed = False
            for suffix in trailing:
                # 整词恰等于动作后缀（想去爬山 / 吃火锅 / 看升旗）时也剥离，
                # 剥成空后由下面的 not name 丢弃；真实地名+动作仍保留地名
                if name.endswith(suffix):
                    name = name[: -len(suffix)].strip()
                    changed = True
        if not name:
            continue
        if name.isdigit() or name in _MUST_SEE_GENERIC:
            continue
        # 拆分千分位后残留的纯金额片段（「000元」）不是地名
        if re.fullmatch(r"[\d,，.\s]*元?", name):
            continue
        if 2 <= len(name) <= 24 and name not in names:
            names.append(name)
    return names


def _iso_date(value: object) -> _date | None:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    # 末尾紧跟数字（2026-11-100）是写错位的日期：盲截前 10 位会把「100 日」
    # 静默算成 10 号，行程天数 / 冲突检测随之用错日期。
    if len(text) > 10 and text[10].isdigit():
        return None
    try:
        return _date.fromisoformat(text[:10])
    except ValueError:
        return None


def _date_range_days(requirements: dict[str, Any]) -> int | None:
    """起止日期都在时用日期算天数（比模型抽取的 duration_days 可靠）。"""
    start = _iso_date(requirements.get("start_date"))
    end = _iso_date(requirements.get("end_date"))
    if start is None or end is None or end < start:
        return None
    days = (end - start).days + 1
    return days if 0 < days <= 366 else None


def _duration_number(raw: str) -> int | None:
    """天数数值：小数天数向上取整（1.5 天跨两个日历日）。

    无单位的中文数字连写（两三天 / 一两天 / 三五天）是概数，按首位取，
    与编排层 ``_trip_duration_days`` 的口径一致；含 十/百/千/万 的结构化
    数字（十二 / 二十 / 一百二十三 / 三百六十五）仍按位值解析。
    """
    text = str(raw or "").strip()
    if len(text) > _MAX_NUMBER_TEXT:
        return None
    if "." in text:
        try:
            return math.ceil(float(text))
        except (ValueError, OverflowError):
            return None
    if len(text) > 1 and all(char in _CN_DIGITS for char in text):
        return _CN_DIGITS[text[0]]
    return _cn_number(text)


def _text_duration(text: str) -> int | None:
    """「N 天 / 日」「N 周」天数；跳过「3月4日」「第一天」「5日到7日」。

    序数（第 N 天）与日期区间（N 日到 M 日）不是行程总天数：把「第一天」
    读成 1 天会让天数校验把正确行程判失败。优先「玩 / 待 / 住 / 停留」
    后面的天数：「往返路上 2 天，在杭州玩 3 天」取 3。
    """
    preferred: int | None = None
    fallback: int | None = None
    # 省月写法里第二个日期的日号（「3月4日出发，5日返回」）是日期不是
    # 时长：记录句内已出现的完整「N月N日」span 供裸「N日」消歧
    month_day_spans = [
        (match.start(), match.end())
        for match in re.finditer(r"\d{1,2}\s*月\s*\d{1,2}\s*[日号]?", text)
    ]
    for match in _DURATION_RE.finditer(text):
        prefix = text[: match.start()].rstrip()
        if prefix.endswith(("月", "第", "到", "至", "~", "—", "-")):
            continue
        suffix = text[match.end() :].lstrip()
        # 「3天后 / 3天之后 / 3天前」是出发偏移，不是行程长度：
        # 跳过偏移语，让控制流继续看后面的「一周」等时长表述
        if suffix.startswith(
            ("之后", "之前", "以后", "以前", "后", "前", "到", "至", "~", "—", "-")
        ):
            continue
        number = _duration_number(match.group(1))
        # 「两天半 / 一天半」：半天空折进天数后向上取整，与写入层同口径
        if number and suffix.startswith("半"):
            number = math.ceil(number + 0.5)
        if not number or not 0 < number <= 366:
            continue
        if prefix.endswith(("玩", "待", "住", "停留", "游玩", "旅游", "行程")):
            preferred = number
            break
        # 日期语义的裸「N日」（无「N月」前置）：日号落在句首 / 句读边界且
        # 后接出发 / 返回等日期动词时不是行程天数
        if match.group(0).strip().endswith("日") and _bare_day_is_date(
            prefix, suffix
        ):
            continue
        # 日期语义的裸「N日」：句内已有「N月N日」，且前缀是句读 / 空格 /
        # 并列连接词、后缀是返回 / 出发等日期动词时，不是行程天数
        if (
            match.group(0).strip().endswith("日")
            and any(end <= match.start() for _start, end in month_day_spans)
            and text[: match.start()]
            and text[: match.start()][-1] in "，,、；;。. \t\n和与及"
            and (
                not suffix
                or suffix.startswith(
                    (
                        "返回", "回程", "返程", "回到", "回来", "回",
                        "出发", "抵达", "到", "至", "去", "飞", "离",
                    )
                )
            )
        ):
            continue
        if fallback is None:
            fallback = number
    if preferred is not None:
        return preferred
    if fallback is not None:
        return fallback
    for match in _WEEK_DURATION_RE.finditer(text):
        prefix = text[: match.start()].rstrip()
        if prefix.endswith(("第", "到", "至", "~", "—", "-")):
            continue
        suffix = text[match.end() :].lstrip()
        # 「三周年」是年份不是行程长度；「一周后 / 一周前」是出发偏移
        if suffix.startswith(
            ("之后", "之前", "以后", "以前", "后", "前", "到", "至", "~", "—", "-", "年")
        ):
            continue
        number = _duration_number(match.group(1))
        if not number:
            continue
        # 「一周半 / 两个半星期」：半周折成 3.5 天后再向上取整
        days = math.ceil(number * 7 + 3.5) if suffix.startswith("半") else number * 7
        if 0 < days <= 366:
            return days
    # 纯晚数表达（没有天 / 周时长时）：N 晚 = N+1 个日历日。
    # 「今晚 / 明晚 / 晚餐 / 第一晚 / 最后一晚 / 3晚后」不是行程时长。
    for match in _NIGHT_DURATION_RE.finditer(text):
        prefix = text[: match.start()].rstrip()
        if prefix.endswith(("第", "最后", "今", "明", "昨", "当", "每", "前", "后", "傍")):
            continue
        suffix = text[match.end() :].lstrip()
        if suffix.startswith(("餐", "宴", "会", "间", "上", "后", "前", "到", "至")):
            continue
        number = _duration_number(match.group(1))
        if not number:
            continue
        days = math.ceil(number + 1)
        if 0 < days <= 366:
            return days
    # 「一个月 / 一年」：与写入层 _trip_duration_days 的 30 / 365 天近似
    # 同口径；排除日期（3月4日）、偏移（3个月后）、纪念年份（三周年）
    for match in _MONTH_YEAR_DURATION_RE.finditer(text):
        prefix = text[: match.start()].rstrip()
        if prefix.endswith(("第", "到", "至", "~", "—", "-")):
            continue
        unit = match.group("unit")
        suffix = text[match.end() :].lstrip()
        half = bool(match.group("half")) or suffix.startswith("半")
        if half and suffix.startswith("半"):
            suffix = suffix[1:].lstrip()
        if unit == "月":
            # 「3月4日」的日号、「3月份」不是时长
            if suffix[:1].isdigit() or suffix.startswith(
                ("日", "号", "份", "初", "底", "中")
            ):
                continue
        else:
            if suffix.startswith(("周年", "度", "级", "纪", "代")):
                continue
        if suffix.startswith(("之后", "之前", "以后", "以前", "后", "前")):
            continue
        number = _duration_number(match.group(1))
        if not number:
            continue
        if unit == "月":
            days = math.ceil(number * 30 + 15) if half else number * 30
        else:
            days = math.ceil(number * 365 + 182.5) if half else number * 365
        if 0 < days <= 366:
            return days
    return None


def _budget_amount(raw: object, unit: object) -> float | None:
    """预算金额归一：千分位 / 小数 / 中文数字，万、千、k、w 单位换算。"""
    text = str(raw or "").strip()
    if not text:
        return None
    if text[0].isdigit():
        try:
            amount = float(re.sub(r"[,，\s]", "", text))
        except ValueError:
            return None
    else:
        number = _cn_number(text)
        if number is None:
            return None
        amount = float(number)
    unit_text = str(unit or "")
    if unit_text in ("万元", "万", "w", "W"):
        amount *= 10000
    elif unit_text in ("千元", "千", "k", "K"):
        amount *= 1000
    return amount if math.isfinite(amount) else None


def _budget_tail_value(
    raw: object, unit: object, tail: object, tail_unit: object
) -> float:
    """「1万5 / 2万3 / 1万5千」尾数的面值：万后取千位、千后取百位。

    与 ``_cn_number`` 的「一万五 = 15000、两千五 = 2500」同口径；尾数
    后显式带 千/百 时按显式单位（「1万5千」= 15000）。
    """
    marker = str(unit or "").strip()
    if not marker:
        text = str(raw or "").strip()
        if text and text[-1] in "万千":
            marker = text[-1]
    if marker.startswith(("万", "w", "W")):
        next_unit = 1000
    elif marker.startswith(("千", "k", "K")):
        next_unit = 100
    else:
        return 0.0
    explicit = str(tail_unit or "").strip()
    scale = 1000 if explicit == "千" else 100 if explicit == "百" else next_unit
    try:
        return float(int(str(tail)) * scale)
    except (TypeError, ValueError):
        return 0.0


def _budget_mixed_tail_value(tail: object) -> float:
    """「1万2000 / 1万零500」万/千后混写余数的面值（按元累加）。"""
    try:
        return float(int(str(tail).lstrip("零")))
    except (TypeError, ValueError):
        return 0.0


# 金额单位后紧跟时间量词（「预算3天」「花费2小时」）时，后面的数字不是
# 金额尾数：与 _BUDGET_RE 末尾的负向断言同口径，供费用侧 _number 复用
_AMOUNT_TIME_UNIT_RE = re.compile(
    r"\s*(?:个?半?(?:小时|钟头)|分钟|天|日|个?周|个?(?:星期|礼拜|月))"
)


def _amount_tail_value(text: str, end: int, unit: object) -> float:
    """费用字段里金额单位后的尾数：1万5 / 1万5千 / 1万2000 / 2千500。

    与预算侧 ``_budget_tail_value`` / ``_budget_mixed_tail_value`` 同一
    口径；「1万50」（两位无零）与「1万5天」（时间量词）不算尾数。
    """
    marker = str(unit or "").strip()
    if marker.startswith(("万", "w", "W")):
        next_unit = 1000
    elif marker.startswith(("千", "k", "K")):
        next_unit = 100
    else:
        return 0.0
    rest = text[end:]
    match = re.match(r"(?P<digit>\d)(?P<explicit>千|百)?(?![0-9])", rest)
    if match:
        if _AMOUNT_TIME_UNIT_RE.match(rest[match.end() :]):
            return 0.0
        explicit = match.group("explicit")
        scale = 1000 if explicit == "千" else 100 if explicit == "百" else next_unit
        return float(int(match.group("digit")) * scale)
    match = re.match(r"(?P<mixed>零?[0-9]{3,4})(?![0-9])", rest)
    if match:
        if _AMOUNT_TIME_UNIT_RE.match(rest[match.end() :]):
            return 0.0
        return float(int(match.group("mixed").lstrip("零")))
    return 0.0


def _cn_amount_number(text: str) -> float | None:
    """费用字段里的中文数字金额：「一万五 / 一万五千元 / 五万元」。

    只在没有 ASCII 金额匹配时兜底；数字串自带单位（万 / 千 / 百 / 十）
    直接采用，否则只有紧跟货币单位时才换算，避免把「两人 / 免费」当成钱。
    """
    for match in re.finditer(r"[一二两三四五六七八九十百千万零]+", text):
        raw = match.group(0)
        number = _cn_number(raw)
        if number is None:
            continue
        rest = text[match.end() :]
        if _AMOUNT_TIME_UNIT_RE.match(rest):
            continue
        if any(char in _CN_UNIT_VALUES for char in raw):
            return float(number)
        unit_match = re.match(r"(?:万元|万|千元|千|[kKwW])", rest.lstrip())
        if unit_match:
            unit_text = unit_match.group(0)
            scale = 10000 if unit_text in ("万元", "万", "w", "W") else 1000
            return float(number) * scale
    return None


def extract_requirements(
    user_query: object, event_data: object = None
) -> dict[str, Any]:
    """从用户原话与事项收集结果提取可校验约束（缺失的键不返回）。"""
    requirements: dict[str, Any] = {}
    event = normalize_event_data(event_data)
    duration = event.get("duration_days")
    if isinstance(duration, str):
        # 模型 / 备份里的字符串天数（"7" / "7天"）此前被静默丢弃
        stripped = duration.strip()
        if re.fullmatch(r"\d{1,3}", stripped):
            duration = int(stripped)
        else:
            duration = _text_duration(stripped)
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        # 小数天数向上取整（1.5 天跨两个日历日），与 _duration_number /
        # 落库路径 _trip_duration_days 同口径；NaN/inf 不能穿出
        try:
            days = math.ceil(duration)
        except (ValueError, OverflowError):
            days = None
        if days is not None and 0 < days <= 366:
            requirements["duration_days"] = days
    for key in ("start_date", "end_date"):
        value = event.get(key)
        # 只接受能被解析成 ISO 日期的值：归一失败的原串不能当合法需求
        if isinstance(value, str) and _iso_date(value) is not None:
            requirements[key] = value.strip()
    # 起止日期完整时以日期算出的天数为准：模型抽取的 duration_days 与
    # 日期冲突时（或根本没抽）会漏掉天数校验
    date_days = _date_range_days(requirements)
    if date_days is not None:
        requirements["duration_days"] = date_days

    text = str(user_query or "")
    # 「酒店费用800，预算3000」：显式的 预算 / 总预算 优先；没有时再退化
    # 到第一个 费用 / 花费 候选（时间 / 数量数字已由正则排除）。分项前缀
    # 对 预算 同样生效（「酒店预算800」「机票预算2000」不是整趟上限），且
    # 显式「总预算」无论出现顺序都压过普通「预算」
    budget_match = None
    total_match = None
    fallback_match = None
    for candidate in _BUDGET_RE.finditer(text):
        kind = candidate.group("kind")
        # 「酒店费用800 / 机票花费2000 / 酒店预算800 / 人均预算800」是
        # 分项开销；只有「总花费 / 全程费用 / 裸费用」这类整体表述才退化
        # 作为总预算。名词后的 费/费用 同样是分项（机票费预算 != 总预算）
        if _ITEM_COST_PREFIX_RE.search(text[: candidate.start()]):
            continue
        # 按天口径（每天 / 每日 / 日均 / 按天 / 每晚）不是整趟总预算：
        # 与人均同口径按分项处理，避免多日行程被日均金额误判超支。
        # 放在 kind 判断前，保证「每天预算5000，总预算15000」仍取总预算
        if _BUDGET_PER_DAY_PREFIX_RE.search(text[: candidate.start()]):
            continue
        # 人均口径不是整趟总预算（与前置「人均预算」一致按分项处理）：
        # 否则多人出行的正常合计费用会被误判 budget_exceeded
        middle = text[candidate.start() + len(kind) : candidate.start("amount")]
        if _BUDGET_PER_PERSON_MIDDLE_RE.search(middle):
            continue
        if _BUDGET_PER_DAY_MIDDLE_RE.search(middle):
            continue
        if _BUDGET_PER_PERSON_SUFFIX_RE.match(text, candidate.end()):
            continue
        if _BUDGET_PER_DAY_SUFFIX_RE.match(text, candidate.end()):
            continue
        if kind == "总预算":
            total_match = candidate
            break
        if kind == "预算":
            if budget_match is None:
                budget_match = candidate
            continue
        if fallback_match is not None:
            continue
        fallback_match = candidate
    budget_match = total_match or budget_match or fallback_match
    if budget_match:
        amounts = [
            _budget_amount(budget_match.group("amount"), budget_match.group("unit"))
        ]
        # 科学计数法（1e4）的尾数无法按「万/千后一位」解释：跳过尾数累加，
        # 避免把指数形式金额再加几千
        if (
            budget_match.group("tail")
            and amounts[0] is not None
            and not re.search(r"[eE]", budget_match.group("amount") or "")
        ):
            amounts[0] += _budget_tail_value(
                budget_match.group("amount"),
                budget_match.group("unit"),
                budget_match.group("tail"),
                budget_match.group("tail_unit"),
            )
        if (
            budget_match.group("tail_mixed")
            and amounts[0] is not None
            and not re.search(r"[eE]", budget_match.group("amount") or "")
        ):
            amounts[0] += _budget_mixed_tail_value(
                budget_match.group("tail_mixed")
            )
        if budget_match.group("amount2"):
            amounts.append(
                _budget_amount(
                    budget_match.group("amount2"), budget_match.group("unit2")
                )
            )
            if (
                budget_match.group("tail2")
                and amounts[-1] is not None
                and not re.search(r"[eE]", budget_match.group("amount2") or "")
            ):
                amounts[-1] += _budget_tail_value(
                    budget_match.group("amount2"),
                    budget_match.group("unit2"),
                    budget_match.group("tail2"),
                    budget_match.group("tail_unit2"),
                )
            if (
                budget_match.group("tail2_mixed")
                and amounts[-1] is not None
                and not re.search(r"[eE]", budget_match.group("amount2") or "")
            ):
                amounts[-1] += _budget_mixed_tail_value(
                    budget_match.group("tail2_mixed")
                )
        amount = max((value for value in amounts if value is not None), default=None)
        if amount is not None and amount > 0:
            requirements["budget"] = amount

    must_see: list[str] = []
    pos = 0
    while True:
        match = _MUST_SEE_RE.search(text, pos)
        if match is None:
            break
        pos = match.end()
        # 「不想去 / 不太想去 / 不一定要去 / 不必去」里的地点不是必去项
        negated = text[max(0, match.start() - 6) : match.start()]
        if _MUST_SEE_NEGATION_RE.search(
            _MUST_SEE_AFFIRMATIVE_RE.sub("", negated)
        ):
            continue
        captured = match.group(1)
        # 24 字兜底在分隔符处截断（第一分支的边界不含分隔符，停在分隔符
        # 只可能是兜底分支）：继续取同一枚举的剩余项，不能静默丢后面的必去项
        while pos < len(text) and text[pos] in "、，,/ ":
            rest = _MUST_SEE_ENUM_TAIL_RE.match(text, pos)
            if rest is None:
                break
            captured += rest.group(0)
            pos = rest.end()
        for name in _clean_must_see(captured):
            if name not in must_see:
                must_see.append(name)
    # 后置触发词：「西湖、灵隐寺都要去 / 故宫必须去」；「不一定要去」里
    # 触发词前紧邻「不」时是否定，不能算必去项；「不一定都要去」命中的
    # 是「都要去」、捕获段以「不一定 / 未必 / 不都」结尾，同一守卫要认
    for match in _MUST_SEE_SUFFIX_RE.finditer(text):
        raw = match.group(1).rstrip()
        if re.search(r"(?:不一定|未必|并非|不都|不全都?)$|[不别没未]$", raw):
            continue
        for name in _clean_must_see(raw):
            if name not in must_see:
                must_see.append(name)
    destination = str(event.get("destination") or "").strip()
    if must_see and destination:
        dest_core = _strip_admin_suffix(destination)
        # 只对已知目的地生效：「到杭州后西湖」剥成「西湖」；destination
        # 为空时不动，避免误剥「到后海」这类真实地名
        forms = sorted(
            {
                form
                for base in (destination, dest_core)
                if base
                for form in (
                    base,
                    f"{base}的",
                    f"到{base}后",
                    f"到{base}的",
                    f"到{base}",
                    f"去{base}后",
                    f"去{base}的",
                )
            },
            key=len,
            reverse=True,
        )
        refined: list[str] = []
        for name in must_see:
            name_core = _strip_admin_suffix(name)
            # 「北京出差」这类只剩城市名的，是出行目的不是景点
            if name == destination or name_core == dest_core:
                continue
            # 「杭州市西湖」「杭州西湖」都剥掉城市前缀后保留「西湖」
            stripped = name
            for form in forms:
                if stripped.startswith(form) and len(stripped) >= len(form) + 2:
                    stripped = _strip_leading_admin_suffix(
                        stripped[len(form) :].strip()
                    )
                    break
            name = stripped
            if name and name not in _MUST_SEE_GENERIC and name not in refined:
                refined.append(name)
        must_see = refined
    if must_see:
        requirements["must_see"] = must_see

    if "duration_days" not in requirements:
        duration_days = _text_duration(text)
        if duration_days:
            requirements["duration_days"] = duration_days
    return requirements


def _daily_plan_entries(itinerary: object) -> list[tuple[str | None, dict]]:
    """（来源日键, 当天计划）列表；与渲染层同一「一天」口径。

    列表形态：非 None 的 dict 条目（null 槽位不是一天）；字典形态：键对应
    的 dict 或活动列表值（「Day 1」→ [...] 包装成当天 activities；标量
    备注值不是一天）。此前字典形态的列表值被整体丢弃，同一份行程被渲染
    层正常展示、校验层却报 missing_daily_plans 并触发修复重生成。
    """
    if not isinstance(itinerary, dict):
        return []
    plans = itinerary.get("daily_plans")
    if isinstance(plans, list):
        return [(None, plan) for plan in plans if isinstance(plan, dict)]
    if isinstance(plans, dict):
        entries: list[tuple[str | None, dict]] = []
        for key in sorted(plans, key=_day_key):
            value = plans[key]
            key_text = str(key).strip()
            if isinstance(value, dict):
                entries.append((key_text, value))
            elif isinstance(value, list):
                entries.append((key_text, {"activities": value}))
        return entries
    return []


def _daily_plans(itinerary: object) -> list[dict]:
    return [plan for _key, plan in _daily_plan_entries(itinerary)]


_DAY_KEY_RE = re.compile(r"(?:day\s*|第\s*)?(\d+)\s*(?:天|日)?", re.IGNORECASE)


def _day_key(item: object) -> tuple[int, int, str]:
    """字典形态 daily_plans 的日历序键：数字 / Day N / 第N天按数值排序。

    纯字符串序把 10 排到 2 前面，10 天以上行程的「第 N 天」编号与跨午夜
    相邻日比较全部错位；非数字键（ISO 日期、morning 等标签）保持字符串序。
    """
    text = str(item).strip()
    match = _DAY_KEY_RE.fullmatch(text)
    if match:
        return (0, int(match.group(1)), "")
    return (1, 0, text)


def _plan_day_number(plan: dict, source_key: str | None) -> int | None:
    """当天的真实日号：plan["day"]（数字 / "Day 1"）优先，其次来源日键。"""
    value = plan.get("day")
    if isinstance(value, bool):
        value = None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (OverflowError, ValueError):
            number = None
        if number is not None and math.isfinite(number) and number.is_integer():
            return int(number)
    elif isinstance(value, str):
        match = re.search(r"\d+", value)
        if match:
            try:
                return int(match.group(0))
            except ValueError:
                pass
    if source_key:
        match = _DAY_KEY_RE.fullmatch(source_key)
        if match:
            return int(match.group(1))
    return None


_ACTIVITY_KEYS = ("activities", "schedule", "安排", "计划")
# 渲染层额外兼容历史键 time_slots；校验层保持原键集不变
RENDER_ACTIVITY_KEYS = _ACTIVITY_KEYS + ("time_slots",)


def day_activities(
    plan: dict, keys: Sequence[str] = _ACTIVITY_KEYS, *, keep_raw: bool = False
) -> list[Any]:
    """一天的活动列表：支持列表、「键→活动」字典与 schedule 等别名键。

    LLM 输出偶尔把 activities 写成 ``{"09:00": {...}, "14:00": {...}}``，
    或把安排放在 schedule 键下——只认 list / 单个 dict 会让时间冲突与
    费用检查整体静默跳过，渲染层也会输出空行程。校验与渲染共用本函数，
    渲染传 ``RENDER_ACTIVITY_KEYS``（额外兼容 time_slots）且
    ``keep_raw=True``（保留纯文本条目按原样渲染；校验只处理 dict）。
    标量值（``{"09:00-12:00": "西湖"}``）两层都展开为 time/activity 条目：
    只给渲染层展开会让时间冲突漏检、必去项误报缺失。
    """
    for key in keys:
        items = plan.get(key)
        if isinstance(items, str):
            # 模型偶尔把整天安排写成一段文字：渲染层按原文展示，校验层
            # （keep_raw=False）仍视为无活动，行为不变
            if keep_raw and items.strip():
                return [items]
            continue
        if isinstance(items, list):
            if keep_raw:
                if items:
                    return list(items)
                continue
            activities = [item for item in items if isinstance(item, dict)]
            if activities:
                return activities
        elif isinstance(items, dict):
            if any(
                field in items
                for field in ("time", "title", "name", "activity", "cost", "price", "fee")
            ):
                return [items]
            nested: list[dict] = []
            scalar: list[dict[str, str]] = []
            for key, value in items.items():
                key_text = str(key).strip()
                if isinstance(value, dict):
                    # 字典键本身是时间区间（{"09:00-12:00": {...}}）时补回
                    # time 字段：否则时间区间全部丢失、重叠检测整体跳过。
                    # 只认整键恰为区间的形态（morning / late 等标签不注入）
                    if "time" not in value and _TIME_RANGE_RE.fullmatch(key_text):
                        value = {**value, "time": key_text}
                    nested.append(value)
                elif isinstance(value, (str, int, float)) and str(value).strip():
                    # {"morning": "散步"} / {"09:00-12:00": "西湖"} 这类标量
                    # 日程：校验层也要展开，否则时间区间与必去项整体丢失
                    scalar.append({"time": key_text, "activity": str(value)})
            if nested:
                return nested
            if scalar:
                return scalar
            return [items]
    return []


# 校验层的既有内部名（调用点不变）
_activities = day_activities


def _parse_time_ranges(value: object) -> tuple[list[tuple[int, int]], bool]:
    """解析 time 字段里的全部区间；返回 ``(区间列表, 是否含非法区间)``。

    一个活动可能写成「09:00-12:00，14:00-18:00」（午休拆段）：只取第一段
    会让下午段既不参与本活动、也不参与与其它活动的重叠检测。任一段数值
    越界时按整条非法处理（与单段行为一致）。
    """
    ranges: list[tuple[int, int]] = []
    for match in _TIME_RANGE_RE.finditer(str(value or "")):
        hour, minute, next_day, end_hour, end_minute = match.groups()
        hour, minute = int(hour), int(minute)
        end_hour, end_minute = int(end_hour), int(end_minute)
        if hour > 23 or minute > 59 or end_minute > 59:
            return [], True
        # 「22:00-24:00」：24:00 是当天结束的合法写法
        if end_hour > 24 or (end_hour == 24 and end_minute != 0):
            return [], True
        start = hour * 60 + minute
        end = end_hour * 60 + end_minute
        if next_day:
            end += 1440
        ranges.append((start, end))
    return ranges, False


def _parse_time_range(value: object) -> tuple[int, int] | None:
    ranges, _invalid = _parse_time_ranges(value)
    return ranges[0] if ranges else None


def _number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        # JSON 里 309~4300 位的整数是合法 int，float() 会抛 OverflowError：
        # 模型输出的超大费用不能让整份行程被当成规划失败丢弃
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
    elif isinstance(value, str):
        # 费用字段可能是「约1.5万元」「10,000元」「2人共500元」：支持
        # 千分位与万 / 千单位；数量词（2 人 / 2 张）不是金额，优先取
        # 「共 / 合计 / 总价」修饰或带货币单位的数
        matches = list(_NUMBER_RE.finditer(value))
        if not matches:
            # 没有 ASCII 数字：中文金额（一万五 / 一万五千元 / 五万）与
            # 预算侧 extract_requirements 同口径，避免费用校验整体失效
            return _cn_amount_number(value)
        chosen = None
        total_hit = None
        for match in matches:
            if match.group(2) not in (
                "元", "块", "万元", "万", "千元", "千", "k", "K", "w", "W"
            ):
                continue
            prefix = value[max(0, match.start() - 4) : match.start()]
            if re.search(r"(?:共|合计|总计|共计|总价)", prefix):
                total_hit = match
                break
            if chosen is None:
                chosen = match
        match = total_hit or chosen or matches[-1]
        raw = re.sub(r"[,，\s]", "", match.group(1))
        try:
            number = float(raw)
        except ValueError:
            return None
        if match.group(2) in ("万元", "万", "w", "W"):
            number *= 10000
        elif match.group(2) in ("千元", "千", "k", "K"):
            number *= 1000
        # 「1万5 / 1万5千 / 1万2000」的尾数：与预算侧同一口径（含时间
        # 量词排除），否则同一金额在预算检查与费用复核里得到两个数
        number += _amount_tail_value(value, match.end(), match.group(2))
    else:
        return None
    return number if math.isfinite(number) else None


def _activity_cost(activity: dict) -> float | None:
    for key in ("cost", "price", "fee", "estimated_cost", "花费", "费用"):
        if key in activity:
            number = _number(activity.get(key))
            if number is not None:
                return number
    return None


def _estimate(itinerary: dict) -> float | None:
    for key in ("estimated_budget", "total_cost", "budget", "总预算"):
        if key in itinerary:
            number = _number(itinerary.get(key))
            if number is not None:
                return number
    return None


def validate_itinerary(
    itinerary: object, requirements: dict[str, Any] | None = None
) -> list[dict[str, str]]:
    """五项检查；返回 ``[{code, message}, ...]``，空列表表示通过。"""
    requirements = requirements or {}
    issues: list[dict[str, str]] = []
    if not isinstance(itinerary, dict):
        return [
            {
                "code": "missing_itinerary",
                "message": "行程结果不是对象，无法校验",
            }
        ]
    entries = _daily_plan_entries(itinerary)
    plans = [plan for _key, plan in entries]
    if not plans:
        return [
            {
                "code": "missing_daily_plans",
                "message": "行程没有每日安排（daily_plans 为空）",
            }
        ]

    # 1) 天数
    expected_days = requirements.get("duration_days")
    if isinstance(expected_days, int) and expected_days > 0 and len(plans) != expected_days:
        issues.append(
            {
                "code": "day_count_mismatch",
                "message": (
                    f"要求 {expected_days} 天，实际安排了 {len(plans)} 天"
                ),
            }
        )

    # 2) 时间冲突 / 非法时间
    # carry: 前一天跨午夜活动落到日历次日的尾巴（绝对分钟已减 1440）。
    # 反向区间最多 12 小时，尾巴不会越过次日全天，一步传递足够。尾巴带上
    # 当天日期 / 日号，只在可判定相邻时比较：plan 日期有缺口时把几天后的
    # 00:30 活动当成「次日凌晨」会误报重叠并触发修复重生成。
    carry: list[tuple[int, str, int, _date | None, int | None]] = []
    for day_index, (source_key, plan) in enumerate(entries, 1):
        plan_date = _iso_date(plan.get("date"))
        if plan_date is None and source_key is not None:
            plan_date = _iso_date(source_key)
        plan_day = _plan_day_number(plan, source_key)
        display_day = plan_day if plan_day is not None else day_index
        intervals: list[tuple[int, int, str]] = []
        for activity in _activities(plan):
            raw_time = activity.get("time")
            ranges, has_invalid = _parse_time_ranges(raw_time)
            label = str(
                activity.get("title")
                or activity.get("name")
                or activity.get("activity")
                or raw_time
            )
            if has_invalid or not ranges:
                # 形态是「HH:MM-HH:MM」却解析失败 = 时/分越界（25:00 /
                # 10:99）；与「没写时间 / 未支持写法」不同，不能静默跳过，
                # 否则非法时间既不报错也不参与重叠检测
                if _TIME_RANGE_RE.search(str(raw_time or "")):
                    issues.append(
                        {
                            "code": "invalid_time_range",
                            "message": (
                                f"第 {display_day} 天「{label}」的时间"
                                f"「{raw_time}」非法（时或分越界）"
                            ),
                        }
                    )
                continue
            activity_ranges: list[tuple[int, int]] = []
            bad_reverse = False
            for start, end in ranges:
                if end <= start:
                    # 跨午夜（22:00-02:00 / 20:00-次日01:00）是合法安排；
                    # 零长度或超过 12 小时的反向区间（15:00-09:00）仍是非法时间
                    if end == start or end + 1440 - start > 12 * 60:
                        issues.append(
                            {
                                "code": "invalid_time_range",
                                "message": (
                                    f"第 {display_day} 天「{label}」的结束时间不晚于开始时间"
                                ),
                            }
                        )
                        bad_reverse = True
                        break
                    end += 1440
                activity_ranges.append((start, end))
            if bad_reverse:
                continue
            # 同一活动的多段区间（「09:00-12:00，14:00-18:00」）先合并：
            # 首尾相接 / 自身重叠的段不能自己与自己报冲突
            activity_ranges.sort()
            merged_ranges: list[tuple[int, int]] = []
            for start, end in activity_ranges:
                if merged_ranges and start <= merged_ranges[-1][1]:
                    merged_ranges[-1] = (
                        merged_ranges[-1][0],
                        max(merged_ranges[-1][1], end),
                    )
                else:
                    merged_ranges.append((start, end))
            for start, end in merged_ranges:
                intervals.append((start, end, label))
        intervals.sort(key=lambda item: (item[0], item[1]))
        for previous, current in zip(intervals, intervals[1:]):
            if current[0] < previous[1]:
                issues.append(
                    {
                        "code": "time_conflict",
                        "message": (
                            f"第 {display_day} 天「{previous[2]}」与「{current[2]}」"
                            "时间重叠"
                        ),
                    }
                )
        # 与前一天跨午夜活动的尾巴比较：有日期 / 日号时只与真正的次日
        # 比较；两者都不可用时维持「假定相邻」的宽容口径（兼容没有
        # day/date 的历史输出）
        for carried_end, carried_label, carried_day, carried_date, carried_num in carry:
            if carried_date is not None and plan_date is not None:
                if (plan_date - carried_date).days != 1:
                    continue
            elif carried_num is not None and plan_day is not None:
                if plan_day != carried_num + 1:
                    continue
            for start, _end, label in intervals:
                if start < carried_end:
                    issues.append(
                        {
                            "code": "time_conflict",
                            "message": (
                                f"第 {carried_day} 天「{carried_label}」与"
                                f"第 {display_day} 天「{label}」时间重叠（跨午夜）"
                            ),
                        }
                    )
        carry = [
            (end - 1440, label, display_day, plan_date, plan_day)
            for _start, end, label in intervals
            if end > 1440
        ]

    # 3) + 5) 费用复核：逐项合法性、合计与申报预算一致性
    costs: list[float] = []
    for plan in plans:
        for activity in _activities(plan):
            cost = _activity_cost(activity)
            if cost is None:
                continue
            label = str(
                activity.get("title")
                or activity.get("name")
                or activity.get("activity")
                or ""
            )
            if cost < 0 or cost > 1_000_000:
                issues.append(
                    {
                        "code": "cost_anomaly",
                        "message": f"「{label}」的费用 {cost:g} 元异常（需为 0–1000000）",
                    }
                )
            costs.append(cost)
    item_total = sum(cost for cost in costs if 0 <= cost <= 1_000_000)
    estimated = _estimate(itinerary)
    if costs and estimated is not None and item_total > 0:
        if abs(estimated - item_total) / item_total > 0.2:
            issues.append(
                {
                    "code": "cost_mismatch",
                    "message": (
                        f"申报总费用 {estimated:g} 元与分项合计 {item_total:g} 元"
                        "差异超过 20%"
                    ),
                }
            )

    # 4) 预算
    budget = requirements.get("budget")
    if isinstance(budget, (int, float)) and budget > 0:
        # 申报总额与分项合计都可能是真实支出：取较大者，避免「申报 4800、
        # 分项 5800」在 20% 容差内既不报 cost_mismatch 也不报超预算
        candidates = [
            value for value in (estimated, item_total) if value is not None
        ]
        actual = max(candidates) if candidates else 0.0
        if actual > budget * 1.02:
            if (
                estimated is not None
                and actual == item_total
                and item_total > estimated
            ):
                message = (
                    f"分项合计 {item_total:g} 元超出预算 {budget:g} 元"
                    f"（申报 {estimated:g} 元）"
                )
            else:
                message = f"预计费用 {actual:g} 元超出预算 {budget:g} 元"
            issues.append(
                {
                    "code": "budget_exceeded",
                    "message": message,
                }
            )

    # 5) 必去项：只核对每日活动的名称 / 地点等身份字段。整份 JSON 会把
    # 备注、当天主题、交通说明里顺带提到的地名也算作「已安排」，行程
    # 实际没去也判通过
    must_see = requirements.get("must_see")
    if isinstance(must_see, list):
        parts: list[str] = []
        for plan in plans:
            for activity in _activities(plan):
                for key in (
                    "title",
                    "name",
                    "activity",
                    "location",
                    "place",
                    "景点",
                    "名称",
                    "目的地",
                ):
                    value = activity.get(key)
                    if isinstance(value, str) and value.strip():
                        parts.append(value)
        text = "\n".join(parts).casefold()
        for name in must_see:
            if str(name).casefold() not in text:
                issues.append(
                    {
                        "code": "must_see_missing",
                        "message": f"必去项「{name}」未出现在行程中",
                    }
                )
    return issues


def format_issues(issues: Iterable[dict[str, str]]) -> str:
    """把校验问题格式化为给模型 / 用户看的编号列表。"""
    lines = [
        f"{index}. [{issue.get('code', 'issue')}] {issue.get('message', '')}"
        for index, issue in enumerate(issues, 1)
    ]
    return "\n".join(lines)
