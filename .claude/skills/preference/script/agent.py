"""
偏好智能体
职责：收集用户的长期偏好
如"我的家在XXX"、"我喜欢XXX酒店"
"""
import asyncio
import json
import logging
import os
import re
import sys

from agentscope.agent import AgentBase
from agentscope.message import Msg

# Add project root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../..")))

from utils.access_log import _safe_log_text
from utils.llm_resilience import (
    is_permanent_llm_error,
    is_retriable_error,
    provider_error_from_completion_text,
)
from utils.log_redact import redact_paths
from utils.preference_values import (
    EXPLANATORY_PREF_KEYS,
    has_preference_value,
    is_manageable_pref_type,
    merge_preference_value,
    preference_prompt_lines,
)
from utils.user_query import extract_user_query
from utils.prompt_safety import bounded_prompt_text, neutralize_prompt_text
from utils.json_parser import (
    decode_json_array_at,
    extract_json_from_async_response,
    has_unclosed_json_object,
    iter_json_object_spans_with_repair,
)

logger = logging.getLogger(__name__)

# 结果包装键与说明键：旧格式字典扫描必须跳过（{"data": {...}} 的 data
# 不是偏好类型，否则会落库一条 type="data" 的垃圾偏好）
_PREF_NON_TYPE_KEYS = frozenset(EXPLANATORY_PREF_KEYS | {"data", "result", "output", "preferences"})


def _neutralize_prompt_data(value: object) -> str:
    """中和偏好文本里的数据块分隔符与全角方括号。

    偏好值可经备份导入写入外部内容，原样拼进 prompt 能伪造「【任务说明】」
    等结构。与 memory-query / plan-trip 对同类内容的处理一致。
    """
    return neutralize_prompt_text(value)



def _has_unclosed_array(text: str) -> bool:
    """文本里是否存在未闭合的 JSON 数组（模型输出被 max_tokens 截断）。

    回显示例对象在前、正式裸数组在后且被截断时，示例对象自带的
    preferences 数组会绕过对象截断守卫被当成正式结果——必须先拒绝这种
    截断输出，让技能返回明确错误而不是把示例偏好写进长期记忆。
    """
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth = max(0, depth - 1)
    return depth > 0


