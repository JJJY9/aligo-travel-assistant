"""偏好值合并（列表语义，JSON / PostgreSQL / 编排器共用）。"""
import json
import math
import re
import unicodedata
from typing import Any

from utils.invisible_text import has_visible_content, strip_invisible_format

# 单个偏好值序列化后的字符上限：与 Web PUT /api/preferences 的
# _PREFERENCE_VALUE_MAX_JSON、CLI 偏好编辑、备份恢复同一口径。超过后
# 该偏好在面板 / CLI 永远无法编辑，还会持续撑大每轮意图 prompt。
PREFERENCE_VALUE_MAX_CHARS = 10000

# 偏好值允许的最大嵌套深度：与 Web PUT /api/preferences 的 _text_write_problem、
# CLI 偏好编辑 _pref_value_problem、备份恢复 _bad_text_in_value 同为 16 层。
# 写入侧漏配深度守卫会让 17~49 层嵌套的偏好变成一个「对话可写、导出后导入被
# 整条跳过、面板 / CLI 也无法编辑」的僵尸值（导出 sanitize_json 上限 50 层
# 会原样保留，恢复端却按 16 层拒绝）。
PREFERENCE_MAX_DEPTH = 16

# 浏览器可精确表示的整数上限（Number.MAX_SAFE_INTEGER）。超过它的整数
# 经 /api/status → 浏览器 JSON.parse 会被舍入：面板行内编辑回传的 expect
# 与库内精确值恒不相等（永久 409），超大值还会变成 Infinity。写入侧必须
# 与「面板 / CLI 可编辑」契约同口径拒绝（导入端同样跳过）。
JSON_SAFE_INT_MAX = 2**53 - 1

# 旧版字典格式偏好里的说明性键：模型附带 note/message 等时不能被当成
# 偏好类型落库 / 回显 / 进入后续批次上下文（三处消费口径必须一致）
EXPLANATORY_PREF_KEYS = frozenset(
    {
        "has_preferences",
        "error",
        "note",
        "notes",
        "message",
        "reason",
        "reasoning",
        "summary",
        "explanation",
        "confidence",
        "status",
        "action",
    }
)


def _is_blank_item(value: Any) -> bool:
    """单个偏好值是否有实际内容：None / 空白串 / 空容器视为空。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not has_visible_content(value)
    if isinstance(value, (list, tuple, dict, set)):
        return not value
    return False


def is_blank_pref_item(value: Any) -> bool:
    """单条偏好值是否为空的公开口径（合并、面板与 CLI 展示共用）。"""
    return _is_blank_item(value)


def _preference_text_key(text: str) -> str:
    """偏好去重比较键：NFKC + 去不可见格式符 + 首尾空白 + casefold。

    只用于判断「是否同一条」，落库仍保留首次出现的原文：全角 / 半角、
    兼容字符、尾随空白与零宽格式符不应产生重复条目（README「避免重复」
    承诺），但与搜索 / 城市匹配的等价口径保持一致。
    """
    return (
        unicodedata.normalize("NFKC", strip_invisible_format(text))
        .strip()
        .casefold()
    )


def preference_items_equal(left: Any, right: Any) -> bool:
    """两条偏好值是否等价：字符串按 Unicode 等价比较，其余类型精确比较。

    非字符串（对象 / 数值 / 列表项）保持精确相等，避免把结构不同的值误
    合并；数值沿用 Python ``==`` 口径（``0 == False``），与旧去重一致。
    """
    if isinstance(left, str) and isinstance(right, str):
        return _preference_text_key(left) == _preference_text_key(right)
    return left == right


def canonical_preference_value(value: Any) -> Any:
    """偏好「expect 比对」口径：与 visible_preferences 的列表投影一致。

    /api/status 返回的可见值会逐项剔除空项，而存储里可能保留备份恢复 /
    旧版本写入的 ``["东航", null]``。面板行内编辑把可见值作为 expect 发回，
    若存储层拿原始值精确比对，这类偏好会永久 409。比对前把两侧按本函数
    投影：列表剔除空项，其它类型原样返回。
    """
    if isinstance(value, list):
        return [item for item in value if not _is_blank_item(item)]
    return value


def has_preference_value(value: Any) -> bool:
    """偏好是否有实际值。

    0 / False 是合法偏好（如预算为 0、不要靠窗），只有 None、空串、空白串、
    空列表 / 空字典以及「列表里全是空值」（``[null]`` / ``[""]``）视为
    「未设置」——模型输出的 null 项不能绕过门禁落库。
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(has_visible_content(value))
    if isinstance(value, (list, tuple)):
        return any(not _is_blank_item(item) for item in value)
    if isinstance(value, dict):
        return bool(value)
    return True


