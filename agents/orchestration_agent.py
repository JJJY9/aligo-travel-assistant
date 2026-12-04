"""
协调器智能体 OrchestrationAgent
职责：根据意图识别结果，协调调度多个子智能体完成任务

核心功能：
1. 接收 IntentionAgent 的调度决策
2. 按照优先级顺序执行子智能体
3. 管理智能体之间的消息传递
4. 聚合多个智能体的结果
5. 与三层记忆系统集成

执行模式：
- Sequential (顺序执行): 按优先级依次执行，前一个的输出作为后一个的输入
- Parallel (并行执行): 同时执行多个智能体（暂不实现）
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from agentscope.agent import AgentBase
from agentscope.message import Msg

from utils.agent_names import canonical_agent_name
from utils.access_log import _safe_log_text
from utils.skill_loader import skill_name_forms
from utils.daemon_executor import DaemonThreadPoolExecutor
from utils.entity_normalize import normalize_city, strip_clock_suffix
from utils.itinerary_validation import _duration_number as _cn_duration_number
from utils.json_safe import sanitize_json, strip_nul
from utils.log_redact import redact_paths, redacted_exc_text
from utils.llm_resilience import (
    RetryBudgetExhausted,
    is_permanent_llm_error,
    is_retriable_error,
    retry_with_backoff,
)
from utils.preference_values import (
    EXPLANATORY_PREF_KEYS,
    has_preference_value,
    is_manageable_pref_type,
    merge_preference_value,
    preference_value_problem,
    shadow_preference_types,
    visible_preferences,
)
from utils.result_formatter import normalize_missing_items
from utils.timestamps import parse_iso_datetime
from utils.turn_meta import strip_turn_meta

logger = logging.getLogger(__name__)

# 说明性键集合：落库 / 回显 / 后续批次上下文三处共用同一口径
_PREF_EXPLANATORY_KEYS = EXPLANATORY_PREF_KEYS

# 单个子智能体的执行上限与瞬时错误重试：防止一个卡住的智能体让整轮对话
# （以及该用户的会话锁）无限等待；重试只针对可重试的 LLM / 网络错误。
# 上限值由 config 共享（plan-trip 等单次 reply 内串行多轮模型调用的技能
# 据此提前停止「注定来不及」的修复轮，避免整份结果被取消丢弃）
try:
    from config import AGENT_EXEC_TIMEOUT_SEC

    _AGENT_TIMEOUT_SEC = AGENT_EXEC_TIMEOUT_SEC
except Exception:  # noqa: BLE001 - 配置不可用时按默认上限
    _AGENT_TIMEOUT_SEC = 300.0
_AGENT_RETRY_MAX = 1
_AGENT_RETRY_BASE_DELAY = 1.0
_AGENT_RETRY_MAX_DELAY = 5.0
# 检查点 I/O 超过逐智能体预算 / 整轮预算时的哨兵：按「检查点不可用」降级
# （读取→重跑、写入→跳过），与「检查点失败不阻断对话」的既有口径一致
_CHECKPOINT_IO_SKIPPED = object()


def _warn_agent_timeout_ceiling() -> None:
    """LLM_REQUEST_TIMEOUT_SEC 超过单智能体执行预算时明确告警。

    config 允许把单次 HTTP read 超时调到 3600 秒，但子智能体另有 300 秒
    总执行上限（含懒加载与一次重试）：配置越大，重试越可能在半途被取消
    （已发出的调用照常计费却被丢弃）。只告警，不改上限——上限本身是
    保护用户锁 / 会话锁的既有设计。
    """
    try:
        from config import SYSTEM_CONFIG

        configured = float(SYSTEM_CONFIG.get("timeout", 120))
    except Exception:  # noqa: BLE001 - 配置异常由读取方负责报错
        return
    attempts = _AGENT_RETRY_MAX + 1
    try:
        from config import PLAN_CONFIG

        if PLAN_CONFIG.get("repair_enabled", True):
            # plan-trip 单次 reply 内串行 1+attempts 次模型调用（初始 +
            # 修复轮），同样被逐智能体执行上限包裹：修复轮越多，最坏
            # 耗时越可能越界，必须一起计入告警估算
            attempts = max(
                attempts,
                1 + int(PLAN_CONFIG.get("max_repair_attempts", 1) or 0),
            )
    except Exception:  # noqa: BLE001 - 配置异常由读取方负责报错
        pass
    if configured * attempts > _AGENT_TIMEOUT_SEC:
        if not logging.getLogger().hasHandlers():
            # 本函数在 import 期执行（早于 cli / webapp 配置日志 handler）：
            # 直接 logger.warning 会落到 lastResort 的裸行，LOG_FORMAT=json
            # 下破坏逐行契约。走 config 的暂存队列，入口配置日志后重放。
            try:
                from config import _warn_config
            except Exception:  # noqa: BLE001 - config 异常时退回直接记录
                pass
            else:
                _warn_config(
                    "LLM_REQUEST_TIMEOUT_SEC=%s 秒：单智能体最多 %s 次尝试，"
                    "最坏可达 %s 秒，超过逐智能体执行上限 %s 秒；"
                    "长生成仍会在上限处被取消",
                    configured,
                    attempts,
                    configured * attempts,
                    _AGENT_TIMEOUT_SEC,
                )
                return
        logger.warning(
            "LLM_REQUEST_TIMEOUT_SEC=%s 秒：单智能体最多 %s 次尝试，最坏可达"
            " %s 秒，超过逐智能体执行上限 %s 秒；长生成仍会在上限处被取消",
            configured,
            attempts,
            configured * attempts,
            _AGENT_TIMEOUT_SEC,
        )


_warn_agent_timeout_ceiling()

# 懒加载专用执行器：RAG 首次构造会在全局锁内 import torch 并加载（或联网
# 下载）嵌入模型；放进默认线程池会在冷启动时占满 min(32, CPU+4) 个 token，
# 把对话限流 / 记忆读写 / 会话构造等所有 asyncio.to_thread 一起阻塞。
# 超时只中断等待、线程本身仍占着——隔离到小池后阻塞范围限定在加载自身。
# 守护线程且不登记 atexit join：加载进行中停服不被拖住（见
# utils.daemon_executor）。
_DaemonLoadExecutor = DaemonThreadPoolExecutor


_AGENT_LOAD_EXECUTOR = _DaemonLoadExecutor(
    max_workers=2, thread_name_prefix="aligo-agent-load"
)
# RAG 知识库的冷加载（import torch + 嵌入模型加载 / 联网下载）可能持续
# 数十秒到数分钟，且嵌入模型本身有全局加载锁：与轻量技能共用小池时两路
# 冷启动就会占满线程，其它会话的技能加载全部排队吃「执行超时」。单独
# 隔离一个 worker——模型锁已串行化，多个 RAG 实例同时加载没有收益。
_RAG_LOAD_EXECUTOR = _DaemonLoadExecutor(
    max_workers=1, thread_name_prefix="aligo-rag-load"
)


def _load_executor_for(agent_name: str) -> ThreadPoolExecutor:
    """RAG 知识库技能用隔离执行器，其余技能用通用加载池。"""
    if canonical_agent_name(agent_name).casefold() == "rag_knowledge":
        return _RAG_LOAD_EXECUTOR
    return _AGENT_LOAD_EXECUTOR

# 行程规划依赖事项收集与偏好抽取的结果：两者同批时规划拿不到这些上下文
_PLANNING_DEPENDENCIES = {"event_collection", "preference"}
# v2.0 固定 DAG：依赖方必须在依赖项之后一批执行（LLM 给的优先级只会
# 在满足 DAG 的前提下生效，可能被上调、不会被下调）
_AGENT_DEPENDENCIES: dict[str, set[str]] = {
    "itinerary_planning": set(_PLANNING_DEPENDENCIES),
    # v2.0 扩展技能：预算 / 市内交通以行程为输入，必须排在规划之后；
    # 行前清单 / 安全 / 贴士只需要事项收集的目的地、日期等基本信息
    "trip-budget": {"itinerary_planning"},
    "local-transport": {"itinerary_planning"},
    "packing-list": {"event_collection"},
    "travel-checklist": {"event_collection"},
    "safety-tips": {"event_collection"},
    "trip-notes": {"event_collection"},
}

# missing_info 文案 → 事项字段：聚合层（顶层汇总）与回填后条目共用同一
# 口径（已由 key_entities 回填的字段不再要求用户补充）
_MISSING_FIELD_BY_LABEL = {
    "出发地": "origin",
    "出发城市": "origin",
    "起点": "origin",
    "目的地": "destination",
    "目的城市": "destination",
    "终点": "destination",
    "出发日期": "start_date",
    "开始日期": "start_date",
    "出行日期": "start_date",
    "start_date": "start_date",
    "返程日期": "end_date",
    "回程日期": "end_date",
    "结束日期": "end_date",
    "end_date": "end_date",
    "返程地": "return_location",
    "返回地": "return_location",
    "回程地": "return_location",
    "天数": "duration_days",
    "时长": "duration_days",
    "事由": "trip_purpose",
    "出行目的": "trip_purpose",
    "目的": "trip_purpose",
}

# 技能智能体通常把 LLM / 网络异常吞成 {"error": ...} 返回，外层重试等不到
# 异常；识别这些瞬时错误标记并重新抛出，走与真实异常相同的退避重试
_TRANSIENT_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "deadline exceeded",
    "connection",
    "rate limit",
    "too many requests",
    "unavailable",
    "overloaded",
    "429",
    "502",
    "503",
    "504",
    "超时",
    "连接",
    "限流",
    "暂时不可用",
    # query-info 等技能把「200 空响应」折叠成错误文本返回：按瞬时故障
    # 重试一次，与异常通道的空响应（ConnectionError）同口径
    "空响应",
    # query-info 天气的本地繁忙 / 全局额度耗尽都是「稍后重试」语义：
    # 用完整短语而非裸词，避免误命中其它技能的「导入槽位繁忙」等无关文本
    "天气服务繁忙",
    "天气查询过于频繁",
)


_TEXT_SCALAR_KEYS = ("city", "name", "destination", "value", "text", "label")


def _as_text(value: Any) -> str:
    """把模型输出（可能为列表 / 对象 / 数字 / None）转为可持久化的单行文本。

    对象不能直接 str()：Python repr 是单引号伪 JSON，会污染行程历史与
    ``frequent_destinations`` 统计键并让去重永远失配；优先取常见标量字段
    （``{"city": "杭州"}`` → ``杭州``），否则输出合法 JSON 文本。
    """
    if isinstance(value, (list, tuple)):
        return "、".join(text for text in (_as_text(item) for item in value) if text)
    if isinstance(value, dict):
        for key in _TEXT_SCALAR_KEYS:
            if key in value:
                text = _as_text(value.get(key))
                if text:
                    return text
        return json.dumps(value, ensure_ascii=False)
    return str(value or "").strip()


# 与 Web 手动写入 / 行程导入同一字段上限：超长字段会让面板编辑 422、
# CSV 导出再导入整行跳过（这条行程永远无法再编辑或往返）
_TRIP_FIELD_MAX_CHARS = 100


def _trip_field(value: Any) -> str:
    """行程文本字段：单行化并截断到 100 字（超长时告警）。"""
    text = _as_text(value)
    if len(text) > _TRIP_FIELD_MAX_CHARS:
        logger.warning(
            "行程字段超过 %s 字，已截断（防止面板无法编辑 / 往返失败）",
            _TRIP_FIELD_MAX_CHARS,
        )
        text = text[:_TRIP_FIELD_MAX_CHARS]
    return text


def _trip_duration_days(value: Any) -> int | None:
    """事项收集的 duration_days：正整数且不超过一年（含闰年 366 天）才采用。

    意图模板里的 ``duration`` 常是自然语言（``3天`` / ``三天`` / ``一周``）：
    只认纯数字会让「上一轮说过日期 / 时长、本轮只说按刚才的规划」的兜底
    失效（行程规划成功却不落库）。
    """
    if isinstance(value, bool):
        return None
    number: int | None
    if isinstance(value, (int, float)):
        # 小数时长（1.5 天）向上取整，与 itinerary_validation 的校验口径一致
        try:
            number = math.ceil(value)
        except (OverflowError, ValueError):
            return None
    else:
        text = _as_text(value).strip()
        if not text:
            return None
        # 负号不是时长；\d{1,3} 会把「3650」「2026-03-11」截成 365 / 202 天
        # 绕过下面的 >366 守卫，与 int 分支（100000 → None）口径不一致
        if text.startswith(("-", "－")):
            return None
        # 日期形态（「3月4日」）不是时长：之前会被读成 3 天
        if re.fullmatch(
            r"(?:\d{4}\s*[年/.\-]\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]?", text
        ):
            return None
        match = re.search(r"\d+(?:\.\d+)?", text)
        amount_end = 0
        if match:
            raw = match.group(0)
            # 超长数字串（float 溢出 / int 位数上限）不是时长
            if len(raw) > 32:
                return None
            number = math.ceil(float(raw)) if "." in raw else int(raw)
            amount_end = match.end()
        else:
            # 中文数字与校验层共用同一解析（含位值：一百天 / 三百六十五天；
            # 无单位连写按概数取首位：两三天 = 2 天），不再维护第二套简化
            # 解析器，避免同一输入写入层与校验层得到不同天数
            cn_match = re.match(r"[一二两三四五六七八九十百千万零]+", text)
            if cn_match is None:
                # 句中出现的中文时长（「周末住两晚 / 玩三天」）：只接受
                # 数字后紧邻时长单位，且前一字符不是序号 / 时间词，避免
                # 「第一次」「最后一晚」被当成行程天数
                cn_match = re.search(
                    r"(?<![第今明昨当每前后傍])"
                    r"([一二两三四五六七八九十百千万零]+)"
                    r"\s*(?=天|日|晚|周|星期|礼拜|月|年)",
                    text,
                )
            if cn_match is None:
                return None
            number = _cn_duration_number(cn_match.group(0))
            if number is None:
                return None
            amount_end = cn_match.end()
        # 「一天半 / 两周半 / 一个半月 / 一年半」：半单位折进天数后再走
        # 上限守卫；否则「一年半」会按中文数字首位落成 1 天并绕过一年上限
        tail = text[amount_end:].lstrip() if amount_end else ""
        unit_tail = tail[1:].lstrip() if tail.startswith("个") else tail
        half_unit: str | None = None
        after_half = ""
        half_match = re.match(r"(天|日|晚|周|星期|礼拜|月|年)半", unit_tail)
        if half_match:
            half_unit = half_match.group(1)
            after_half = unit_tail[half_match.end() :].lstrip()
        elif unit_tail.startswith("半月"):
            half_unit = "月"
            after_half = unit_tail[2:].lstrip()
        if half_unit:
            if half_unit in ("天", "日", "晚"):
                number = math.ceil(number + 0.5)
            elif half_unit in ("周", "星期", "礼拜"):
                number = math.ceil(number * 7 + 3.5)
            elif half_unit == "月":
                number = math.ceil(number * 30 + 15)
            else:
                if after_half[:1] in ("后", "前"):
                    return None
                number = math.ceil(number * 365 + 182.5)
        elif unit_tail.startswith("晚") and not unit_tail.startswith(
            ("晚餐", "晚宴", "晚会")
        ):
            # 纯「N晚」按住宿晚数：N 晚 = N+1 个日历日（4 天 3 晚口径）；
            # 文本同时给出天 / 日时长时以天数表达为准（「3天2晚」= 3 天）
            if "天" not in text and "日" not in text:
                number += 1
        # 「周末 3 天」「假期 3 天」里的「周」不是周单位：文本已经给出
        # 天 / 日 / 晚时按天解释；只有纯周表达（两周、3 个星期）才 ×7，
        # 否则会把 3 天误算成 21 天并推导出离谱的返程日期
        if (
            half_unit is None
            and ("周" in text or "星期" in text or re.search(r"个?礼拜(?!天)", text))
            and "周年" not in text
            and not any(unit in text for unit in ("天", "日", "晚"))
        ):
            number *= 7
        # 「一个月 / 一年」：按 30 / 365 天近似（与「一周 = 7 天」同口径）。
        # 单位必须紧跟数字，且排除日期（「3月4日」）、纪念年份（「三周年」）
        # 与偏移写法（「3个月后」）
        if half_unit is None and amount_end:
            tail = text[amount_end:].lstrip()
            unit_tail = tail[1:] if tail.startswith("个") else tail
            if unit_tail.startswith("月"):
                after = unit_tail[1:].lstrip()
                if after[:1] in ("后", "前"):
                    return None
                if not re.match(r"\d", after) and after[:1] not in (
                    "日",
                    "号",
                    "份",
                    "初",
                    "底",
                    "中",
                ):
                    number *= 30
            elif unit_tail.startswith("周年"):
                return None
            elif unit_tail.startswith("年"):
                after = unit_tail[1:].lstrip()
                if after[:1] in ("后", "前"):
                    return None
                if after[:1] not in ("半", "度", "级", "纪", "代"):
                    number *= 365
    if number is None or number <= 0 or number > 366:
        return None
    return number


# ISO 周日期（2026-W45-1）：3.11 起 ``fromisoformat`` 才接受，3.10 直接
# ValueError——同一输入会在 3.12 落库、3.10 静默丢弃。这里显式归一，保证
# 两个受支持版本行为一致（可选时间后缀沿用其它 ISO 形态的宽松口径）。
_ISO_WEEK_DATE = re.compile(
    r"^(?P<year>\d{4})-W(?P<week>\d{2})(?:-(?P<day>\d))?(?:[T ].*)?$"
)


def _trip_date(value: Any) -> str:
    """行程日期的宽松归一：不可解析为真实日历日时返回空串。

    模型偶尔输出 ``2026/03/11``、``2026-02-30``、带时间的 ISO 串或
    「下周一」：原样落库后 trip_interval 的 strptime 失败直接跳过，该行程
    在冲突提示 / 状态徽标 / 日历导出 / 统计中全部静默消失，且去重身份
    与补零写法不同会重复建档。ISO 日期与 ISO 时间戳归一为日期，其余丢弃。
    """
    text = _as_text(value).strip()
    if not text:
        return ""
    # 带时间的日期先剥离时间段：未补零日号 + 时间（2026-12-1 09:00）会
    # 被下面的 index-10 守卫误判为「多一位日号」而整字段丢弃
    text = strip_clock_suffix(text)
    # 末尾紧跟数字的串（2026-11-100）是写错位的日期：strptime(text[:10])
    # 会把它静默改写成 10 号（与 entity_normalize._parse_iso 同一守卫）
    if len(text) > 10 and text[10].isdigit():
        logger.warning("忽略无法解析的行程日期：%r", text[:40])
        return ""
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date().isoformat()
    except ValueError:
        pass
    week = _ISO_WEEK_DATE.fullmatch(text)
    if week is not None:
        try:
            parsed_date = date.fromisocalendar(
                int(week.group("year")),
                int(week.group("week")),
                int(week.group("day") or 1),
            )
        except ValueError:
            logger.warning("忽略无法解析的行程日期：%r", text[:40])
            return ""
        return parsed_date.isoformat()
    # 统一走 3.10/3.12 同口径的 ISO 归一（基本格式、偏移写法等 3.11+ 才被
    # fromisoformat 接受的形态），避免版本间落库与否分叉
    parsed = parse_iso_datetime(text)
    if parsed is None:
        logger.warning("忽略无法解析的行程日期：%r", text[:40])
        return ""
    return parsed.date().isoformat()


def _trip_identity_date(value: Any) -> str:
    """历史行程行按身份口径归一日期（斜杠 / 未补零 / 不全日期）。

    读侧 trip_interval 与存储去重都按 ``normalize_identity_date`` 解析
    （备份恢复保真保留的 ``2026/03/11`` 是合法历史形态）；用写入侧的
    严格 ``_trip_date`` 比较历史行会永远匹配不上斜杠行，补出发地 / 补
    返程分支失效后同一趟行程被重复建档。

    身份日期只认完整的 ``YYYY-MM-DD``：带时间后缀 / 基本格式 / 待定的
    值在状态、统计、排序里都视为无日期（README「带时间后缀按无日期」），
    不能在这里用 ``_trip_date`` 截成日期——否则同一条历史行在编排的同趟
    识别里是有效日期、在存储去重里不是，两边口径互相矛盾。当前轮输入
    仍走 ``_trip_date`` 的严格归一（写入侧语义不变）。
    """
    from utils.trip_export import normalize_identity_date

    normalized = normalize_identity_date(value)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", normalized):
        return ""
    return _trip_date(normalized)


def _trip_end_identity(trip: dict[str, Any]) -> str:
    """历史行程的返程身份：9999「返程未定」占位按出发日折叠。

    存储去重与 utils.trip_conflicts.find_saved_trip 已按
    ``normalize_identity_end`` 比较；编排的补出发地 / 补返程分支若按字面
    ``9999-12-31`` 比较，会认不出同一趟行程，重规划时再插一条重复行。
    """
    from utils.trip_export import normalize_identity_end

    return normalize_identity_end(
        trip.get("end_date"), _trip_identity_date(trip.get("start_date"))
    )


def _trip_id_occurs_once(history: list[dict[str, Any]], trip_id: Any) -> bool:
    """``trip_id`` 在同一份历史里是否唯一。

    存储层 ``update_trip`` 按 trip_id 顺序命中第一条即更新：历史里同一
    trip_id 对应多条不同行程时，按 id 盲更会改到另一条。编排的补齐路径
    先按内容选中了具体旧行，必须确认该 id 唯一后才能安全按 id 更新。
    """
    from utils.trip_dedupe import trip_id_text

    target = trip_id_text(trip_id)
    if not target:
        return False
    return (
        sum(
            1
            for trip in history
            if trip_id_text(trip.get("trip_id")) == target
        )
        == 1
    )


def _agent_error_text(data: dict[str, Any]) -> str:
    """汇总技能返回 JSON 里的错误文本（顶层 / 嵌套 results 两种形状）。

    query-info 等技能把失败信息放在 ``results`` 里并用 ``query_success``
    标记结果（``{"query_success": false, "results": {"message": "搜索库未安装"}}``
    或 ``{"results": {"error": "搜索失败: timeout"}}``）；只看顶层 ``error``
    会把它当成成功（前端显示 ✓、元数据记为 success、瞬时故障也不会重试）。
    """
    if data.get("error"):
        return str(data.get("error"))
    state = str(data.get("status") or "").lower()
    if state == "error":
        return str(data.get("message") or "智能体返回错误状态")
    nested = data.get("results")
    nested_error = ""
    nested_message = ""
    if isinstance(nested, dict):
        nested_error = str(nested.get("error") or "")
        nested_message = str(nested.get("message") or "")
    if nested_error:
        return nested_error
    if data.get("query_success") is False:
        return nested_message or str(data.get("message") or "查询失败")
    return ""


def _redacted_agent_error_payload(data: dict[str, Any]) -> dict[str, Any]:
    """复制技能错误 JSON 并遮蔽错误文本（会随回答展示、落库与导出）。

    与 ``except`` 分支同一口径：上游网关的 401 响应体常回显 API Key 与
    本机路径，结构化错误（顶层 error / 嵌套 results）同样必须先脱敏。
    """
    cleaned = dict(data)
    for key in ("error", "message", "technical_error"):
        value = cleaned.get(key)
        if isinstance(value, str) and value:
            cleaned[key] = redact_paths(value)
    nested = cleaned.get("results")
    if isinstance(nested, dict):
        nested = dict(nested)
        for key in ("error", "message"):
            value = nested.get(key)
            if isinstance(value, str) and value:
                nested[key] = redact_paths(value)
        cleaned["results"] = nested
    return cleaned


def _transient_agent_error(response: Any) -> str | None:
    """技能返回的错误 JSON 若像瞬时故障，返回错误文本以触发重试。"""
    content = getattr(response, "content", None)
    if not isinstance(content, str):
        return None
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    text = _agent_error_text(data)
    if not text:
        return None
    lowered = text.lower()
    if any(marker in lowered for marker in _TRANSIENT_ERROR_MARKERS):
        return text
    return None


class _TransientAgentError(ConnectionError):
    """技能上报的上游瞬时错误（搜索 / 天气等第三方服务不可用）。

    子类仍是 ConnectionError：技能内部退避重试照常生效。但外层必须把
    它与真实 LLM 调用错误区分开——外部搜索 / 天气服务故障不能计入全局
    LLM 熔断（连续 5 个搜索型回合就会让所有用户 503，即使模型完全健康）。
    """

# 注册器同时接受技能目录名与旧智能体名（plan-trip / event-collection 等）；
# 下游的聚合、记忆写入与前端展示统一使用旧名称。映射放在
# utils.agent_names，供轮次元数据等模块共用

ProgressCallback = Callable[[dict[str, Any]], None]


class _AgentTimeoutInternal(Exception):
    """技能执行超过单智能体上限：内部信号，与技能自身抛出的超时区分。"""


def _extras_digest_for(
    context: dict[str, Any], previous_results: list[dict]
) -> str:
    """整轮重试缓存键里的「本步骤实际可见输入」摘要。

    同一批并行任务共享同一份 context / previous_results：批内每个智能体
    各算一次相同的 json.dumps + sha256（合法上限偏好下可达数十毫秒且
    同步占用事件循环），批级只算一次即可，字节与逐智能体计算相同。
    """
    input_extras = {
        "previous_results": previous_results,
        "user_preferences": context.get("user_preferences") or {},
        "key_entities": context.get("key_entities") or {},
        "rewritten_query": context.get("rewritten_query") or "",
        "recent_dialogue": context.get("recent_dialogue") or [],
        "user_query": context.get("user_query") or "",
    }
    if not any(input_extras.values()):
        return ""
    return hashlib.sha256(
        json.dumps(
            input_extras,
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    ).hexdigest()


class OrchestrationAgent(AgentBase):
    """协调器智能体 - 调度和协调多个子智能体"""

    def __init__(
        self,
        name: str = "OrchestrationAgent",
        agent_registry: Any = None,  # dict 或 LazyAgentRegistry（鸭子类型）
        memory_manager: Any = None,
        **kwargs
    ):
        """
        初始化协调器

        Args:
            name: 智能体名称
            agent_registry: 子智能体注册表 {agent_name: agent_instance}
            memory_manager: 记忆管理器
        """
        super().__init__()
        self.name = name
        self.agent_registry = agent_registry or {}
        self.memory_manager = memory_manager
        # defer_memory=True 时暂存的偏好/行程落库负载：由调用方在整轮问答
        # 成功落库之后通过 commit_deferred_memory 提交（取消 / 墓碑否决的
        # 回合不能留下没有对应对话的幽灵行程与偏好）
        self._deferred_memory: tuple[dict[str, Any], list[dict[str, Any]]] | None = None
        # 暂存负载所属的延迟记忆纪元（由对话运行时按轮传入）：迟到的上一轮
        # 落库回调只能提交它自己那一轮的负载，不能把新一轮的负载提前提交
        self._deferred_epoch: int | None = None
        # 单飞中的延迟提交任务：第二次调用等待第一次写完，而不是立即返回
        # False（否则 drain 会以为没有在途写入、提前释放用户锁）
        self._deferred_commit_task: asyncio.Future[bool] | None = None
        # 执行检查点（v2.0）：键在 reply 入口设置；存储懒加载 / 测试可注入
        self._checkpoint_key: str | None = None
        # 检查点作用域（user:session，只存哈希）：会话删除时按它清理检查点
        self._checkpoint_scope: str | None = None
        self._checkpoint_store = None
        # 检查点存储的单飞构造锁：首个回合并行批次会有多个协程同时进入
        # _checkpoint_store_for_turn，非原子的 check-and-construct 会让它们
        # 各建一个实例，实例级锁互不覆盖，同键 update_step 丢写
        self._checkpoint_store_init_lock = threading.Lock()
        # 本轮偏好 / 行程未能写入长期记忆的类型（只记类型名，不回显值）：
        # 调用方据此在回复里提示「已更新」实际没有落库，避免用户以为保存成功
        self._last_memory_write_failures: list[str] = []
        # 本轮落库行程与既有行程的日期重叠（供回复提示；对话路径此前与
        # Web / CLI 手动入口口径分叉，重叠行程静默入库无从察觉）
        self._last_trip_conflicts: list[dict[str, Any]] = []
        self._last_trip_conflict_total: int = 0

    def register_agent(self, agent_name: str, agent: AgentBase):
        """注册子智能体"""
        self.agent_registry[agent_name] = agent
        logger.info(f"Registered agent: {agent_name}")

    def unregister_agent(self, agent_name: str):
        """注销子智能体"""
        if agent_name in self.agent_registry:
            del self.agent_registry[agent_name]
            logger.info(f"Unregistered agent: {agent_name}")

    async def reply(
        self,
        x: Msg | list[Msg] | None = None,
        on_event: ProgressCallback | None = None,
        defer_memory: bool = False,
        defer_epoch: int | None = None,
        retry_cache: dict[str, dict[str, Any]] | None = None,
        checkpoint_key: str | None = None,
        checkpoint_scope: str | None = None,
        retry_deadline: float | None = None,
        user_query: str | None = None,
    ) -> Msg:
        """
        协调执行流程

        Args:
            x: 输入消息，应包含 IntentionAgent 的输出
            on_event: 进度回调（可选），接收 agent_start / agent_done 事件
            checkpoint_key: 执行检查点键（v2.0，可选）。提供时把已成功的
                子智能体结果落盘，同一键的重试 / 重启复用这些结果。
            checkpoint_scope: 检查点作用域（``user:session``，可选）。
                只保存哈希，供会话删除时定向清理检查点。
            retry_deadline: 整轮重试预算的截止时刻（``time.monotonic()``，
                可选）。编排内的逐智能体重试与串行批次都受它约束：预算
                耗尽后不再发起新的尝试（已成功步骤由检查点 / 重试缓存
                保留），避免单回合远超宣称的 ``turn_retry_budget_sec``。

        Returns:
            Msg: 执行结果
        """
        # v2.0 持久化执行：本轮检查点键（未提供则不复用 / 不落盘）
        self._checkpoint_key = (
            str(checkpoint_key).strip() if checkpoint_key else None
        )
        self._checkpoint_scope = (
            str(checkpoint_scope).strip() if checkpoint_scope else None
        )
        self._retry_deadline = retry_deadline
        # 上一轮失败 / 取消 / 空调度遗留的暂存负载不能带入本轮：只有本轮
        # 成功落库后的 commit 才应写库；遗留负载会变成没有对话支撑的幽灵
        # 行程与偏好（no_agents / 非法意图早退路径同样要先清空）
        self._deferred_memory = None
        self._deferred_epoch = None
        # 记忆写入失败清单同样按轮清零：上一轮的失败不能出现在本轮回显里
        self._last_memory_write_failures = []
        # 行程重叠提示同样按轮清零
        self._last_trip_conflicts = []
        self._last_trip_conflict_total = 0
        if x is None:
            return Msg(
                name=self.name,
                content=json.dumps({"error": "No input provided"}),
                role="assistant"
            )

        # 解析输入
        if isinstance(x, list):
            intention_output = x[-1].content if x else "{}"
        else:
            intention_output = x.content

        # 解析意图识别结果
        try:
            intention_data = json.loads(intention_output) if isinstance(intention_output, str) else intention_output
        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse intention output: {e}")
            return Msg(
                name=self.name,
                content=json.dumps({"error": "Invalid intention format"}),
                role="assistant"
            )

        # 获取智能体调度计划
        if not isinstance(intention_data, dict):
            logger.error("Intention output is not a JSON object")
            return Msg(
                name=self.name,
                content=json.dumps({"error": "Invalid intention format"}),
                role="assistant",
            )
        # 模型输出可能含孤立代理项（截断 emoji 的 \ud800）：意图数据会进入
        # 智能体 prompt、进度事件与 _update_memory 落库，先在入口统一转义，
        # 避免 UTF-8 编码失败让整轮在 LLM 调用后作废
        intention_data = strip_nul(sanitize_json(intention_data))
        # 规范化调度计划：LLM 可能返回字符串项 / 单对象 / 非法 priority，
        # 直接 sorted 会抛 TypeError 让整轮对话 500
        raw_schedule = intention_data.get("agent_schedule", [])
        if isinstance(raw_schedule, dict):
            raw_schedule = [raw_schedule]
        if not isinstance(raw_schedule, list):
            raw_schedule = []
        agent_schedule: list[dict[str, Any]] = []
        for task in raw_schedule:
            if not isinstance(task, dict):
                continue
            name = str(task.get("agent_name") or "").strip()
            if not name:
                continue
            # 存回裁剪后的名称：canonical 映射与注册表查找都依赖它，
            # 带空白的原始值会让 " plan-trip " 匹配不到任何智能体
            task["agent_name"] = name
            agent_schedule.append(task)
        for task in agent_schedule:
            try:
                task["priority"] = int(task.get("priority", 999))
            except (TypeError, ValueError, OverflowError):
                task["priority"] = 999

        # 行程规划必须在事项收集 / 偏好抽取之后一批执行，否则拿不到本轮结果
        def _canonical(task: dict[str, Any]) -> str:
            agent_name = str(task.get("agent_name") or "")
            # 注册表（LazyAgentRegistry）认识 SKILL.md frontmatter 别名：
            # 先解析成技能目录名再 canonical，别名与目录名 / 标准名指向同一
            # 技能时去重与依赖排序才能生效（纯 dict 注册表无此方法）
            resolver = getattr(self.agent_registry, "resolve_agent_name", None)
            if callable(resolver):
                try:
                    resolved = resolver(agent_name)
                except Exception:  # noqa: BLE001 - 解析失败按标准名处理
                    resolved = None
                if resolved:
                    agent_name = resolved
            return canonical_agent_name(agent_name)

        # 同一智能体可能以「技能目录名 + 标准名」或重复条目出现：注册表同时
        # 接受两种写法，不去重会被并行执行多次（重复调用 LLM、偏好重复落库、
        # 回复出现两份结果）。按 canonical 名保留第一次出现的条目
        deduped_schedule: list[dict[str, Any]] = []
        seen_agents: set[str] = set()
        for task in agent_schedule:
            canonical = _canonical(task)
            if canonical in seen_agents:
                logger.warning("调度计划中重复的智能体已去重：%s", canonical)
                continue
            seen_agents.add(canonical)
            deduped_schedule.append(task)
        agent_schedule = deduped_schedule
        if not agent_schedule and raw_schedule:
            # 调度项全部非法（字符串 / 缺 agent_name）：与「缺少
            # agent_schedule」同一降级（默认信息查询），不能静默 no_agents
            # 让用户的规划 / 查询请求被当成「已记录」而没有任何智能体执行
            logger.warning(
                "agent_schedule 条目全部无效，降级为默认信息查询：%r",
                raw_schedule[:3],
            )
            agent_schedule = [
                {
                    "agent_name": "information_query",
                    "priority": 1,
                    "reason": "默认查询",
                    "expected_output": "查询结果",
                }
            ]

        # 固定 DAG：依赖方必须在依赖项之后一批执行。LLM 给的优先级只在
        # 满足 DAG 的前提下生效（只会被上调，不会被下调）；迭代到不再
        # 变化，传递依赖同样成立。没有依赖的任务保持模型给的优先级。
        canonical_schedule = [(task, _canonical(task)) for task in agent_schedule]
        for _ in range(len(agent_schedule)):
            changed = False
            for task, canonical in canonical_schedule:
                dependencies = _AGENT_DEPENDENCIES.get(canonical, set())
                if not dependencies:
                    continue
                dependency_priorities = [
                    other["priority"]
                    for other, other_canonical in canonical_schedule
                    if other_canonical in dependencies
                ]
                if (
                    dependency_priorities
                    and task["priority"] <= max(dependency_priorities)
                ):
                    task["priority"] = max(dependency_priorities) + 1
                    changed = True
            if not changed:
                break
        if not agent_schedule:
            return Msg(
                name=self.name,
                content=json.dumps({
                    "status": "no_agents",
                    "message": "没有需要调度的智能体"
                }),
                role="assistant"
            )

        # 按优先级排序
        sorted_schedule = sorted(agent_schedule, key=lambda x: x["priority"])

        logger.info(f"Orchestrating {len(sorted_schedule)} agents")

        # 准备上下文信息（短期 / 长期记忆读取是阻塞 IO，放到线程池，
        # 避免配置 Redis / PostgreSQL 时卡住共享事件循环）
        context = await asyncio.to_thread(
            self._prepare_context, intention_data, user_query
        )

        # 并行执行智能体（按优先级分组）
        results: list[dict[str, Any]] = []
        current_priority = None
        parallel_tasks = []

        for task in sorted_schedule:
            priority = task.get("priority", 0)

            # 如果优先级变化，先执行当前批次
            if current_priority is not None and priority != current_priority:
                # 并行执行当前优先级的所有任务
                if parallel_tasks:
                    self._check_turn_budget()
                    batch_results = await self._execute_parallel_agents(
                        parallel_tasks,
                        self._context_with_previous_preferences(context, results),
                        results,
                        on_event,
                        retry_cache,
                    )
                    results.extend(batch_results)
                    parallel_tasks = []

            current_priority = priority
            parallel_tasks.append(task)

        # 执行最后一批
        if parallel_tasks:
            self._check_turn_budget()
            batch_results = await self._execute_parallel_agents(
                parallel_tasks,
                self._context_with_previous_preferences(context, results),
                results,
                on_event,
                retry_cache,
            )
            results.extend(batch_results)

        # 聚合结果
        final_result = self._aggregate_results(results, intention_data)

        # 更新记忆（长期 / 短期写入是阻塞 IO，放到线程池）。defer_memory
        # 由对话运行时使用：偏好 / 行程必须等整轮问答成功落库后再写，
        # 否则取消、墓碑否决、编辑重发都会留下幽灵行程与偏好
        if self.memory_manager:
            if defer_memory:
                self._deferred_memory = (intention_data, results)
                self._deferred_epoch = defer_epoch
            else:
                await asyncio.to_thread(
                    self._update_memory, intention_data, results
                )

        return Msg(
            name=self.name,
            content=json.dumps(final_result, ensure_ascii=False),
            role="assistant"
        )

    async def commit_deferred_memory(self, epoch: int | None = None) -> bool:
        """提交 defer_memory=True 暂存的偏好 / 行程写入。

        只应在整轮问答成功落库之后调用：编排完成到落库之间被取消或墓碑
        否决时，本轮的记忆写入不会执行（没有对话的行程 / 偏好会把台账与
        统计污染成「用户从未经历过的事实」）。返回是否真的执行了写入。

        ``epoch`` 为调用方那一轮的延迟记忆纪元：当前暂存负载属于另一轮
        （新一轮已暂存）时直接跳过，迟到的上一轮回调不能把下一轮的负载
        提前提交。

        单飞：并发 / 重入调用等待同一个写入任务完成（先到者清空负载并
        开始写，后到者此前会立即返回 False，drain 因此提前放行用户锁）。
        """
        waited = False
        while True:
            running = getattr(self, "_deferred_commit_task", None)
            if running is None or running.done():
                break
            # 等旧提交结束后必须回头提交当前负载：此前直接 return True，
            # 当前 _deferred_memory 会在下一轮 reply 入口被清空（静默丢失）
            waited = True
            await asyncio.shield(running)
        if epoch is not None and getattr(self, "_deferred_epoch", None) != epoch:
            # 当前暂存负载属于另一轮：迟到的回调不能提前提交它。若此刻
            # 确有新一轮负载，说明旧一轮的偏好 / 行程已在 reply 入口被
            # 取代（落库超时后用户已开始下一轮）：丢失不可避免，但必须
            # 留一条 warning，避免「有对话、无台账」的静默不一致
            if getattr(self, "_deferred_memory", None):
                logger.warning(
                    "延迟记忆负载已被新一轮取代（纪元 %s != %s），"
                    "上一轮的偏好 / 行程未写入",
                    epoch,
                    getattr(self, "_deferred_epoch", None),
                )
            return False
        payload = getattr(self, "_deferred_memory", None)
        if not payload:
            # 等待期间旧提交已完成且没有新的暂存负载：对调用方而言待写
            # 记忆已经落库（并发调用都返回 True，与单飞语义一致）
            return waited
        self._deferred_memory = None
        self._deferred_epoch = None
        intention_data, results = payload

        async def _commit() -> bool:
            wrote_trips = await asyncio.to_thread(
                self._update_memory, intention_data, results
            )
            # 复查与写入之间会话仍可能被删除（TOCTOU）：删除方清空的行程
            # 链接会被本次晚到的写入重新指回已删除会话。写后再查一次墓碑，
            # 命中时定向清空链接（只清链接、不删行程）。只有本轮确实写过
            # 行程才需要复查：纯偏好 / 闲聊回合没有可被重新指回的链接，
            # 每轮强制读一次共享墓碑只会在 Redis 降级时白等一个超时。
            # 复查/清理失败按「未删除」处理，不把已成功写入的记忆报成失败
            if wrote_trips:
                await asyncio.to_thread(self._clear_deleted_session_trip_links)
            return True

        task = asyncio.ensure_future(_commit())
        self._deferred_commit_task = task

        def _clear(done: asyncio.Future[bool]) -> None:
            if getattr(self, "_deferred_commit_task", None) is done:
                self._deferred_commit_task = None
            # 等待方被取消 / 超时放弃时无人再取这个任务的异常，事件循环
            # 只会打印未脱敏的 "Task exception was never retrieved"。这里
            # 取走并脱敏记录；正常等待路径会由调用方再记一条（可接受的
            # 重复日志），关键是不再静默丢失失败信息
            if done.cancelled():
                return
            exc = done.exception()
            if exc is not None:
                logger.warning(
                    "延迟记忆提交失败（后台）：%s", redacted_exc_text(exc)
                )

        task.add_done_callback(_clear)
        return await asyncio.shield(task)

    def discard_deferred_memory(self, epoch: int | None = None) -> None:
        """丢弃尚未提交的延迟记忆负载（会话已被删除时）。

        与「取消 / 墓碑否决的回合不提交」同一语义：删除后的会话不能再
        写入带 session_id 的行程 / 偏好，否则面板出现打不开的幽灵链接。
        ``epoch`` 不为 None 且与当前负载所属纪元不一致时不丢弃（那份
        负载属于新一轮，删掉的应是旧负载，不能误伤）。
        """
        if epoch is not None and getattr(self, "_deferred_epoch", None) != epoch:
            return
        self._deferred_memory = None
        self._deferred_epoch = None

    def _clear_deleted_session_trip_links(self) -> None:
        """提交后复查墓碑：会话已被删除则清空本次晚到写入的行程会话链接。

        删除方先落墓碑再清链接，但复查与 ``_update_memory`` 写入之间的
        竞态会让新增 / 去重更新把链接重新指回已删除会话（面板出现永远
        打不开的「查看对应对话」）。这里只做定向清理，不清会话消息、偏好
        或其它行程；任何失败都按「未删除」处理，不影响已提交的记忆。
        """
        memory = getattr(self, "memory_manager", None)
        if memory is None:
            return
        check = getattr(memory, "session_deleted", None)
        if not callable(check):
            return
        try:
            try:
                deleted = bool(check(force=True))
            except TypeError:
                # 无 force 参数的测试替身 / 旧实现：退回无参调用
                deleted = bool(check())
        except Exception:  # noqa: BLE001 - 状态不明按未删除处理
            return
        if not deleted:
            return
        long_term = getattr(memory, "long_term", None)
        clear_links = getattr(long_term, "clear_session_trip_links", None)
        session_id = str(getattr(memory, "session_id", "") or "")
        if not callable(clear_links) or not session_id:
            return
        try:
            cleared = int(clear_links(session_id) or 0)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响已落库记忆
            logger.warning(
                "清空已删除会话的行程链接失败（会话 %s）：%s",
                self._session_scope_text(),
                redact_paths(exc),
            )
            return
        if cleared:
            logger.info(
                "会话已删除：清空 %d 条行程的会话链接（会话 %s）",
                cleared,
                self._session_scope_text(),
            )

    @staticmethod
    def _agent_dialogue_item(item: Any) -> Any:
        """给子智能体的对话副本：剥掉内部 metadata 与助手 `_meta`。

        短期记忆原样保存 ``metadata.client_turn_id``（回合 id 回填 / 删除
        要读），助手 content 里也带 `_meta` 账目；这些内部字段不能进入
        子智能体 prompt。返回浅拷贝，不原地修改共享 dict。
        """
        if not isinstance(item, dict):
            return item
        clean = {
            key: value for key, value in item.items() if key != "metadata"
        }
        if item.get("role") == "assistant" and isinstance(
            item.get("content"), str
        ):
            clean["content"] = strip_turn_meta(item["content"])
        return clean

    def _prepare_context(
        self, intention_data: dict[str, Any], user_query: str | None = None
    ) -> dict[str, Any]:
        """
        准备上下文信息，供子智能体使用

        Args:
            intention_data: 意图识别结果
            user_query: 本轮用户原话（可选）。调用方没有短期记忆
                （plan_trip_execution 直跑 / 技能示例）时显式传入：
                改写后的 query 常丢「必去 / 预算」等口语标记，
                extract_requirements 只能从原话里取这些约束。

        Returns:
            上下文字典
        """
        context = {
            "reasoning": intention_data.get("reasoning", ""),
            "intents": intention_data.get("intents", []),
            "key_entities": intention_data.get("key_entities", {}),
            "rewritten_query": intention_data.get("rewritten_query", "")
        }

        # 从记忆系统获取上下文
        if self.memory_manager:
            short_term = getattr(self.memory_manager, "short_term", None)
            recent_context = (
                short_term.get_recent_context(3) if short_term is not None else []
            )
            # 助手消息在短期记忆里原样带 _meta（回合 id 回填 / 删除要读），
            # 用户消息带 metadata.client_turn_id：传给子智能体的副本统一
            # 剥掉内部字段（与意图上下文 strip_turn_meta 同口径），不能
            # 原地修改共享 dict，否则删除最后一轮找不到 turn_id
            context["recent_dialogue"] = [
                self._agent_dialogue_item(item) for item in recent_context
            ]
            # 用户本轮原话：偏好等抽取只依据该文本，避免把上下文 / 助手建议
            # 里的内容误当成用户偏好
            context["user_query"] = next(
                (
                    str(item.get("content") or "")
                    for item in reversed(recent_context)
                    if item.get("role") == "user"
                ),
                "",
            )

            # 长期记忆：用户偏好（PG 后端走 5 秒快照缓存，写入时失效）
            get_preferences = getattr(
                self.memory_manager, "get_preferences", None
            )
            preferences = (
                get_preferences()
                if callable(get_preferences)
                else self.memory_manager.long_term.get_preference()
            )
            # PG 读取期不清洗不可寻址键 / 空值脏行：面板与导出口径都会
            # 隐藏它们，下发子智能体前统一切到同一可见口径，避免脏键进入
            # plan-trip / memory-query 的模型提示词（JSON 后端加载即过滤）
            context["user_preferences"] = (
                visible_preferences(preferences)
                if isinstance(preferences, dict)
                else preferences
            )

        # 调用方显式提供的本轮原话优先于短期记忆回填（无记忆管理器的直跑
        # 入口靠它把「必去 / 预算」等口语约束带给校验层）
        if user_query is not None:
            context["user_query"] = str(user_query)

        return context

    def _extract_preferences_payload(self, data: Any) -> Any:
        """取出技能结果里的 preferences 段。

        兼容三种历史形状：``data["preferences"]`` 直接是列表 / 字典、
        结果整体是 ``{"has_preferences": ..., "preferences": ...}`` 被再包
        一层（``data["preferences"]["preferences"]``）、以及 ``data.data``
        嵌套。包一层时不能把外层字典当成 ``{type: value}`` 偏好表——会写入
        一个垃圾键 "preferences" 并丢弃真实偏好。
        """
        if not isinstance(data, dict):
            return None
        raw = data.get("preferences")
        if raw is None and isinstance(data.get("data"), dict):
            raw = data["data"].get("preferences")
        if isinstance(raw, dict) and isinstance(
            raw.get("preferences"), (list, dict)
        ):
            # 包裹层：正式偏好在内层。外层其余键（note 等说明元数据）不能
            # 当偏好类型落库——此前只有在没有其它键时才解包，带 note 的
            # 结果会把 "preferences" / "note" 写成垃圾偏好
            return raw.get("preferences")
        if isinstance(raw, dict) and "type" in raw and "value" in raw:
            # 模型常见的单对象偏差：{"preferences": {type, value, action}}。
            # 按旧格式 {类型: 值} 表落库会写入 type / value / action 三条
            # 垃圾偏好并把真实偏好（hotel_brands 等）丢掉
            return [raw]
        return raw

    def _context_with_previous_preferences(
        self, context: dict[str, Any], previous_results: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """把前序批次里偏好智能体抽到的新偏好合并进上下文。

        偏好在全部智能体执行完才落库，后续批次的行程规划需要先看到本轮
        新偏好（例如用户刚说「我搬到上海了」就开始规划行程）。
        """
        merged = dict(context)
        preferences = dict(context.get("user_preferences") or {})
        for result in previous_results:
            if result.get("agent_name") != "preference":
                continue
            # 抽取失败（status=error）的偏好不能进入后续批次上下文：界面与
            # 聚合结果已把它标为失败，携带的 preferences 可能是残缺 / 错误的
            # （与 _update_memory 的落库守卫一致），会误导行程规划
            if (result.get("result") or {}).get("status") != "success":
                continue
            data = (result.get("result") or {}).get("data") or {}
            if not isinstance(data, dict):
                continue
            raw = self._extract_preferences_payload(data)
            if isinstance(raw, list):
                for item in raw:
                    if not isinstance(item, dict):
                        continue
                    pref_type = item.get("type")
                    value = item.get("value")
                    if not is_manageable_pref_type(pref_type):
                        # 不可哈希 / 含 "/" / 超长的 type 落库会被拒绝：
                        # 上下文同样不能携带（与落库同一口径）
                        continue
                    pref_type = str(pref_type).strip()
                    if pref_type in _PREF_EXPLANATORY_KEYS:
                        # status / note / message 等说明性条目不是偏好：
                        # 与旧字典分支同一口径，不进入后续批次上下文
                        continue
                    if not has_preference_value(value):
                        continue
                    action = str(item.get("action") or "replace").strip().lower()
                    if action in {"append", "add", "追加"}:
                        # 与持久化路径一致：列表值逐项合并，不能把整个列表
                        # 塞进列表（嵌套列表会让后续 ", ".join 报错）
                        preferences[pref_type] = merge_preference_value(
                            preferences.get(pref_type), value
                        )
                    else:
                        preferences[pref_type] = value
            elif isinstance(raw, dict):
                for raw_pref_type, value in raw.items():
                    # 与列表分支 / _update_memory 落库分支同一口径：先 strip
                    # 再判说明性键与可管理性，否则「 note 」这类带空白的键
                    # 会绕过过滤进入后续批次的偏好上下文
                    pref_type = str(raw_pref_type).strip()
                    if pref_type in _PREF_EXPLANATORY_KEYS:
                        continue
                    if not is_manageable_pref_type(pref_type):
                        continue
                    if has_preference_value(value):
                        preferences[pref_type] = value
        merged["user_preferences"] = preferences
        return merged

    def _session_deleted_now(self, force: bool = True) -> bool:
        """提交检查点前复查共享墓碑（读取失败按未删除处理，保真优先）。

        ``force=True`` 跳过墓碑读取的故障冷却：冷却窗口内的删除方清理
        可能已错过本次落盘，写后复查若同样被冷却按「未删除」返回，含
        用户数据的检查点会残留到 TTL。低频写路径应真实读取一次。
        """
        check = getattr(self.memory_manager, "session_deleted", None)
        if not callable(check):
            return False
        try:
            return bool(check(force=force))
        except TypeError:
            # 无 force 参数的测试替身 / 旧实现：退回无参调用
            try:
                return bool(check())
            except Exception:  # noqa: BLE001 - 状态不明按未删除处理
                return False
        except Exception:  # noqa: BLE001 - 状态不明按未删除处理
            return False

    @staticmethod
    def _retry_cache_key(task: dict) -> str:
        """外层整轮回退重试时的智能体结果缓存键（同一计划内稳定）。"""
        return "|".join(
            (
                str(task.get("agent_name") or ""),
                str(task.get("priority", 0)),
                str(task.get("reason", "")),
                str(task.get("expected_output", "")),
            )
        )

    def _check_turn_budget(self) -> None:
        """整轮重试预算耗尽后不再发起新的批次。

        外层整轮重试只限制「再发起新的尝试」，单次在途尝试此前可把串行
        多批全部跑完（每批每智能体 300 秒上限，最坏十几分钟），用户会话
        锁与半开试探名额被长时间占住。批次边界是最安全的截断点：已成功
        的步骤已由执行检查点 / 重试缓存保留，重试可从断点继续。
        """
        deadline = getattr(self, "_retry_deadline", None)
        if deadline is not None and time.monotonic() >= deadline:
            logger.warning("整轮重试预算已耗尽，停止发起新的编排批次")
            raise RetryBudgetExhausted("本轮处理时间超出预算，请重试")

    async def _await_checkpoint_io(self, fn, *args):
        """在线程池执行检查点 I/O，并受逐智能体上限 / 整轮预算约束。

        检查点构造、load、update_step 都是阻塞 I/O（fsync / prune），
        此前只交给线程池、没有截止时刻：慢盘或取消回合遗留写线程持锁时，
        编排会在逐智能体 300 秒上限之外被无界拖住，长期占住用户会话锁与
        半开试探名额。超时只结束等待（线程无法中断），按「检查点不可用」
        返回哨兵，调用方降级继续。
        """
        timeout = (
            _AGENT_TIMEOUT_SEC
            if _AGENT_TIMEOUT_SEC and _AGENT_TIMEOUT_SEC > 0
            else None
        )
        deadline = getattr(self, "_retry_deadline", None)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            timeout = remaining if timeout is None else min(timeout, remaining)
        if timeout is not None and timeout <= 0:
            # 整轮预算已耗尽：不再发起新的检查点 I/O
            return _CHECKPOINT_IO_SKIPPED
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(fn, *args), timeout=timeout
            )
        except asyncio.TimeoutError:
            logger.warning(
                "检查点 I/O 超时（>%s 秒），本轮按无检查点继续（会话 %s）",
                timeout,
                self._session_scope_text(),
            )
            return _CHECKPOINT_IO_SKIPPED

    def _resolved_label(self, requested: str) -> str:
        """结果 / 事件 / 计划的统一名称：先按注册器解析别名，再 canonical。

        与 ConversationRuntime._normalized_schedule / turn_meta 同序：请求
        名被注册器解析到其它目录时以解析结果为准。此前对「已能 canonical
        到已知名」的请求跳过解析：自定义技能的 frontmatter name 恰是标准
        名（且对应内置目录不在包里）时，计划步骤按目录名标注、结果 /
        agent_start / agent_done 却按标准名标注，同一技能在 Web 执行路线
        里显示成两个步骤（其一永远 pending）。
        """
        requested = str(requested or "").strip()
        resolver = getattr(self.agent_registry, "resolve_agent_name", None)
        if callable(resolver):
            try:
                resolved = resolver(requested)
            except Exception:  # noqa: BLE001 - 解析失败按请求名处理
                resolved = None
            if resolved:
                resolved_canonical = canonical_agent_name(resolved)
                if resolved_canonical:
                    return resolved_canonical
        return canonical_agent_name(requested)

    async def _execute_parallel_agents(
        self,
        tasks: list[dict],
        context: dict[str, Any],
        previous_results: list[dict],
        on_event: ProgressCallback | None = None,
        retry_cache: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict]:
        """
        并行执行多个智能体

        Args:
            tasks: 任务列表，每个任务包含 agent_name, priority, reason, expected_output
            context: 上下文信息
            previous_results: 前序智能体的结果
            on_event: 进度回调

        Returns:
            执行结果列表
        """
        if not tasks:
            return []

        # 如果只有一个任务，直接执行
        if len(tasks) == 1:
            task = tasks[0]
            result: dict[str, Any] = await self._execute_agent(
                agent_name=str(task.get("agent_name") or ""),
                context=context,
                reason=task.get("reason", ""),
                expected_output=task.get("expected_output", ""),
                previous_results=previous_results,
                on_event=on_event,
                retry_cache=retry_cache,
                cache_key=self._retry_cache_key(task),
            )
            requested_name = str(task.get("agent_name") or "")
            return [{
                "agent_name": self._resolved_label(requested_name),
                "priority": task.get("priority", 0),
                "result": result
            }]

        # 多个任务并行执行
        logger.info(f"Executing {len(tasks)} agents in parallel")

        # 批内各智能体可见的输入完全相同：摘要只算一次（含 2MB 级偏好 /
        # 对话上下文时逐智能体重复序列化会同步阻塞事件循环数十毫秒）
        batch_extras_digest = _extras_digest_for(context, previous_results)
        # 创建并行任务
        parallel_coroutines = []
        for task in tasks:
            agent_name = str(task.get("agent_name") or "")
            priority = task.get("priority", 0)
            reason = task.get("reason", "")
            expected_output = task.get("expected_output", "")

            logger.info(f"Parallel executing agent: {agent_name} (priority={priority})")

            # 创建协程
            coroutine = self._execute_agent(
                agent_name=agent_name,
                context=context,
                reason=reason,
                expected_output=expected_output,
                previous_results=previous_results,
                on_event=on_event,
                retry_cache=retry_cache,
                cache_key=self._retry_cache_key(task),
                batch_extras_digest=batch_extras_digest,
            )
            parallel_coroutines.append((agent_name, priority, coroutine))

        # 使用 asyncio.gather 并行执行
        execution_results = await asyncio.gather(
            *[coro for _, _, coro in parallel_coroutines],
            return_exceptions=True
        )

        # LLM 类失败必须整批上抛：return_exceptions 会把 _run_agent 上抛的
        # 可重试 / 永久错误重新收集成普通结果，外层随即把整轮记为成功
        # （熔断器永远打不开、整轮不重试）；单智能体批次直接 await 会正常
        # 上抛，行为不能取决于调度分组
        for exec_result in execution_results:
            if isinstance(exec_result, BaseException) and (
                is_retriable_error(exec_result)
                or is_permanent_llm_error(exec_result)
            ):
                raise exec_result

        # 整理结果
        results: list[dict[str, Any]] = []
        for (agent_name, priority, _), exec_result in zip(parallel_coroutines, execution_results):
            canonical_name = self._resolved_label(agent_name)
            if isinstance(exec_result, BaseException):
                # 异常文本可能含本机路径 / 上游 URL：与 _run_agent 同口径
                # 先脱敏再进回答与日志（text 日志还要压成单行）
                safe_error = redact_paths(exec_result)
                logger.error(
                    "Parallel agent execution failed: %s, error: %s",
                    agent_name,
                    _safe_log_text(
                        safe_error.replace("\n", " ").replace("\r", " ")
                    )[:300],
                )
                result = {
                    "status": "error",
                    "agent_name": canonical_name,
                    "data": {"error": safe_error},
                    "message": f"并行执行失败: {safe_error}"
                }
            else:
                result = exec_result

            results.append({
                "agent_name": canonical_name,
                "priority": priority,
                "result": result
            })

        return results

    @staticmethod
    def _emit(on_event: ProgressCallback | None, event: dict[str, Any]) -> None:
        """安全地发出进度事件（回调异常不影响调度）。"""
        if on_event is None:
            return
        try:
            on_event(event)
        except Exception:  # noqa: BLE001 - 进度展示失败不应中断执行
            logger.debug("Progress callback failed", exc_info=True)

    def _session_scope_text(self) -> str:
        """日志用会话标识：检查点告警可能发生在后台线程，需要能对应到用户。"""
        memory = getattr(self, "memory_manager", None)
        user_id = getattr(memory, "user_id", None) or "-"
        session_id = getattr(memory, "session_id", None) or "-"
        return f"{user_id}/{session_id}"

    async def _checkpoint_store_for_turn(self):
        """本轮检查点存储（懒加载）；未提供键或初始化失败时返回 None。

        构造可能因磁盘 / 权限失败：必须按「检查点失败只记日志、不阻断
        对话」的承诺吞掉，否则持久化执行反而让每一轮都 500。构造会做
        目录创建 / 过期清理 / 旧根扫描——放到线程池，避免每个新会话
        首回合在事件循环上阻塞其它用户请求。
        """
        if not getattr(self, "_checkpoint_key", None):
            return None
        store = getattr(self, "_checkpoint_store", None)
        if store is not None:
            return store
        # object.__new__ 构造的测试替身 / 旧版序列化实例可能没有该锁：补建。
        # 赋值发生在任何 await 之前，同一事件循环上的并发调用都能看到它
        if getattr(self, "_checkpoint_store_init_lock", None) is None:
            self._checkpoint_store_init_lock = threading.Lock()

        def _init_store():
            # 构造包含目录创建 / 过期清理 / 旧根扫描，且必须单飞：并发的
            # check-and-construct 会各自 new 一个 CheckpointStore，实例级
            # threading.Lock 不互斥，同键 update_step 的后写者会用旧快照
            # 覆盖先写者的已成功步骤（重试 / 重启续跑静默失效）
            with self._checkpoint_store_init_lock:
                existing = getattr(self, "_checkpoint_store", None)
                if existing is not None:
                    return existing
                from utils.execution_checkpoint import CheckpointStore

                # 不传显式 root：默认存储初始化时会清理旧 CWD / 包根目录
                # 里已过 TTL 的检查点（显式 root 按测试 / 自定义部署语义
                # 跳过清理，此前传默认路径让旧文件永远清不掉）
                fresh = CheckpointStore()
                self._checkpoint_store = fresh
                return fresh

        try:
            # 目录创建 / 过期清理放到线程池，避免每个新会话首回合在事件
            # 循环上阻塞其它用户请求；同样受逐智能体上限 / 整轮预算约束，
            # 慢盘时按「检查点不可用」降级而不是无界等待
            store = await self._await_checkpoint_io(_init_store)
        except Exception as exc:  # noqa: BLE001 - 检查点不可用不影响对话
            logger.warning(
                "初始化执行检查点失败（会话 %s），跳过持久化: %s",
                self._session_scope_text(),
                redacted_exc_text(exc),
            )
            return None
        if store is _CHECKPOINT_IO_SKIPPED:
            return None
        return store

    def clear_checkpoint(self) -> None:
        """整轮成功落库后丢弃本轮检查点。

        检查点只服务于同一轮的重试 / 重启；回合已完整落库后再用同一键
        请求（前端复用 client_turn_id 或客户端 bug）必须重新执行，不能
        静默返回上一问缓存的子智能体结果。
        """
        key = getattr(self, "_checkpoint_key", None)
        store = getattr(self, "_checkpoint_store", None)
        self._checkpoint_key = None
        self._checkpoint_scope = None
        if not key or store is None:
            return
        try:
            store.clear(key)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响对话
            logger.warning(
                "清理执行检查点失败（会话 %s）: %s",
                self._session_scope_text(),
                redact_paths(exc),
            )

    def clear_checkpoint_key(self, key: str) -> None:
        """清理指定键的检查点（取消回合的迟到落库回调使用）。

        不能只清「当前键」：上一轮取消后落库线程完成时，下一轮可能已经开始，
        按当前键清会误删新一轮的检查点。
        """
        target = str(key or "").strip()
        store = getattr(self, "_checkpoint_store", None)
        if not target or store is None:
            return
        try:
            store.clear(target)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响对话
            logger.warning(
                "清理执行检查点失败（会话 %s）: %s",
                self._session_scope_text(),
                redact_paths(exc),
            )
        if getattr(self, "_checkpoint_key", None) == target:
            self._checkpoint_key = None
            self._checkpoint_scope = None

    async def _execute_agent(
        self,
        agent_name: str,
        context: dict[str, Any],
        reason: str,
        expected_output: str,
        previous_results: list[dict],
        on_event: ProgressCallback | None = None,
        retry_cache: dict[str, dict[str, Any]] | None = None,
        cache_key: str = "",
        batch_extras_digest: str | None = None,
    ) -> dict[str, Any]:
        """执行单个智能体，并在开始 / 结束时发出进度事件。"""
        # 注册器两种名称都接受，但事件与结果统一用标准名（frontmatter
        # 别名先经注册器解析，避免结果落到别名上）
        canonical_name = self._resolved_label(agent_name)
        # 整轮重试缓存的键必须绑定本步骤实际可见的输入（上游批次结果 /
        # 记忆偏好 / 抽取实体 / 重写后的查询 / 最近对话 / 本轮用户原话）：
        # 同轮回退时上游已由失败重跑为成功，下游若只按计划文本命中缓存会
        # 复用「基于失败上游」的结果；query-info / memory-query / plan-trip
        # 把 rewritten_query 当作实际查询输入，计划措辞恰好一致时不能沿用
        # 旧查询的结果。仅绑定计划而不绑定对话上下文时，客户端用同一
        # client_turn_id 断线重发、而该会话期间又落了新轮次（另一标签页 /
        # 设备继续聊），子智能体会拿到「旧对话下产出」的缓存结果。
        # recent_dialogue 由 _prepare_context 剥离了回合元数据（时间戳 /
        # client_turn_id 不入摘要），同轮正常重试摘要稳定、仍可复用。
        extras_digest = ""
        effective_key = cache_key
        if cache_key:
            # 并行批内由调用方一次算好同一份摘要（见 _extras_digest_for）；
            # 单任务 / 外部直调路径（未传）保持逐智能体计算，字节一致
            extras_digest = (
                batch_extras_digest
                if batch_extras_digest is not None
                else _extras_digest_for(context, previous_results)
            )
            if extras_digest:
                effective_key = f"{cache_key}|{extras_digest}"
        if (
            retry_cache is not None
            and effective_key
            and effective_key in retry_cache
        ):
            # 外层整轮回退重试：复用首轮已完成的智能体结果，不重复调用
            # 模型（一次 429/5xx 曾让同批已成功的智能体整体重发），也不再
            # 重发进度事件（首轮已经展示过）
            return retry_cache[effective_key]
        checkpoint_store = await self._checkpoint_store_for_turn()
        checkpoint_key = getattr(self, "_checkpoint_key", None)
        # 检查点复用必须绑定「本轮计划里的这份任务」：只按智能体名取回
        # 成功步骤时，同 client_turn_id 的重试若意图计划已变（reason /
        # expected_output / priority 不同），会把旧计划下的子结果拼进新
        # 回复。摘要沿用 retry 缓存的同源键，计划措辞变化即不复用。
        plan_digest = (
            hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
            if cache_key
            else ""
        )
        # 判定还必须绑定该步骤实际可见的输入（见上方 input_extras）：
        # 结构化输入全为空时回退纯计划摘要，兼容旧格式检查点与既有
        # 单步骤用例（安全方向：不命中就重跑）。
        if plan_digest and extras_digest:
            task_digest = hashlib.sha256(
                f"{plan_digest}|{extras_digest}".encode("utf-8")
            ).hexdigest()
        else:
            task_digest = plan_digest
        if checkpoint_store is not None and checkpoint_key:
            try:
                state = await self._await_checkpoint_io(
                    checkpoint_store.load, checkpoint_key
                )
            except Exception as exc:  # noqa: BLE001 - 检查点读取失败按无缓存
                logger.warning(
                    "读取执行检查点失败（会话 %s）: %s",
                    self._session_scope_text(),
                    redact_paths(exc),
                )
                state = None
            if state is _CHECKPOINT_IO_SKIPPED:
                # 读超时按「无检查点」处理：安全方向是重跑，不阻断对话
                state = None
            steps = state.get("steps") if isinstance(state, dict) else None
            step_keys = (
                state.get("step_keys") if isinstance(state, dict) else None
            )
            cached = steps.get(canonical_name) if isinstance(steps, dict) else None
            if (
                isinstance(cached, dict)
                and cached.get("status") == "success"
                and task_digest
                and isinstance(step_keys, dict)
                and step_keys.get(canonical_name) == task_digest
            ):
                # 持久化检查点里同一任务的已成功结果：直接复用
                # （重启 / 失败重试场景）；旧格式状态缺 step_keys 视为
                # 未命中重跑（安全方向）
                logger.info("复用检查点中的已成功步骤：%s", canonical_name)
                # 复用的智能体不会真正执行：新流（重试 / 重启）里必须补发
                # 开始 / 完成事件，否则前端执行路线上它们一直停在 pending
                self._emit(
                    on_event, {"type": "agent_start", "agent_name": canonical_name}
                )
                self._emit(
                    on_event,
                    {
                        "type": "agent_done",
                        "agent_name": canonical_name,
                        "status": cached.get("status", "success"),
                        "message": cached.get("message", ""),
                        "duration": cached.get("duration"),
                    },
                )
                if retry_cache is not None and effective_key:
                    # 与真正执行成功的路径同口径登记：同一轮的外层整轮回退
                    # 重试走 retry_cache 快路径，不再重复补发进度事件
                    retry_cache[effective_key] = cached
                return cached
            if (
                isinstance(cached, dict)
                and cached.get("status") == "success"
                and task_digest
                and isinstance(step_keys, dict)
            ):
                # 计划文本（reason / expected_output / priority）与检查点里
                # 保存的摘要不一致：按未命中重跑是安全方向，但必须留痕——
                # 跨请求重试时意图 LLM 重新生成的计划措辞常会漂移，用户为
                # 已完成的子智能体再次付费不能完全静默（只记名称，不含原文）
                logger.info("检查点步骤摘要不匹配，重新执行：%s", canonical_name)
        self._emit(on_event, {"type": "agent_start", "agent_name": canonical_name})
        started = time.perf_counter()
        result = await self._run_agent(
            agent_name=agent_name,
            context=context,
            reason=reason,
            expected_output=expected_output,
            previous_results=previous_results,
        )
        duration = round(time.perf_counter() - started, 2)
        result["duration"] = duration
        if result.pop("_timed_out", False) and effective_key:
            if retry_cache is not None:
                # 超时结果按整轮缓存键记录：同一轮的回退重试（同一个
                # retry_cache 对象）直接复用、不再跑满 300 秒；下一轮由
                # 调用方新建的空 dict 自然失效。不能挂在编排器实例上——
                # 那会把一次瞬时超时永久毒化同键任务（跨轮跳过执行）
                retry_cache[effective_key] = dict(result)
        self._emit(
            on_event,
            {
                "type": "agent_done",
                "agent_name": canonical_name,
                "status": result.get("status", "unknown"),
                "message": result.get("message", ""),
                "duration": duration,
            },
        )
        if (
            retry_cache is not None
            and effective_key
            and result.get("status") == "success"
        ):
            # 只复用首轮已成功的结果：status=error（模型格式错误 / 超时）
            # 在整轮回退重试时应当重新执行，否则瞬时失败被缓存成永久失败
            retry_cache[effective_key] = result
        if (
            checkpoint_store is not None
            and checkpoint_key
            and result.get("status") == "success"
        ):
            # 会话删除（CLI / 另一实例）已清理该作用域的检查点：在途回合
            # 不能再写出新的检查点文件（会残留到 TTL 且含用户数据）。
            # 墓碑复查只在确实要写检查点时执行：失败 / 超时结果不写检查点，
            # 无需为此多付一次 Redis 查询（Redis 变慢时延迟用户可见错误）
            scope = getattr(self, "_checkpoint_scope", None)

            def _persist_step_and_recheck() -> None:
                """写前复查 + 落盘 + 写后复查补删，全部在同一个线程里完成。

                写后复查若留在协程里，断连取消会整段跳过补删（与
                「两种时序都不会留到 TTL」的承诺不符）；放进同一同步函数
                后，取消只可能发生在写之前（不落盘）或线程整体完成之后
                （补删已执行）。
                """
                if self._session_deleted_now():
                    return
                try:
                    checkpoint_store.update_step(
                        checkpoint_key,
                        canonical_name,
                        result,
                        scope=scope,
                        task_digest=task_digest or None,
                    )
                except Exception as exc:  # noqa: BLE001 - 检查点失败不阻断对话
                    logger.warning(
                        "保存执行检查点失败（会话 %s）: %s",
                        self._session_scope_text(),
                        redact_paths(exc),
                    )
                    return
                # 落盘期间可能刚被跨实例删除：删除方的按作用域清理扫描
                # 早于本次落盘时不会包含该文件。落盘后再复查一次——
                # 墓碑已写 ⇒ 这里补删刚写出的键；墓碑在本复查之后才写
                # ⇒ 删除方的扫描必能看到已存在的文件并清掉。
                if self._session_deleted_now():
                    self.clear_checkpoint_key(checkpoint_key)

            skipped = await self._await_checkpoint_io(_persist_step_and_recheck)
            if skipped is _CHECKPOINT_IO_SKIPPED:
                # 落盘超时只跳过本次写入（线程可能稍后完成并由成功路径的
                # clear_checkpoint 清理），不能因此让已完成的智能体失败
                logger.warning(
                    "检查点落盘超时，跳过本次写入（会话 %s）",
                    self._session_scope_text(),
                )
        return result

    async def _run_agent(
        self,
        agent_name: str,
        context: dict[str, Any],
        reason: str,
        expected_output: str,
        previous_results: list[dict]
    ) -> dict[str, Any]:
        """
        执行单个智能体

        Args:
            agent_name: 智能体名称
            context: 上下文信息
            reason: 调用原因
            expected_output: 期望输出
            previous_results: 前序智能体的结果

        Returns:
            执行结果
        """
        # 检查智能体是否注册。纯 dict 注册表（如 plan_trip_execution）只注册
        # 标准名：模型输出的 Itinerary_Planning / plan-trip 等变体此前被误判
        # 「未注册」，与同轮去重 / 依赖排序已按 canonical 名处理的口径不一致
        #
        # 标准名被自定义目录占用时（技能根里存在 itinerary_planning 目录），
        # 按宣传名 plan-trip 调度不能先 canonical 成 itinerary_planning——
        # 那会落到自定义技能而不是内置 plan-trip。请求名本身与注册器解析
        # 结果同形（即请求的就是该目录名）时以解析结果为准。
        canonical_name = canonical_agent_name(agent_name)
        resolver = getattr(self.agent_registry, "resolve_agent_name", None)
        resolved = None
        if callable(resolver):
            try:
                resolved = resolver(agent_name)
            except Exception:  # noqa: BLE001 - 解析失败按请求名处理
                resolved = None
        requested_forms = skill_name_forms(agent_name)
        if (
            resolved
            and requested_forms
            and skill_name_forms(resolved) & requested_forms
        ):
            lookup_name = resolved
        else:
            lookup_name = (
                canonical_name
                if canonical_name in self.agent_registry
                else agent_name
            )
        if lookup_name not in self.agent_registry:
            logger.warning(f"Agent not registered: {agent_name}")
            error_message = f"智能体未注册: {agent_name}"
            return {
                "status": "error",
                # data.error 供结果聚合与 CLI 展示使用（此前只放在 message 字段，
                # 聚合后错误原因会丢失，界面显示为"未知错误"）
                "data": {"error": error_message},
                "message": error_message,
            }

        # 懒加载执行器按技能目录名选择：RAG 技能的冷加载（导入 torch /
        # 加载嵌入模型）必须走隔离的 1-worker 池，否则会占住共享池、让
        # 其它技能排队到超时。frontmatter 别名调度时 lookup_name 是别名，
        # 不解析回目录名会被误判成普通技能
        executor_name = lookup_name
        resolver = getattr(self.agent_registry, "resolve_agent_name", None)
        if callable(resolver):
            try:
                resolved = resolver(lookup_name)
            except Exception:  # noqa: BLE001 - 解析失败按请求名选池
                resolved = None
            if resolved:
                executor_name = resolved

        # 构建输入消息
        input_msg = Msg(
            name="Orchestrator",
            content=json.dumps({
                "context": context,
                "reason": reason,
                "expected_output": expected_output,
                "previous_results": previous_results
            }, ensure_ascii=False),
            role="user"
        )

        # 懒加载失败（缺依赖 / 模型文件损坏 / 嵌入模型离线下载失败）属于
        # 单个技能不可用，不是 LLM 服务故障：下面的可重试上抛分支只对
        # 「技能已加载、调用阶段失败」生效，避免把注册器错误计入全局熔断
        agent_loaded = False

        try:
            # 懒加载失败（缺依赖 / 模型文件损坏）也必须落在下面的 except 里，
            # 否则错误会绕过 per-agent 处理让整轮对话 500、进度停在执行中。
            # 首次加载 RAG 会导入 torch / 加载嵌入模型（约 10s），放到线程池
            # 避免卡住事件循环（SSE 心跳与其它会话）；加载与调用一起受超时
            # 约束，卡在导入 / 模型加载上也不会无限占用整轮与该用户的会话锁
            async def _load_and_reply() -> Any:
                nonlocal agent_loaded
                agent = await asyncio.get_running_loop().run_in_executor(
                    _load_executor_for(executor_name),
                    self.agent_registry.__getitem__,
                    lookup_name,
                )
                agent_loaded = True

                async def _reply_once() -> Any:
                    # 调用智能体：瞬时 LLM / 网络错误重试一次。技能智能体
                    # 会把异常吞成 error JSON 返回，这里识别瞬时标记后重新
                    # 抛出（ConnectionError 属可重试类型），让退避重试生效；
                    # 用 _TransientAgentError 标记「技能上报的上游故障」，
                    # 外层不把它计入全局 LLM 熔断
                    response = await agent.reply(input_msg)
                    error_text = _transient_agent_error(response)
                    if error_text is not None:
                        raise _TransientAgentError(f"瞬时错误：{error_text}")
                    return response

                return await retry_with_backoff(
                    _reply_once,
                    max_retries=_AGENT_RETRY_MAX,
                    base_delay_sec=_AGENT_RETRY_BASE_DELAY,
                    max_delay_sec=_AGENT_RETRY_MAX_DELAY,
                    # 逐智能体重试同样受整轮预算约束：批内失败退避后预算
                    # 已过就不再发起新的模型调用（不打断在途调用）
                    deadline_monotonic=getattr(
                        self, "_retry_deadline", None
                    ),
                )

            # 用 shield + 完成状态区分两种超时：wait_for 上限触发（技能仍
            # 在跑）与技能自身抛出的 TimeoutError（应走可重试分类，不能
            # 误报「执行超时（>300 秒）」并吞掉重试与熔断记账）
            attempt = asyncio.ensure_future(_load_and_reply())
            try:
                response = await asyncio.wait_for(
                    asyncio.shield(attempt), timeout=_AGENT_TIMEOUT_SEC
                )
            except asyncio.CancelledError:
                # 外层取消（用户停止 / 客户端断连）：shield 不传播取消，必须
                # 显式取消并收尾技能任务——否则断连后技能继续跑满自身时长
                # （消耗模型额度，还会与下一轮并发共用注册表缓存的同一实例）
                attempt.cancel()
                with contextlib.suppress(BaseException):
                    await attempt
                raise
            except asyncio.TimeoutError:
                if attempt.done() and not attempt.cancelled():
                    skill_exc = attempt.exception()
                    if skill_exc is None:
                        # 结果与上限触发落在同一事件循环批次：shield 已屏蔽
                        # 外层取消，attempt 里是完整成功结果，必须照常解析——
                        # 否则成功结果被当作技能超时丢弃，还会走可重试上抛
                        # 触发整轮重试、重复调用模型（计费放大）
                        response = attempt.result()
                    else:
                        # 上限未触发：是技能自己的 TimeoutError
                        raise skill_exc
                else:
                    attempt.cancel()
                    # asyncio.wait 不会把 attempt 自身被取消的 CancelledError
                    # 抛给调用方，但外层（用户停止 / 断连）在收尾期间取消
                    # 当前任务时 CancelledError 会照常传播——Python 3.10
                    # 同样成立，不依赖 3.11+ 的 Task.cancelling() 判定
                    await asyncio.wait({attempt})
                    if not attempt.cancelled():
                        # 技能在取消收尾中抛出的异常：取回消费，避免
                        # "Task exception was never retrieved"
                        attempt.exception()
                    raise _AgentTimeoutInternal(agent_name) from None

            # 解析响应
            if isinstance(response.content, str):
                try:
                    result = json.loads(response.content)
                except json.JSONDecodeError:
                    result = {"output": response.content}
            else:
                result = response.content

            # 技能结果会直接进入 _update_memory 落库（偏好 / 行程）与聚合
            # 回复：孤立代理项必须在写库前转义，否则 UTF-8 写入抛
            # MemoryPersistenceError，整轮在技能 LLM 调用完成后作废；
            # NUL 在 PostgreSQL（JSONB / TEXT）确定性写入失败而 JSON 后端
            # 能保存——与 Web / 备份恢复同口径，入库前剔除
            result = strip_nul(sanitize_json(result))

            # 智能体可能用顶层 error / status=error 表示失败，也可能把失败
            # 嵌套在 results 里并标记 query_success=false（query-info 等技能）；
            # error 为 null / 空串时是正常输出，不能当作失败
            if isinstance(result, dict):
                error_msg = _agent_error_text(result)
                if error_msg:
                    # 与下方 except 分支同口径：回答渲染 / 落库 / 导出前
                    # 必须脱敏（瞬时分类已在 _transient_agent_error 用原文完成）
                    return {
                        "status": "error",
                        "agent_name": agent_name,
                        "data": _redacted_agent_error_payload(result),
                        "message": redact_paths(error_msg),
                    }

            return {
                "status": "success",
                "agent_name": agent_name,
                "data": result
            }

        except RetryBudgetExhausted:
            # 整轮预算耗尽不是单个技能失败：继续把剩余批次跑完只会放大
            # 耗时与计费，直接上抛由外层映射 503 / 退出码
            raise
        except _AgentTimeoutInternal:
            logger.error("Agent execution timed out: %s", agent_name)
            # 标记为超时结果：整轮回退重试时不再重新跑满上限（见 _execute_task）
            return {
                "status": "error",
                "agent_name": agent_name,
                "data": {"error": f"执行超时（>{_AGENT_TIMEOUT_SEC:g} 秒）"},
                "message": f"执行超时（>{_AGENT_TIMEOUT_SEC:g} 秒）",
                "_timed_out": True,
            }

        except Exception as e:
            # 返回友好的错误信息，但不中断流程。原始异常文本会渲染进回答并
            # 随助手消息落库 / 导出：本机缓存路径与上游 URL 必须遮蔽；
            # 日志同样只记脱敏文本并压成单行（text 模式下可伪造日志行）
            safe_error = redact_paths(e)
            if (
                agent_loaded
                and not isinstance(e, _TransientAgentError)
                and (is_retriable_error(e) or is_permanent_llm_error(e))
            ):
                # 子智能体的 LLM 调用失败（重试耗尽后的 429/5xx、401/402 等）
                # 不能吞成 status=error：外层会把整轮记为成功，熔断器只看
                # 意图调用时永远打不开。上抛交由 conversation / CLI 的
                # retry_with_backoff 与熔断器记账
                logger.error(
                    "Agent execution failed (llm): %s, error: %s",
                    agent_name,
                    _safe_log_text(
                        safe_error.replace("\n", " ").replace("\r", " ")
                    )[:300],
                )
                raise
            logger.error(
                "Agent execution failed: %s, error: %s",
                agent_name,
                _safe_log_text(
                    safe_error.replace("\n", " ").replace("\r", " ")
                )[:300],
            )
            return {
                "status": "error",
                "agent_name": agent_name,
                "data": {"error": safe_error},
                "message": f"智能体执行失败: {safe_error}"
            }

    def _aggregate_results(
        self,
        results: list[dict],
        intention_data: dict[str, Any]
    ) -> dict[str, Any]:
        """
        聚合多个智能体的结果

        Args:
            results: 所有智能体的执行结果
            intention_data: 原始意图识别结果

        Returns:
            聚合后的最终结果
        """
        aggregated: dict[str, Any] = {
            "status": "completed",
            "intention": {
                "intents": intention_data.get("intents", []),
                "key_entities": intention_data.get("key_entities", {})
            },
            "agents_executed": len(results),
            "results": []
        }

        # 收集每个智能体的结果
        entities = intention_data.get("key_entities")
        entities = entities if isinstance(entities, dict) else {}
        entity_aliases = (
            ("origin", ("origin",)),
            ("destination", ("destination",)),
            ("start_date", ("start_date", "date")),
            ("end_date", ("end_date",)),
            ("trip_purpose", ("trip_purpose",)),
            ("duration_days", ("duration_days", "duration")),
        )
        reconciled_event_data: dict[int, dict] = {}
        for result in results:
            entry = {
                "agent_name": result["agent_name"],
                "priority": result["priority"],
                "status": result["result"].get("status", "unknown"),
                "data": result["result"].get("data", {}),
                "duration": result["result"].get("duration"),
            }
            # 失败原因（_run_agent 已从嵌套 results / query_success 提取）：
            # 不带上会在回复 / 历史重渲染里退化成「未知错误」
            message = result["result"].get("message")
            if message:
                entry["message"] = message
            if (
                canonical_agent_name(str(entry["agent_name"] or ""))
                == "event_collection"
                and entry["status"] == "success"
                and entities
            ):
                # 跨轮追问时事项抽取只读本轮原话：意图层已合并进 key_entities
                # 的上一轮目的地 / 日期在此回填（已有非空值不覆盖，本轮更正
                # 优先），展示与实际落库口径一致，不再重复追问
                merged = self._merged_skill_payload(entry["data"])
                backfilled = False
                for target, sources in entity_aliases:
                    if merged.get(target) not in (None, ""):
                        continue
                    for source in sources:
                        value = entities.get(source)
                        if value not in (None, ""):
                            merged[target] = value
                            backfilled = True
                            break
                # 回填后的字段不能再出现在 missing_info 里（否则同一条回复
                # 既给出「目的地：上海」又要求补充目的地）：与聚合层同一
                # 口径过滤，Web 实时 / 历史 / CLI 三个出口自动一致
                info = normalize_missing_items(merged.get("missing_info"))
                filtered = [
                    text
                    for text in info
                    if not (
                        _MISSING_FIELD_BY_LABEL.get(text)
                        and merged.get(_MISSING_FIELD_BY_LABEL[text])
                        not in (None, "")
                    )
                ]
                missing_pruned = filtered != info
                if missing_pruned:
                    if filtered:
                        merged["missing_info"] = filtered
                    else:
                        merged.pop("missing_info", None)
                if backfilled or missing_pruned:
                    entry["data"] = merged
                reconciled_event_data[id(result)] = merged
            aggregated["results"].append(entry)

        # 检查是否有错误
        errors = [r for r in results if r["result"].get("status") == "error"]
        if errors:
            aggregated["status"] = "partial_failure"
            aggregated["errors"] = len(errors)

        # v2.0：事项收集 / 行程规划的缺失信息随结果返回（不阻断规划，
        # 前端 / CLI 可提示用户补充；字段归一兼容字符串与
        # {field/name/description} 对象）
        missing_field_by_label = _MISSING_FIELD_BY_LABEL
        missing: list[str] = []
        for result in results:
            if canonical_agent_name(
                str(result.get("agent_name") or "")
            ) not in ("event_collection", "itinerary_planning"):
                continue
            payload = result.get("result") or {}
            # 失败结果里的 missing_info 是兜底占位（如「所有信息」），
            # 不能当成用户真的少给了信息——真实原因是该技能执行失败
            if isinstance(payload, dict) and payload.get("status") == "error":
                continue
            data = reconciled_event_data.get(id(result))
            if data is None:
                data = (payload.get("data") if isinstance(payload, dict) else None) or {}
                if isinstance(data, dict) and isinstance(data.get("data"), dict):
                    data = {
                        **data["data"],
                        **{key: value for key, value in data.items() if key != "data"},
                    }
            raw_missing = (
                data.get("missing_info") if isinstance(data, dict) else None
            )
            # 模型偶发返回 null / 数字 / 包装对象：与展示层同一归一
            # （直接 str() 会把 "None" / "123" 当「还需要补充」）；已被
            # key_entities 回填的字段不再重复追问
            for text in normalize_missing_items(raw_missing):
                field = missing_field_by_label.get(text)
                if field and isinstance(data, dict) and data.get(field) not in (
                    None,
                    "",
                ):
                    continue
                if text not in missing:
                    missing.append(text)
        if missing:
            aggregated["missing_info"] = missing[:8]
            aggregated["clarification"] = (
                "为更准确规划，请补充：" + "、".join(missing[:8])
            )

        return aggregated

    @staticmethod
    def _merged_skill_payload(data: Any) -> dict[str, Any]:
        """技能结果的实际负载：兼容模型把字段再套一层 ``{"data": {...}}``。

        展示层（result_formatter）与 CLI 都显式读取 ``data.data`` 里的
        itinerary / 事项字段；落库路径只看顶层会让「界面显示完整行程、
        trip_history 却没有记录」。
        """
        if not isinstance(data, dict):
            return {}
        nested = data.get("data")
        merged: dict[str, Any] = dict(nested) if isinstance(nested, dict) else {}
        merged.update({key: value for key, value in data.items() if key != "data"})
        return merged

    def _invalidate_preference_cache(self) -> None:
        """偏好写入后失效 MemoryManager 的快照缓存（自定义记忆实现可无此方法）。

        本实例失效之外再按 user_id 做一次类级失效：同一用户的其它会话实例
        各自持有偏好快照（PG 后端 TTL 5 秒），面板 / 导入写入已走类级失效，
        对话侧写入不能只清自己——未配置 Redis 时兄弟实例只能等 TTL 过期，
        紧接着的规划会按旧偏好生成。
        """
        invalidate = getattr(
            self.memory_manager, "invalidate_preference_cache", None
        )
        if callable(invalidate):
            invalidate()
        user_id = getattr(self.memory_manager, "user_id", None)
        invalidate_all = getattr(
            type(self.memory_manager), "invalidate_all_preference_caches", None
        )
        if user_id and callable(invalidate_all):
            try:
                invalidate_all(user_id)
            except Exception:  # noqa: BLE001 - 失效失败不影响本轮写入结果
                logger.warning("偏好缓存全局失效失败（用户 %s）", user_id)

    def _cleanup_shadow_preferences(self, written_types: list[str]) -> None:
        """清理与刚写入类型仅差首尾空白的存量偏好键（best-effort）。

        历史备份导入为防碰撞保留了「 home_location」这类原始键：写入规范
        键后影子行仍回显旧值、继续占类型名额。面板 PUT / CLI pref-set 已
        清理，对话写入在此补齐；异常只记警告，不影响本轮写入结果。
        """
        if not written_types:
            return
        long_term = getattr(self.memory_manager, "long_term", None)
        if long_term is None:
            return
        try:
            existing = long_term.get_preference()
        except Exception:  # noqa: BLE001 - 读不到就不清理
            return
        if not isinstance(existing, dict):
            return
        shadows: list[str] = []
        for pref_type in written_types:
            for shadow in shadow_preference_types(existing, pref_type):
                if shadow not in shadows:
                    shadows.append(shadow)
        if not shadows:
            return
        try:
            delete_many = getattr(long_term, "delete_preferences", None)
            if callable(delete_many):
                removed = delete_many(shadows)
            else:
                removed = {
                    key for key in shadows if long_term.delete_preference(key)
                }
        except Exception:  # noqa: BLE001 - 清理失败不阻断本次写入
            logger.warning("清理影子偏好失败（%d 条）", len(shadows))
            return
        for key in sorted(removed, key=str):
            # %r：影子键可含控制字符（带换行的存量键），转义后进日志
            logger.info("清理影子偏好条目: %r", key)

    def _seed_shadow_preference_base(self, pref_type: str) -> None:
        """append 前把仅存的首尾空白影子值种为规范键基线。

        影子行来自备份导入保留的原始键（如「 hotel_brands」）。存储层的
        原子追加只按精确键取基线：仅存在影子行时旧值不会并入追加结果，
        随后影子清理又删除该行，用户唯一存量值静默丢失。Web 面板 PUT
        已有同一预置逻辑，对话写入补齐。
        """
        long_term = getattr(self.memory_manager, "long_term", None)
        if long_term is None:
            return
        try:
            existing = long_term.get_preference()
        except Exception:  # noqa: BLE001 - 读不到就不预置（按旧行为继续）
            return
        if not isinstance(existing, dict) or pref_type in existing:
            return
        for shadow in shadow_preference_types(existing, pref_type):
            value = existing.get(shadow)
            if not has_preference_value(value):
                continue
            try:
                long_term.save_preference(pref_type, value)
            except Exception as exc:  # noqa: BLE001 - 预置失败按旧行为继续
                logger.warning(
                    "预置影子偏好基线失败（类型 %s）：%s",
                    pref_type,
                    type(exc).__name__,
                )
            return

    def _apply_single_preference(
        self, pref_type: str, pref_value: Any, pref_action: str
    ) -> bool:
        """写入一条偏好：append 优先走存储层原子追加，否则覆盖保存。

        返回是否真正落库：调用方据此维护「本轮成功写入的规范类型」并做
        影子清理——被跳过（超限 / 嵌套过深）的类型此前也会被记为已写入，
        清理随即删掉影子行而规范键并未写入，造成超出本条失败的额外丢失。
        """
        problem = preference_value_problem(pref_value)
        if problem:
            # 超限值落库后该偏好在面板 / CLI 永远无法编辑：按条跳过并
            # 记录类型（值可能是隐私内容，不写日志），其余偏好照常写入
            logger.warning("跳过偏好（类型 %s）：%s", pref_type, problem)
            self._last_memory_write_failures.append(str(pref_type))
            return False
        if pref_action in {"append", "add", "追加"}:
            # 规范键缺失、仅有影子行时先种基线：追加不丢旧值
            self._seed_shadow_preference_base(pref_type)
            append_pref = getattr(
                self.memory_manager.long_term,
                "append_preference",
                None,
            )
            if callable(append_pref):
                # 存储层在锁内重新读取再合并，避免覆盖本轮 LLM 调用期间
                # 用户在记忆面板写入的偏好
                append_pref(pref_type, pref_value)
                self._invalidate_preference_cache()
                # 偏好值可能是证件号 / 住址等隐私内容：只记录类型
                logger.info("Appended to %s", pref_type)
                return True
            # 旧实现 / 自定义后端没有原子追加时的兜底：与持久化 / 上下文
            # 路径一致，用 merge_preference_value 逐项合并（列表值整体
            # append 会形成嵌套列表）
            current_prefs = self.memory_manager.long_term.get_preference()
            existing_value = current_prefs.get(pref_type)
            merged_value = merge_preference_value(existing_value, pref_value)
            self.memory_manager.long_term.save_preference(pref_type, merged_value)
            self._invalidate_preference_cache()
            logger.info("Appended to %s", pref_type)
            return True
        self.memory_manager.long_term.save_preference(pref_type, pref_value)
        self._invalidate_preference_cache()
        logger.info("Replaced preference: %s", pref_type)
        return True

    def _infer_trip_origin(
        self,
        origin: str,
        destination: str,
        start_date: str,
        end_date: str | None,
    ) -> tuple[str, bool]:
        """本轮未抽取到出发地时推断：既有同趟行程的 origin → 常住地偏好。

        行程身份包含 origin：以空串落库会把同一趟行程拆成两条（统计 /
        常去目的地翻倍、两条互相报日期冲突，trips-dedupe 因 origin 不同
        也无法归组），因此能从历史或偏好推断时不要用空串。

        返回 ``(origin, degraded)``：``degraded`` 表示读取历史或偏好失败、
        推断结果不可信（与「确实没有数据」区分）。调用方据此避免把空
        出发地落库成与既有行程身份不等的重复行。
        """
        if origin:
            return origin, False
        degraded = False
        destination = normalize_city(destination)
        want_end = end_date or start_date
        try:
            trips = self.memory_manager.long_term.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - 推断失败退回空串
            logger.warning(
                "推断出发地读取历史失败（%s），按无历史处理", type(exc).__name__
            )
            degraded = True
            trips = []
        for trip in trips:
            if normalize_city(_trip_field(trip.get("destination"))) != destination:
                continue
            if _trip_identity_date(trip.get("start_date")) != start_date:
                continue
            if _trip_end_identity(trip) != want_end:
                continue
            existing = _trip_field(trip.get("origin"))
            if existing:
                return existing, degraded
        try:
            home = self.memory_manager.long_term.get_preference("home_location")
        except Exception as exc:  # noqa: BLE001 - 推断失败退回空串
            logger.warning(
                "推断出发地读取常住地偏好失败（%s），按无偏好处理",
                type(exc).__name__,
            )
            degraded = True
            home = None
        return _trip_field(home), degraded

    def _record_trip_conflicts(
        self,
        trip_id: Any,
        record: dict[str, Any],
        start_date: str,
        end_date: str | None,
    ) -> None:
        """记录本轮保存行程与既有行程的日期重叠（仅用于回复提示）。

        与 Web POST/PUT 的保存响应提示同一口径；``find_saved_trip`` 按
        「id + 关键字段」精确排除本次记录，重规划命中存储去重时不会自报
        重叠。任何异常只记类型名，不影响保存。
        """
        try:
            from utils.trip_conflicts import (
                find_saved_trip,
                trip_conflicts,
                trip_interval,
            )

            interval = trip_interval(
                {"start_date": start_date, "end_date": end_date}
            )
            if interval is None:
                return
            history = self.memory_manager.long_term.get_trip_history(limit=None)
            saved = find_saved_trip(history, str(trip_id), record)
            found = trip_conflicts(
                history,
                interval[0],
                interval[1],
                exclude_id=str(trip_id),
                exclude_trip=saved,
            )
            self._last_trip_conflict_total = len(found)
            self._last_trip_conflicts = [
                {
                    key: trip.get(key)
                    for key in (
                        "trip_id",
                        "destination",
                        "start_date",
                        "end_date",
                    )
                }
                for trip in found[:5]
            ]
        except Exception as exc:  # noqa: BLE001 - 冲突提示失败不阻断保存
            logger.warning(
                "行程重叠检查失败（%s），不影响保存", type(exc).__name__
            )

    def _update_memory(self, intention_data: dict[str, Any], results: list[dict]):
        """更新记忆系统（本轮全部落库合并为一次重载 + 一次原子写回）。

        一轮对话通常要写偏好 / 行程 / 会话元数据等多处：JSON 后端逐次写会
        各自重载并整份重写用户记忆（大账号一轮 3-4 次）。长期记忆提供
        ``write_batch`` 时把整轮写入合并；PostgreSQL / 测试替身没有该接口
        时保持原路径。

        Args:
            intention_data: 意图识别结果
            results: 智能体执行结果

        Returns:
            本轮是否真正写入过行程（提交后的墓碑复查据此决定是否执行）。
        """
        if not self.memory_manager:
            return False
        # 每轮重新统计：上一轮的失败不能带到本轮回复提示里
        self._last_memory_write_failures = []
        self._last_trip_conflicts = []
        self._last_trip_conflict_total = 0
        long_term = getattr(self.memory_manager, "long_term", None)
        batch_factory = getattr(long_term, "write_batch", None)
        if callable(batch_factory):
            wrote_trips = False
            try:
                with batch_factory():
                    wrote_trips = self._apply_memory_updates(
                        intention_data, results
                    )
            except Exception:
                # 批量落盘失败（磁盘满 / 写锁超时）：逐条失败的记录已在
                # _apply_memory_updates 内部登记；整份落盘失败时已写入的
                # 偏好 / 行程同样没有持久化，补登记后继续上抛
                if not self._last_memory_write_failures:
                    self._last_memory_write_failures.append("偏好/行程")
                # 批内 _record_trip_conflicts 基于内存快照登记的重叠同样
                # 随整批回滚失效：不清空的话回复会同时宣称「写入失败」和
                # 「新保存的行程与已有行程重叠」，指向面板中不存在的行程
                self._last_trip_conflicts = []
                self._last_trip_conflict_total = 0
                raise
            return wrote_trips
        return self._apply_memory_updates(intention_data, results)

    def _apply_memory_updates(
        self, intention_data: dict[str, Any], results: list[dict]
    ) -> bool:
        """把智能体结果写入长期记忆（调用方负责加锁 / 批量语义）。

        返回本轮是否真正写入过行程（新增 / 去重更新或补齐出发地、返程
        日期）：提交后的墓碑复查只需在写过行程时执行，否则纯偏好 / 闲聊
        回合会白付一次强制 Redis 往返（黑洞时最多 1.5 秒）。
        """
        if not self.memory_manager:
            return False
        wrote_trips = False

        # 提取并保存信息到长期记忆
        for result in results:
            agent_name = result["agent_name"]
            data = result["result"].get("data", {})

            # 如果是偏好智能体，保存偏好信息到长期记忆
            if agent_name == "preference" and isinstance(data, dict):
                # 抽取失败（status=error）的结果不能落库：界面与聚合已把它
                # 标为失败，携带的 preferences 可能是残缺 / 错误的（与下方
                # 行程分支同一防护）
                if result["result"].get("status") != "success":
                    continue
                preferences_data = self._extract_preferences_payload(data)
                # 本轮成功写入的规范类型：写完后清理首尾空白存量影子键
                # （面板 PUT / CLI pref-set 已清理，对话写入此前漏掉）
                written_pref_types: list[str] = []

                # 新格式：preferences 是列表，包含 {type, value, action}
                if isinstance(preferences_data, list):
                    for pref_item in preferences_data:
                        if not isinstance(pref_item, dict):
                            continue

                        pref_type = pref_item.get("type")
                        pref_value = pref_item.get("value")
                        pref_action = str(pref_item.get("action") or "replace").strip().lower()

                        if not is_manageable_pref_type(pref_type):
                            # 不可哈希 / 含 "/" / 超长的 type 落库后会让
                            # get_preference 抛错或面板 / CLI 无法管理：
                            # 与 Web 请求模型同一约束，直接跳过
                            continue
                        pref_type = str(pref_type).strip()
                        if pref_type in _PREF_EXPLANATORY_KEYS:
                            # 说明性条目不是偏好：与旧字典分支同一口径，
                            # 避免 status / note / message 被落库并回显
                            continue
                        if not has_preference_value(pref_value):
                            continue

                        # 根据 action 决定操作（模型可能返回 Append / add / 追加 等变体）。
                        # 单条写入失败（磁盘满 / 锁超时 / PG 抖动）只跳过该条：
                        # 此前异常会中断整个循环，后续偏好与同一轮行程永不落库，
                        # 整轮回答也因异常穿出 reply 而作废
                        try:
                            # 只有真正落库的类型才参与影子清理：被跳过
                            # （超限 / 嵌套过深）的类型不能触发删除存量
                            if self._apply_single_preference(
                                pref_type, pref_value, pref_action
                            ):
                                written_pref_types.append(pref_type)
                        except Exception as exc:  # noqa: BLE001 - 单条失败继续
                            logger.warning(
                                "保存偏好失败（%s，类型 %s），继续处理其余结果",
                                type(exc).__name__,
                                pref_type,
                            )
                            self._last_memory_write_failures.append(pref_type)

                # 旧格式兼容：preferences 是字典
                elif isinstance(preferences_data, dict):
                    for raw_pref_type, value in preferences_data.items():
                        # 先 strip 再校验 / 落库：与列表分支同一口径，否则
                        # 「 hotel_brands 」这类键会被原样写成影子行
                        pref_type = str(raw_pref_type).strip()
                        if (
                            has_preference_value(value)
                            and pref_type not in _PREF_EXPLANATORY_KEYS
                            and is_manageable_pref_type(pref_type)
                        ):
                            try:
                                self.memory_manager.long_term.save_preference(
                                    pref_type, value
                                )
                                self._invalidate_preference_cache()
                                written_pref_types.append(pref_type)
                                logger.info(
                                    "Updated preference: %s (legacy format)",
                                    pref_type,
                                )
                            except Exception as exc:  # noqa: BLE001 - 单条失败继续
                                logger.warning(
                                    "保存偏好失败（%s，类型 %s），继续处理其余结果",
                                    type(exc).__name__,
                                    pref_type,
                                )
                                self._last_memory_write_failures.append(
                                    str(pref_type)
                                )

                # 规范键写入成功后清理首尾空白影子键（best-effort）：
                # 否则规范键与影子键并存、互相矛盾的旧值仍回显进面板与 prompt
                self._cleanup_shadow_preferences(written_pref_types)

            # 如果是行程规划智能体，保存行程到长期记忆
            if agent_name == "itinerary_planning" and isinstance(data, dict):
                # 规划失败时 plan-trip 返回的兜底 itinerary 不是真实行程，
                # 不能写入历史/统计/日历
                if result["result"].get("status") != "success":
                    continue
                # 兼容 {"data": {"itinerary": ...}} 的嵌套形状（与展示层同口径）
                itinerary = self._merged_skill_payload(data).get("itinerary", {})

                # 只要有行程信息就保存（不管是否完全规划好）
                if itinerary:
                    # 提取事项收集的信息（出发地、目的地等）
                    event_data: dict[str, Any] = {}
                    event_failed = False
                    for r in results:
                        if r["agent_name"] != "event_collection":
                            continue
                        if r["result"].get("status") != "success":
                            # 被判失败的事项抽取（如上游超时）不能作为行程
                            # 信息来源落库：偏好 / 规划分支已有同一守卫
                            logger.warning(
                                "事项收集失败（%s），跳过本轮行程落库",
                                r["result"].get("status"),
                            )
                            event_data = {}
                            event_failed = True
                            break
                        event_data = self._merged_skill_payload(
                            r["result"].get("data", {})
                        )
                        break

                    # 本轮事项抽取缺失的字段用意图识别的 key_entities 兜底：
                    # 行程信息在上一轮陈述、本轮只说「按刚才说的规划」时，
                    # event_collection 只读本轮原话会缺目的地 / 日期，规划
                    # 成功却不落库（台账 / 日历 / 记忆查询全部没有）。
                    # 意图 prompt 的 key_entities 输出键是 date / duration，
                    # 与事项抽取的 start_date / duration_days 不同名，必须
                    # 按别名读取，否则兜底永远命中不了
                    entities = intention_data.get("key_entities")
                    if isinstance(entities, dict):
                        entity_aliases = (
                            ("origin", ("origin",)),
                            ("destination", ("destination",)),
                            ("start_date", ("start_date", "date")),
                            ("end_date", ("end_date",)),
                            ("trip_purpose", ("trip_purpose",)),
                            ("duration_days", ("duration_days", "duration")),
                        )
                        for target, sources in entity_aliases:
                            current = event_data.get(target)
                            # 日期字段即使非空，不可解析也会被下方 _trip_date
                            # 丢弃：按缺失处理，否则合法 key_entities.date
                            # 被挡住、整条行程规划成功却不落库
                            if current not in (None, "") and not (
                                target in ("start_date", "end_date")
                                and not _trip_date(current)
                            ):
                                continue
                            for source in sources:
                                value = entities.get(source)
                                if isinstance(value, str):
                                    # NUL 在 PG 文本列确定性失败（行程静默
                                    # 不落库）、在 JSON 后端存成不可编辑记录
                                    value = strip_nul(value)
                                if value not in (None, ""):
                                    if (
                                        target in ("start_date", "end_date")
                                        and not _trip_date(value)
                                    ):
                                        # 不可解析的别名（如「3月4号」）不能
                                        # 占位挡住后续合法的 date 别名：
                                        # 按缺失处理，尝试下一个来源
                                        continue
                                    if (
                                        target == "start_date"
                                        and _trip_date(value)
                                        and _trip_date(value)
                                        == _trip_date(event_data.get("end_date"))
                                    ):
                                        # 只给返程日时 key_entities.date 就是
                                        # 返程日：回填成出发日会造出 start=end
                                        # 的单日假行程（并补上常住地出发地）
                                        logger.warning(
                                            "忽略与返程日期相同的 key_entities.date：%r",
                                            str(value)[:20],
                                        )
                                        continue
                                    event_data[target] = value
                                    break

                    # 模型可能给出列表（多目的地）或数字，统一转成单行文本
                    # 再落库（不可哈希值会让统计更新抛 TypeError，整轮作废）
                    origin = normalize_city(_trip_field(event_data.get("origin")))
                    destination = normalize_city(
                        _trip_field(event_data.get("destination"))
                    )
                    start_date = _trip_date(event_data.get("start_date"))
                    end_date = _trip_date(event_data.get("end_date"))
                    if start_date and not end_date:
                        # 只给出时长（「出差一周」）时按天数补出返程日期：
                        # 否则整条行程按单日落库，出行天数 / 日历 / 冲突
                        # 全部少算；下次模型补出返程日期还会因去重身份不同
                        # （缺省 end=start）再插一条同行程记录
                        duration = _trip_duration_days(
                            event_data.get("duration_days")
                        )
                        if duration:
                            try:
                                start_dt = datetime.strptime(
                                    start_date, "%Y-%m-%d"
                                )
                                end_date = (
                                    start_dt + timedelta(days=duration - 1)
                                ).date().isoformat()
                            except (OverflowError, ValueError):
                                # 9999-12-31 这类「未定」占位日期 + 长时长会
                                # 越界：异常穿出会让整轮对话作废，按单日落库
                                logger.warning(
                                    "返程日期推导越界（%s + %s 天），按单日落库",
                                    start_date,
                                    duration,
                                )
                    # 返程不得早于出发；9999-12-31 是模型常用的「返程未定」
                    # 占位日期，倒置区间 / 占位值会让台账状态与冲突检测错乱，
                    # 按未知处理（出发日期保持原行为：仍是真实可计数行程）
                    if end_date and (
                        end_date.startswith("9999")
                        or (start_date and end_date < start_date)
                    ):
                        logger.warning(
                            "忽略不可信的返程日期 %s（出发 %s）",
                            end_date,
                            start_date,
                        )
                        end_date = ""
                    # 本轮未给出返程日期：既有同趟行程（目的地 + 出发日）若
                    # 已有真实返程区间，说明是同一趟行程的再次规划，沿用其
                    # origin / end。否则「未知返程」会按单日身份（end=start）
                    # 再插一条：统计与常去目的地翻倍，trips-dedupe 因身份含
                    # end 无法归组，origin 还会被 home_location 误推成常住地
                    if destination and start_date and not end_date:
                        try:
                            history = self.memory_manager.long_term.get_trip_history(
                                limit=None
                            )
                        except Exception as exc:  # noqa: BLE001 - 读取失败按旧行为
                            logger.warning(
                                "读取历史行程失败（%s），按单日落库",
                                type(exc).__name__,
                            )
                            history = []
                        candidates = [
                            old
                            for old in history
                            if normalize_city(str(old.get("destination") or ""))
                            == destination
                            and _trip_identity_date(old.get("start_date"))
                            == start_date
                            and _trip_identity_date(old.get("end_date"))
                            and _trip_identity_date(old.get("end_date"))
                            != start_date
                            and (
                                not origin
                                or normalize_city(str(old.get("origin") or ""))
                                == origin
                            )
                        ]
                        # 同日同目的地存在多条不同返程时不猜，保持原行为
                        if len(candidates) == 1:
                            end_date = _trip_identity_date(
                                candidates[0].get("end_date")
                            )
                            if not origin:
                                origin = normalize_city(
                                    str(candidates[0].get("origin") or "")
                                )
                    purpose = _trip_field(event_data.get("trip_purpose"))
                    if event_failed and not (destination and start_date):
                        # 事项收集失败且 key_entities 也补不出目的地 / 日期：
                        # 规划照常展示，但行程不会写入台账——必须让用户看到
                        # 未保存提示，不能静默缺失
                        self._last_memory_write_failures.append("行程")
                    if destination and start_date:
                        inferred_origin, origin_read_failed = (
                            self._infer_trip_origin(
                                origin, destination, start_date, end_date
                            )
                        )
                        origin = normalize_city(inferred_origin)
                        # 上一轮缺出发地已落库的同趟行程：本轮补出发地时
                        # 按身份（目的地 + 起止日期）找到旧行补齐 origin。
                        # 否则 origin 不同会被当成新行程再插一条，统计与
                        # 常去目的地翻倍，且两条互相报日期冲突
                        ambiguous_complement = False
                        if origin:
                            try:
                                updater = getattr(
                                    self.memory_manager.long_term,
                                    "update_trip",
                                    None,
                                )
                                if callable(updater):
                                    history = (
                                        self.memory_manager.long_term.get_trip_history(
                                            limit=None
                                        )
                                    )
                                    for old in history:
                                        if (
                                            normalize_city(
                                                str(old.get("destination") or "")
                                            )
                                            == destination
                                            and _trip_identity_date(
                                                old.get("start_date")
                                            )
                                            == start_date
                                            and _trip_end_identity(old)
                                            == (end_date or start_date)
                                            and not str(
                                                old.get("origin") or ""
                                            ).strip()
                                            and old.get("trip_id")
                                        ):
                                            if not _trip_id_occurs_once(
                                                history, old.get("trip_id")
                                            ):
                                                # 重复 trip_id：按 id 更新会改到
                                                # 另一条行程；跳过补齐并放弃本次
                                                # 保存（否则身份没补上仍会插重复行）
                                                ambiguous_complement = True
                                                logger.warning(
                                                    "历史行程存在重复 trip_id，"
                                                    "跳过补齐出发地与本次保存"
                                                )
                                                break
                                            updater(
                                                str(old["trip_id"]),
                                                {"origin": origin},
                                            )
                                            wrote_trips = True
                                            break
                            except Exception as exc:  # noqa: BLE001 - 补齐失败不阻断保存
                                logger.warning(
                                    "补齐历史行程出发地失败（%s），继续保存",
                                    type(exc).__name__,
                                )
                        # 上一轮只知出发日、本轮补出返程日期：缺省 end 的
                        # 同趟行程按身份（目的地 + 出发日）命中并补写 end，
                        # 否则存储层去重身份含 end，会再插一条重复行程
                        # （统计翻倍且两条互相报日期冲突）
                        if end_date:
                            try:
                                updater = getattr(
                                    self.memory_manager.long_term,
                                    "update_trip",
                                    None,
                                )
                                if callable(updater):
                                    history = (
                                        self.memory_manager.long_term.get_trip_history(
                                            limit=None
                                        )
                                    )
                                    for old in history:
                                        # 目的地先比较再归一日期 / 出发地：绝大
                                        # 多数历史行在此短路（5000 条上限实测
                                        # 75ms → 2.5ms），判定条件逐项不变
                                        if (
                                            normalize_city(
                                                str(old.get("destination") or "")
                                            )
                                            != destination
                                        ):
                                            continue
                                        old_start = _trip_identity_date(
                                            old.get("start_date")
                                        )
                                        old_end = _trip_end_identity(old)
                                        old_origin = normalize_city(
                                            str(old.get("origin") or "")
                                        )
                                        if (
                                            old_start == start_date
                                            and (
                                                not old_end
                                                or old_end == old_start
                                            )
                                            and (
                                                not old_origin
                                                or old_origin == origin
                                            )
                                            and old.get("trip_id")
                                        ):
                                            if not _trip_id_occurs_once(
                                                history, old.get("trip_id")
                                            ):
                                                ambiguous_complement = True
                                                logger.warning(
                                                    "历史行程存在重复 trip_id，"
                                                    "跳过补齐返程日期与本次保存"
                                                )
                                                break
                                            fields = {"end_date": end_date}
                                            # 同一轮既补出发地又补返程日期时，
                                            # 上面的出发地补齐分支按「旧 end
                                            # 等于新 end」找不到旧行；这里必须
                                            # 把缺失的 origin 一并写入，否则
                                            # 存储层去重身份含 origin，会再插
                                            # 一条重复行程（统计翻倍、互相报
                                            # 日期冲突）
                                            if origin and not old_origin:
                                                fields["origin"] = origin
                                            updater(
                                                str(old["trip_id"]), fields
                                            )
                                            wrote_trips = True
                                            break
                            except Exception as exc:  # noqa: BLE001 - 补齐失败不阻断保存
                                logger.warning(
                                    "补齐历史行程返程日期失败（%s），继续保存",
                                    type(exc).__name__,
                                )
                        record: dict[str, Any] = {
                            "origin": origin,
                            "destination": destination,
                            "start_date": start_date,
                            "end_date": end_date,
                            "session_id": getattr(
                                self.memory_manager, "session_id", None
                            ),
                        }
                        # 未抽取到目的时不写默认值：命中既有行程时存储层会
                        # 用非 None 目的覆盖（把用户改过的「出差」变回模板
                        # 值），与 trip-add 的修复同口径
                        if purpose:
                            record["purpose"] = purpose
                        if ambiguous_complement:
                            # 重复 trip_id 下的补齐危险已记录：不保存本次
                            # 行程，避免改错既有行或插入重复身份
                            pass
                        elif origin_read_failed and not origin:
                            # 出发地推断因存储读取失败而缺失：空出发地与
                            # 既有同趟行程身份不等，落库即插入一条重复行
                            # （统计翻倍、日期互相冲突）。本轮跳过保存并
                            # 明确提示，下一轮读取恢复后可正常补全
                            logger.warning(
                                "出发地推断读取失败且本轮无出发地，"
                                "跳过保存行程以免产生重复行"
                            )
                            self._last_memory_write_failures.append("行程")
                        else:
                            try:
                                trip_id = self.memory_manager.long_term.save_trip_history(
                                    record
                                )
                                wrote_trips = True
                                logger.info("Saved trip to long-term memory")
                                self._record_trip_conflicts(
                                    trip_id, record, start_date, end_date
                                )
                            except Exception as exc:  # noqa: BLE001 - 行程写入失败不阻断回复
                                logger.warning(
                                    "保存行程失败（%s），本轮回答照常返回",
                                    type(exc).__name__,
                                )
                                self._last_memory_write_failures.append("行程")

        logger.info("Memory updated after orchestration")
        return wrote_trips