def _normalize_preference_items(items: list) -> list[dict]:
    """按 type 合并条目，避免同类型逐条覆盖只剩最后一条。

    同类型多条合并规则：值按出现顺序合并；只要组内出现过明确的 replace，
    整组最终就是 replace——此前「任一条是 append 就把整组改成 append」，
    用户要求替换掉的旧值会被 append 语义保留下来。
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if "type" not in item and "value" not in item:
            pairs = [
                (key, value)
                for key, value in item.items()
                if key not in _PREF_NON_TYPE_KEYS
                and is_manageable_pref_type(key)
                and has_preference_value(value)
            ]
            if len(pairs) == 1:
                item = {"type": pairs[0][0], "value": pairs[0][1]}
            else:
                continue
        # type 必须是字符串：此前 str() 强转让数字 / 容器类型绕过可管理
        # 校验，垃圾键（如 "5"）被落库、真实类型丢失
        pref_type = item.get("type")
        if not isinstance(pref_type, str):
            continue
        pref_type = pref_type.strip()
        value = item.get("value")
        if not is_manageable_pref_type(pref_type) or not has_preference_value(
            value
        ):
            continue
        action = str(item.get("action") or "replace").strip().lower()
        is_append = action in {"append", "add", "追加"}
        had_action = "action" in item
        if pref_type in merged:
            entry = merged[pref_type]
            entry["value"] = merge_preference_value(entry.get("value"), value)
            if is_append:
                # 此前已有 replace：保持 replace（整组替换存储，含本批值）
                if entry.get("action") != "replace":
                    entry["action"] = "append"
            elif had_action or entry.get("action") == "replace":
                # 只有「本条显式 replace」或「组内此前已显式 replace」才整组
                # 覆盖；无 action 的后续条目不是显式 replace，不能把此前
                # append 的组翻成覆盖（会删掉存储里的既有偏好）
                entry["action"] = "replace"
            elif entry.get("action") != "append":
                # 无 action 条目继承组内既有动作：append 组保持 append；
                # 此前也没有任何 action 时保持无 action（默认覆盖）
                entry.pop("action", None)
        else:
            entry = {"type": pref_type, "value": value}
            if is_append:
                entry["action"] = "append"
            elif had_action:
                entry["action"] = "replace"
            merged[pref_type] = entry
            order.append(pref_type)
    return [merged[pref_type] for pref_type in order]


def _iter_preference_arrays(text: str):
    """按位置产出「元素形如偏好」的完整 JSON 数组（起始, 结束, 元素列表）。

    空数组 ``[]`` 也是候选（正式结果表示「没有新偏好」）；元素全部非
    对象或不含 type / value 的数组（引用标记 ``[1]``、说明 ``[注]``）
    不是候选。
    """
    index = text.find("[")
    while index != -1:
        value, end = _decoded_array_at(text, index)
        if value is None:
            index = text.find("[", index + 1)
            continue
        if isinstance(value, list):
            items = [item for item in value if isinstance(item, dict)]
            if not value or (
                items
                and any(
                    "type" in item
                    or "value" in item
                    or any(
                        key not in _PREF_NON_TYPE_KEYS
                        and is_manageable_pref_type(key)
                        for key in item
                    )
                    for item in items
                )
            ):
                yield index, end, items
        index = text.find("[", max(end, index + 1))


def _expand_legacy_array_items(items: list) -> list:
    """数组元素兼容旧格式字典（{"home_location": "上海"}）：展开为
    {type, value} 后再走统一归一。"""
    expanded: list = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if "type" in item or "value" in item:
            expanded.append(item)
            continue
        for key, value in item.items():
            if (
                key not in _PREF_NON_TYPE_KEYS
                and is_manageable_pref_type(key)
                and has_preference_value(value)
            ):
                expanded.append({"type": key, "value": value})
    return expanded


def _result_from_preferences(
    candidate: dict, preferences: object, _depth: int = 0
) -> dict | None:
    """把 preferences 字段的几种形态规范成列表结果；无法解析返回 None。"""
    if (
        _depth < 2
        and isinstance(preferences, dict)
        and isinstance(preferences.get("preferences"), (list, dict))
    ):
        # 模型偶尔把结果对象再包一层：
        # {"preferences": {"preferences": [...], "has_preferences": true}}。
        # 直接按单对象处理会把内层的 preferences / has_preferences 键过滤掉，
        # 归一结果为空列表——技能返回成功但用户偏好被静默丢弃。编排层已兼容
        # 该形状（_extract_preferences_payload），技能侧按同一口径解包。
        return _result_from_preferences(
            candidate, preferences.get("preferences"), _depth + 1
        )
    if isinstance(preferences, list):
        preferences = _expand_legacy_array_items(preferences)
    elif isinstance(preferences, dict):
        # 旧格式 {类型: 值} 字典（可含多个可管理键）：按数组元素同一口径
        # 展开每个可管理键。此前整个字典当作单条目，多键时在归一环节被
        # 静默丢弃（返回「成功但无偏好」），单键却能用——兼容分支缺环
        preferences = _expand_legacy_array_items([preferences])
    elif isinstance(preferences, str):
        # 模型可能把数组序列化成字符串：能解析就恢复，否则按无结果处理
        try:
            parsed = json.loads(preferences)
        except (json.JSONDecodeError, ValueError):
            return None
        if (
            _depth < 2
            and isinstance(parsed, dict)
            and isinstance(parsed.get("preferences"), (list, dict))
        ):
            return _result_from_preferences(
                candidate, parsed.get("preferences"), _depth + 1
            )
        if isinstance(parsed, dict):
            parsed = [parsed]
        if not isinstance(parsed, list):
            return None
        preferences = parsed
    elif preferences is None:
        return {**candidate, "preferences": [], "has_preferences": False}
    elif not isinstance(preferences, list):
        return None
    items = [item for item in preferences if isinstance(item, dict)]
    normalized = _normalize_preference_items(items)
    result = {**candidate, "preferences": normalized}
    if not normalized:
        # 条目全不可管理时不能宣称「有偏好」：编排层会按空列表展示成功
        result["has_preferences"] = False
    elif "has_preferences" not in result:
        # 模型常省略冗余标志：SKILL.md 契约要求 preferences + has_preferences，
        # 缺键会让按文档示例直调的写回守卫静默跳过
        result["has_preferences"] = True
    return result


def _as_preference_result(obj: object, _depth: int = 0) -> dict | None:
    """取出结果对象；兼容 data 包装、单对象与旧格式字典。

    找不到可解析的偏好形状时返回 None（调用方据此继续找其它候选或报错），
    不能把形状不对的对象当成功结果返回——否则非法 preferences 值会以
    「成功」流进编排层，用户偏好被静默丢弃。
    """
    if not isinstance(obj, dict):
        return None
    data = obj.get("data")
    if (
        isinstance(data, dict)
        and _depth < 2
        and "preferences" not in data
        and "has_preferences" not in data
    ):
        # {"data": {"home_location": "上海"}}：data 里是旧格式 / 单对象形状
        inner = _as_preference_result(data, _depth + 1)
        if inner is not None:
            return inner
    candidate = (
        data
        if isinstance(data, dict)
        and ("preferences" in data or "has_preferences" in data)
        else obj
    )
    if "preferences" in candidate:
        return _result_from_preferences(candidate, candidate.get("preferences"))
    if "has_preferences" in candidate:
        if candidate.get("has_preferences") and "preferences" not in candidate:
            # 旧格式 / 单对象 + has_preferences：不能直接原样返回（编排层
            # 取不到 preferences 列表，偏好静默不落库）。先按正常形状
            # 归一（单对象 {type,value} 或旧字典），命中再补回标志；
            # has_preferences=false 错误负载与空结果保持原样
            inner = _as_preference_result(
                {
                    key: value
                    for key, value in candidate.items()
                    if key != "has_preferences"
                },
                _depth + 1,
            )
            if inner is not None and isinstance(inner.get("preferences"), list):
                return {**inner, "has_preferences": True}
        return candidate
    # 模型常见单对象偏差：{"type": ..., "value": ..., "action": ...}
    if "type" in obj and "value" in obj:
        items = _normalize_preference_items([obj])
        if items:
            return {"preferences": items, "has_preferences": True}
        return None
    # 旧格式 {类型: 值} 字典（只挑可管理的偏好键，包装 / 说明键除外）
    legacy = [
        {"type": key, "value": value}
        for key, value in obj.items()
        if key not in _PREF_NON_TYPE_KEYS
        and is_manageable_pref_type(key)
        and has_preference_value(value)
    ]
    if legacy:
        return {
            "preferences": _normalize_preference_items(legacy),
            "has_preferences": True,
        }
    return None


def _looks_result_keyed(value: dict) -> bool:
    """对象是否「形如偏好结果」（含 preferences / has_preferences 键）。"""
    data = value.get("data")
    if isinstance(data, dict) and (
        "preferences" in data or "has_preferences" in data
    ):
        return True
    return "preferences" in value or "has_preferences" in value


# 正式空结果前的标签：取数组前最后一个非空、非围栏行；行内只允许
# 「一个短语」（可带引导词「以下是/本次」等），剔除加粗 / 标题 / 方括号
# 装饰。结果短语白名单覆盖常见终稿写法（结果如下 / 偏好 / 输出结果…）；
# 说明 / 指令句（返回：若无偏好时输出：）不算。
_RESULT_LABELS = frozenset(
    {
        "正式结果",
        "正式",
        "结果",
        "结果如下",
        "结论",
        "偏好",
        "本次结果",
        "本次输出结果",
        "最终结果",
        "最终结果如下",
        "最终输出",
        "输出结果",
        "最终",
    }
)
_LEAD_INS = ("以下是", "以下为", "下面是", "如下是", "这里是", "这是", "本次")


_PAREN_GROUP_RE = re.compile(r"（[^（）]*）|\([^()]*\)")
_PAREN_EXAMPLE = frozenset(
    {
        "示例",
        "例如",
        "样例",
        "示例输出",
        "示例结果",
        "示例格式",
        "输出示例",
        "严格JSON",
        "严格json",
        "JSON",
        "json",
    }
)
_PAREN_EXAMPLE_OUTER = frozenset(
    {
        "结果",
        "正式结果",
        "最终结果",
        "结果如下",
        "提取结果",
        "偏好",
        "偏好结果",
        "输出结果",
        "输出格式",
        "格式",
        "行程",
        "行程结果",
        "规划",
        "规划结果",
        "事项",
        "事项结果",
    }
)


_EXAMPLE_WORDS = (
    "示例",
    "例如",
    "样例",
    "比如",
    "以下示例",
    "举例如下",
    "输出格式示例",
)


def _colon_example_marker(line: str) -> bool:
    """「示例：北京行程」式短标签：冒号前短语是示例词、冒号后是短描述。

    括号组先整体剔除（「示例：北京3日游（2.27-3.1）」）；冒号后允许
    逗号分隔的短枚举（「示例：北京，上海」）。带叙述词（真实 / 正式 /
    结果 / 如下 / 实际）或超长分句的行是说明文字，不算示例标签。"""
    without_groups = line
    while True:
        stripped = _PAREN_GROUP_RE.sub("", without_groups)
        if stripped == without_groups:
            break
        without_groups = stripped
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", without_groups)
    parts = [
        part
        for part in re.split(r"[:：=]", decoration_free.rstrip(":：="))
        if part
    ]
    if not parts or parts[0] not in _EXAMPLE_WORDS:
        return False
    rest = parts[1:]
    if not rest:
        return True
    if len(rest) > 1:
        return False
    tail = rest[0]
    if any(word in tail for word in ("真实", "正式", "结果", "如下", "实际")):
        return False
    if any(ch in tail for ch in "。；、！？;!?…"):
        return False
    segments = [seg for seg in re.split(r"[，,]+", tail) if seg]
    if not segments:
        return False
    return all(len(seg) <= 8 for seg in segments)


def _paren_example_marker(line: str) -> bool:
    """括号里自称示例的短标签（「结果（示例）：」「（示例）：」）。

    去掉括号组后剩余文本不含句子标点（叙述句不算），且某个括号组的
    内容精确命中示例短语——「按照（示例）格式，结果如下：」不算示例。"""
    outside = _PAREN_GROUP_RE.sub("", line)
    if any(ch in outside for ch in "，。；、！？,;!?…"):
        return False
    outside_clean = re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", outside)
    changed = True
    while changed:
        changed = False
        for lead in _LEAD_INS:
            if outside_clean.startswith(lead) and len(outside_clean) > len(lead):
                outside_clean = outside_clean[len(lead):]
                changed = True
                break
    if outside_clean and outside_clean not in _PAREN_EXAMPLE_OUTER:
        # 括号外还有叙述性文字（「按照（示例）格式如下：」）：不是短标签
        return False
    for group in _PAREN_GROUP_RE.findall(line):
        content = re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", group[1:-1])
        if content in _PAREN_EXAMPLE:
            return True
    return False




def _label_phrase(line: str) -> str | None:
    # 成对括号里的解释（「正式结果（本轮无新偏好）：」「（正式结果）：」）
    # 先整体剔除，不并进短语里
    cleaned_line = line
    while True:
        stripped = _PAREN_GROUP_RE.sub("", cleaned_line)
        if stripped == cleaned_line:
            break
        cleaned_line = stripped
    if not re.sub(r"[#*`【】\[\]（）>\-•\s:：=]", "", cleaned_line):
        # 整行就是括号里的标签（「（正式结果）：」）：取括号内容
        match = _PAREN_GROUP_RE.search(line)
        if match:
            cleaned_line = match.group(0)[1:-1]
    decoration_free = re.sub(r"[#*`【】\[\]（）>\-•\s]", "", cleaned_line)
    parts = [
        part
        for part in re.split(r"[:：=]", decoration_free.rstrip(":：="))
        if part
    ]
    if not parts:
        return None
    if any(part not in _LEAD_INS for part in parts[:-1]):
        # 行内还有其它短语（示例：正式结果、说明：…）：不是纯标签行
        return None
    phrase = parts[-1]
    changed = True
    while changed:
        changed = False
        for lead in _LEAD_INS:
            if phrase.startswith(lead) and len(phrase) > len(lead):
                phrase = phrase[len(lead):]
                changed = True
                break
    return phrase


_EXAMPLE_LABELS = frozenset(
    {"输出示例", "输出样例", "格式示例", "示例输出", "以下示例", "举例如下", "比如", "输出格式示例"}
)
_SENTENCE_PUNCT = "，。；、！？,;!?…"


def _is_example_label(label: str) -> bool:
    """候选前的标签是否是回显示例（短标签约束，叙述句不算）。"""
    line = ""
    for item in label.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            line = cleaned
    if not line:
        return False
    if _paren_example_marker(line):
        return True
    line = _strip_line_json_values(line)
    if not line:
        return False
    if _colon_example_marker(line):
        return True
    phrase = _label_phrase(line)
    if not phrase or any(ch in phrase for ch in _SENTENCE_PUNCT):
        return False
    if phrase in _EXAMPLE_LABELS:
        return True
    return len(phrase) <= 8 and phrase.startswith(("示例", "例如", "样例", "比如", "以下示例", "举例如下"))


def _strip_line_json_values(line: str) -> str:
    """去掉行内粘在标签前的完整 JSON 值（「示例：{…} 正式结果：」
    「示例：[] 正式结果：」只留标签部分）。不含 JSON 的行原样返回。"""
    decoder = json.JSONDecoder()
    best_end = 0
    for opener in ("{", "["):
        index = line.find(opener)
        while index != -1:
            try:
                _value, end = decoder.raw_decode(line, index)
            except json.JSONDecodeError:
                index = line.find(opener, index + 1)
                continue
            best_end = max(best_end, end)
            index = line.find(opener, end)
    if best_end:
        return line[best_end:].strip()
    return line


_RESULT_SUFFIXES = ("结果", "偏好", "结论")


def _is_result_phrase(phrase: str) -> bool:
    """短语是否结果标签：白名单，或以「结果 / 偏好 / 结论」收尾的短短语
    （容忍「如下 / 为 / 是」后缀）——「提取结果」「正式结果如下」「无新
    偏好」都算，「返回」「输出」等指令词不算。"""
    if phrase.startswith(("示例", "例如", "样例", "比如", "以下示例", "举例如下")):
        return False
    if phrase in _RESULT_LABELS:
        return True
    stripped = phrase
    for suffix in ("如下", "为", "是"):
        if stripped.endswith(suffix) and len(stripped) > len(suffix):
            stripped = stripped[: -len(suffix)]
            break
    if stripped in _RESULT_LABELS:
        # 「输出结果如下 / 本次输出结果如下」：去后缀后回到白名单
        return True
    if any(
        word in stripped
        for word in ("返回", "输出", "若无", "如果", "若", "请", "需")
    ):
        # 指令 / 条件短语（「返回结果」「若无偏好返回结果」）不是结果标签
        return False
    return len(stripped) <= 8 and stripped.endswith(_RESULT_SUFFIXES)


def _empty_array_is_formal(text: str, start: int, end: int) -> bool:
    """空数组是本轮正式空结果吗？

    只认两种形态：整个输出就是这个数组，或数组前最后一个非空、非围栏
    行的唯一短语是结果标签（``正式结果：[]`` / ``结果如下：[]``）。标签行
    里混入任何其它短语（条件说明、指令、「返回：」「输出：」等）即判为
    示例，避免说明散文里的 ``[]`` 按位置顶掉已解析的真实偏好。正式空
    结果之后的说明散文（换行括号注释 / 句号）不影响判定。"""
    prefix = text[:start]
    if not prefix.strip():
        return True
    cleaned_lines: list[str] = []
    for item in prefix.splitlines():
        cleaned = re.sub(r"```+\s*\w*\s*$", "", item).strip()
        if cleaned:
            cleaned_lines.append(cleaned)
    if not cleaned_lines:
        return True
    label_line = _strip_line_json_values(cleaned_lines[-1])
    if _paren_example_marker(label_line) or (
        _colon_example_marker(label_line)
        and not _label_phrase(label_line)
    ):
        # 「结果（示例）：[]」括号里自称示例：不是正式空结果；
        # 「示例：北京行程」式标签同理
        return False
    phrase = _label_phrase(label_line)
    if not phrase or not _is_result_phrase(phrase):
        return False
    if len(cleaned_lines) >= 2:
        previous = cleaned_lines[-2].rstrip()
        if previous.endswith(("：", ":")) and any(
            word in previous
            for word in ("若", "如果", "如无", "无偏好")
        ):
            # 折行指令 / 条件说明：「（…若本轮没有新偏好，按格式返回：」
            # 换行后跟「结果：[]）」——标签行是续行，不是独立结果标签。
            # 普通标题行（「分析：」「说明：」）不在此列
            return False
    # 数组之后同一行的括号标注：自称示例或条件说明（「[]（示例）」
    # 「[]（若无新偏好时）」）时不是正式空结果
    tail_line = text[end:].split("\n", 1)[0]
    for group in _PAREN_GROUP_RE.findall(tail_line):
        stripped_group = group[1:-1].strip()
        if (
            re.search(r"示例|例如|样例", group)
            or any(word in group for word in ("若", "如果", "如无", "需要"))
            or stripped_group.endswith("时")
        ):
            # 描述性括注（「（无偏好）」「（本轮无偏好）」）不在此列；
            # 条件式（「（无偏好时）」）在此列
            return False
    residual = _PAREN_GROUP_RE.sub("", tail_line)
    residual = re.sub(r"[`\s，,。.；;、！!？?…）)\-—】」}:：]+", "", residual)
    if residual:
        # 行尾还有普通文字（「[] 即可」「[] 表示清空」）：说明性写法
        return False
    return True


def _decoded_array_at(text: str, index: int):
    """严格解析失败时按「括号配平 + 修复尾逗号 / 单引号」再试一次。

    返回 ``(value, end)``；无法修复时返回 ``(None, None)``。修复实现见
    :func:`utils.json_parser.decode_json_array_at`（字符串感知，不会改写
    值里的撇号 / ",]" 字面量）。"""
    return decode_json_array_at(text, index)


def _iter_array_spans(text: str):
    index = text.find("[")
    while index != -1:
        value, end = _decoded_array_at(text, index)
        if value is None:
            index = text.find("[", index + 1)
            continue
        if isinstance(value, list):
            yield index, end
        index = text.find("[", max(end, index + 1))


def _select_preference_result(text: str) -> dict | None:
    """在完整输出里按位置选出偏好结果（后出现的正式结果胜过回显示例）。

    候选包括显式结果对象（preferences / has_preferences）、data 包装、
    裸单对象 {type, value} 与旧格式字典——此前只扫描含结果键的对象，
    后置的其它形状永远选不中、回显示例反而被当成正式结果写入长期记忆。
    裸数组与对象按起始位置比较先后；数组若位于某个对象内部（示例对象
    自带的 preferences 数组）不算独立候选。
    """
    spans: list[tuple[int, int]] = []
    objects: list[tuple[int, int, dict, bool]] = []
    unparsable_keyed: list[tuple[int, bool]] = []
    failed_tail = False
    last_end = -1
    prev_end = 0
    for start, value, end, looks_like in iter_json_object_spans_with_repair(text):
        if value is None:
            fragment_is_example = _is_example_label(text[:start])
            if (
                looks_like
                and start >= last_end
                and not fragment_is_example
            ):
                # 「像结果但解析不了」的尾片段：正式结果可能被截断，不能
                # 回退到更早的示例对象（示例标签的片段除外）
                failed_tail = True
            # 不可解析片段（JSON5 示例等）同样推进标签基线
            if isinstance(end, int):
                prev_end = max(prev_end, end)
            continue
        label_example = _is_example_label(text[prev_end:start])
        prev_end = end
        spans.append((start, end))
        last_end = max(last_end, end)
        normalized = _as_preference_result(value)
        if normalized is not None:
            objects.append((start, end, normalized, label_example))
            failed_tail = False
        elif _looks_result_keyed(value):
            # 形如结果却解析不了（preferences 是非法字符串等）：记录位置
            # 与示例标记，选择时不回退到它之前的回显示例（示例标签的除外）
            unparsable_keyed.append((start, label_example))
    if failed_tail:
        raise ValueError("模型输出在结果对象处被截断，拒绝回退到更早的候选")
    arrays: list[tuple[int, int, list, bool]] = []
    for start, end, items in _iter_preference_arrays(text):
        if any(span_start <= start < span_end for span_start, span_end in spans):
            continue
        arrays.append((start, end, items, _is_example_label(text[:start])))
    # 数组内的元素对象不单独参与竞争：数组本身携带完整元素列表（数组
    # 起点必然早于元素，按位置比较元素会永远压倒数组、只留下最后一个
    # 元素）；示例数组（偏好条目数组与任意顶层示例数组）的元素继承
    # 示例标记
    array_spans = [(s, e) for s, e, _items, _ex in arrays]
    example_spans = [(s, e) for s, e, _items, ex in arrays if ex]
    for array_start, array_end in _iter_array_spans(text):
        if any(span_start <= array_start < span_end for span_start, span_end in spans):
            continue
        if any(es == array_start for es, _ee in example_spans):
            continue
        if _is_example_label(text[:array_start]):
            example_spans.append((array_start, array_end))
    if example_spans:
        objects = [
            (
                s,
                e,
                obj,
                flag or any(es <= s < ee for es, ee in example_spans),
            )
            for (s, e, obj, flag) in objects
        ]
    if array_spans:
        objects = [
            item
            for item in objects
            if not any(s < item[0] < e for s, e in array_spans)
        ]
    # 回显示例候选（「示例：」前缀）不参与竞争：只剩示例时宁可报错
    # （reply 侧按解析失败返回），也不把示例偏好当成真实结果写库
    real_objects = [item for item in objects if not item[3]]
    real_arrays = [item for item in arrays if not item[3]]
    if (objects or arrays) and not real_objects and not real_arrays:
        return None
    array = None
    for start, end, items, _ in real_arrays:
        if not items and not _empty_array_is_formal(text, start, end):
            continue
        array = (start, end, items)
    chosen: tuple[dict, int, int] | None = None
    if real_objects:
        obj_start, obj_end, obj, _ = real_objects[-1]
        chosen = (obj, obj_start, obj_end)
        if array is not None and array[0] > obj_start:
            chosen = None
    if chosen is None and array is not None:
        chosen = (
            {
                "preferences": _normalize_preference_items(
                    _expand_legacy_array_items(array[2])
                ),
                "has_preferences": bool(array[2]),
            },
            array[0],
            array[1],
        )
    if chosen is None:
        return None
    result, result_start, result_end = chosen
    def _in_example_span(position: int) -> bool:
        return any(es <= position < ee for es, ee in example_spans)

    if any(
        start > result_start
        and not (is_example or _in_example_span(start))
        for start, is_example in unparsable_keyed
    ):
        # 正式结果（形如偏好结果的对象）解析失败：报错而不是把更早的
        # 回显示例写进长期记忆
        raise ValueError("模型输出中的偏好结果无法解析，拒绝回退到更早的候选")
    if has_unclosed_json_object(text[result_end:]):
        raise ValueError("模型输出在结果对象处被截断，拒绝回退到更早的候选")
    return result



class PreferenceAgent(AgentBase):
    """偏好智能体"""

    def __init__(self, name: str = "PreferenceAgent", model=None, memory_manager=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model
        self.memory_manager = memory_manager
        from utils.skill_loader import SkillLoader
        self.skill_loader = SkillLoader()

    async def reply(self, x: Msg | list[Msg] | None = None) -> Msg:
        if x is None:
            # Msg.content 必须是 str 或 content block 列表（agentscope 断言）；
            # 传 {} 会让 reply(None) 直接 AssertionError
            return Msg(name=self.name, content="{}", role="assistant")

        # 解析输入内容
        if isinstance(x, list):
            content = x[-1].content if x else "{}"
        else:
            content = x.content

        context: dict = {}
        # 如果content是JSON字符串，解析它
        if isinstance(content, str):
            try:
                data = json.loads(content)
            except json.JSONDecodeError:
                data = None
            # 顶层 / context 可能不是对象（数组 / 数字 / null）：直接 .get 会
            # AttributeError 绕过上面的兜底，按纯文本输入处理
            if isinstance(data, dict):
                raw_context = data.get("context")
                if isinstance(raw_context, dict):
                    context = raw_context
                # 优先使用用户本轮原话：只从用户自己的表述中抽取偏好，
                # 避免把上下文或助手建议（如行程里提到的舱位）误记为用户偏好
                user_query = (
                    context.get("user_query")
                    or context.get("rewritten_query", "")
                    or str(data)
                )
            else:
                user_query = extract_user_query(content)
        else:
            user_query = extract_user_query(content)

        # 获取当前已保存的偏好。读取失败不能静默当成「没有偏好」：抽取
        # 规则会把空基线下「我喜欢住如家」判成首次设置（replace），随后
        # 整值覆盖已有列表偏好——先退到编排层随输入下发的
        # context.user_preferences（可能来自更新几秒内的快照缓存），仍
        # 不可用则把本轮非 append 结果降级为 append（见下方
        # baseline_unavailable 分支），保证旧值不被覆盖
        baseline: object = None
        if self.memory_manager:
            # 偏好查询是阻塞 IO（JSON 文件 / PostgreSQL 网络往返）：
            # 放到线程池执行，留在事件循环线程会冻结同进程所有 SSE 流
            try:
                baseline = await asyncio.to_thread(
                    self.memory_manager.long_term.get_preference
                )
            except Exception as e:  # noqa: BLE001 - 存储抖动走降级
                logger.warning(
                    "Failed to load current preferences: %s",
                    _safe_log_text(redact_paths(e)),
                )
                baseline = None
        if not isinstance(baseline, dict):
            fallback = context.get("user_preferences")
            if isinstance(fallback, dict):
                baseline = fallback
        baseline_unavailable = not isinstance(baseline, dict)
        current_preferences = baseline if isinstance(baseline, dict) else {}

        # 预算化 + 分隔符中和：偏好单值上限 10000 字符、类型上限 200，
        # 全量原样拼接最多约 2MB，任何模型上下文都会超限（该账号的偏好
        # 抽取永久失败）；值里伪造的「【任务说明】」也不能当成 prompt 结构
        pref_lines = preference_prompt_lines(current_preferences)
        current_prefs_str = (
            _neutralize_prompt_data("\n".join(pref_lines))
            if pref_lines
            else "（暂无已保存偏好）"
        )

        # 动态读取 Prompt 指令 (Progressive Disclosure)
        skill_instruction = self.skill_loader.get_skill_content("preference")
        if not skill_instruction:
            skill_instruction = "请分析用户的偏好。"

        prompt = f"""你是用户偏好分析专家，负责提取用户的长期偏好信息。