def merge_preference_value(current: Any, value: Any) -> list[Any]:
    """把新值合并进现有偏好，返回去重后的列表（保持先后顺序）。

    模型可能给出列表形式的 append 值（如 ``["汉庭", "如家"]``）；逐项合并
    而不是把整个列表塞进列表，避免存储出现嵌套列表并让后续的
    ``", ".join`` 报 TypeError。``0`` / ``False`` 是合法偏好（预算为 0、
    不要靠窗），不能用真值判断丢弃；``None`` / 空白项逐项过滤，不落库。
    字符串去重按 :func:`preference_items_equal` 的 Unicode 等价口径
    （NFKC / 零宽格式符 / 首尾空白 / 大小写），落库保留首次出现的原文。
    """
    merged: list[Any] = (
        list(current)
        if isinstance(current, list)
        else ([current] if has_preference_value(current) else [])
    )
    # 顺带清理历史数据里已经存在的空值项（旧版本可能写入了 [null]）
    merged = [item for item in merged if not _is_blank_item(item)]
    incoming = value if isinstance(value, list) else [value]
    for item in incoming:
        if _is_blank_item(item):
            continue
        if not any(preference_items_equal(item, existing) for existing in merged):
            merged.append(item)
    # 兜底只在「新值本身有意义」时启用：value 为空列表时按未设置返回 []，
    # 否则会把 [] 塞进列表得到 [[]]（正是本函数要避免的嵌套列表）
    if not merged and has_preference_value(value):
        merged = [value]
    return merged


def is_manageable_pref_type(pref_type: object) -> bool:
    """偏好键是否能被面板 / CLI 管理（与 Web ``^[^/]{1,64}$`` 同一约束）。

    含 "/" 的键在面板路径里会被拆成两段（404）、CLI 的字符集校验也会拒绝；
    落库、上下文合并与回复渲染必须用同一口径过滤，否则界面宣称「已更新」
    而长期记忆实际没有写入。
    """
    if not isinstance(pref_type, str):
        return False
    # 控制字符 / 行分隔符按原始字符串判定：strip 只用于空串 / 纯空白与
    # 「.」「..」判断；用剥离后的值校验会让 “home\n”（尾随换行）漏过——
    # 面板 DELETE / CLI 都按原始键校验，永远 422 / 拒绝，落库后成了脏键
    if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", pref_type):
        # 控制字符 / 行分隔符会被写进 INFO 日志（%0A 伪造日志行）与面板路径
        return False
    if not has_visible_content(pref_type):
        # 仅零宽等不可见字符组成的键在面板上渲染为空文本，落库后既无法
        # 辨认也无法正常编辑
        return False
    text = pref_type.strip()
    if text in (".", ".."):
        # 面板用 /api/preferences/{encodeURIComponent(type)} 编辑 / 删除；
        # "." / ".." 不转义且会被浏览器 URL 解析规范化成别的路径（404），
        # 落库后只能靠 CLI 清理
        return False
    return 0 < len(text) <= 64 and "/" not in text


def shadow_preference_types(
    preferences: dict[str, Any], canonical: str
) -> list[str]:
    """返回与 ``canonical`` 仅差首尾空白的存量偏好键（影子键）。

    历史备份导入为防碰撞保留了「 home_location」这类原始键；写入规范键后
    影子行仍回显旧值、继续占类型名额，面板与 prompt 会同时出现两条互相
    矛盾的值。写入路径（面板 PUT / CLI pref-set）在保存规范键后应 best-effort
    删除这些影子键。
    """
    return [
        key
        for key in preferences
        if isinstance(key, str)
        and key != canonical
        and key.strip() == canonical
    ]


def expand_legacy_preference_wrapper(
    preferences: dict[str, Any],
) -> dict[str, Any]:
    """展开旧版错误嵌套的 ``preferences`` 包裹行（与 JSON 加载期迁移同口径）。

    历史版本曾把整个偏好列表当成一条 ``preferences`` 偏好写入。JSON 后端
    在加载期会把它展开成独立类型，PostgreSQL 读路径没有这一步：真实偏好
    （酒店 / 航司）被包在里面，面板 / 提示词只看到一条无法编辑的伪类型，
    plan-trip 等精确认读也取不到。展开规则与 ``long_term_memory`` 的加载
    期迁移一致：嵌套条目逐项校验，显式顶层键优先，嵌套同类型保留最后
    一条；不是列表的包裹值原样返回。
    """
    wrapper = preferences.get("preferences")
    if not isinstance(wrapper, list):
        return preferences
    expanded = {
        key: value for key, value in preferences.items() if key != "preferences"
    }
    nested: dict[str, Any] = {}
    for item in wrapper:
        if not isinstance(item, dict):
            continue
        nested_type = item.get("type")
        if not isinstance(nested_type, str) or "value" not in item:
            continue
        # 嵌套展开同样不能把不可寻址 / 保留类型的键提升为顶层：面板改不掉
        # 也删不掉，只能占上限名额
        if nested_type == "preferences" or not is_manageable_pref_type(nested_type):
            continue
        if not has_preference_value(item.get("value")):
            continue
        nested[nested_type] = item.get("value")
    for key, value in nested.items():
        expanded.setdefault(key, value)
    return expanded


def visible_preferences(preferences: dict[str, Any]) -> dict[str, Any]:
    """面板 / 导出 / 上限预检共用的偏好可见口径。

    过滤 None / 空白串 / 空容器，列表内逐项剔除 null、空白项与 {} / []；
    全空的列表整体隐藏（此前 [null] / "   " 会原样返回，面板渲染成
    「东航、null」；空容器会让面板显示「汉庭、{}」且下一次追加时被合并层
    静默丢弃）。面板 / CLI 无法寻址的键（含 "/"、控制字符、"."/".."、超长）
    同样隐藏：PostgreSQL 后端加载时不做这类清洗，脏键经 /api/status 进入
    面板后既改不掉也删不掉，还会占用偏好类型上限（与 JSON 后端加载即丢弃
    同口径）。CLI 备份导出与偏好上限预检必须用同一过滤，否则含隐形行的
    账号会导出一份「导入时必被跳过」的备份、或误报超过 200 上限。
    """
    visible: dict[str, Any] = {}
    for key, value in preferences.items():
        if not is_manageable_pref_type(key):
            continue
        if isinstance(value, list):
            items = [item for item in value if not _is_blank_item(item)]
            if items:
                visible[key] = items
        elif has_preference_value(value):
            visible[key] = value
    return visible


# 偏好拼进 LLM prompt 时的预算：单值截断 + 总量截断。偏好单值上限
# 10000 字符、类型上限 200，全量原样拼接可达约 2MB，任何模型上下文都会
# 超限：该账号的偏好抽取与每轮意图识别会持续失败（不是单次抖动）。
PROMPT_PREFERENCE_VALUE_MAX_CHARS = 500
PROMPT_PREFERENCE_TEXT_MAX_CHARS = 4000


def _prompt_preference_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value)


def neutralize_prompt_text(value: object) -> str:
    """中和偏好文本里的数据块分隔符与全角方括号。

    偏好值可经备份导入 / 面板写入外部内容，原样拼进意图或规划 prompt 能
    伪造「【重要提示】」等结构；与 preference / memory-query / plan-trip
    技能对同类内容的处理同一口径。
    """
    from utils.prompt_safety import neutralize_prompt_text as _neutralize

    return _neutralize(value)