【当前已保存的用户偏好】
（值过长时已截断；被截断的值仅用于判断该字段已存在，不要原样回填到输出）
{current_prefs_str}

【新的用户输入】
{_neutralize_prompt_data(bounded_prompt_text(user_query))}

【任务说明】
{skill_instruction}

请直接输出JSON：
"""

        try:
            # 调用模型
            response = await self.model([
                {"role": "user", "content": prompt}
            ])

            # 获取响应文本（兼容非流式 ChatResponse / 流式生成器 / 测试 mock）
            text = await extract_json_from_async_response(response)
            if not text or not str(text).strip():
                raise ConnectionError("模型返回空响应")
            # 200 + 错误体：不能当「没有可解析偏好结果」的普通失败吞掉，
            # 否则上游 401 / 配额等永久故障不会上抛、熔断器永远看不到
            provider_error = provider_error_from_completion_text(text)
            if provider_error is not None:
                raise provider_error

            # 清理文本，移除markdown代码块标记
            text = text.strip()
            text = text.removeprefix('```json')
            text = text.removeprefix('```')
            text = text.removesuffix('```')
            text = text.strip()

            if _has_unclosed_array(text):
                # 正式裸数组被截断：不能让回显示例对象里的数组顶替
                raise ValueError("模型输出被截断（数组未闭合）")

            # 模型可能先复述示例对象 / 输出示例再给正式结果：按位置取
            # 「最后一个可解析的偏好结果」，示例对象 / 示例数组不会顶掉
            # 后置的正式结果；没有候选时报错走错误降级
            result = _select_preference_result(text)
            if result is None:
                raise ValueError("模型输出中没有可解析的偏好结果对象")
            if baseline_unavailable and isinstance(result.get("preferences"), list):
                # 当前偏好读取失败（直读与 context.user_preferences 都不可用）：
                # 本轮非 append 的条目降级为 append——存储层会在锁内重新读取
                # 并合并，空基线下的 replace 不会整值覆盖已有列表偏好
                for item in result["preferences"]:
                    if not isinstance(item, dict):
                        continue
                    action = str(item.get("action") or "").strip().lower()
                    if action not in {"append", "add", "追加"}:
                        item["action"] = "append"
                if result["preferences"]:
                    result["baseline_unavailable"] = True
                    logger.warning(
                        "偏好基线不可用，本轮非 append 结果已降级为 append"
                    )
        except Exception as e:
            if is_retriable_error(e) or is_permanent_llm_error(e):
                # 瞬时错误交给编排层重试；401/402/403/404 等永久错误
                # 同样穿透，由外层上抛并计入熔断——吞成 error JSON 会让
                # 密钥失效 / 余额耗尽时熔断器永远打不开
                raise
            safe_error = redact_paths(e)
            logger.error(
                "Preference collection failed: %s", _safe_log_text(safe_error)
            )
            # SKILL.md 文档化支持直接调用：错误 JSON 同样不能带本机路径 /
            # 上游 URL / 网关回显的密钥
            result = {"has_preferences": False, "error": safe_error}

        return Msg(name=self.name, content=json.dumps(result, ensure_ascii=False), role="assistant")