def preference_prompt_lines(
    preferences: object,
    *,
    bullet: str = "•",
    max_value_chars: int = PROMPT_PREFERENCE_VALUE_MAX_CHARS,
    max_total_chars: int = PROMPT_PREFERENCE_TEXT_MAX_CHARS,
) -> list[str]:
    """把偏好格式化为带预算的 prompt 行（``• 类型: 值``）。

    单值超过 ``max_value_chars`` 截断并加省略号；累计超过
    ``max_total_chars`` 后不再输出值，但对剩余类型仍保留「值已省略」行
    ——模型据此判断该字段已存在，不会把既有列表型偏好当首次设置而
    replace 覆盖；类型名也放不下时以「（更多偏好已省略）」收尾。
    面板不可寻址的键（含 "/"、控制字符等）与未设置的空值不渲染：
    PG 存量脏键不能经提示词进入模型，空值也不该显示成 ``None``。
    """
    if not isinstance(preferences, dict):
        return []
    lines: list[str] = []
    used = 0
    for key, value in preferences.items():
        if not is_manageable_pref_type(key) or not has_preference_value(value):
            continue
        name = neutralize_prompt_text(key)
        text = neutralize_prompt_text(_prompt_preference_text(value))
        if len(text) > max_value_chars:
            text = text[:max_value_chars] + "…"
        line = f"{bullet} {name}: {text}"
        if used + len(line) + 1 > max_total_chars:
            line = f"{bullet} {name}: （值已省略）"
            if used + len(line) + 1 > max_total_chars:
                lines.append("（更多偏好已省略）")
                break
        lines.append(line)
        used += len(line) + 1
    return lines


def _preference_shape_problem(value: Any, depth: int = 0) -> str | None:
    """偏好值的形状 / 数值域问题（深度与 Web / CLI / 导入同口径的 16 层）。

    数值域与深度同一次遍历：非有限浮点会让 JSON 后端写出非法
    ``Infinity`` 字面量（严格解析器拒绝、PostgreSQL jsonb 拒收），超过
    ``JSON_SAFE_INT_MAX`` 的整数经浏览器 JSON.parse 会被舍入成僵尸值。
    两类问题此前只在「非有限浮点」的部分入口拦截，超大整数四道门禁全部
    放行。
    """
    if depth > PREFERENCE_MAX_DEPTH:
        return f"偏好值嵌套过深（超过 {PREFERENCE_MAX_DEPTH} 层）"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "偏好值包含非有限数（NaN / Infinity）"
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        if abs(value) > JSON_SAFE_INT_MAX:
            return "偏好值整数超出安全表示范围（绝对值大于 2^53-1）"
        return None
    if isinstance(value, list):
        for item in value:
            problem = _preference_shape_problem(item, depth + 1)
            if problem is not None:
                return problem
    elif isinstance(value, dict):
        for item in value.values():
            problem = _preference_shape_problem(item, depth + 1)
            if problem is not None:
                return problem
    return None


def preference_value_problem(value: Any) -> str | None:
    """偏好值能否落库：形状 / 数值域合法、可 JSON 序列化且不超长度。

    返回问题描述（给日志 / 错误用），可落库时返回 None。上限与 Web PUT、
    CLI 偏好编辑、备份恢复同一口径——模型写入绕过上限后，该偏好会变成
    面板 / CLI 永远无法编辑的「僵尸值」，还会持续撑大每轮意图 prompt。
    """
    shape_problem = _preference_shape_problem(value)
    if shape_problem is not None:
        return shape_problem
    try:
        # 与前端 JSON.stringify 同一紧凑分隔符口径：默认的 ", " / ": "
        # 会让前端按 10000 放行的边界值在服务端被多算空格而 422。
        # allow_nan=False 是形状检查之后的兜底：任何绕过 _preference_shape_problem
        # 的路径都写不出非标准 JSON。
        serialized = json.dumps(
            value,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError):
        return "偏好值不是可序列化的 JSON"
    if len(serialized) > PREFERENCE_VALUE_MAX_CHARS:
        return (
            f"偏好值过大（序列化后超过 {PREFERENCE_VALUE_MAX_CHARS} 字符）"
        )
    return None
