#!/usr/bin/env python
"""
Aligo 商旅助手 - CLI 交互界面
使用 Rich 库实现美观的终端交互
"""
import asyncio
import contextlib
import inspect
import logging
import os
import re
import signal
import subprocess
import sys
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Callable

# 添加项目根目录到路径（仅源码 checkout）。
# wheel 安装时包目录就是 site-packages：它本来就在 sys.path 中（位于 stdlib
# 之后），再插到 sys.path[0] 会把依赖里任何与 stdlib 同名的顶层模块
# （token / types / copy / platform …）抬到标准库之前；安装形态下本项目
# 模块已在 site-packages 中，无需此锚点。判定口径同 utils.paths.is_source_checkout。
project_root = os.path.dirname(os.path.abspath(__file__))
if os.path.isfile(os.path.join(project_root, "pyproject.toml")):
    sys.path.insert(0, project_root)

import json
import math

# 轻量组件直接导入；运行时组件（agentscope / rich / 模型）单独保护：
# doctor / skills 等诊断命令必须在这些依赖缺失时仍能启动并如实报告缺失项
from config import (
    LLM_CONFIG,
    RESILIENCE_CONFIG,
    SYSTEM_CONFIG,
    flush_early_warnings,
)
from utils.circuit_breaker import CircuitBreaker, CircuitOpenError
from utils.console import (
    PipeSafeTextIO,
    configure_stdio,
    is_pipe_error,
    strip_display_format_controls,
    strip_terminal_controls,
)
from utils.atomic_write import (
    cleanup_legacy_export_temp_files,
    cleanup_orphan_temp_files,
    write_bytes_atomic,
    write_text_atomic,
)
from utils.errors import MemoryPersistenceError
from utils.identifiers import is_valid_web_id, is_valid_web_session_id
from utils.invisible_text import has_visible_content
from utils.paths import default_data_root
from utils.llm_resilience import RetryBudgetExhausted, retry_with_backoff
from utils.llm_resilience import run_health_check as check_llm_health
from utils.preference_values import (
    EXPLANATORY_PREF_KEYS,
    JSON_SAFE_INT_MAX,
    has_preference_value,
    is_blank_pref_item,
    is_manageable_pref_type,
    neutralize_prompt_text,
    preference_prompt_lines,
    preference_value_problem,
    shadow_preference_types,
    visible_preferences,
)
from utils.progress import format_progress_event
from utils.trip_dedupe import trip_id_text
from utils.session_title import (
    DEFAULT_SESSION_TITLE,
    auto_title_from_messages,
    normalized_preview_from_content,
    session_title_from_content,
)
from utils.timestamps import chronological_key, future_cutoff_key
from utils.text_search import ci_contains as _ci_contains
from utils.text_search import collapsed_whitespace as _collapsed_whitespace
from utils.text_search import visible_match_snippet as _visible_match_snippet
from utils.turn_meta import attach_turn_meta, build_turn_meta, strip_turn_meta
from utils.usage import add_usage
from utils.version import APP_VERSION

_RUNTIME_IMPORT_ERROR: Exception | None = None
try:
    from rich.cells import cell_len as _rich_cell_len
    from rich.cells import split_graphemes as _rich_split_graphemes
    from rich.console import Console
    from rich.markup import escape as _rich_markup
    from rich.prompt import Prompt
    from rich.table import Table

    from agents.intention_agent import IntentionAgent
    from agents.orchestration_agent import OrchestrationAgent
    from config_agentscope import create_chat_model, init_agentscope
    from context.memory_manager import MemoryManager, _trip_sort_key
except Exception as exc:  # noqa: BLE001 - 依赖缺失时诊断命令仍要能运行
    _RUNTIME_IMPORT_ERROR = exc
    Console = _rich_markup = Prompt = Table = None  # type: ignore[assignment,misc]
    IntentionAgent = OrchestrationAgent = None  # type: ignore[assignment,misc]
    create_chat_model = init_agentscope = None  # type: ignore[assignment]
    MemoryManager = None  # type: ignore[assignment,misc]
    _trip_sort_key = None  # type: ignore[assignment]
    _rich_cell_len = None  # type: ignore[assignment]
    _rich_split_graphemes = None  # type: ignore[assignment]


# 终端显示专用的不可见格式符集合在 utils.console.strip_display_format_controls
# 统一维护（doctor 表格等其它显示路径共用同一口径）。


def _strip_display_unsafe(value: object) -> str:
    """终端显示层清洗：剥终端控制序列 + 不可见格式符（含双向覆盖）。"""
    return strip_display_format_controls(value)


def _markup_safe(value: object) -> str:
    """先剥终端控制字符，再转义 rich 标记（顺序不可交换）。

    rich.markup.escape 只转义「[ 紧跟 tag 字符」的片段：先转义后剥控制
    字符时，``[`` + ESC + ``red]`` 不会被转义，剥掉 ESC 后又拼成有效
    markup——样式注入或 unmatched 关闭标签的 MarkupError 终止 REPL。
    """
    text = _strip_display_unsafe(value)
    return _rich_markup(text) if _rich_markup is not None else text


def _terminal_safe(value: object) -> str:
    """动态文本（Rich 输出路径）的安全包装：剥控制序列 + 转义 markup。"""
    return _markup_safe(value)


def _field_safe(value: object) -> str:
    """单行字段（偏好 / 事项等实时回显）：折叠换行后再转义 markup。

    模型给出的值含换行时可以伪造出与程序输出同格式的「• 目的地」行。
    """
    return _markup_safe(_single_line_safe(value))


def _plain_safe(value: object) -> str:
    r"""纯 ``print`` 输出：只剥终端控制序列，不做 rich 转义。

    rich 的反斜杠式转义只在 Rich 渲染时才有意义：直接写 stdout 会把
    ``[/x]`` 变成字面量 ``\[/x]``，错误文本被改形。
    """
    return _strip_display_unsafe(value)


def _table_cell(value: object) -> str:
    """Rich Table 单元格：单行化 + rich 标记转义（数据不是 markup）。"""
    return _field_safe(value)


def _visible_command_key(text: str) -> str:
    """交互命令匹配键：剥除不可见格式符与控制字符后去首尾空白再小写。

    网页 / 输入法粘贴带入的零宽字符不应让 ``exit`` / ``help`` 等命令
    变成一次 LLM 回合；普通查询仍把原文交给 process_query。
    """
    return "".join(
        char for char in text if unicodedata.category(char) not in ("Cf", "Cc")
    ).strip().lower()


def _single_line_safe(value: object) -> str:
    """单行终端输出：剥离终端控制序列并把换行 / 制表符折叠为空格。

    ``strip_terminal_controls`` 有意保留换行与制表符（导出正文需要）；
    列表行、标题回显与偏好值必须单行，否则存储内容可以用换行伪造列表行。
    """
    return " ".join(_strip_display_unsafe(value).split())


def _cli_prefix() -> str:
    """当前安装形态下的 CLI 命令前缀（源码 checkout / wheel）。"""
    from utils.skill_paths import cli_command_prefix

    return cli_command_prefix()


def _display_width(value: object) -> int:
    """终端显示宽度：东亚宽字符/全角（W/F）按 2 列，组合符/零宽格式符按 0 列。

    Python 的 ``str.ljust`` / 格式宽度按码点补齐，中文与 emoji 在等宽终端
    占 2 列，直接用 ``{:<32}`` 会让消息数、时间列随标题语种漂移。
    ZWJ 组合 / VS16 / 键帽等 emoji 序列按码点相加会严重高估（👨‍👩‍👧 实占
    2 列、逐码点算 6 列）：rich 可用时按字素簇测量（Rich Table 本身也用
    同一实现）；rich 缺失（doctor / skills 等无运行时依赖场景）时回退。
    """
    text = str(value)
    if _rich_cell_len is not None:
        return int(_rich_cell_len(text))
    width = 0
    for char in text:
        width += _char_display_width(char)
    return width


def _char_display_width(char: str) -> int:
    """单个字符的显示宽度（组合符 / 零宽格式符为 0，宽字符为 2，其余 1）。"""
    if unicodedata.combining(char) or unicodedata.category(char) in ("Mn", "Me", "Cf"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def _truncate_display(value: str, limit: int) -> str:
    """按显示宽度截断，不劈开宽字符（纯 ASCII 时与 ``[:limit]`` 等价）。

    rich 可用时按字素簇边界截断：ZWJ 组合 / 变体选择符不会被切在簇中间
    （截出「半个 emoji」或孤立连接符）。
    """
    if _rich_split_graphemes is not None:
        spans, total = _rich_split_graphemes(value)
        if total <= limit:
            return value
        width = 0
        end = 0
        for start, stop, cell_width in spans:
            if width + cell_width > limit:
                end = start
                break
            width += cell_width
            end = stop
        return value[:end]
    width = 0
    out: list[str] = []
    for char in value:
        char_width = _char_display_width(char)
        if width + char_width > limit:
            break
        out.append(char)
        width += char_width
    return "".join(out)


def _pad_display(value: str, width: int) -> str:
    """按显示宽度右补空格（纯 ASCII 时与 ``{:<width}`` 等价）。"""
    return value + " " * max(0, width - _display_width(value))


def _valid_web_id(value: object) -> bool:
    """与 Web 端点同一字符集（Rust ``\\w`` 语义）的 ID 校验。

    Python re 的 ``\\w`` 与 pydantic-core 的 Rust ``\\w`` 双向不一致（如
    「²」Python 接受而 Web 拒绝；连接符标点 / 组合符 Web 接受而旧正则
    拒绝）：CLI 生成的备份必须能被 Web 打开，Web 导出的备份也必须能被
    CLI 恢复。前导 ``-`` 仍是 CLI 选项解析的硬限制。
    """
    if not isinstance(value, str) or not value or value.startswith("-"):
        return False
    return is_valid_web_id(value)


def _valid_session_id(value: object) -> bool:
    """会话 ID：字符集同 Web，但不拒绝 Windows 设备保留名。

    会话 ID 不会成为记忆库文件名，Web 的 ChatRequest.session_id 允许
    ``nul`` / ``con`` 等名字；CLI 按用户 ID 口径拒绝会让这些会话无法
    查看 / 删除，备份恢复还会丢弃其消息。
    """
    if not isinstance(value, str) or not value or value.startswith("-"):
        return False
    return is_valid_web_session_id(value)


def _deletable_session_id(value: object) -> bool:
    """``session-delete`` 的入参校验：普通寻址校验之上放宽，用于打捞清理。

    旧版本导入可能写入含空格 / 超长 / 上标类字符的会话 ID：Web / CLI 列表
    按端点可寻址口径隐藏后，它们仍需要一个清理入口。这里只要求非空、
    不以 ``-`` 开头、长度 ≤512 且不含控制字符（日志 / Redis 键安全）；
    删除仍走存储层的精确相等匹配（JSON/PG 均参数化），不会误删别的会话。
    """
    if not isinstance(value, str) or not value or value.startswith("-"):
        return False
    if len(value) > 512:
        return False
    # 控制字符口径与 _valid_pref_type / utils.console 一致：C0、DEL 与
    # C1（0x80–0x9F，含单字节 CSI/OSC）都拒绝，日志 / Redis 键安全
    return all(
        ord(ch) >= 0x20 and not 0x7F <= ord(ch) <= 0x9F for ch in value
    )


def _countable_session_id(value: object) -> str | None:
    """会话列表 / 统计同口径的会话 ID 归一；不计入返回 None。

    整数 0 是合法会话 ID（与 Web 列表 / PG 同口径）；None 与纯空白串不是
    会话。保留字（``export``）被 Web 静态导出路由遮蔽、面板永远打不开，
    列表与统计同样不计入；端点不可寻址的 ID（含空格 / 超长 / 上标类
    字符，旧版本导入可能写入）在列表里同样打不开、删不掉，与 Web
    ``_addressable_session_id`` 同口径隐藏。两类都可经 session-delete
    精确打捞清理。
    """
    from utils.session_ids import RESERVED_SESSION_IDS

    if value is None:
        return None
    text = str(value)
    if not text.strip() or text in RESERVED_SESSION_IDS:
        return None
    if not is_valid_web_session_id(text):
        return None
    return text


def _valid_pref_type(value: object) -> bool:
    """与 Web PUT /api/preferences/{type} 同一字符集。

    Web 只排除控制字符、行 / 段分隔符与斜杠（允许空格、点号、中文，
    可由模型或面板自定义）；CLI 此前只允许单词字符与短横线，Web / 模型
    写入的“hotel brand”这类类型既不能更新也不能删除。
    """
    text = str(value or "")
    if not text or len(text) > 64:
        return False
    for char in text:
        code = ord(char)
        if (
            char == "/"
            or code < 0x20
            or 0x7F <= code <= 0x9F
            or code in (0x2028, 0x2029)
        ):
            return False
    return True


if Console is not None:

    class _SanitizedConsole(Console):  # type: ignore[misc,valid-type]
        """所有 str 输出先剥终端控制字符（表格单元格由调用方另行处理）。"""

        def print(self, *objects, **kwargs):  # type: ignore[override]
            safe = tuple(
                strip_terminal_controls(obj) if isinstance(obj, str) else obj
                for obj in objects
            )
            super().print(*safe, **kwargs)

else:

    class _SanitizedConsole:  # type: ignore[no-redef]
        """rich 不可用时的占位：保证模块可导入，诊断命令不构造它。"""

        def __init__(self, *args, **kwargs):
            raise RuntimeError(
                _RUNTIME_IMPORT_ERROR or "缺少运行时依赖，请先安装 requirements.txt"
            )

# 移除其他智能体的导入，改用懒加载


def _console_kwargs() -> dict:
    """Rich Console 的宽度守卫：无效 COLUMNS（0 / 1 / 非数字）会让 Rich 把
    max_width 缓存成 0/-1，横幅 / 帮助 / 表格全部静默消失。此时显式回退 80；
    COLUMNS 未设置时交给 Rich 按真实终端宽度自适应（cmd/PowerShell 默认不导出
    COLUMNS，固定 80 会在窄终端折行、宽终端只用一半）。"""
    raw = os.environ.get("COLUMNS")
    if raw is None:
        return {}
    try:
        columns = int(raw or "0")
    except ValueError:
        columns = 0
    if columns >= 20:
        return {}
    return {"width": 80}


def _stream_isatty(stream: object) -> bool:
    """安全判断流是否为终端（抽象流 / 已关闭流按非终端处理）。"""
    try:
        isatty = getattr(stream, "isatty", None)
        return bool(isatty()) if callable(isatty) else False
    except Exception:  # noqa: BLE001 - 判断失败按非终端处理
        return False


def _pref_display_item(item: Any) -> str:
    """偏好列表项的展示文本：对象 / 数组按 JSON（与 Web 面板一致），其余 ``str``。

    对象项此前走 ``str(item)`` 显示成 Python repr（``{'city': '北京'}``），
    与 Web 的 ``JSON.stringify`` 口径不同，复制回面板时还得手改引号。
    """
    if isinstance(item, (dict, list, tuple)):
        from utils.json_safe import sanitize_json

        safe = sanitize_json(item)
        return json.dumps(
            item if safe is None else safe, ensure_ascii=False
        )
    if isinstance(item, float) and not math.isfinite(item):
        # NaN / Infinity 不是 JSON 字面量：文本侧与 --json（sanitize 后为
        # null）同口径显示占位符，避免复制回 --json-value 解析失败
        return "—"
    return str(item)


def _preference_value_text(value: Any) -> str:
    """单个偏好值的展示文本（REPL 表格与一次性 preferences 共用口径）：

    中文类型名之外的取值规则——列表逐项剔除空项，布尔显示是 / 否，
    对象按 JSON，空值显示占位符。
    """
    if isinstance(value, list):
        return (
            "、".join(
                _pref_display_item(item)
                for item in value
                if not is_blank_pref_item(item)
            )
            or "—"
        )
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return _pref_display_item(value)


class AligoCLI:
    """Aligo 商旅助手 CLI"""

    def __init__(self):
        """初始化 CLI"""
        # stdout 走管道安全包装：`| head` 提前关闭后 Rich 写入静默丢弃，
        # 不再在错误分支二次抛错打出 traceback（退出时还原见 run()）
        self.console = _SanitizedConsole(
            file=PipeSafeTextIO(sys.stdout), **_console_kwargs()
        )
        self.user_id = None
        self.session_id = None
        # 用户 ID 是否来自非 TTY 管道的首行：EOF 时一个命令都没读到要显式
        # 失败，避免把被吞掉的查询当成一次成功运行
        self._user_id_from_stdin = False
        self._processed_any_command = False
        # 管道模式下是否有命令失败（异常或明确的失败返回）：EOF 收尾时
        # 非零退出，脚本 / CI 不能把「没有回答的失败回合」当成功
        self._command_failed = False
        self.memory_manager = None
        self.orchestrator = None
        self.intention_agent = None
        self.model = None
        self._agent_cache = {}  # 智能体缓存
        self.circuit_breaker = None  # 在 initialize_system 中从 RESILIENCE_CONFIG 初始化
        # SIGINT 来源标记（run() 的处理器读写）：count 连按计数、user 是否由
        # 用户 Ctrl-C 发起、at_prompt 是否停在同步 input 上。初始化阶段也要
        # 用（用户ID 提示符），所以放在实例上而不是 run() 的局部变量。
        self._interrupt = {
            "count": 0,
            "user": False,
            "at_prompt": False,
            "force": False,
        }
        # 失败 / 未落库回合的用量账目：并入下一轮成功回合的展示与 _meta
        self._unsettled_usage = None

    def print_banner(self):
        """打印欢迎横幅"""
        self.console.print("\n[bold cyan]🌏 Aligo 商旅助手[/bold cyan] - 让差旅更简单\n", style="bold")

    def print_help(self):
        """打印帮助信息"""
        table = Table(title="命令列表", show_header=True, header_style="bold magenta")
        table.add_column("命令", style="cyan", width=20)
        table.add_column("说明", style="white")

        table.add_row("help", "显示此帮助信息")
        table.add_row("status", "查看当前状态和记忆")
        table.add_row("health", "检查 LLM 服务是否可用")
        table.add_row(
            "doctor",
            "环境自检（Python / 依赖 / 密钥 / 版本一致性 / 技能目录 / "
            "数据目录 / 记忆存储 / 嵌入模型 / 知识库 / 连通性）",
        )
        table.add_row("clear", "清空当前任务（保留长期记忆）")
        table.add_row("history", "查看历史行程")
        table.add_row("preferences", "查看用户偏好")
        table.add_row("export", "导出用户数据（JSON + Markdown，保存到 exports/）")
        table.add_row("exit", "退出程序")
        table.add_row("", "")
        table.add_row("[自然语言]", "直接输入您的需求，如：")
        table.add_row("", "  - 我要从上海去北京出差")
        table.add_row("", "  - 北京的住宿标准是多少")
        table.add_row("", "  - 查询明天的天气")

        self.console.print(table)

    def _prompt_console(self):
        """提示相关输出的流：提示符与提示相关诊断（校验错误 / EOF / Ctrl-C
        反馈）同去向——键盘与屏幕都是终端时写 stdout（交互外观不变）；
        stdin 是管道或 stdout 被重定向时改走 stderr——否则提示符会粘在命令
        输出的首行前（``用户ID: ✓ …``、``>: 表格``），``> session.log`` 时
        提示又完全不可见。"""
        if _stream_isatty(getattr(sys, "stdin", None)) and _stream_isatty(
            getattr(sys, "stdout", None)
        ):
            return self.console
        console = getattr(self, "_prompt_stderr_console", None)
        if console is None:
            console = _SanitizedConsole(
                file=PipeSafeTextIO(sys.stderr), **_console_kwargs()
            )
            self._prompt_stderr_console = console
        return console

    def _prompt_user_id(self) -> str:
        """交互式询问用户 ID，并按与 Web 相同的规则校验。"""

        is_tty = bool(getattr(sys.stdin, "isatty", lambda: True)())
        while True:
            try:
                self._interrupt["at_prompt"] = True
                try:
                    # 非终端不提供默认账号：前导空行会静默落到 default_user，
                    # 真正的用户 ID 行则留在输入流里被当成第一条查询发给模型。
                    # default=None 时 Rich 对空行返回 None（而非空串）
                    raw_value = Prompt.ask(
                        "用户ID",
                        default="default_user" if is_tty else None,
                        console=self._prompt_console(),
                    )
                    value = (raw_value or "").strip()
                finally:
                    self._interrupt["at_prompt"] = False
            except KeyboardInterrupt:
                # 启动提示符处按 Ctrl-C：立即干净退出。若不在这里接管，
                # asyncio 默认处理器只把取消挂在主任务上，输入照常继续，
                # 进入 REPL 后第一条命令的第一个 await 才收到取消（命令
                # 被静默吞掉，进程退出）
                self._prompt_console().print("\n已取消，退出", style="dim")
                raise SystemExit(130) from None
            except EOFError:
                # 管道 / IDE 运行到末尾：退出而不是抛出 traceback 后死循环。
                # 走 console（PipeSafeTextIO）：stdout 管道已关闭时静默丢弃，
                # 不再等到解释器退出 flush 才抛 OSError（退出码 120）
                self._prompt_console().print()
                self._prompt_console().print("未检测到输入，已退出")
                raise SystemExit(0) from None
            except (RuntimeError, ValueError, OSError) as exc:
                self._prompt_console().print(
                    f"无法读取输入（{_terminal_safe(exc)}），"
                    "请改用非交互子命令或接入终端后重试"
                )
                raise SystemExit(1) from None
            if not value:
                if not is_tty:
                    # 管道里首行是空行 / 纯空白：与非法非空首行同口径直接
                    # 失败，不能静默换账号、把后面的 ID 行当查询
                    self._prompt_console().print(
                        "[red]用户 ID 只能包含中文、字母、数字、下划线和短横线；"
                        "当前输入不是终端，首行必须是合法的用户 ID[/red]"
                    )
                    raise SystemExit(1)
                value = "default_user"
            if _valid_web_id(value):
                if not is_tty:
                    self._user_id_from_stdin = True
                return value
            if not is_tty:
                # 非交互管道里下一行是查询数据而不是身份重试：继续循环会把
                # 「北京天气」之类的查询当作 ID 接受、真实查询被吞掉且以 0
                # 退出——首个非法行直接报错，由用户显式修正输入
                self._prompt_console().print(
                    "[red]用户 ID 只能包含中文、字母、数字、下划线和短横线；"
                    "当前输入不是终端，首行必须是合法的用户 ID[/red]"
                )
                raise SystemExit(1)
            self._prompt_console().print(
                "[red]用户 ID 只能包含中文、字母、数字、下划线和短横线[/red]"
            )

    def _print_quarantine_notice(self, marker: str) -> None:
        """打印记忆文件隔离提示（启动守卫与 REPL 内复检共用同一文案）。"""
        if marker == _QUARANTINE_PENDING_DISPLAY:
            self.console.print(
                "[red]记忆文件损坏且隔离备份尚未完成（文件可能被"
                "占用），请稍后重试或联系维护[/red]"
            )
        elif marker == _QUARANTINE_NO_BACKUP_DISPLAY:
            self.console.print(
                "[red]记忆文件损坏且未找到可用隔离备份（标记损坏"
                "或备份已被清理），请稍后重试或联系维护[/red]"
            )
        else:
            self.console.print(
                f"[red]记忆文件损坏，已隔离备份到 {_markup_safe(marker)}"
                "（当前会按空快照处理）[/red]"
            )
            self.console.print(
                "[dim]请先运行 python cli.py user-import <用户ID> <备份文件> "
                "恢复数据后重试[/dim]"
            )

    def _reload_long_term_checked(self) -> bool:
        """重载长期记忆并复核隔离状态；隔离时提示并返回 False。

        REPL 长驻期间记忆文件可能被其它进程 / 云同步 / 磁盘错误损坏并被
        存储层隔离：reload_long_term 会把空快照实例静默换入，读命令与对话
        若不复查，就会把「数据被隔离」显示成「没有数据」，或在空长期记忆
        上跑完整轮 LLM 调用后才在落库处失败。
        """
        if self.memory_manager is None:
            return True
        self.memory_manager.reload_long_term()
        quarantined = _manager_quarantine_marker(self.memory_manager)
        if quarantined:
            self._print_quarantine_notice(quarantined)
            self._command_failed = True
            return False
        from config import STORAGE_CONFIG
        from context.long_term_memory import LongTermMemory

        if STORAGE_CONFIG.get("postgres_dsn") and isinstance(
            getattr(self.memory_manager, "long_term", None), LongTermMemory
        ):
            # 与 user-export / CLI 子命令 / Web 读接口同口径：PostgreSQL
            # 故障期的回退 JSON 可能为空或过期，不能当账号现状展示
            self._command_failed = True
            self.console.print(
                "[red]PostgreSQL 不可用：长期记忆当前为本地 JSON 回退库"
                "（可能为空或过期），不展示为账号现状；请恢复数据库后重试[/red]"
            )
            return False
        return True

    async def initialize_system(self):
        """初始化系统 - 使用懒加载优化启动速度"""
        # 获取用户信息
        self.user_id = self._prompt_user_id()

        # 生成会话ID
        import uuid
        self.session_id = str(uuid.uuid4())[:8]

        with self.console.status("初始化中...", spinner="dots"):
            # 初始化AgentScope
            init_agentscope()

            # 初始化模型
            if not LLM_CONFIG["api_key"]:
                self.console.print(
                    "[bold red]⚠ 未检测到 API Key，请设置环境变量 LLM_API_KEY，"
                    '或创建 config_local.py（内容：API_KEY = "sk-..."）[/bold red]'
                )
                # 空 api_key 构造模型会抛 OpenAIError（未捕获 traceback 把整个
                # 进程打挂）：干净退出；无需模型的维护命令请直接用子命令
                self.console.print(
                    "[dim]未配置密钥无法进入交互模式；维护类命令请直接运行 "
                    "python cli.py <命令>（如 doctor / sessions / trips）。[/dim]"
                )
                raise SystemExit(2)
            timeout_sec = SYSTEM_CONFIG.get("timeout", 60)
            try:
                self.model = create_chat_model(timeout=timeout_sec)
            except Exception as exc:  # noqa: BLE001 - 配置/网络问题给出清晰提示
                # 异常文本可能回显上游 URL / 配置内容：先剥控制字符并转义
                # rich 标记，`[/...]` 之类的文本否则会让 print 抛 MarkupError，
                # 启动以原始 traceback 结束而不是这条清晰提示
                self.console.print(
                    f"[bold red]❌ 模型初始化失败：{_terminal_safe(exc)}[/bold red]"
                )
                raise SystemExit(1) from None

            # 初始化记忆管理器（传入LLM模型用于总结）。显式传运行期数据
            # 目录：默认 "data/memory" 会锚定包根（wheel 下为 site-packages），
            # 与 Web 面板 / CLI 子命令 / 同一交互会话的 export 读取的
            # default_data_root()/memory 分叉
            self.memory_manager = MemoryManager(
                user_id=self.user_id,
                session_id=self.session_id,
                storage_path=str(default_data_root() / "memory"),
                llm_model=self.model,
            )
            # 交互模式不走 _open_cli_store：这里补同口径隔离守卫，
            # 否则会在隔离后的空快照上继续写、重建主文件让隔离备份不可见
            quarantined = _interactive_quarantine_marker(
                self.memory_manager.long_term
            )
            if quarantined:
                self._print_quarantine_notice(quarantined)
                raise SystemExit(1)

            # 初始化意图识别智能体（必须预加载）
            self.intention_agent = IntentionAgent(
                name="IntentionAgent",
                model=self.model
            )

            # 使用懒加载注册器（智能体在首次使用时才加载）
            from agents.lazy_agent_registry import LazyAgentRegistry
            self._agent_cache = {}
            lazy_registry = LazyAgentRegistry(
                model=self.model,
                cache=self._agent_cache,
                memory_manager=self.memory_manager,
                # 复用 CLI 控制台：自建 Console 会绕过 Live 状态区渲染钩子，
                # 技能加载提示拼到 spinner 行并残留伪状态
                console=self.console,
            )

            # 预先加载关键智能体（可选，利用 preload）
            # lazy_registry.preload("memory_query", "preference")

            # 初始化协调器
            self.orchestrator = OrchestrationAgent(
                name="OrchestrationAgent",
                agent_registry=lazy_registry,
                memory_manager=self.memory_manager
            )

            # 熔断器（连接与可用性）
            rc = RESILIENCE_CONFIG
            self.circuit_breaker = CircuitBreaker(
                failure_threshold=rc.get("circuit_failure_threshold", 5),
                recovery_timeout_sec=rc.get("circuit_recovery_timeout_sec", 60.0),
                half_open_successes=rc.get("circuit_half_open_successes", 2),
            )

        self.console.print(f"✓ 就绪 (用户: {self.user_id}) - 输入 help 查看帮助\n", style="green")

    async def process_query(self, user_input: str):
        """
        处理用户查询（原逻辑保留；仅在入口加熔断检查、对 LLM 调用加重试）
        """
        import time

        from utils.json_safe import sanitize_json

        # 回合耗时用单调时钟：墙钟在回合中被校时 / 回拨会得到负值或虚高耗时
        start_time = time.perf_counter()
        usage_before = self.model.usage.snapshot() if hasattr(self.model, "usage") else None

        # ---------- 仅新增：熔断检查 ----------
        if self.circuit_breaker:
            try:
                self.circuit_breaker.raise_if_open()
            except CircuitOpenError:
                self._command_failed = True
                self.console.print(
                    "\n[bold yellow]⚠ 服务暂时不可用，请稍后再试。[/bold yellow]\n",
                    style="dim"
                )
                return

        # 半开试探名额是否已被本轮消费（记录过成功 / 失败）。真正调用 LLM
        # 之前失败或 Ctrl-C（CancelledError 不经过 record_*）时在 finally 里
        # 归还名额，否则后续查询会被熔断拒绝最多 recovery_timeout 秒
        probe_recorded = False
        # 暂存 / 落库标记：编排失败或 Ctrl-C 时短期记忆里的暂存提问要在
        # finally 里回滚，否则重试同一问题会在上下文里出现重复提问
        staged = False
        persisted = False
        # 本轮用量增量与「是否已写入持久化消息」：失败 / 未落库回合在 finally
        # 记账到下一轮，否则下一轮的增量快照会把它们减掉（永久少记）
        usage_delta = None
        usage_settled = False

        try:
            rc = RESILIENCE_CONFIG
            max_retries = int(rc.get("max_retries", 3))
            # 整轮重试预算：意图 / 编排两段外层重试共享同一截止时刻，避免
            # 内层 2 次 × 外层 4 次叠加把单回合拖到十几分钟（与 Web 同口径）
            retry_budget = float(rc.get("turn_retry_budget_sec", 300.0) or 0.0)
            retry_deadline = (
                time.monotonic() + retry_budget if retry_budget > 0 else None
            )

            # 每轮对话前重载长期记忆（与 Web 端一致）：记忆面板 / 其它进程刚写入的
            # 标题、偏好、行程必须进入本轮上下文，本进程的旧快照也不能在写回时
            # 覆盖它们。重载后复核隔离状态（文件可能在 REPL 长驻期间被外部损坏）：
            # 命中即提示并中止本轮，避免在空长期记忆上白跑整轮 LLM、最后才在落库处失败
            await asyncio.to_thread(self.memory_manager.reload_long_term)
            quarantined = _manager_quarantine_marker(self.memory_manager)
            if quarantined:
                self._print_quarantine_notice(quarantined)
                # 管道模式：本轮没有回答，EOF 收尾不能以 0 汇报成功
                # （与 _reload_long_term_checked 的读命令口径一致）
                self._command_failed = True
                return

            with self.console.status("正在理解需求…", spinner="dots"):
                from agentscope.message import Msg

                # 1. 获取长期记忆摘要与上下文（原逻辑不变）
                long_term_summary = await self._get_long_term_summary(user_input)
                recent_context = self.memory_manager.short_term.get_recent_context(n_turns=5)
                context_messages = []
                if long_term_summary:
                    context_messages.append(Msg(name="system", content=long_term_summary, role="system"))
                for msg in recent_context:
                    role = msg.get("role") if isinstance(msg, dict) else None
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if role not in ("user", "assistant", "system"):
                        continue
                    if not isinstance(content, str):
                        continue
                    if role == "assistant":
                        # 助手消息是带 _meta 的整轮编排 JSON：_meta 只服务
                        # 历史回看，送进意图模型既浪费 token 也暴露内部
                        # 账目（与 Web 的 _build_context 同一口径）
                        content = strip_turn_meta(content)
                    context_messages.append(Msg(name=role, content=content, role=role))
                context_messages.append(Msg(name="user", content=user_input, role="user"))

                # 2. 意图识别（仅此调用加重试，原逻辑不变）
                intention_result = None
                try:
                    intention_result = await retry_with_backoff(
                        lambda: self.intention_agent.reply(context_messages),
                        max_retries=max_retries,
                        base_delay_sec=rc.get("retry_base_delay_sec", 1.0),
                        max_delay_sec=rc.get("retry_max_delay_sec", 30.0),
                        deadline_monotonic=retry_deadline,
                    )
                    # 意图调用成功不记 record_success：每轮都清零连续失败计数
                    # 会让子智能体的 429/5xx 永远凑不满熔断阈值（与 Web 的
                    # ConversationRuntime 一致，成功统一由编排调用记账）
                except CircuitOpenError:
                    raise
                except MemoryPersistenceError:
                    # 记忆写盘失败与 LLM 健康无关，不计入熔断（与 ConversationRuntime 一致）
                    raise
                except RetryBudgetExhausted:
                    # 整轮重试预算耗尽不是 LLM 故障：不计入熔断，文案由
                    # 外层按普通错误展示（「本轮处理时间超出预算，请重试」）
                    raise
                except Exception:
                    if self.circuit_breaker:
                        self.circuit_breaker.record_failure()
                        probe_recorded = True
                    raise

                # 3. 解析意图识别结果（原逻辑不变：解析失败则友好提示并 return）
                try:
                    intention_data = json.loads(intention_result.content)
                except json.JSONDecodeError:
                    self._command_failed = True
                    self.console.print("❌ 无法理解您的需求，请重新描述", style="bold red")
                    return
                # 模型输出可能含孤立代理项（截断 emoji 的 \ud800）：这里的数据
                # 会进入显示、轮次元数据与持久化，先统一转义，避免 UTF-8 写入
                # 抛 MemoryPersistenceError（Web 端 ConversationRuntime 已做）
                intention_data = sanitize_json(intention_data)

            # 4. 本轮提问先只进短期记忆：编排智能体从短期记忆读取「用户本轮
            # 原话」（与 Web 的 ConversationRuntime 一致）；长期记忆仍在本轮
            # 成功后落库，编排失败 / Ctrl-C 时不留无回复的孤儿用户轮
            self.memory_manager.stage_message("user", user_input)
            staged = True

            # 5. 调度智能体（实时显示智能体进度）
            orchestration_result = None
            # 真实编排器支持延迟记忆：偏好 / 行程要等整轮问答落库成功后再写
            # （与 Web ConversationRuntime 一致），墓碑否决 / 落库失败 / 取消
            # 的回合不能留下没有对话的幽灵记录。测试替身可能没有该参数，
            # 按签名探测后再传。
            defer_supported = False
            retry_cache_supported = False
            retry_deadline_supported = False
            user_query_supported = False
            try:
                parameters = inspect.signature(
                    self.orchestrator.reply
                ).parameters
                accepts_var_kwargs = any(
                    item.kind is inspect.Parameter.VAR_KEYWORD
                    for item in parameters.values()
                )
                defer_supported = "defer_memory" in parameters or accepts_var_kwargs
                # 本轮原话显式交给编排器（与 ConversationRuntime 一致）：
                # 缺省时编排器从短期窗口推导 user_query，共享 Redis 并发 /
                # 写失败回退影子时可能拿到别的回合提问
                user_query_supported = (
                    "user_query" in parameters or accepts_var_kwargs
                )
                # 整轮重试复用首轮已成功的子智能体结果（与 ConversationRuntime
                # 一致）：一次 429/5xx 不再把所有子智能体全部重跑、重复计费
                retry_cache_supported = (
                    "retry_cache" in parameters or accepts_var_kwargs
                )
                # 编排内的逐智能体重试 / 串行批次共享整轮预算截止时刻
                retry_deadline_supported = (
                    "retry_deadline" in parameters or accepts_var_kwargs
                )
            except (TypeError, ValueError):
                defer_supported = False
                retry_cache_supported = False
                retry_deadline_supported = False
                user_query_supported = False
            orchestration_retry_cache: dict[str, dict[str, Any]] = {}
            try:
                with self.console.status("正在调度智能体…", spinner="dots") as orchestration_status:

                    def on_progress(event: dict) -> None:
                        text = format_progress_event(event, self._get_agent_display_name)
                        if text:
                            orchestration_status.update(text)

                    def _reply_once():
                        options: dict[str, Any] = {"on_event": on_progress}
                        if user_query_supported:
                            options["user_query"] = user_input
                        if defer_supported:
                            options["defer_memory"] = True
                        if retry_cache_supported:
                            options["retry_cache"] = orchestration_retry_cache
                        if retry_deadline_supported and retry_deadline is not None:
                            options["retry_deadline"] = retry_deadline
                        return self.orchestrator.reply(intention_result, **options)

                    orchestration_result = await retry_with_backoff(
                        _reply_once,
                        max_retries=max_retries,
                        base_delay_sec=rc.get("retry_base_delay_sec", 1.0),
                        max_delay_sec=rc.get("retry_max_delay_sec", 30.0),
                        deadline_monotonic=retry_deadline,
                    )
                if self.circuit_breaker:
                    self.circuit_breaker.record_success()
                    probe_recorded = True
            except CircuitOpenError:
                raise
            except MemoryPersistenceError:
                # 记忆写盘失败与 LLM 健康无关，不计入熔断（与 ConversationRuntime 一致）
                raise
            except RetryBudgetExhausted:
                # 整轮重试预算耗尽不是 LLM 故障：不计入熔断
                raise
            except Exception:
                if self.circuit_breaker:
                    self.circuit_breaker.record_failure()
                    probe_recorded = True
                raise

            # 6. 解析执行结果（原逻辑不变）
            try:
                result_data = json.loads(orchestration_result.content)
            except json.JSONDecodeError:
                # 与意图解析失败 / 非对象结果 / Web ConversationRuntime 同
                # 口径：没有有效回答的回合不能把内部错误对象当助手回答
                # 落入长期记忆，管道模式也不能以 0 退出
                self._command_failed = True
                self.console.print(
                    "❌ 编排结果解析失败，请重试", style="bold red"
                )
                return
            # 同上：先转义孤立代理项，再做显示与落库
            result_data = sanitize_json(result_data)
            if not isinstance(result_data, dict):
                # 合法 JSON 但不是对象（如 "[]"）：后续 _display_results 的
                # 兜底分支仍会 .get()，异常逃到外层把回答变成 traceback。
                # 与 Web（ConversationRuntime）同口径按「格式错误」提示
                self._command_failed = True
                self.console.print(
                    "❌ 编排结果格式错误，请重试", style="bold red"
                )
                return

            # 管道模式（脚本 / CI）的退出码：所有被调度的智能体都失败时
            # 没有任何有效回答，不能与成功回合同样以 0 结束。部分成功
            # （任一 success / no_knowledge）不受影响
            results_list = (
                result_data.get("results")
                if isinstance(result_data, dict)
                else None
            )
            if (
                isinstance(result_data, dict)
                and result_data.get("status") == "partial_failure"
                and isinstance(results_list, list)
                and results_list
                and all(
                    isinstance(entry, dict) and entry.get("status") == "error"
                    for entry in results_list
                )
            ):
                self._command_failed = True

            # 7. 显示调用的智能体与最终结果（原逻辑不变）
            self._display_agents_called(result_data)
            self.console.print()
            self._display_results(result_data)

            # 8. 本次查询的 LLM 用量与耗时（模型层统一统计；含之前失败回合
            # 暂存未结算的用量）
            usage_delta = self._drain_unsettled_usage(
                self._usage_delta(usage_before)
            )
            elapsed = time.perf_counter() - start_time
            if usage_delta is not None:
                delta_calls = usage_delta["calls"]
                if delta_calls > 0:
                    self.console.print(
                        f"[dim]📊 本次调用 LLM {delta_calls} 次 · "
                        f"tokens {usage_delta['total_tokens']}"
                        f"（输入 {usage_delta['input_tokens']} / "
                        f"输出 {usage_delta['output_tokens']}）· "
                        f"总耗时 {elapsed:.1f}s[/dim]"
                    )

            # 9. 写入长期记忆（附带执行元数据，Web 端历史会话可回看执行路线）；
            # 用户消息的短期副本已在编排前暂存，这里只补长期记忆，避免重复
            meta = build_turn_meta(
                intention_data if isinstance(intention_data, dict) else {},
                result_data,
                usage=usage_delta,
                elapsed=elapsed,
                # 与 Web 同一口径：frontmatter 别名按注册器解析后再与
                # 编排结果匹配，历史执行路线不丢已执行步骤
                resolver=getattr(
                    getattr(self.orchestrator, "agent_registry", None),
                    "resolve_agent_name",
                    None,
                ),
            )
            committed = self.memory_manager.persist_turn(
                user_input,
                json.dumps(attach_turn_meta(result_data, meta), ensure_ascii=False),
            )
            if committed is False:
                # 会话已在面板 / 另一终端被删除（共享墓碑否决整轮）：本轮回
                # 答不会写入长期记忆，暂存的提问由 finally 回滚。必须明确
                # 提示——否则墓碑有效期内每轮都被静默丢弃，用户无感知
                self.console.print(
                    "\n[bold yellow]该会话已被删除（面板 / 其它终端），"
                    "本轮未写入长期记忆；请重新开始会话。[/bold yellow]"
                )
            else:
                # None（旧实现无返回值）按成功处理，与 ConversationRuntime 一致
                persisted = True
                usage_settled = True
                # 整轮已落库：现在才提交延迟的偏好 / 行程写入（墓碑否决 /
                # 落库失败 / 取消的回合不提交，避免幽灵记录）
                commit_deferred = getattr(
                    self.orchestrator, "commit_deferred_memory", None
                )
                if defer_supported and callable(commit_deferred):
                    # 落库后、提交前会话可能被其它进程 / 实例删除：复查共享
                    # 墓碑，删除后丢弃负载（不写带 session_id 的幽灵行程）
                    deleted = False
                    pending_cancel = False
                    deleted_check = getattr(
                        self.memory_manager, "session_deleted", None
                    )
                    if callable(deleted_check):
                        # force=True：一次瞬时 Redis 故障后的 60 秒失败冷却
                        # 不能让删除复查盲读放行，否则恢复后的共享墓碑被
                        # 忽略，本轮仍会写出幽灵行程 / 偏好
                        try:
                            deleted = await asyncio.to_thread(
                                deleted_check, force=True
                            )
                        except asyncio.CancelledError:
                            # 回合已落库、延迟提交尚未发生：取消（Ctrl-C）
                            # 不能静默丢弃偏好 / 行程负载——下一轮 reply 的
                            # 入口会清空暂存。先按「未删除」完成提交，再把
                            # 取消留给上层循环回到提示符
                            pending_cancel = True
                        except TypeError:
                            # 无 force 参数的测试替身 / 旧实现：退回无参调用
                            try:
                                deleted = await asyncio.to_thread(deleted_check)
                            except asyncio.CancelledError:
                                pending_cancel = True
                            except Exception:  # noqa: BLE001 - 状态不明按未删除
                                deleted = False
                        except Exception:  # noqa: BLE001 - 状态不明按未删除
                            deleted = False
                    if deleted:
                        discard = getattr(
                            self.orchestrator, "discard_deferred_memory", None
                        )
                        if callable(discard):
                            discard()
                    else:
                        failures: list[str] = []
                        try:
                            await commit_deferred()
                        except asyncio.CancelledError:
                            pending_cancel = True
                        except Exception:  # noqa: BLE001 - 逐条写入已吞异常，这里兜底
                            failures = ["偏好 / 行程"]
                        else:
                            # 编排层对逐条失败只记录不抛异常（超限 / 上限 /
                            # 单条写入失败），提交成功不代表偏好 / 行程真的
                            # 落库——与 Web 端 #957 同口径在回复后提示
                            failures = [
                                str(item).strip()
                                for item in (
                                    getattr(
                                        self.orchestrator,
                                        "_last_memory_write_failures",
                                        None,
                                    )
                                    or []
                                )
                                if str(item).strip()
                            ]
                        if failures:
                            from utils.result_formatter import preference_label

                            labels: list[str] = []
                            for item in failures:
                                label = (
                                    "行程"
                                    if item == "行程"
                                    else preference_label(item)
                                )
                                if label not in labels:
                                    labels.append(label)
                            self.console.print(
                                "[dim yellow]偏好 / 行程写入记忆失败（"
                                + _markup_safe("、".join(labels))
                                + "），可在面板核对或重试[/dim yellow]"
                            )
                        # 本轮落库行程与既有行程重叠：与 Web POST/PUT 保存
                        # 响应同口径提示（对话路径此前静默入库）
                        conflicts = [
                            item
                            for item in (
                                getattr(
                                    self.orchestrator,
                                    "_last_trip_conflicts",
                                    None,
                                )
                                or []
                            )
                            if isinstance(item, dict)
                        ]
                        if conflicts:
                            def _conflict_label(value: object) -> str:
                                return (
                                    str(value or "")
                                    .replace("\r", " ")
                                    .replace("\n", " ")
                                )

                            total = int(
                                getattr(
                                    self.orchestrator,
                                    "_last_trip_conflict_total",
                                    len(conflicts),
                                )
                                or len(conflicts)
                            )
                            routes = "、".join(
                                "#"
                                + _conflict_label(item.get("trip_id"))
                                + " "
                                + _conflict_label(item.get("destination"))
                                + "（"
                                + _conflict_label(item.get("start_date"))
                                + "~"
                                + _conflict_label(
                                    item.get("end_date")
                                    or item.get("start_date")
                                )
                                + "）"
                                for item in conflicts
                            )
                            more = (
                                f"等 {total} 条"
                                if total > len(conflicts)
                                else ""
                            )
                            self.console.print(
                                "[dim yellow]⚠️ 新保存的行程与"
                                + _markup_safe(more)
                                + "已有行程日期重叠："
                                + _markup_safe(routes)
                                + "（可在面板查看，必要时调整日期）[/dim yellow]"
                            )
                    if pending_cancel:
                        raise asyncio.CancelledError()
        finally:
            if staged and not persisted:
                rollback = getattr(self.memory_manager, "rollback_staged_message", None)
                if callable(rollback):
                    rollback(user_input)
            if not usage_settled:
                # 本轮用量没有写进任何持久化消息：并入下一轮成功回合展示与
                # _meta（落库失败 / 取消 / 编排失败都适用）
                self._accumulate_unsettled_usage(
                    usage_delta
                    if usage_delta is not None
                    else self._usage_delta(usage_before)
                )
            if self.circuit_breaker and not probe_recorded:
                self.circuit_breaker.release_probe()

    def _usage_delta(self, before: dict | None) -> dict | None:
        """本轮模型调用的用量增量（模型层统一统计）。"""
        after = (
            self.model.usage.snapshot() if hasattr(self.model, "usage") else None
        )
        if before is None or after is None:
            return None
        return {key: after[key] - before[key] for key in before}

    def _accumulate_unsettled_usage(self, usage: dict | None) -> None:
        """失败 / 未落库回合的用量记账：并入下一轮成功回合展示与 _meta。"""
        if not usage:
            return
        self._unsettled_usage = add_usage(
            getattr(self, "_unsettled_usage", None), usage
        )

    def _drain_unsettled_usage(self, usage: dict | None) -> dict | None:
        """把之前未结算的用量并入本轮用量并清空账目。"""
        pending = getattr(self, "_unsettled_usage", None)
        if not pending:
            return usage
        self._unsettled_usage = None
        return add_usage(pending, usage)

    def _display_agents_called(self, result_data: dict):
        """显示调用的智能体列表"""
        from utils.result_formatter import normalize_results

        # 与 _display_results 同一归一：对象 / 标量形状不能在这里先炸掉
        # （异常发生在落库与用量结算之前，整轮已完成的编排会被丢弃）
        results = normalize_results(result_data)
        if not results:
            return

        # 收集所有调用的智能体
        agents_called = []
        for result in results:
            agent_name = result.get("agent_name", "")
            status = result.get("status", "")

            display_name = self._get_agent_display_name(agent_name)
            duration = result.get("duration")
            suffix = f" {float(duration):.1f}s" if isinstance(duration, (int, float)) else ""

            # 根据状态添加标记
            if status == "success":
                agents_called.append(f"{display_name} ✓{suffix}")
            elif status == "error":
                agents_called.append(f"{display_name} ✗{suffix}")
            else:
                agents_called.append(f"{display_name} ?{suffix}")

        if agents_called:
            self.console.print()
            self.console.print(
                f"🤖 调用智能体: {_markup_safe(', '.join(agents_called))}",
                style="dim",
            )

    def _display_results(self, result_data: dict):
        """显示执行结果 - 确保永远有回复"""
        from utils.result_formatter import normalize_results

        if not isinstance(result_data, dict):
            # 防御：合法 JSON 但不是对象时（历史版本 / 注入的假编排）仍要
            # 走「没有结果」分支，不能让 .get() 抛 AttributeError
            result_data = {}

        self.console.print()

        # 获取结果列表（模型 / 旧编排可能把 results 返回成对象或标量：
        # 非列表时按无结果处理，不能让后续 result.get 在 REPL 里抛异常）
        results = normalize_results(result_data)

        if not results:
            # 情况1: 没有任何智能体被调用
            status = result_data.get("status", "unknown")
            if status == "no_agents":
                self.console.print("✓ 好的，我已记录下来。", style="green")
                self.console.print("\n💡 您可以继续补充信息，或者尝试：", style="dim")
                self.console.print("  • 规划行程：「帮我规划去北京的行程」", style="dim")
                self.console.print("  • 查询信息：「北京的天气怎么样」", style="dim")
                self.console.print("  • 问问题：「差旅标准是多少」", style="dim")
            else:
                self.console.print("未能获取有效结果，请重新描述您的需求。", style="yellow")
        else:
            # 情况2: 有智能体被调用，生成人性化回复
            has_output = self._generate_human_response(results)

            # 情况3: 智能体执行了但没有显示内容（兜底）
            if not has_output:
                self.console.print("✓ 已处理您的请求。", style="green")

        self.console.print()

    async def _get_long_term_summary(self, user_input: str = "") -> str:
        """
        生成长期记忆摘要，用于传递给IntentionAgent
        使用LLM总结历史聊天记录 + 结构化偏好

        Args:
            user_input: 用户输入，用于筛选相关历史行程

        Returns:
            格式化的长期记忆摘要
        """
        summary_parts = []

        # 1. 用户偏好信息（始终加载）。存储读取放到线程池：PostgreSQL 后端
        # 是同步网络往返，跑在事件循环线程上会让 Ctrl-C 长时间失效。
        prefs = await asyncio.to_thread(
            self.memory_manager.long_term.get_preference
        )
        if isinstance(prefs, dict) and prefs:
            # 与面板 / 导出 / Web 会话同一可见口径：PG 存量脏键与空值行
            # 不进 CLI 意图摘要（0 / False 仍是合法偏好）
            visible = visible_preferences(prefs)
            if visible:
                # 单值 / 总量预算与 Web 会话上下文同口径（500 / 4000）：
                # 偏好合法上限 200 类型 × 10000 字符，全量原样拼接约 2MB，
                # 每轮意图识别都会超上下文
                pref_lines = [
                    "【用户背景信息】（来自长期记忆，可用于推断缺失信息）"
                ]
                pref_lines.extend(preference_prompt_lines(visible))
                summary_parts.extend(pref_lines)

        # 2. 使用LLM总结历史聊天记录
        chat_summary = await self.memory_manager.get_long_term_summary_async(max_messages=50)
        if chat_summary:
            summary_parts.append("\n【历史会话总结】")
            # 摘要来自模型总结的会话历史（可能含第三方搜索 / RAG 文本），
            # 作为 system 记忆注入前中和结构标记
            summary_parts.append(neutralize_prompt_text(chat_summary))

        # 2.1 当前会话滚动摘要（与 Web _build_context 同口径）：长期总结
        # 排除了当前会话、意图上下文只带最近 5 轮原文，长会话更早的预算 /
        # 硬性约束会随窗口滑出；摘要覆盖最近 10 轮并跨窗口累积。测试 /
        # 自定义记忆实现不提供该方法时保持原行为
        recent_summary_getter = getattr(
            self.memory_manager, "get_recent_summary_async", None
        )
        if callable(recent_summary_getter):
            try:
                recent_summary = (
                    await recent_summary_getter(max_turns=10)
                ) or ""
            except Exception:  # noqa: BLE001 - 摘要失败只降级本轮上下文
                recent_summary = ""
            if recent_summary:
                summary_parts.append("\n【最近对话摘要】")
                summary_parts.append(
                    neutralize_prompt_text(recent_summary)
                )

        # 3. 智能筛选相关历史行程（同为同步存储读取，放线程池避免阻塞循环）
        all_trips = await asyncio.to_thread(
            self.memory_manager.long_term.get_trip_history, None
        )
        if all_trips and _trip_sort_key is not None:
            # 与 Web 摘要窗口同口径：按出发日期升序，最近行程在尾部
            # （存储层按插入 / id 升序返回，头部是最旧行程）
            all_trips = sorted(all_trips, key=_trip_sort_key)
        if all_trips:
            # 筛选相关的行程（地点匹配）
            relevant_trips = []
            other_trips = []

            for trip in all_trips:
                origin = str(trip.get("origin") or "")
                destination = str(trip.get("destination") or "")

                # 如果用户输入提到了这个行程的地点，标记为相关
                if (origin and origin in user_input) or (destination and destination in user_input):
                    relevant_trips.append(trip)
                else:
                    other_trips.append(trip)

            # 优先显示相关的，再补充最近的（排序后尾部是最新行程）
            trips_to_show = relevant_trips[-2:] + other_trips[-1:]  # 2条相关 + 1条最近

            if trips_to_show:
                summary_parts.append("\n【历史行程】")

                def _trip_text(value: object) -> str:
                    # 行程字段可经备份导入写入外部内容：中和结构标记并
                    # 压成单行，避免在 system 记忆里伪造段落
                    return " ".join(neutralize_prompt_text(value).split())

                for i, trip in enumerate(trips_to_show[:3], 1):
                    origin = _trip_text(trip.get("origin", "未知"))
                    destination = _trip_text(trip.get("destination", "未知"))
                    start_date = _trip_text(trip.get("start_date", ""))
                    purpose = _trip_text(trip.get("purpose", ""))

                    # 标记相关性
                    relevance_mark = "✦ " if trip in relevant_trips else ""
                    summary_parts.append(
                        f"{i}. {relevance_mark}{origin} → {destination} ({start_date}) - {purpose}"
                    )

        return "\n".join(summary_parts) if summary_parts else ""

    @staticmethod
    def _format_result_value(value: object) -> str:
        """结果字段的展示文本：列表「、」拼接、字典 JSON，其余 str。"""
        if isinstance(value, (list, tuple)):
            items = [
                _pref_display_item(item)
                for item in value
                if not (
                    item is None
                    or (isinstance(item, str) and not item.strip())
                )
            ]
            return "、".join(items) or "—"
        if isinstance(value, dict):
            import json as _json

            return _json.dumps(value, ensure_ascii=False)
        return str(value)

    def _print_plan_validation_warning(self, data: dict) -> None:
        """行程校验未通过时当场提示（与 Web 实时回复 / 历史渲染同一渲染器）：
        只在重看历史时才出现警告会让用户按不合约束的行程执行。

        行程规划结果顶层的 missing_info 同样在这里提示：只调度行程规划的
        轮次里，模型给出的补充信息不能在所有出口丢失。"""
        from utils.result_formatter import (
            _render_plan_validation_warning,
            normalize_missing_items,
        )

        nested = data.get("data")
        nested = nested if isinstance(nested, dict) else {}
        validation = data.get("validation") or nested.get("validation")
        warning = _render_plan_validation_warning(validation)
        if warning.strip():
            self.console.print()
            for line in warning.strip().splitlines():
                text = line[4:] if line.startswith("### ") else line
                self.console.print(_markup_safe(text), style="yellow")
        missing_items = normalize_missing_items(
            data.get("missing_info") or nested.get("missing_info") or []
        )
        if missing_items:
            self.console.print()
            self.console.print(
                f"💡 还需要补充: {_field_safe(', '.join(missing_items))}",
                style="yellow",
            )

    def _generate_human_response(self, results: list) -> bool:
        """
        根据结果生成人性化的回复
        """
        has_output = False

        for result in results:
            if not isinstance(result, dict):
                continue
            agent_name = result.get("agent_name", "")
            status = result.get("status", "")
            raw_data = result.get("data", {})
            # 与 Web / 历史渲染同口径：非 dict 载荷（字符串答案）包成
            # {"result": ...}，交给通用兜底打印正文，不再静默显示「已完成」
            data = raw_data if isinstance(raw_data, dict) else {"result": raw_data}
            current_agent_shown = False  # 标记当前Agent是否有内容展示

            # 处理失败的智能体
            if status == "error":
                # 聚合结果条目上的 message 携带真实原因（query-info 等把错误
                # 嵌套在 data.results 里，_run_agent 已提取到条目 message），
                # 与 Web / 历史渲染同一取值顺序
                error_msg = (
                    data.get("error")
                    or data.get("message")
                    or result.get("message")
                    or "未知错误"
                )
                agent_display_name = self._get_agent_display_name(agent_name)
                self.console.print(
                    f"❌ {_markup_safe(str(agent_display_name))}执行失败: {_markup_safe(str(error_msg))}",
                    style="red",
                )
                has_output = True
                continue

            # 只处理成功的智能体 (RAG 的 no_knowledge 视为一种特殊的成功/提示)
            if status != "success" and not (agent_name == "rag_knowledge" and status == "no_knowledge"):
                continue

            # --- 特定 Agent 处理 ---

            # 行程规划
            if agent_name == "itinerary_planning":
                itinerary = data.get("itinerary")
                # 增强：支持从 data.data.itinerary 获取
                if not itinerary and "data" in data and isinstance(data["data"], dict):
                    itinerary = data["data"].get("itinerary")

                if isinstance(itinerary, str) and itinerary.strip():
                    # 模型可能直接返回一段文字行程
                    self.console.print()
                    self.console.print("✈️  [bold cyan]行程规划[/bold cyan]")
                    self.console.print(_markup_safe(itinerary))
                    self._print_plan_validation_warning(data)
                    current_agent_shown = True
                elif itinerary and not isinstance(itinerary, dict):
                    self.console.print()
                    self.console.print("✈️  [bold cyan]行程规划[/bold cyan]")
                    self.console.print(_markup_safe(str(itinerary)))
                    self._print_plan_validation_warning(data)
                    current_agent_shown = True
                elif itinerary:
                    title = _markup_safe(str(itinerary.get("title") or "行程规划"))
                    self.console.print()
                    self.console.print(f"✈️  [bold cyan]{title}[/bold cyan]")
                    # 与共享渲染器同口径：duration 为 null / 缺省时省略，
                    # 不能打印「时长: None」
                    duration = itinerary.get("duration")
                    if duration:
                        self.console.print(
                            f"时长: {_markup_safe(str(duration))}"
                        )
                    route = itinerary.get("route")
                    if route:
                        self.console.print(
                            f"路线: {_markup_safe(self._format_result_value(route))}"
                        )
                    self.console.print()

                    # 与共享渲染器同一归一：字典形态 daily_plans 保留日键并按
                    # 日历序展示（此前只取 values()，全部显示「第 ? 天」）
                    from utils.itinerary_validation import (
                        RENDER_ACTIVITY_KEYS,
                        day_activities,
                    )
                    from utils.result_formatter import ordered_daily_plans

                    for _key, day_plan in ordered_daily_plans(itinerary):
                        if not isinstance(day_plan, dict):
                            self.console.print(_markup_safe(str(day_plan)))
                            continue
                        day = day_plan.get("day")
                        # 与 Web / 历史同一口径：缺失或 null 显示「第 ? 天」，
                        # 不能伪造「第 1 天」或输出「第 None 天」
                        day_num = "?" if day is None else _markup_safe(str(day))
                        heading = f"第 {day_num} 天"
                        date_text = str(day_plan.get("date") or "").strip()
                        city_text = str(day_plan.get("city") or "").strip()
                        extra = " · ".join(
                            text for text in (date_text, city_text) if text
                        )
                        if extra:
                            heading += f"（{_markup_safe(extra)}）"
                        self.console.print(f"[bold yellow]{heading}[/bold yellow]")
                        theme = str(day_plan.get("theme") or "").strip()
                        if theme:
                            self.console.print(
                                f"  主题: {_markup_safe(theme)}"
                            )

                        # 与校验层同一归一：activities / schedule / 安排 /
                        # 计划 / time_slots 与时间区间键字典都要渲染，否则
                        # 校验通过的行在 CLI 只显示「第 N 天」空标题
                        activities = day_activities(
                            day_plan, RENDER_ACTIVITY_KEYS, keep_raw=True
                        )
                        for slot in activities:
                            if not isinstance(slot, dict):
                                self.console.print(_markup_safe(str(slot)))
                                continue
                            time_text = _markup_safe(str(slot.get("time") or ""))
                            activity = _markup_safe(
                                str(
                                    slot.get("activity")
                                    or slot.get("location")
                                    or slot.get("title")
                                    or slot.get("name")
                                    or slot.get("place")
                                    or ""
                                )
                            )
                            description = slot.get("description", "")
                            transport = slot.get("transport", "")

                            self.console.print(f"  {time_text} - {activity}")
                            if description:
                                self.console.print(
                                    f"    {_markup_safe(str(description))}", style="dim"
                                )
                            if transport:
                                self.console.print(
                                    f"    🚇 {_markup_safe(str(transport))}", style="dim"
                                )

                        # 餐食建议
                        meals = day_plan.get("meals") or {}
                        if meals and not isinstance(meals, dict):
                            # 模型偶尔把餐食写成列表 / 字符串：按原文展示，
                            # 不能整块丢弃
                            self.console.print(
                                f"  🍽️ {_markup_safe(self._format_result_value(meals))}",
                                style="dim",
                            )
                            meals = {}
                        if meals:
                            self.console.print()
                            if meals.get("lunch"):
                                self.console.print(
                                    f"  🍜 {_markup_safe(str(meals['lunch']))}", style="dim"
                                )
                            if meals.get("dinner"):
                                self.console.print(
                                    f"  🍽️  {_markup_safe(str(meals['dinner']))}", style="dim"
                                )
                        self.console.print()

                    # 注意事项
                    notes = itinerary.get("notes") or []
                    if isinstance(notes, str):
                        notes = [notes]
                    elif isinstance(notes, dict):
                        notes = [self._format_result_value(notes)]
                    if not isinstance(notes, list):
                        notes = []
                    if notes:
                        self.console.print("[bold]📌 注意事项[/bold]")
                        for note in notes:
                            self.console.print(f"  • {_markup_safe(str(note))}")
                    budget = itinerary.get("estimated_budget")
                    if budget:
                        self.console.print(
                            "[bold]预估预算[/bold]: "
                            f"{_markup_safe(self._format_result_value(budget))}"
                        )
                    self._print_plan_validation_warning(data)
                    current_agent_shown = True

            # 偏好管理
            elif agent_name == "preference":
                nested = data.get("data")
                nested = nested if isinstance(nested, dict) else {}
                raw_prefs = data.get("preferences")
                # 增强：支持从 data.data.preferences 获取
                if not raw_prefs:
                    raw_prefs = nested.get("preferences")
                if isinstance(raw_prefs, dict) and "preferences" not in raw_prefs:
                    # 旧版偏好智能体返回 {type: value} 字典：转成条目列表，
                    # 否则回显为空、和实际已落库的内容不一致
                    raw_prefs = {
                        "preferences": [
                            {"type": key, "value": value}
                            for key, value in raw_prefs.items()
                        ]
                    }

                if isinstance(raw_prefs, dict):
                    prefs_list = raw_prefs.get("preferences", [])
                else:
                    prefs_list = raw_prefs if isinstance(raw_prefs, list) else []
                if not isinstance(prefs_list, list):
                    # 模型可能把 preferences 返回成对象 / 标量：按无条目处理，
                    # 不能让列表推导在 REPL 里抛 TypeError
                    prefs_list = []
                # 模型可能返回字符串 / null 等非对象条目，或把 type 返回成
                # 对象 / 数组 / 含 "/" 的键：落库路径（orchestration_agent）
                # 只接受可管理的字符串 type，这里同一口径过滤——否则回显
                # 宣称「已更新」而长期记忆实际没有写入
                prefs_items = [
                    item
                    for item in prefs_list
                    if isinstance(item, dict)
                    and is_manageable_pref_type(item.get("type"))
                    # 说明性键（note / status / message 等）不会落库：
                    # 与落库路径 / Web 渲染器同一口径，不能回显「已更新」
                    and str(item.get("type") or "").strip()
                    not in EXPLANATORY_PREF_KEYS
                    # 空值 = 未设置，不会被写入（清空请用删除）
                    and has_preference_value(item.get("value"))
                    # 与落库路径 / Web 渲染器同口径：超限 / 畸形的值不会
                    # 真正写入，不能先回显「已更新」
                    and preference_value_problem(item.get("value")) is None
                ]

                if prefs_items:
                    self.console.print("✓ [bold green]已更新您的偏好设置[/bold green]")
                    type_names = {
                        "home_location": "常驻地",
                        "transportation_preference": "交通偏好",
                        "hotel_brands": "酒店偏好",
                        "airlines": "航空公司偏好",
                        "seat_preference": "座位偏好",
                        "meal_preference": "餐食偏好",
                        "food_preference": "美食偏好",
                        "budget_level": "预算等级"
                    }
                    for pref in prefs_items:
                        pref_type = pref.get("type", "")
                        pref_value = pref.get("value", "")
                        action = str(pref.get("action", "replace")).lower()
                        display_type = type_names.get(pref_type, pref_type)
                        # 与落库路径（orchestration_agent）和 Web 渲染器同一
                        # 口径：Append / add / 追加 都表示追加而不是覆盖
                        action_text = (
                            "追加"
                            if action in {"append", "add", "追加"}
                            else "设置为"
                        )
                        self.console.print(
                            f"  • {_field_safe(str(display_type))} {action_text} "
                            f"[cyan]{_field_safe(self._format_result_value(pref_value))}"
                            "[/cyan]"
                        )
                    current_agent_shown = True
                    has_itinerary = any(r.get("agent_name") == "itinerary_planning" for r in results)
                    if not has_itinerary:
                        self.console.print("\n💡 下次规划行程时会参考这些偏好。", style="dim")
                else:
                    # 检查是否有错误信息
                    err = data.get("error", "")
                    if err:
                        self.console.print(f"偏好未保存: {_markup_safe(str(err))}", style="yellow")
                        current_agent_shown = True
                    # 如果只是没提取到，可能就是没偏好，不强求显示，交给兜底逻辑

            # 事项收集
            elif agent_name == "event_collection":
                # 增强：支持从 data.data 获取（data.data 非对象时按空处理，
                # 否则 .get 抛 AttributeError 让整轮回答丢失）
                nested = data.get("data")
                nested = nested if isinstance(nested, dict) else {}
                origin = data.get("origin") or nested.get("origin")
                destination = data.get("destination") or nested.get("destination")
                start_date = data.get("start_date") or nested.get("start_date")
                end_date = data.get("end_date") or nested.get("end_date")
                trip_purpose = data.get("trip_purpose") or nested.get("trip_purpose")
                missing_info = data.get("missing_info") or nested.get("missing_info") or []

                from utils.agent_names import canonical_agent_name

                def _has_rendered_itinerary() -> bool:
                    """本轮是否有可渲染的成功行程（失败 / 空行程不抑制事项回显）。"""
                    for item in results:
                        if not isinstance(item, dict):
                            continue
                        if (
                            canonical_agent_name(
                                str(item.get("agent_name") or "")
                            )
                            != "itinerary_planning"
                            or item.get("status") != "success"
                        ):
                            continue
                        item_data = item.get("data")
                        if not isinstance(item_data, dict):
                            continue
                        itinerary = item_data.get("itinerary")
                        if not itinerary and isinstance(item_data.get("data"), dict):
                            itinerary = item_data["data"].get("itinerary")
                        if itinerary:
                            return True
                    return False

                info_shown = False
                # 与 Web / 历史渲染同口径：任一实质字段存在就回显（仅有
                # 出行目的 / 日期时不能整块隐藏）；只有真正成功的行程
                # 会取代这份摘要，规划失败时用户仍需核对已收集的实体
                if not _has_rendered_itinerary():
                    collected = [
                        ("出发地", origin),
                        ("目的地", destination),
                        ("出发日期", start_date),
                        ("返程日期", end_date),
                        ("出行目的", trip_purpose),
                    ]
                    collected = [
                        (label, value) for label, value in collected if value
                    ]
                    if collected:
                        self.console.print("✓ [bold green]已收集行程信息[/bold green]")
                        for label, value in collected:
                            self.console.print(
                                f"  • {label}: [cyan]"
                                f"{_field_safe(self._format_result_value(value))}[/cyan]"
                            )
                        info_shown = True

                if missing_info:
                    # 与 Web 渲染同一归一：null / 数字条目不显示成
                    # "None" / "123"（dict 条目取 field/name/description）
                    from utils.result_formatter import normalize_missing_items

                    missing_items = normalize_missing_items(missing_info)
                    if missing_items:
                        self.console.print()
                        self.console.print(
                            f"💡 还需要补充: {_field_safe(', '.join(missing_items))}",
                            style="yellow",
                        )
                        info_shown = True

                if info_shown:
                    current_agent_shown = True

            # 信息查询
            elif agent_name == "information_query":
                query_results = data.get("results")
                if not query_results and "data" in data and isinstance(data["data"], dict):
                    query_results = data["data"].get("results")
                if not query_results:
                    query_results = data # 兜底：data 本身就是 results

                if not isinstance(query_results, dict):
                    query_results = {}

                summary = query_results.get("summary", "")
                sources = query_results.get("sources", []) or []
                if not isinstance(sources, list):
                    sources = []
                message = query_results.get("message", "")
                error = query_results.get("error", "")

                if summary:
                    self.console.print()
                    self.console.print(_markup_safe(str(summary)))
                    current_agent_shown = True
                elif message:
                    self.console.print()
                    self.console.print(_markup_safe(str(message)), style="dim")
                    current_agent_shown = True
                elif error:
                    self.console.print()
                    self.console.print(_markup_safe(str(error)), style="yellow")
                    current_agent_shown = True

                if sources:
                    self.console.print("\n[bold]参考来源[/bold]")
                    for i, source in enumerate(sources[:3], 1):
                        url = source.get("url", "") if isinstance(source, dict) else str(source)
                        self.console.print(f"  {i}. {_markup_safe(str(url))}", style="dim")
                    current_agent_shown = True

            # RAG知识库查询
            elif agent_name == "rag_knowledge":
                answer = data.get("answer")
                if not answer and "data" in data and isinstance(data["data"], dict):
                    answer = data["data"].get("answer")
                
                # 增强：也查找 content（data["data"] 可能是字符串 / null：
                # 与上方 answer 分支同口径先做 isinstance 守卫）
                if not answer:
                    nested = data.get("data")
                    answer = data.get("content") or (
                        nested.get("content")
                        if isinstance(nested, dict)
                        else None
                    )

                # 深度清洗
                if isinstance(answer, dict):
                    answer = answer.get("answer", str(answer))
                
                if isinstance(answer, str) and answer.strip().startswith("{") and answer.strip().endswith("}"):
                    try:
                        import json
                        json_obj = json.loads(answer)
                        if isinstance(json_obj, dict) and "answer" in json_obj:
                            answer = json_obj["answer"]
                    except Exception:
                        pass

                if answer:
                    self.console.print()
                    self.console.print(_markup_safe(str(answer)))
                    current_agent_shown = True

                # 参考来源 / 参考片段：与 Web / 历史 / 导出的 Markdown
                # 渲染共用同一收集口径，终端主路径也能看到知识溯源
                from utils.result_formatter import rag_source_extracts
                source_data = data if isinstance(data, dict) else {}
                if not source_data.get("retrieved_documents"):
                    nested_data = source_data.get("data")
                    if isinstance(nested_data, dict):
                        source_data = nested_data
                doc_names, snippets = rag_source_extracts(source_data)
                if doc_names:
                    self.console.print("\n[bold]参考来源[/bold]")
                    for doc_name in doc_names:
                        self.console.print(f"  {_markup_safe(doc_name)}", style="dim")
                    current_agent_shown = True
                if snippets:
                    self.console.print("\n[bold]参考片段[/bold]")
                    for snippet in snippets:
                        self.console.print(f"  > {_markup_safe(snippet)}", style="dim")
                    current_agent_shown = True

            # 记忆查询
            elif agent_name == "memory_query":
                query_result = data.get("answer") or data.get("result") or data.get("content")
                if not query_result and "data" in data and isinstance(data["data"], dict):
                    inner = data["data"]
                    query_result = inner.get("answer") or inner.get("result") or inner.get("content")

                if query_result:
                    self.console.print()
                    self.console.print(_markup_safe(str(query_result)))
                    current_agent_shown = True

            # --- 通用兜底 (如果特定逻辑未生效) ---
            if not current_agent_shown:
                # 尝试查找通用字段
                common_keys = [
                    "answer",
                    "content",
                    "result",
                    "message",
                    "summary",
                    "text",
                    "description",
                    # orchestration 把非 JSON 技能输出包成 {"output": ...}：
                    # 缺这个键时只显示「✓ X已完成」、正文被丢弃
                    "output",
                    # 六个简单技能文档化的结果键（answer 缺失的外部技能包 /
                    # 人工修过的记录仍能取出正文；仅在其它键全部缺失时生效）
                    "budget_advice",
                    "packing_list",
                    "checklist",
                    "transport_advice",
                    "safety_tips",
                    "trip_notes",
                ]
                fallback_content = ""
                
                # 扁平查找
                for k in common_keys:
                    if k in data and isinstance(data[k], str) and data[k].strip():
                        fallback_content = data[k]
                        break
                
                # 嵌套查找 data.data
                if not fallback_content and "data" in data and isinstance(data["data"], dict):
                    for k in common_keys:
                        if k in data["data"] and isinstance(data["data"][k], str) and data["data"][k].strip():
                            fallback_content = data["data"][k]
                            break

                if fallback_content:
                    self.console.print()
                    self.console.print(_markup_safe(str(fallback_content)))
                    current_agent_shown = True
                else:
                    # 实在啥也没有，打印个成功标记，避免完全静默
                    agent_display_name = self._get_agent_display_name(agent_name)
                    self.console.print(
                        f"✓ {_terminal_safe(agent_display_name)}已完成",
                        style="green",
                    )
                    current_agent_shown = True

            if current_agent_shown:
                has_output = True

        return has_output

    def _get_agent_display_name(self, agent_name: str) -> str:
        """获取智能体的显示名称（与 Web / 历史渲染共用一份映射）。"""
        from utils.result_formatter import display_name

        return display_name(agent_name)

    async def show_status(self):
        """显示当前状态"""
        # 其它进程（Web 面板 / CLI）可能刚写入：先重载 JSON 快照；
        # 文件在 REPL 长驻期间被隔离时提示并中止，不能把空快照当现状
        if not self._reload_long_term_checked():
            return
        # 记忆统计：PostgreSQL 后端是同步网络往返，跑在事件循环线程上会让
        # Ctrl-C 长时间失效（与对话路径 / 长期摘要同口径，见 process_query）
        full_context = await asyncio.to_thread(
            self.memory_manager.get_full_context
        )
        short_term_stats = full_context["short_term"]["statistics"]
        long_term_stats = full_context["long_term"]["statistics"]

        memory_table = Table(title="记忆状态", show_header=True, header_style="bold magenta")
        memory_table.add_column("类型", style="cyan")
        memory_table.add_column("状态", style="white")

        memory_table.add_row(
            "短期记忆",
            f"{short_term_stats['total_messages']} 条消息"
        )
        memory_table.add_row(
            "长期记忆",
            f"{long_term_stats['total_trips']} 次行程"
        )
        memory_table.add_row(
            "已加载智能体",
            f"{len(self._agent_cache)} 个"
        )
        usage = getattr(self.model, "usage", None)
        if usage is not None:
            memory_table.add_row(
                "本次会话 LLM 用量",
                f"{usage.calls} 次调用 · tokens {usage.total_tokens}"
                f"（输入 {usage.input_tokens} / 输出 {usage.output_tokens}）"
            )

        self.console.print(memory_table)
        self.console.print()

        # 历史对话（Redis 短期记忆同样是同步网络往返，移出事件循环线程）
        recent_messages = await asyncio.to_thread(
            self.memory_manager.short_term.get_recent_context, n_turns=5
        )
        if recent_messages:
            dialogue_table = Table(title="最近对话 (最多5轮)", show_header=True, header_style="bold cyan")
            dialogue_table.add_column("角色", style="cyan", width=8)
            dialogue_table.add_column("内容", style="white", width=60)
            dialogue_table.add_column("时间", style="dim", width=12)

            from utils.stored_message import render_stored_message

            for msg in recent_messages:
                role_name = "👤 用户" if msg["role"] == "user" else "🤖 助手"
                content = (
                    str(msg.get("content", ""))
                    if msg.get("role") == "user"
                    else render_stored_message(msg)
                )

                # 截断过长的内容
                if len(content) > 100:
                    content = content[:100] + "..."

                # 格式化时间：与 sessions / session-show 同一稳健解析
                # （3.10 不接受 Z / +0800 / 基本格式）；aware 值先换算本地
                # 时区，不能把 UTC 墙钟原样显示成东八区时刻
                timestamp = msg.get("timestamp", "")
                time_str = ""
                if timestamp:
                    from utils.timestamps import parse_iso_datetime

                    try:
                        dt = parse_iso_datetime(str(timestamp))
                        if dt is not None:
                            if dt.tzinfo is not None:
                                dt = dt.astimezone()
                            time_str = dt.strftime("%H:%M:%S")
                    except (OverflowError, OSError, ValueError):
                        time_str = ""

                dialogue_table.add_row(
                    _table_cell(role_name),
                    # 消息内容可以是多行（Web 多行输入 / 助手多行回答）：固定
                    # 列宽的表格必须单行化，否则一条消息会拆成多行、后续列错位
                    _table_cell(content),
                    _table_cell(time_str),
                )

            self.console.print(dialogue_table)
            self.console.print()

    async def run_health_check(self):
        """在会话内执行健康检查并显示熔断器状态"""
        if self.circuit_breaker:
            status = self.circuit_breaker.get_status()
            self.console.print(f"[bold]熔断器[/bold]: {status['state']}", style="cyan")
        ok, msg = await check_llm_health(
            base_url=LLM_CONFIG["base_url"],
            api_key=LLM_CONFIG["api_key"],
            model_name=LLM_CONFIG["model_name"],
            timeout_sec=RESILIENCE_CONFIG.get("health_check_timeout_sec", 10.0),
        )
        if ok:
            self.console.print("LLM 服务: [green]正常[/green]", style="bold")
        else:
            # 管道 / 脚本模式下与 `cli.py health` 同口径：探测失败要反映
            # 到退出码，而不是只打印一行红字
            self._command_failed = True
            self.console.print(
                f"LLM 服务: [red]不可用[/red] - {_markup_safe(str(msg))}",
                style="bold",
            )
        self.console.print()

    async def run_doctor(self):
        """在会话内执行环境自检。

        检查项：Python 版本 / 依赖 / 密钥 / 版本一致性 / 技能目录 /
        数据目录 / 记忆存储 / 嵌入模型 / 知识库 / 连通性。
        """
        from utils.doctor import (
            build_report_table,
            has_failures,
            run_doctor,
            summarize,
        )

        results = await run_doctor(include_network=bool(LLM_CONFIG["api_key"]))
        if has_failures(results):
            # 与 `cli.py doctor` 独立命令同口径（失败项 → 退出码 1）
            self._command_failed = True
        self.console.print(build_report_table(results))
        text, style = summarize(results)
        self.console.print(text, style=style)
        self.console.print()

    async def show_history(self):
        """显示历史行程（最近 10 条，按出发日期新→旧）"""
        if not self._reload_long_term_checked():
            return
        long_term = self.memory_manager.long_term

        def _fetch_history():
            # 存储按插入序保存，备份恢复会把旧行程追加到表尾：按插入序截尾
            # 展示的会是旧行程、真实近期行程被挤出窗口（/api/status 与跨会话
            # 摘要同款修复）。优先走按出发日期取数的存储方法；测试替身没有
            # 该方法时退回全量取数再按日期排序
            by_date = getattr(long_term, "get_recent_trips_by_date", None)
            if callable(by_date):
                history = by_date(10)
            elif _trip_sort_key is not None:
                try:
                    everything = long_term.get_trip_history(limit=None)
                except TypeError:
                    # 测试替身可能只实现单参形态（get_trip_history(n)）
                    everything = long_term.get_trip_history(10)
                history = sorted(
                    (
                        trip
                        for trip in everything
                        if isinstance(trip, dict)
                    ),
                    key=_trip_sort_key,
                )[-10:]
            else:
                history = long_term.get_trip_history(10)
            if _trip_sort_key is not None:
                history = sorted(history, key=_trip_sort_key, reverse=True)
            return history

        # PostgreSQL 后端是同步网络往返：读取移出事件循环线程，慢库 / 半开
        # 连接时 Ctrl-C 仍能送达（否则整个 REPL 冻结数秒到一分钟）
        history = await asyncio.to_thread(_fetch_history)

        if not history:
            self.console.print("暂无历史行程", style="yellow")
            return

        table = Table(
            title="历史行程（最近 10 条，最近在前）",
            show_header=True,
            header_style="bold magenta",
        )
        table.add_column("ID", style="cyan")
        table.add_column("出发地", style="white")
        table.add_column("目的地", style="white")
        table.add_column("日期", style="white")
        table.add_column("目的", style="white")

        for trip in history:
            # Table 单元格按 markup 解析：存储内容里的 ESC 序列（OSC 52 /
            # OSC 8）必须剥掉，`[/x]` 之类的文本还必须转义——否则 Rich 抛
            # MarkupError 崩溃或渲染出伪造链接。PostgreSQL 存量行未写的
            # 字段是 NULL（键存在、值为 None），需与 trips 列表同口径兜底
            table.add_row(
                _table_cell(trip.get("trip_id", "")),
                _table_cell(trip.get("origin") or "—"),
                _table_cell(trip.get("destination") or "—"),
                _table_cell(trip.get("start_date") or "—"),
                _table_cell(trip.get("purpose") or "出行"),
            )

        self.console.print(table)

    async def show_preferences(self):
        """显示用户偏好"""
        if not self._reload_long_term_checked():
            return
        from utils.result_formatter import preference_label

        # PostgreSQL 后端是同步网络往返：读取移出事件循环线程
        prefs = await asyncio.to_thread(
            self.memory_manager.long_term.get_preference
        )
        visible = visible_preferences(prefs)
        if not visible:
            # 空账号只打印一张零数据表格会让用户分不清「没有偏好」与
            # 「命令失败」；与一次性命令 preferences-list 的空态同口径
            self.console.print("还没有偏好记录", style="dim")
            return

        table = Table(title="用户偏好", show_header=True, header_style="bold magenta")
        table.add_column("类型", style="cyan")
        table.add_column("值", style="white")

        for key, value in visible.items():
            # 0 / False 是合法偏好值（预算为 0、不要靠窗）：真值判断会把
            # 整行藏掉，与 standalone preferences 和 Web 面板不一致；
            # 类型名与取值渲染也复用一次性命令的口径（中文标签、是 / 否），
            # 同一命令两个入口不能给出不同格式
            table.add_row(
                _table_cell(preference_label(key)),
                _table_cell(_preference_value_text(value)),
            )

        self.console.print(table)

    def export_memory(self):
        """把当前用户的长期记忆导出为 JSON 与 Markdown（exports/ 目录）"""
        from datetime import datetime

        from context.storage import create_long_term_memory
        from utils.exporter import export_files, write_export_files

        # strict：PostgreSQL 配置但不可用时，user-export 与 /api/export 都会
        # 明确拒绝；交互式导出不能静默导出空 / 过期的回退 JSON 并宣称成功
        try:
            store = create_long_term_memory(
                self.user_id, str(default_data_root() / "memory"), strict=True
            )
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            self._command_failed = True
            self.console.print(
                f"[red]导出中止：{_markup_safe(exc)}[/red]"
            )
            return
        try:
            # 与 standalone user-export / Web 同口径：走统一隔离门禁。
            # 标记损坏且无可用备份（或备份待完成）时不能把隔离标记文件
            # 本身当备份路径展示，也不能把空快照当作成功备份写出
            marker = _interactive_quarantine_marker(store)
            if marker:
                self._command_failed = True
                if marker == _QUARANTINE_NO_BACKUP_DISPLAY:
                    self.console.print(
                        "[red]导出中止：记忆文件损坏且未找到可用隔离备份"
                        "（标记损坏或备份已被清理），请稍后重试或联系维护"
                        "（当前会导出空快照）[/red]"
                    )
                elif marker == _QUARANTINE_PENDING_DISPLAY:
                    self.console.print(
                        "[red]导出中止：记忆文件损坏且隔离备份尚未完成"
                        "（文件可能被占用），请稍后重试或联系维护"
                        "（当前会导出空快照）[/red]"
                    )
                else:
                    self.console.print(
                        "[red]导出中止：记忆文件损坏，已隔离备份到 "
                        f"{_markup_safe(marker)}（当前会导出空快照）[/red]"
                    )
                return
            snapshot = getattr(store, "export_snapshot", None)
            if callable(snapshot):
                sections = snapshot()
            else:  # pragma: no cover - 未知后端
                sections = {
                    "preferences": store.get_preference(),
                    "trip_history": store.get_trip_history(limit=None),
                    "chat_history": store.get_chat_history(),
                    "session_titles": store.get_session_titles(),
                    "pinned_sessions": store.get_pinned_sessions(),
                    "archived_sessions": store.get_archived_sessions(),
                    "statistics": store.get_statistics(),
                }
        except Exception as exc:  # noqa: BLE001 - 读取失败直接展示原因
            self._command_failed = True
            self.console.print(
                f"[red]导出中止：{_markup_safe(exc)}[/red]"
            )
            return
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()
        data = {
            "user_id": self.user_id,
            "session_id": getattr(self.memory_manager, "session_id", "") or "",
            "exported_at": datetime.now().isoformat(),
            **sections,
        }
        # 与 user-export / Web /api/export 同一可见偏好口径：隐形 / 空值
        # 偏好不计入导出上限预检（恢复时必被跳过）
        prefs = data.get("preferences")
        if isinstance(prefs, dict):
            data["preferences"] = visible_preferences(prefs)
        # 与 user-export 的落盘口径一致：导出文件固定 LF（newline="\n"），
        # 体积轴按 LF 估算，不再按平台 CRLF 高估
        # 与 user-export / Web /api/export 同一口径：除原始文件形状外还要按
        # 「恢复到新账号后的导出形状」复核（时间戳归一 32 字符、补行程编号、
        # 重算统计）——只看原始字节会写出导入端必然拒绝的备份（#929 只迁移了
        # standalone 与 Web，交互菜单路径遗漏）
        from utils.user_import import export_backup_limit_problem

        prepared: dict[str, Any] = {}
        problem = export_backup_limit_problem(data, prepared_out=prepared)
        if problem:
            self._command_failed = True
            self.console.print(
                f"[red]导出中止：{problem}（该文件将无法再导入恢复，"
                "请先清理部分旧会话 / 行程后重试）[/red]"
            )
            return
        # 体积预检已序列化过一次：直接写同一串字节，不再清洗 + dumps 一遍
        if prepared.get("cleaned") is not None and "json_bytes" in prepared:
            paths = write_export_files(
                prepared["cleaned"], prepared["json_bytes"], "exports"
            )
        else:
            paths = export_files(data, "exports")
        for path in paths:
            self.console.print(f"✓ 已导出: {path}", style="green")

    async def run(self):
        """运行 CLI"""
        # 打印横幅
        self.print_banner()

        # 自己接管 SIGINT（必须在初始化之前安装）：asyncio.run 的默认
        # 处理器只取消主任务，而「提示符下按的 Ctrl-C」这个取消要等到下
        # 一条命令的第一个 await 才送达，会把刚输入的命令静默取消；关闭
        # 阶段（Runner.close）对主任务的取消也会被 REPL 当成用户中断吞掉，
        # 进程卡在提示符不退出。初始化阶段同理：用户ID 提示符处按 Ctrl-C
        # 若不接管，取消会一直挂到进入 REPL 后毒化第一条命令。这里记录取消
        # 来源：用户 Ctrl-C 才回提示符 / 干净退出，关闭取消继续向上抛。
        main_task = asyncio.current_task()
        interrupt = self._interrupt
        interrupt["count"] = 0
        interrupt["user"] = False
        interrupt["at_prompt"] = False
        interrupt["force"] = False

        def _on_sigint(signum, frame):
            if main_task is None or main_task.done():
                return
            interrupt["count"] += 1
            if interrupt["count"] > 1:
                # 连按两次：强制退出（与 asyncio 默认处理器同一语义）。
                # 关闭阶段还会取消主任务，先清掉用户标记让这次取消按关闭
                # 处理（否则会被 REPL 吞掉、gather 永远等不到主任务）
                interrupt["count"] = 0
                interrupt["user"] = False
                interrupt["force"] = True
                raise KeyboardInterrupt
            if interrupt["at_prompt"]:
                # 提示符处（同步 input）按 Ctrl-C：直接打断 input 回到新
                # 提示符。不能改为取消任务——任务此刻在同步代码中，取消会
                # 挂起到下一条命令的第一个 await 才送达，把刚输入的命令
                # 静默取消（C 实现的 Task 也无法事后撤回挂起的取消）
                interrupt["count"] = 0
                interrupt["user"] = False
                raise KeyboardInterrupt
            interrupt["user"] = True
            main_task.cancel()

        previous_handler = None
        try:
            previous_handler = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _on_sigint)
        except (ValueError, OSError):
            # 非主线程 / 受限环境：无法安装，沿用 asyncio 处理器
            previous_handler = None

        def _clear_pending_cancel() -> None:
            task = asyncio.current_task()
            if task is None:
                return
            if hasattr(task, "uncancel"):
                # 取消已送达后回退计数，避免连锁取消（3.11+）
                while task.cancelling():  # type: ignore[attr-defined]  # 3.11+；hasattr 已守卫
                    task.uncancel()

        async def _drain_pending_cancel() -> None:
            """把同步命令执行期间排队的用户取消在已知检查点就地消化。

            同步命令不让出事件循环时 Task.cancel() 只把 ``_must_cancel``
            置位；3.10 无 uncancel，3.11+ 的 uncancel 也不清它。若不在此
            交付并吞掉，取消会杀死下一条命令，甚至让 exit / EOF 的收尾以
            CancelledError 崩溃（traceback、退出码 1）。
            """
            _clear_pending_cancel()
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                _clear_pending_cancel()

        def _abort_startup(message: str) -> None:
            interrupt["user"] = False
            interrupt["count"] = 0
            _clear_pending_cancel()
            self._prompt_console().print(message, style="dim")

        try:
            # 初始化系统。用户ID 提示符在 _prompt_user_id 里由处理器直接
            # 打断并退出；初始化其余部分是同步代码，期间按 Ctrl-C 只会取消
            # 主任务，取消要到下面的检查点才送达——必须在进入 REPL 前消化
            # 掉，否则会取消刚输入的第一条命令。
            try:
                await self.initialize_system()
                await asyncio.sleep(0)  # 取消派发检查点
            except OSError as exc:
                # 数据目录不可写 / 句柄失效等初始化失败：原始 traceback 对
                # 用户没有可操作性，给出目录与排查建议
                self.console.print(
                    f"[red]启动失败：{_terminal_safe(exc)}[/red]"
                )
                self.console.print(
                    f"[dim]请检查数据目录（ALIGO_DATA_DIR）是否指向可写目录，"
                    f"或运行 {_cli_prefix()} doctor 排查[/dim]"
                )
                raise SystemExit(1) from None
            except MemoryPersistenceError as exc:
                # 瞬时读占用 / 大小写冲突等存储初始化失败（RuntimeError
                # 子类，OSError 分支捕不到）：与子命令 _open_cli_store
                # 同口径提示，不能把原始 traceback 甩给用户
                self.console.print(
                    f"[red]启动失败：{_terminal_safe(exc)}[/red]"
                )
                self.console.print(
                    "[dim]「暂时不可读」请稍后重试；用户 ID 与已有账号仅"
                    "大小写不同时，请改用完全一致的大小写[/dim]"
                )
                raise SystemExit(1) from None
            except KeyboardInterrupt:
                _abort_startup("\n已取消，退出")
                raise SystemExit(130) from None
            except asyncio.CancelledError:
                if not interrupt["user"]:
                    raise
                _abort_startup("\n已取消，退出")
                # 取消启动是用户主动中止：退出码与提示符处 Ctrl-C 一致（130），
                # 不能以 0 汇报成功
                raise SystemExit(130) from None

            # 主循环
            while True:
                try:
                    if interrupt["count"]:
                        # 上一条同步命令执行期间按下的 Ctrl-C 只能排队（同步
                        # 代码不让出事件循环，取消送不达）：必须在进入提示符
                        # 前就地消化，否则残留计数会让提示符处的一次 Ctrl-C
                        # 被当成「连按两次」直接强制退出（130）
                        interrupt["count"] = 0
                        interrupt["user"] = False
                        # uncancel 清不掉已排队的取消：在检查点交付并吞掉，
                        # 否则下一条命令（或 exit / EOF 的收尾）会收到它
                        await _drain_pending_cancel()
                        self.console.print("已取消上一步操作", style="dim")
                    # 获取用户输入。stdin 不可用只可能发生在 Prompt.ask 本身：
                    # 收窄在这里捕获；放到整个循环体会误伤 MemoryPersistenceError
                    # （RuntimeError 子类），一次记忆写盘失败就被当成 stdin 故障退出
                    try:
                        interrupt["at_prompt"] = True
                        try:
                            user_input = Prompt.ask(
                                "\n[cyan]>[/cyan]",
                                console=self._prompt_console(),
                            )
                        finally:
                            interrupt["at_prompt"] = False
                    except (RuntimeError, ValueError, OSError) as exc:
                        # stdin 读取失败（控制台句柄失效 / pty 断开）不能
                        # 立即重试：无退避会刷屏并打满 CPU，永远到不了 EOF。
                        # 管道模式下命令流被截断，退出码不能仍报成功
                        self._command_failed = True
                        self._prompt_console().print(
                            f"\n无法读取输入（{_markup_safe(str(exc))}），已退出",
                            style="dim",
                        )
                        break

                    if not has_visible_content(user_input):
                        continue
                    self._processed_any_command = True

                    # 处理命令
                    command = _visible_command_key(user_input)

                    if command == "exit":
                        self.memory_manager.end_session()
                        self.console.print("再见！", style="cyan")
                        break
                    elif command == "help":
                        self.print_help()
                    elif command == "status":
                        await self.show_status()
                    elif command == "health":
                        await self.run_health_check()
                    elif command == "doctor":
                        await self.run_doctor()
                    elif command == "clear":
                        self.memory_manager.short_term.clear()
                        # 滚动摘要是短期窗口的派生物：不清缓存的话，下一轮
                        # 会把清空前内容作为【上一版摘要】重新并入
                        invalidate = getattr(
                            self.memory_manager,
                            "invalidate_summary_cache",
                            None,
                        )
                        if callable(invalidate):
                            invalidate()
                        self.console.print("✓ 已清空短期记忆", style="green")
                    elif command == "history":
                        await self.show_history()
                    elif command == "preferences":
                        await self.show_preferences()
                    elif command == "export":
                        self.export_memory()
                    else:
                        # 处理自然语言查询
                        await self.process_query(user_input)

                except EOFError:
                    # 管道 / IDE 末尾：退出，避免每次循环都报错刷屏
                    self._prompt_console().print()
                    if getattr(self, "_user_id_from_stdin", False) and not getattr(
                        self, "_processed_any_command", False
                    ):
                        # 首行被当作用户 ID、其后没有任何命令：多半是把
                        # 整段查询喂进了管道，真实请求被吞掉——不能以 0
                        # 汇报成功
                        self._prompt_console().print(
                            "未从管道读取到任何命令（首行是用户 ID，其后每行"
                            "是一条命令）；如只想问一个问题，请直接运行 "
                            "python cli.py 进入交互模式后输入问题",
                            style="red",
                        )
                        raise SystemExit(2) from None
                    self._prompt_console().print("未检测到输入，已退出", style="dim")
                    break
                except asyncio.CancelledError:
                    # 只有 SIGINT 处理器自己发起的取消才回到提示符；
                    # asyncio.run 关闭阶段对主任务的取消必须继续向上抛，
                    # 否则 Runner.close() 的 gather 永远等不到主任务结束
                    if not interrupt["user"]:
                        raise
                    interrupt["user"] = False
                    interrupt["count"] = 0
                    _clear_pending_cancel()
                    if getattr(self, "_user_id_from_stdin", False):
                        # 管道模式：被中断、没有任何回答的回合仍是失败
                        # 回合，EOF 收尾不能以 0 汇报成功
                        self._command_failed = True
                    self._prompt_console().print("\n使用 'exit' 退出", style="dim")
                except KeyboardInterrupt:
                    interrupt["user"] = False
                    interrupt["count"] = 0
                    _clear_pending_cancel()
                    if interrupt.pop("force", False):
                        # 连按两次 Ctrl-C：强制退出（此前被 REPL 自己的
                        # except 吞掉，永远退不出去）
                        self.console.print()
                        raise SystemExit(130) from None
                    self._prompt_console().print("\n使用 'exit' 退出", style="dim")
                except CircuitOpenError:
                    self._command_failed = True
                    self.console.print("\n[bold yellow]⚠ 服务暂时不可用，请稍后再试。[/bold yellow]", style="dim")
                except Exception as e:
                    # 异常文本常含上游响应体：不转义会在 except 里二次抛
                    # MarkupError 终止整个交互会话；再兜一层 suppress 保证
                    # 错误处理本身绝不打断 REPL。脱敏后展示：响应体里可能
                    # 回显 API Key 与本机路径（与 health / doctor 同口径）
                    self._command_failed = True
                    with contextlib.suppress(Exception):
                        from utils.log_redact import redact_paths

                        self.console.print(
                            f"\n错误: {redact_paths(_terminal_safe(e))}",
                            style="red",
                        )
        finally:
            if previous_handler is not None:
                with contextlib.suppress(ValueError, OSError):
                    signal.signal(signal.SIGINT, previous_handler)

        # 循环因 EOF / exit 结束时，同步命令期间挂起的用户取消（Ctrl-C）
        # 必须在这里消化：否则主任务以已取消状态收尾，asyncio.run 抛
        # CancelledError（traceback、退出码 1）而不是干净退出
        if interrupt["user"]:
            _clear_pending_cancel()
            # 3.12 的 uncancel 不保证清掉已排队的取消：主动让出一次把
            # CancelledError 送达并吞掉（用户已要求退出，不需要回到提示符）
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                _clear_pending_cancel()

        # 管道（非 TTY stdin）模式有命令失败：以非零退出，脚本 / CI
        # 不能把「没有回答的失败回合」当成成功（交互终端行为不变）
        exit_code = self._pipeline_exit_code()
        if exit_code:
            raise SystemExit(exit_code)

    def _pipeline_exit_code(self) -> int:
        """管道模式收尾的退出码：有命令失败时 1（交互终端恒为 0）。"""
        if getattr(self, "_user_id_from_stdin", False) and getattr(
            self, "_command_failed", False
        ):
            return 1
        return 0


def run_health_check_standalone(as_json: bool = False) -> int:
    """
    独立执行健康检查（用于 `python cli.py health`）。
    不进入交互式 CLI，只检测 LLM 是否可达。
    Args:
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）
    Returns:
        0 成功，1 失败（便于脚本/监控）
    """
    import asyncio
    import contextlib
    import io

    if init_agentscope is None:
        from utils.skill_paths import dependency_install_command

        message = (
            "缺少运行时依赖，无法执行健康检查"
            f"（{dependency_install_command()}）"
        )
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "message": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"FAIL: {message}")
        return 1

    if not LLM_CONFIG["api_key"]:
        # 全新机器常见的空状态：未配置密钥时不能把 SDK 的英文
        # Missing credentials 原文抛给首启用户（doctor 与交互模式都是
        # 中文引导），也无需真的发起一次注定失败的探测
        message = (
            "未配置 API Key：请设置环境变量 LLM_API_KEY，"
            '或创建 config_local.py（内容：API_KEY = "sk-..."）'
        )
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "message": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"FAIL: {message}")
        return 1

    def _probe() -> tuple[bool, str]:
        init_agentscope()
        return asyncio.run(
            check_llm_health(
                base_url=str(LLM_CONFIG["base_url"]),
                api_key=str(LLM_CONFIG["api_key"]),
                model_name=str(LLM_CONFIG["model_name"]),
                timeout_sec=RESILIENCE_CONFIG.get("health_check_timeout_sec", 10.0),
            )
        )

    if as_json:
        # init_agentscope 会打印版本信息；JSON 模式屏蔽 stdout，保证输出可解析
        with contextlib.redirect_stdout(io.StringIO()):
            ok, msg = _probe()
        print(json.dumps({"ok": ok, "message": msg}, ensure_ascii=False, indent=2))
    else:
        ok, msg = _probe()
        if ok:
            print("OK")
        else:
            # 上游非 JSON 错误体（反代 502 HTML）可能含 ESC / OSC 终端
            # 控制序列：与 doctor 纯文本回退同口径剥离。多行错误体还要
            # 单行化，否则换行后的内容可以伪造出一行「结果」
            print(f"FAIL: {_single_line_safe(msg)}")
    return 0 if ok else 1


def run_doctor_standalone(
    as_json: bool = False, include_network: bool | None = None
) -> int:
    """
    独立执行环境自检（用于 `python cli.py doctor`），不进入交互式 CLI。

    Args:
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）
        include_network: 是否检查 LLM 连通性；None 表示有 API Key 时检查

    Returns:
        0 无 fail 项；1 存在必须处理的问题（便于脚本/监控）
    """
    import asyncio

    from utils.doctor import (
        STATUS_FAIL,
        CheckResult,
        build_report_table,
        has_failures,
        run_doctor,
        summarize,
    )

    if include_network is None:
        include_network = bool(LLM_CONFIG["api_key"])
    try:
        results = asyncio.run(run_doctor(include_network=include_network))
    except Exception as exc:  # noqa: BLE001 - 诊断命令必须给出可解析的报告
        # 逐项检查已在 run_doctor_offline 内隔离；这里兜住执行器 / 连通性
        # 检查等仍可能抛出的异常：--json 不能让监控拿到空 stdout
        detail = f"自检执行失败（{type(exc).__name__}: {str(exc)[:120]}）"
        results = [CheckResult("自检执行", STATUS_FAIL, detail)]
    failed = has_failures(results)
    if as_json:
        print(
            json.dumps(
                {
                    "status": "fail" if failed else "ok",
                    "checks": [
                        {"name": item.name, "status": item.status, "detail": item.detail}
                        for item in results
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 1 if failed else 0
    if Console is not None:
        Console(**_console_kwargs()).print(build_report_table(results))
        text, style = summarize(results)
        Console(**_console_kwargs()).print(text, style=style)
    else:
        # rich 缺失时退回纯文本：依赖缺失本身也要能被如实看到
        for item in results:
            # 详情常含上游错误原文：与表格分支同口径剥掉 ANSI/OSC 控制序列
            # 并单行化——换行后的内容会在列 0 伪造出一行「结果」
            print(
                f"[{item.status}] {_single_line_safe(item.name)}: "
                f"{_single_line_safe(item.detail)}"
            )
        text, _style = summarize(results)
        print(text)
    return 1 if failed else 0


def _parse_json_flag(args: list[str], usage: str) -> bool | None:
    """解析可选 ``--json``（大小写不敏感、可重复）；非法参数打印用法并返回 None。"""
    if all(item.lower() == "--json" for item in args):
        return bool(args)
    _cli_fail(f"用法：{usage}", _args_have_json(args))
    return None


def _parse_strict_date(value: str):
    """严格解析 YYYY-MM-DD；不补零写法（2026-1-1）返回 None。

    strptime 会接受未补零的日期，同一天换种写法即可绕过去重、生成重复行程。
    """
    from datetime import datetime

    try:
        parsed = datetime.strptime(str(value), "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    if parsed.strftime("%Y-%m-%d") != str(value):
        return None
    return parsed


def _valid_user_id(value: str) -> bool:
    """用户 ID 规则与 API 一致：中文 / 字母 / 数字 / 下划线 / 短横线，1..64 字符。"""
    return (
        _valid_web_id(value)
        and not value.startswith("-")
    )


def _args_have_json(args: list[str]) -> bool:
    """参数列表中是否出现 --json（大小写不敏感；``--`` 之后按位置参数处理）。"""
    for item in args:
        if item == "--":
            return False
        if item.lower() == "--json":
            return True
    return False


_STRICT_TODAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_cli_today(value: str) -> date | None:
    """解析 ``--today YYYY-MM-DD``（严格 ISO，同 Web 面板的 today 参数）。

    服务器（容器常为 UTC）与用户浏览器时区不同时，「进行中 / 即将出行」
    按进程本地日期会与面板分叉；显式传入浏览器日期可对齐口径。非法日期
    返回 None（按用法错误处理，不做静默回退）。
    """
    text = value.strip()
    if not _STRICT_TODAY_RE.fullmatch(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _parse_stats_args(args: list[str]) -> tuple[str, bool, date | None] | None:
    """解析 stats 的 ``<user_id> [--json] [--today YYYY-MM-DD]``。"""
    user_id = None
    as_json = False
    today: date | None = None
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered == "--today" or lowered.startswith("--today="):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            parsed_today = _parse_cli_today(value)
            if parsed_today is None:
                return None
            today = parsed_today
        elif item.startswith("-") or user_id is not None:
            return None
        else:
            user_id = item
        index += 1
    if user_id is None or not _valid_user_id(user_id):
        return None
    return user_id, as_json, today


def _parse_user_and_json_args(args: list[str]) -> tuple[str, bool] | None:
    """解析 ``<user_id> [--json]``（位置不限、大小写不敏感、可重复）。"""
    user_id = None
    as_json = False
    for item in args:
        if item.lower() == "--json":
            as_json = True
        elif item.startswith("-"):
            return None
        elif user_id is None:
            user_id = item
        else:
            return None
    if user_id is None or not _valid_user_id(user_id):
        return None
    return user_id, as_json


_UNIT_FLOAT_RE = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _parse_unit_float(value: str) -> float | None:
    """解析 0..1 的 ASCII 十进制小数（接受 ``.8`` / ``1.`` 写法）。

    ``float()`` 与 argparse 都接受省略整数位 / 小数位的写法；拒绝 Unicode
    数字、下划线、指数与空白（与 ``_parse_cli_int`` 同一严格度）。
    """
    if not _UNIT_FLOAT_RE.fullmatch(value):
        return None
    parsed = float(value)
    if not 0.0 <= parsed <= 1.0:
        return None
    return parsed


def _parse_eval_args(args: list[str]) -> tuple[bool, float] | None:
    """解析 eval 的 ``[--json] [--min-hit5 X]``；非法参数返回 None。

    ``--min-hit5`` 取 0..1 的小数（默认 0.8），用于判定评测是否达标。
    """
    as_json = False
    min_hit5 = 0.8
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered == "--min-hit5" or lowered.startswith("--min-hit5="):
            if lowered == "--min-hit5":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--min-hit5="):]
            parsed = _parse_unit_float(value)
            if parsed is None:
                return None
            min_hit5 = parsed
        else:
            return None
        index += 1
    return as_json, min_hit5


def _parse_doctor_args(args: list[str]) -> tuple[bool, bool] | None:
    """解析 doctor 的 ``[--json] [--offline]``；非法参数返回 None。"""
    as_json = False
    include_network = True
    for item in args:
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered in {"--offline", "--no-network"}:
            include_network = False
        else:
            return None
    return as_json, include_network


def run_skills_standalone(as_json: bool = False) -> int:
    """列出技能目录与已发现的技能（用于 `python cli.py skills`）。

    Args:
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）

    Returns:
        0 至少发现一个技能；1 技能目录缺失或没有可加载技能
    """
    from utils.doctor import (
        _agent_script_problem,
        _skill_md_problem,
        skill_loadable_count,
    )
    from utils.skill_paths import resolve_skills_root, skill_scripts

    root = resolve_skills_root()
    scripts = skill_scripts(root)
    # 与 doctor / /api/health 同一口径：只数 agent.py 会把「全部技能损坏」
    # 误报为可用，退出码必须按真正可调度的技能计算。缺 PyYAML 等核心
    # 依赖时解析器无法导入：诊断命令要如实报告，不能以 traceback 退出
    try:
        loadable = skill_loadable_count(scripts)
    except Exception as exc:  # noqa: BLE001 - 导入失败本身就是检查结果
        detail = (
            f"无法加载技能解析器（{type(exc).__name__}: {str(exc)[:120]}）"
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "root": str(root),
                        "skills": sorted(scripts),
                        "loadable": 0,
                        "ok": False,
                        "error": detail,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"技能校验失败：{detail}")
            print("请安装核心依赖（见 README「安装」一节）")
        return 1
    if as_json:
        print(
            json.dumps(
                {
                    "root": str(root),
                    "skills": sorted(scripts),
                    "loadable": loadable,
                    "ok": loadable > 0,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if loadable > 0 else 1
    if not scripts:
        if not root.is_dir():
            print(f"未找到技能目录：{root}")
            print("请检查安装，或用环境变量 ALIGO_SKILLS_DIR 指定技能目录")
        else:
            print(f"技能目录没有可加载的技能：{root}")
            print("每个技能需要包含 script/agent.py")
        return 1
    if loadable == 0:
        print(f"技能目录中的技能均无法加载：{root}")
        for name in sorted(scripts):
            script_path = Path(scripts[name])
            problem = _skill_md_problem(script_path) or _agent_script_problem(
                script_path
            )
            print(f"  - {name}：{problem}")
        return 1
    print(f"技能目录：{root}")
    print(f"已发现 {len(scripts)} 个技能（{loadable} 个可调度）：")
    for name in sorted(scripts):
        print(f"  - {name}")
    return 0


def run_weather_standalone(city: str, as_json: bool = False) -> int:
    """查询城市天气（用于 `python cli.py weather <城市>`）。

    Args:
        city: 城市名
        as_json: 输出完整 JSON（便于脚本 / 监控）

    Returns:
        0 查询成功；1 城市不存在或天气接口不可用
    """
    from utils.weather import WeatherError, fetch_weather

    try:
        data = fetch_weather(city)
    except WeatherError as exc:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "city": city, "error": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"天气查询失败：{_plain_safe(exc)}")
        return 1

    if as_json:
        print(json.dumps({**data, "ok": True}, ensure_ascii=False, indent=2))
        return 0

    def _temp(value: object) -> str:
        return "?" if value is None else _single_line_safe(value)

    current = data.get("current") or {}
    print(
        f"{_single_line_safe(data.get('city') or city)} 当前天气："
        f"{_single_line_safe(current.get('description') or '未知')}，"
        f"气温 {_temp(current.get('temperature'))}°C，"
        f"湿度 {_temp(current.get('humidity'))}%"
    )
    daily = data.get("daily") or []
    if daily:
        print("未来几天：")
        for day in daily:
            print(
                f"  {_single_line_safe(day.get('date'))}: "
                f"{_single_line_safe(day.get('description') or '未知')}，"
                f"{_temp(day.get('min'))}~{_temp(day.get('max'))}°C"
            )
    if data.get("stale"):
        print("（天气数据可能不是最新）")
    return 0


def run_knowledge_status_standalone(as_json: bool = False) -> int:
    """打印知识库状态（用于 `python cli.py kb`），不进入交互式 CLI。

    Args:
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）

    Returns:
        0 知识库可用且非空；1 未初始化、不可用或集合为空
    """
    from utils.embedding_model import configured_embedding_problem
    from utils.knowledge_stats import (
        configured_dimension_mismatch,
        configured_dimension_unverified,
        knowledge_status,
    )
    from utils.skill_paths import knowledge_init_command

    status = knowledge_status()
    configured_dim = configured_dimension_mismatch(status.get("dimension"))
    # 显式配置的本地嵌入模型缺失时维度无从推断，但 RAG 构造必失败：
    # 不能因为「推不出维度」就放行健康门禁
    model_problem = configured_embedding_problem()
    documents = int(status.get("documents") or 0)
    dimension_unverified = configured_dimension_unverified(status.get("dimension"))
    if dimension_unverified:
        # 与 Web /api/knowledge 同口径（HF 模型 ID 等无法推断维度的合法配置）：
        # 标记未校验，退出码不因此失败；首次检索维度不一致会失败
        status = {**status, "dimension_unverified": True}
    # 集合维度读不到（describe_collection 失败 / 旧客户端）：doctor 已按
    # WARN 提示，CLI 此前静默放行；只提示不改变退出码（与 doctor WARN
    # 不计失败同口径）
    dimension_unreadable = bool(status.get("dimension_unreadable"))
    if as_json:
        if model_problem is not None:
            status = {
                **status,
                "available": False,
                "reason": model_problem,
                "model_unavailable": True,
            }
        elif configured_dim is not None:
            # 集合维度与当前嵌入模型不一致时检索必然 503：JSON 的 available
            # 必须与退出码 / 文本 / Web /api/knowledge 同口径（曾输出 true 但
            # 退出码 1，脚本按 available 判断会当成可用）
            status = {
                **status,
                "available": False,
                "reason": (
                    f"知识库向量维度与当前嵌入模型不一致，请重新运行初始化"
                    f"脚本重建：{knowledge_init_command()}"
                ),
                "dimension_mismatch": True,
                "configured_dimension": configured_dim,
            }
        if status.get("available") and documents <= 0:
            # 空集合能 load、状态查询报 available=True，但检索必然全空；
            # 健康门禁（README 明确 `cli kb` 可当门禁用）与 doctor 的
            # 「知识集合为空」告警同口径：按不可用退出 1
            status = {
                **status,
                "available": False,
                "reason": (
                    "知识集合为空，请运行初始化脚本写入内置知识："
                    f"{knowledge_init_command()}"
                ),
                "empty": True,
            }
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return (
            0
            if status.get("available")
            and configured_dim is None
            and model_problem is None
            else 1
        )
    if status.get("available"):
        # 与 JSON 分支同序：模型缺失先于空集合——否则让用户去跑初始化脚本，
        # 而初始化必然因模型缺失再次失败
        if model_problem is not None:
            print(f"知识库不可用：{model_problem}")
            print(f"数据库：{status['path']}")
            return 1
        if documents <= 0:
            print(
                "知识库不可用：知识集合为空，请运行初始化脚本写入内置知识："
                f"{knowledge_init_command()}"
            )
            print(f"数据库：{status['path']}")
            return 1
        print(f"知识库：{status['collection']} · {status['documents']} 片段")
        print(f"数据库：{status['path']}")
        if configured_dim is not None:
            # 独立 CLI 进程从不加载模型：只能按模型目录配置推断维度。
            # 换模型未重建时检索必然 503，健康门禁必须以失败退出
            print(
                "知识库不可用：集合维度"
                f"（{status.get('dimension')}）与当前嵌入模型配置"
                f"（{configured_dim}）不一致，请重新运行初始化脚本重建："
                f"{knowledge_init_command()}"
            )
            return 1
        if dimension_unverified:
            print(
                "警告：无法从嵌入模型配置推断维度，未校验向量维度"
                "（首次检索维度不一致会失败）",
                file=sys.stderr,
            )
        if dimension_unreadable:
            print(
                "警告：无法读取集合维度，未校验向量维度"
                "（describe_collection 失败或客户端不支持；"
                "换模型未重建时检索会失败）",
                file=sys.stderr,
            )
        return 0
    print(f"知识库不可用：{status.get('reason', '未知原因')}")
    print(f"数据库：{status.get('path', '')}")
    return 1


def run_knowledge_init_standalone(documents: str | None = None) -> int:
    """运行知识库初始化脚本（用于 `python cli.py kb-init [--documents DIR]`）。

    通过 ``resolve_skills_root()`` 定位随 wheel 安装的技能脚本：源码
    checkout 与安装布局都能用，不需要用户自己拼仓库相对路径。
    ``--documents`` 透传给脚本——wheel 安装后内置文档目录不会随包分发，
    需要用 ``--documents`` / ``ALIGO_KB_DOCS_DIR`` 指向自己的文档目录。
    """
    from utils.skill_paths import resolve_skills_root

    script = resolve_skills_root() / "ask-question" / "script" / "init_knowledge_base.py"
    if not script.is_file():
        print(f"❌ 技能目录中找不到初始化脚本：{script}")
        print("   可用 aligo skills / python cli.py skills 查看当前技能目录")
        return 1
    command = [sys.executable, str(script)]
    if documents:
        command.extend(["--documents", documents])
    try:
        completed = subprocess.run(command, check=False)
    except OSError as exc:
        print(f"❌ 启动初始化脚本失败：{exc}")
        return 1
    return 0 if completed.returncode == 0 else 1


def run_rag_eval_standalone(min_hit5: float = 0.8, as_json: bool = False) -> int:
    """运行 RAG 检索评测（用于 `python cli.py eval`），不进入交互式 CLI。

    Args:
        min_hit5: hit@5 达标阈值
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）

    Returns:
        0 评测完成且 hit@5 达标（或知识库未初始化，跳过）；1 未达标或后端故障
    """
    from utils.knowledge_stats import (
        configured_dimension_mismatch,
        knowledge_status,
    )
    from utils.log_redact import redact_paths

    status = knowledge_status()
    if not status.get("available"):
        reason = str(status.get("reason", "未知原因"))
        if reason == "知识库未初始化":
            if as_json:
                print(
                    json.dumps(
                        {"ok": True, "skipped": True, "reason": reason},
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(f"跳过评测：{reason}")
            return 0
        if reason == "集合不存在":
            # 数据库文件存在但集合缺失（初始化中断）：Web 评测返回 503、
            # doctor 提示重新初始化，CLI 不能以 0 退出让 `eval || exit 1`
            # 之类的质量门禁直接放行
            #
            # 显式配置的本地嵌入模型缺失时，初始化脚本同样会失败：先按
            # 模型原因早退，别让「跑初始化」的指引必然再失败
            from utils.embedding_model import configured_embedding_problem

            model_problem = configured_embedding_problem()
            if model_problem is not None:
                message = (
                    "评测失败：知识库不可用"
                    f"（{_plain_safe(redact_paths(model_problem))}）"
                )
                if as_json:
                    print(
                        json.dumps(
                            {
                                "ok": False,
                                "skipped": False,
                                "model_unavailable": True,
                                "error": message,
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                else:
                    print(message)
                return 1
            if as_json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "skipped": False,
                            "error": "知识库缺少集合（初始化未完成），"
                            "请运行初始化脚本后重试",
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(
                    "评测失败：知识库集合不存在（初始化未完成），"
                    "请运行初始化脚本后重试"
                )
            return 1
        # 读取失败 / 文件锁占用等属于基础设施故障，不能当作“跳过”并返回成功
        safe_reason = redact_paths(reason)
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "skipped": False,
                        # 统一字段：其它失败分支都用 error，脚本按 .error
                        # 取原因时不会在此分支得到 null；reason 兼容保留
                        "error": safe_reason,
                        "reason": safe_reason,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"评测失败：知识库不可用（{_plain_safe(safe_reason)}）")
        return 1

    # 显式配置的本地嵌入模型缺失时，初始化脚本追加知识也会失败：先按模型
    # 原因早退，别让「集合为空 → 跑初始化」的指引必然再失败
    from utils.embedding_model import configured_embedding_problem

    model_problem = configured_embedding_problem()
    if model_problem is not None:
        message = (
            "评测失败：知识库不可用"
            f"（{_plain_safe(redact_paths(model_problem))}）"
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "skipped": False,
                        "model_unavailable": True,
                        "error": message,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(message)
        return 1

    # 空集合（初始化中断 / 片段被删空）在 knowledge_status 里仍是
    # available=True：Web /api/knowledge/eval 与 `cli kb` 都另判空，
    # CLI 评测不做的话会白加载 / 下载嵌入模型再跑满 30 题给 0%
    if int(status.get("documents") or 0) <= 0:
        from utils.skill_paths import knowledge_init_command

        message = (
            "评测失败：知识集合为空，无法评测；请运行初始化脚本写入内置知识："
            f"{knowledge_init_command()}"
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "skipped": False,
                        "empty": True,
                        "error": message,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(message)
        return 1

    # 独立 CLI 从不加载嵌入模型，但模型目录配置可零成本推断维度：换模型
    # 未重建时 Agent 构造才报错（先触发 torch 加载 / 下载），与 `cli kb`
    # 和 Web /api/knowledge/eval 的预检口径不一致
    configured_dim = configured_dimension_mismatch(status.get("dimension"))
    if configured_dim is not None:
        from utils.skill_paths import knowledge_init_command

        message = (
            f"知识库向量维度（{status.get('dimension')}）与当前嵌入模型配置"
            f"（{configured_dim}）不一致，请重新运行初始化脚本重建："
            f"{knowledge_init_command()}"
        )
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "skipped": False,
                        "dimension_mismatch": True,
                        "configured_dimension": configured_dim,
                        "error": message,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"评测失败：{message}")
        return 1

    try:
        from agents.rag_knowledge_agent import RAGKnowledgeAgent
        from utils.rag_eval import evaluate_retrieval

        agent = RAGKnowledgeAgent(collection_name=status["collection"])
    except Exception as exc:  # noqa: BLE001 - 依赖 / 技能加载失败与 Agent 初始化同口径
        # 异常文本可能回显 API Key / 本机路径：与交互路径同口径先脱敏
        detail = redact_paths(exc)
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"无法初始化 RAG Agent: {detail}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(
                f"评测失败：无法初始化 RAG Agent（{_plain_safe(detail)}）"
            )
        return 1
    if not agent.initialized:
        # 未初始化原因可能是缺依赖，也可能是缺库 / 维度不一致：优先用
        # agent 的专用提示（init_error），不能一律报「依赖未安装」
        from utils.skill_paths import dependency_install_command

        init_error = getattr(agent, "init_error", "") or (
            f"RAG 依赖未安装（{dependency_install_command()}）"
        )
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": init_error},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"评测失败：{_plain_safe(init_error)}")
        return 1

    try:
        from config import RAG_CONFIG

        result = evaluate_retrieval(
            lambda query, top_k: agent.search_knowledge(
                query, top_k=top_k, strict=True
            ),
            # 与问答链路同一相似度阈值：低于阈值的命中不计入（否则评测
            # 可以 100% 通过而真实回答全是「没有找到相关信息」）
            min_score=float(RAG_CONFIG.get("min_score", 0.5)),
        )
    except Exception as exc:  # noqa: BLE001 - 检索后端故障不能报成 0% 命中
        detail = redact_paths(exc)
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"检索后端不可用：{detail}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"评测失败：检索后端不可用（{_plain_safe(detail)}）")
        return 1
    passed = result["hit5"] >= min_hit5
    if as_json:
        payload = dict(result)
        payload.update({"ok": passed, "skipped": False, "threshold": min_hit5})
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if passed else 1

    for row in result["rows"]:
        mark = f"#{row['rank']}" if row["rank"] else "未命中"
        print(f"  {row['query']} → {mark}")
    print(
        f"检索评测：{result['total']} 个问题 · hit@1 {result['hit1']:.0%} · "
        f"hit@3 {result['hit3']:.0%} · hit@5 {result['hit5']:.0%} · MRR {result['mrr']:.2f}"
    )
    # 口径说明（server / rag_eval 同源）：避免把评测 hit@K 误读为聊天可用率
    eval_note = result.get("note")
    if eval_note:
        print(f"口径：{eval_note}")
    # rag_eval 的多原因诊断（空库 / 阈值过严 / 题库不适用）在 --json 与
    # Web 面板都会原样展示，文本模式此前丢弃会把调高 min_score 后的全
    # 未命中误归因给索引或切分策略
    eval_warning = str(result.get("warning") or "").strip()
    if eval_warning:
        print(f"警告：{eval_warning}")
    if not passed:
        if result["hit5"] == 0:
            print("提示：所有问题均未命中，可能是索引未加载 / 知识库故障")
        if f"{result['hit5']:.0%}" == f"{min_hit5:.0%}":
            # 取整后得分与阈值显示相同（0.7667 / 0.77 都是 77%）时，
            # 「低于阈值 >= 77%」与上一行「hit@5 77%」自相矛盾：升精度
            hits = sum(
                1
                for row in result["rows"]
                if row.get("rank") and row["rank"] <= 5
            )
            print(
                f"低于阈值 hit@5 {hits}/{result['total']}"
                f"（{result['hit5']:.1%}）< 阈值 {min_hit5:g}，"
                "请检查知识库内容、切分策略或 min_score 阈值"
            )
        else:
            print(
                f"低于阈值 hit@5 >= {min_hit5:.0%}，"
                "请检查知识库内容、切分策略或 min_score 阈值"
            )
        return 1
    return 0


def _parse_eval_cases_args(
    args: list[str],
) -> tuple[int, int, str | None, bool, bool] | None:
    """解析 eval-cases 的 ``[--count N] [--seed N] [--out PATH] [--force] [--json]``。"""
    count = 500
    seed = 7
    out_path: str | None = None
    as_json = False
    force = False
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered == "--force":
            force = True
        elif lowered == "--count" or lowered.startswith("--count="):
            if lowered == "--count":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--count="):]
            if not re.fullmatch(r"[0-9]{1,10}", value):
                # 长度上限只防超长数字串；前导零（05000）与数值范围由下方判定
                return None
            count = int(value)
            if count < 1 or count > 5000:
                return None
        elif lowered == "--seed" or lowered.startswith("--seed="):
            if lowered == "--seed":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--seed="):]
            if not re.fullmatch(r"[0-9]{1,10}", value):
                return None
            seed = int(value)
        elif lowered == "--out" or lowered.startswith("--out="):
            if lowered == "--out":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--out="):]
            if not has_visible_content(value) or value.startswith("-"):
                return None
            out_path = value
        else:
            return None
        index += 1
    return count, seed, out_path, as_json, force


def run_eval_cases_standalone(
    count: int = 500,
    seed: int = 7,
    out_path: str | None = None,
    as_json: bool = False,
    force: bool = False,
) -> int:
    """生成分层评测用例（`python cli.py eval-cases`），可选写入 JSONL。

    Returns:
        0 生成成功；1 参数 / 写入失败
    """
    from pathlib import Path

    from utils.eval_cases import build_cases, dump_cases

    try:
        cases = build_cases(count, seed)
        if out_path:
            dump_cases(out_path, cases, force=force)
    except FileExistsError as exc:
        # 覆盖已存在文件是明确的守卫，不是「生成失败」
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            # 路径与异常文本来自用户输入：剥离终端控制 / 双向格式符，
            # 与其它导出命令回显口径一致
            print(_single_line_safe(str(exc)))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"生成评测用例失败：{exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_single_line_safe(f"生成评测用例失败：{exc}"))
        return 1

    categories: dict[str, int] = {}
    for case in cases:
        name = str(case.get("category") or "未分类")
        categories[name] = categories.get(name, 0) + 1
    payload: dict[str, object] = {
        "ok": True,
        "count": len(cases),
        "seed": seed,
        "categories": dict(sorted(categories.items())),
        # 去掉「（第 N 次确认）」后缀后的独立问题数：Pass@1 按用例计分，
        # 不等于独立问题准确率，发布口径时两者都要给出
        "unique_queries": len(
            {str(case.get("base_query") or case.get("query") or "") for case in cases}
        ),
    }
    if out_path:
        payload["path"] = str(Path(out_path))
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(
        f"已生成 {len(cases)} 条评测用例"
        f"（seed={seed}，{len(categories)} 类）"
    )
    for name, number in sorted(categories.items()):
        print(f"  {name}: {number}")
    if out_path:
        print(f"已写入：{_single_line_safe(out_path)}")
    return 0


def _parse_eval_agent_args(
    args: list[str],
) -> tuple[int, int, float, bool] | None:
    """解析 eval-agent 的 ``[--count N] [--seed N] [--min-pass X] [--json]``。"""
    count = 20
    seed = 7
    min_pass = 0.0
    as_json = False
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered == "--count" or lowered.startswith("--count="):
            if lowered == "--count":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--count="):]
            if not re.fullmatch(r"[0-9]{1,10}", value):
                # 长度上限只防超长数字串；前导零（05000）与数值范围由下方判定
                return None
            count = int(value)
            if count < 1 or count > 5000:
                return None
        elif lowered == "--seed" or lowered.startswith("--seed="):
            if lowered == "--seed":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--seed="):]
            if not re.fullmatch(r"[0-9]{1,10}", value):
                return None
            seed = int(value)
        elif lowered == "--min-pass" or lowered.startswith("--min-pass="):
            if lowered == "--min-pass":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--min-pass="):]
            parsed = _parse_unit_float(value)
            if parsed is None:
                return None
            min_pass = parsed
        else:
            return None
        index += 1
    return count, seed, min_pass, as_json


def run_agent_eval_standalone(
    count: int = 20,
    seed: int = 7,
    min_pass: float = 0.0,
    as_json: bool = False,
    intention_factory: Any = None,
) -> int:
    """跑意图评测（`python cli.py eval-agent`），可注入 fake 意图智能体。"""
    from utils.eval_cases import build_cases

    try:
        cases = build_cases(count, seed)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"生成评测用例失败：{exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"生成评测用例失败：{exc}")
        return 1

    try:
        # 依赖导入放进 try：agentscope 缺失 / 装坏时按 --json 契约输出
        # 失败对象，而不是把 ImportError 直接抛到终端
        from utils.agent_eval import (
            collect_intent_predictions,
            evaluate_intent_predictions,
        )

        if intention_factory is None:
            from config import LLM_CONFIG

            if not LLM_CONFIG["api_key"]:
                raise RuntimeError(
                    "未配置模型密钥（LLM_API_KEY 或 config_local）；"
                    "eval-agent 需要真实意图模型"
                )
            from config_agentscope import create_chat_model
            from agents.intention_agent import IntentionAgent

            agent = IntentionAgent(model=create_chat_model())
        else:
            agent = intention_factory()
        predictions = asyncio.run(
            collect_intent_predictions(cases, agent)
        )
        summary = evaluate_intent_predictions(cases, predictions)
    except Exception as exc:  # noqa: BLE001 - 评测失败输出原因并以 1 退出
        from utils.log_redact import redact_paths

        detail = redact_paths(exc)
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"意图评测失败：{detail}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"意图评测失败：{detail}")
        return 1

    passed = float(summary["pass_at_1"]) >= min_pass
    if as_json:
        payload = {
            "ok": passed,
            "count": summary["total"],
            "seed": seed,
            "pass_at_1": summary["pass_at_1"],
            "min_pass": min_pass,
            "by_category": summary["by_category"],
            "failures": summary["failures"][:20],
            # 截断列表必须给出总数：否则 20 条之后的失败原因静默丢失
            "failures_total": len(summary["failures"]),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if passed else 1

    print(
        f"意图评测：{summary['total']} 条 · Pass@1 "
        f"{summary['pass_at_1']:.0%} · 阈值 {min_pass:.0%}"
    )
    for name, bucket in sorted(summary["by_category"].items()):
        total = int(bucket.get("total", 0))
        hit = int(bucket.get("passed", 0))
        ratio = (hit / total) if total else 0.0
        print(f"  {name}: {hit}/{total}（{ratio:.0%}）")
    if summary["failures"]:
        failures = summary["failures"]
        if len(failures) > 5:
            print(f"失败用例（最多 5 条，共 {len(failures)} 条）：")
        else:
            print("失败用例（最多 5 条）：")
        for item in failures[:5]:
            reasons = "；".join(str(reason) for reason in item["reasons"])
            print(f"  {item['id']}（{item['category']}）：{reasons}")
    if not passed:
        if f"{summary['pass_at_1']:.0%}" == f"{min_pass:.0%}":
            # 得分与阈值取整后相同（0.8 / 0.8001 都是 80%）：升精度展示，
            # 避免「Pass@1 80%」紧接着「低于阈值 >= 80%」
            print(
                f"低于阈值 Pass@1 {summary['passed']}/{summary['total']}"
                f"（{summary['pass_at_1']:.1%}）< 阈值 {min_pass:g}"
            )
        else:
            print(f"低于阈值 Pass@1 >= {min_pass:.0%}")
    elif min_pass <= 0.0:
        # 默认阈值 0.0 恒达标：明确告知这不是门禁，避免 CI 误用
        print("提示：--min-pass 0.0 仅生成报告（任何得分都退出 0），CI 回归请显式设置阈值")
    return 0 if passed else 1


def run_knowledge_export_standalone(
    target: str | None = None, force: bool = False, to_stdout: bool = False
) -> int:
    """导出知识库为 JSON（`python cli.py kb-export [path] [--stdout] [--force]`）。

    ``--stdout`` 把 JSON 直接打到标准输出（便于管道给 jq 等），与指定路径
    互斥；默认写入 ``exports/knowledge-export.json``。

    Returns:
        0 导出成功；1 参数 / 知识库不可用 / 文件已存在 / 写入失败
    """
    from pathlib import Path

    from utils.knowledge_admin import export_documents
    from utils.knowledge_stats import knowledge_status

    def _fail(message: str) -> int:
        # --stdout 是数据通道：失败提示一律走 stderr，stdout 留空，避免
        # `kb-export --stdout > kb.json` 的产物变成错误对象被下游误当
        # 导出结果（与其它导出命令及 README 的 --stdout 契约一致）
        if to_stdout:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                ),
                file=sys.stderr,
            )
        else:
            print(_plain_safe(message))
        return 1

    status = knowledge_status()
    if not status.get("available"):
        return _fail(
            f"导出失败：知识库不可用（{status.get('reason', '未知原因')}）"
        )

    try:
        documents = export_documents()
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"导出失败：{exc}")

    # 元数据里的 NaN / Infinity 会让产物不是合法 JSON（标准解析器无法
    # 回读，kb-import 也拒绝）：与 Web 知识导出同口径清洗后再写出。
    # 导入端把含 NUL 的条目标为无效项，导出必须同样剥离 NUL，
    # 否则导出→导入会静默丢片段
    from utils.json_safe import sanitize_json, strip_nul

    documents = strip_nul(sanitize_json(documents))

    if not documents:
        # 空集合写出的 documents:[] 备份会被 kb-import / web 导入端拒绝
        # （空数组即错误），导出→导入自检必然失败；与 cli kb 的空集合
        # 健康门禁（退出码 1）同口径，导出端直接拒绝
        from utils.skill_paths import knowledge_init_command

        return _fail(
            "导出失败：知识集合为空，请运行初始化脚本写入内置知识："
            f"{knowledge_init_command()}"
        )

    from datetime import datetime, timezone

    payload = {
        "version": 1,
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "documents": documents,
    }
    if to_stdout:
        # 与写盘 / Web 知识导出同形：只输出导出内容本身，不加 ok 信封
        # （失败 JSON 已走 stderr，不再需要 success 标记区分成败）
        _print_stdout(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    path = Path(target) if target else Path("exports") / "knowledge-export.json"
    # 与 trips-export / session-export 一致：默认不覆盖已有文件，
    # 避免把用户数据（如误把 data/memory/*.json 当作导出路径）静默替换
    rc = _write_export_target(
        path,
        force,
        lambda target: write_text_atomic(
            target,
            json.dumps(payload, ensure_ascii=False, indent=2),
            newline="\n",
        ),
    )
    if rc:
        return rc
    print(f"已导出 {len(documents)} 条知识片段到 {_single_line_safe(path)}")
    return 0


def run_knowledge_import_standalone(
    source: str, dry_run: bool = False, as_json: bool = False
) -> int:
    """从 JSON 文件批量导入知识片段（`python cli.py kb-import <file> [--dry-run] [--json]`）。

    ``--dry-run`` 只校验 / 去重并报告将导入的数量，不加载嵌入模型、不写入。
    ``--json`` 输出结构化结果（含跳过原因），供脚本消费。

    Returns:
        0 导入成功；1 文件 / 格式 / 知识库错误
    """
    from pathlib import Path

    from utils.knowledge_admin import import_documents

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    path = Path(source)
    if not path.exists():
        return _fail(f"文件不存在：{path}")
    # 读取前预检（与 user-import 的 50MB / trips-import 的 25MB 同口径）：
    # 误把多 GB 的备份 / 数据库文件传进来时不能先整份读入内存。5 万行
    # 导出的最坏合法体积约 550-600MB，1 GiB 不会拒绝合法备份
    try:
        file_size = os.path.getsize(path)
    except OSError:
        file_size = 0
    if file_size > 1024 * 1024 * 1024:
        return _fail(
            f"导入文件过大（{file_size} 字节，超过 1 GiB），请拆分后再导入"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except MemoryError:
        # 整份读入的内存不足：给出可执行提示，而不是裸 traceback
        return _fail(
            "读取失败：文件过大，内存不足以整体解析；请拆分后再导入"
        )
    except (
        OSError,
        UnicodeDecodeError,
        ValueError,
        RecursionError,
    ) as exc:
        # ValueError：JSONDecodeError 是它的子类，Python 3.11+ 对超 4300 位
        # 整数字面量抛普通 ValueError；RecursionError：结构性深层嵌套
        # （如 '['*3000）不是 ValueError 子类——都不捕获会让 --json 模式
        # 打印 traceback、stdout 无结构化输出
        return _fail(f"读取失败：{exc}（文件需为 UTF-8 编码的 JSON）")

    documents = (
        data
        if isinstance(data, list)
        else data.get("documents")
        if isinstance(data, dict)
        else None
    )
    if not isinstance(documents, list) or not documents:
        return _fail("文件中没有知识片段（需要 documents 数组或纯数组）")

    try:
        result = import_documents(documents, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"导入失败：{exc}")
    invalid = int(result.get("skipped_invalid", 0) or 0)
    duplicate = int(result.get("skipped_duplicate", 0) or 0)
    conflict = int(result.get("skipped_conflict", 0) or 0)
    skipped = int(result.get("skipped", invalid + duplicate + conflict) or 0)
    imported = int(result.get("imported", 0) or 0)
    would_import = int(result.get("would_import", 0) or 0)
    problems = result.get("skipped_groups") or []
    reached = would_import if dry_run else imported
    if reached == 0 and (invalid or conflict) and duplicate == 0:
        # 没有导入任何内容、也没有因「已存在」跳过：备份并没有恢复，不能
        # 以成功状态退出（迁移 / CI 脚本按退出码判定会把知识库当已恢复）
        reason = "、".join(
            part
            for part in (
                f"{invalid} 条无效" if invalid else "",
                f"{conflict} 条布局冲突" if conflict else "",
            )
            if part
        )
        message = f"没有可导入的知识片段（{reason}）：备份未能恢复"
        if as_json:
            payload = {
                "ok": False,
                "dry_run": dry_run,
                "error": message,
                "imported": imported,
                "skipped": skipped,
                "skipped_invalid": invalid,
                "skipped_duplicate": duplicate,
                "skipped_conflict": conflict,
                "skipped_groups": problems[:100],
            }
            if dry_run:
                payload["would_import"] = would_import
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 1
        print(message)
        return 1
    if as_json:
        payload = {
            "ok": True,
            "dry_run": dry_run,
            "imported": imported,
            "skipped": skipped,
            "skipped_invalid": invalid,
            "skipped_duplicate": duplicate,
            "skipped_conflict": conflict,
        }
        if problems:
            # 跳过的坏组明细此前被 CLI 丢弃，脚本只能看到计数
            payload["skipped_groups"] = problems[:100]
        if dry_run:
            payload["would_import"] = would_import
            # 越限原因不能丢：迁移脚本据预览结论放行后真实导入会退出 1
            export_limit_problem = result.get("export_limit_problem")
            if export_limit_problem:
                payload["export_limit_problem"] = str(export_limit_problem)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    detail_parts = []
    if duplicate:
        detail_parts.append(f"{duplicate} 条已存在")
    if invalid:
        detail_parts.append(f"{invalid} 条无效")
    if conflict:
        detail_parts.append(
            f"{conflict} 条因布局冲突未导入（请整份编辑或 kb-delete --group 后重试）"
        )
    detail = f"（{' / '.join(detail_parts)}）" if detail_parts else ""
    if dry_run:
        print(
            f"预览：将导入 {would_import} 条知识片段，"
            f"跳过 {skipped} 条{detail}（未写入）"
        )
        export_limit_problem = str(result.get("export_limit_problem") or "")
        if export_limit_problem:
            # 预览已判定越限：真实导入会被拒绝，明确告警而不是只报条数
            print(
                f"警告：{export_limit_problem}（真实导入会被拒绝）",
                file=sys.stderr,
            )
        return 0
    print(f"已导入 {imported} 条知识片段，跳过 {skipped} 条{detail}")
    return 0


def run_knowledge_list_standalone(
    query: str = "", limit: int = 50, as_json: bool = False
) -> int:
    """列出知识片段（`python cli.py kb-list [关键词] [--json]`）。

    ``--json`` 输出 ``{ok, query, total, count, items}``（items 为原始
    id / content / metadata）。

    Returns:
        0 列出成功；1 知识库不可用或读取失败
    """
    from utils.knowledge_admin import list_documents
    from utils.knowledge_stats import knowledge_status

    status = knowledge_status()
    if not status.get("available"):
        reason = status.get("reason", "未知原因")
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"知识库不可用：{reason}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"知识库不可用：{reason}")
        return 1
    try:
        data = list_documents(limit=limit, offset=0, query=query)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"读取失败：{exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"读取失败：{exc}")
        return 1

    items = data.get("items") or []
    total = data.get("total", len(items))
    if as_json:
        from utils.json_safe import sanitize_json

        print(
            json.dumps(
                sanitize_json(
                    {
                        "ok": True,
                        "query": query,
                        "total": total,
                        "count": len(items),
                        "items": items,
                    }
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    suffix = (
        f"（关键词：{_single_line_safe(query)}）" if query else ""
    )
    print(f"共 {total} 条{suffix}，显示前 {len(items)} 条（按 id 倒序）")
    for item in items:
        meta = item.get("metadata") or {}
        # 分类 / 标题来自知识元数据（备份导入可携带换行）：单行化，
        # 否则换行会把一条列表行拆成两条、伪造出条目
        category = _single_line_safe(
            meta.get("category") or meta.get("title") or ""
        )
        preview = _plain_safe(
            " ".join(str(item.get("content", "")).split())[:60]
        )
        tag = f" · {category}" if category else ""
        chunk = ""
        try:
            # 库里可能存有损坏的 parts（JSON 容器的 Infinity → int(inf)
            # 抛 OverflowError）：与 knowledge_admin._meta_int 同口径兜底，
            # 不能让整个 kb-list 展示路径崩掉
            parts = int(meta.get("parts") or 1)
        except (TypeError, ValueError, OverflowError):
            parts = 1
        if parts > 1:
            chunk = f" · 分片 {meta.get('part') or '?'}/{parts}"
        print(f"  #{item['id']}{tag}{chunk}  {preview}")
    return 0


def run_knowledge_categories_standalone(as_json: bool = False) -> int:
    """打印知识片段分类统计（用于 `python cli.py kb-categories`）。

    Args:
        as_json: 输出机器可读的 JSON（便于监控 / 脚本）

    Returns:
        0 读取成功；1 知识库不可用或读取失败
    """
    from utils.knowledge_admin import list_categories
    from utils.knowledge_stats import knowledge_status

    status = knowledge_status()
    if not status.get("available"):
        reason = status.get("reason", "未知原因")
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"知识库不可用：{reason}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"知识库不可用：{reason}")
        return 1
    try:
        categories = list_categories()
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": f"读取失败：{exc}"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"读取失败：{exc}")
        return 1

    total = sum(int(item.get("count") or 0) for item in categories)
    if as_json:
        print(
            json.dumps(
                {"categories": categories, "total": total},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not categories:
        print("暂无分类信息（知识片段未设置 category 元数据）")
        return 0
    print(f"知识分类：{len(categories)} 个分类，共 {total} 片")
    for item in categories:
        # 分类名来自知识正文 / 元数据：ESC / OSC 序列不能直达终端，
        # 换行还会把一条分类行拆成两条
        print(
            f"  · {_single_line_safe(item['category'])}  {item['count']} 片"
        )
    return 0


def run_knowledge_search_standalone(
    query: str, top_k: int = 5, as_json: bool = False
) -> int:
    """语义检索知识片段（`python cli.py kb-search <关键词> [--top-k N] [--json]`）。

    与 Web 面板的语义检索、RAG 问答共用同一条检索链路（嵌入模型 + Milvus）。

    Returns:
        0 检索成功（含无结果）；1 知识库不可用或检索失败
    """
    from utils.knowledge_admin import search_documents
    from utils.knowledge_stats import knowledge_status

    def _fail(error: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": error},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(error)
        return 1

    status = knowledge_status()
    if not status.get("available"):
        return _fail(f"知识库不可用：{status.get('reason', '未知原因')}")
    try:
        results = search_documents(query, top_k=top_k)
    except FileNotFoundError:
        return _fail("知识库未初始化")
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"检索失败：{exc}")

    if as_json:
        from utils.json_safe import sanitize_json

        print(
            json.dumps(
                sanitize_json(
                    {"query": query, "top_k": top_k, "results": results}
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not results:
        print(f"没有与「{_single_line_safe(query)}」相关的内容")
        return 0
    print(
        f"语义检索「{_single_line_safe(query)}」：{len(results)} 条结果"
        "（按相似度排序）"
    )
    for item in results:
        metadata = item.get("metadata") or {}
        # 与 kb-list 同口径：元数据里的换行会把结果行拆开
        category = _single_line_safe(
            metadata.get("category") or metadata.get("title") or ""
        )
        preview = _plain_safe(
            " ".join(str(item.get("content", "")).split())[:60]
        )
        bits: list[str] = []
        if item.get("id") is not None:
            bits.append(f"#{item['id']}")
        if category:
            bits.append(str(category))
        distance = item.get("distance")
        if isinstance(distance, (int, float)):
            bits.append(f"相似度 {float(distance):.3f}")
        prefix = " · ".join(bits)
        if prefix and preview:
            print(f"  {prefix}  {preview}")
        elif prefix:
            print(f"  {prefix}")
        elif preview:
            print(f"  {preview}")
    return 0


def run_knowledge_show_standalone(doc_id: int, as_json: bool = False) -> int:
    """查看知识片段（多分片按整篇拼接，`python cli.py kb-show <id> [--json]`）。

    与面板「编辑整份文档」同一实现（``get_document_group``）：带 group 的
    记录按 part 顺序拼接为整篇，便于在终端核对拆分结果。

    Returns:
        0 查看成功；1 片段不存在 / 知识库不可用 / 读取失败
    """
    from utils.knowledge_admin import get_document_group
    from utils.knowledge_stats import knowledge_status

    def _fail(error: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": error},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(error)
        return 1

    status = knowledge_status()
    if not status.get("available"):
        return _fail(f"知识库不可用：{status.get('reason', '未知原因')}")
    try:
        document = get_document_group(doc_id)
    except FileNotFoundError:
        return _fail("知识库未初始化")
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"读取失败：{exc}")
    if document is None:
        return _fail(f"知识点 #{doc_id} 不存在")
    if as_json:
        from utils.json_safe import sanitize_json

        print(json.dumps(sanitize_json(document), ensure_ascii=False, indent=2))
        return 0
    parts = int(document.get("parts") or 1)
    group = str(document.get("group") or "")
    content = str(document.get("content") or "")
    size = int(document.get("size") or len(content))
    meta = [f"#{doc_id}"]
    if parts > 1:
        if group:
            meta.append(f"整篇 {parts} 片")
            missing = int(document.get("missing_parts") or 0)
            if missing:
                meta.append(f"缺少 {missing} 片")
        else:
            # 旧版多分片记录没有 group：这里只有当前一片，不能标成「整篇」
            part_no = int(document.get("part") or 0)
            label = f"分片 {part_no}/{parts}" if part_no else f"分片（共 {parts} 片）"
            meta.append(f"{label}（旧数据无 group，无法拼接整篇）")
    if group:
        meta.append(f"group {_single_line_safe(group)}")
    meta.append(f"{size} 字")
    print(" · ".join(meta))
    print()
    # 知识内容可经 Web 新增 / 备份导入写入 ESC / OSC（schema 不拦控制字符）：
    # 原样 print 会在支持的终端里执行剪贴板写入 / 清屏 / 伪造链接
    print(_plain_safe(content))
    return 0


def _cli_fail(message: str, as_json: bool) -> int:
    """维护命令的统一失败输出：``--json`` 模式下输出 ``{ok: false, error}``。

    只打纯文本会让脚本的 JSON 解析直接失败——同一命令其它输出都是 JSON，
    失败也必须保持同一契约（与 trips-dedupe / kb-* 的 ``_fail`` 一致）。
    """
    if as_json:
        print(
            json.dumps(
                {"ok": False, "error": message},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(message)
    return 1


def run_stats_standalone(
    user_id: str, as_json: bool = False, today: date | None = None
) -> int:
    """用户数据概览（`python cli.py stats <user_id> [--json] [--today DATE]`）。

    只读汇总：偏好条数、行程统计（总数 / 出行天数 / 到访城市 / 进行中 /
    即将出行）、会话与消息数（含归档数），与 Web 记忆面板同口径。
    ``today`` 显式传入面板的浏览器日期：缺省仍按进程本地日期（旧行为）。

    Returns:
        0 汇总成功；1 参数 / 读取失败
    """

    from utils.travel_stats import summarize_travel

    # 概览的行程统计只取一次「今天」：请求级时钟绑定时与回合内其它环节
    # 同一口径，未绑定时与 datetime.now().date() 相同
    if today is None:
        from utils.clock import today as clock_today

        today = clock_today()

    if not _valid_web_id(user_id):
        return _cli_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线",
            as_json,
        )
    try:
        store = _open_cli_store(user_id)
    except _QuarantinedMemoryError as exc:
        # stats 的 --json 契约包含 corrupt_backup 字段（脚本按它定位隔离文件）
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        # 隔离失败 / 无可用备份时 backup 为空串：按路径消费
                        # 该字段的脚本会把 "" 当 CWD 使用，统一输出 null
                        "corrupt_backup": exc.backup or None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(str(exc)))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _cli_fail(f"打开长期记忆失败：{exc}", as_json)
    try:
        # 损坏文件被隔离后存储以空快照启动：读到的全 0 不是「这个用户没有
        # 数据」，直接按成功返回会让备份 / 清理脚本误判，必须显式报告
        corrupt_backup = getattr(store, "get_recovered_corrupt_backup", None)
        quarantined = corrupt_backup() if callable(corrupt_backup) else None
        if quarantined:
            message = (
                f"记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前统计基于空快照，可用备份文件恢复）"
            )
            if as_json:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": message,
                            "corrupt_backup": str(quarantined),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                print(message)
            return 1
        try:
            preferences = store.get_preference()
            trips = store.get_trip_history(limit=None)
            # 只读汇总只需要计数与去重集合：PostgreSQL 后端整表取回正文
            # 在几十万条历史时峰值内存超过 1GB，优先走轻量接口
            chat_summary = getattr(store, "get_chat_summary", None)
            if callable(chat_summary):
                summary = chat_summary()
                message_count = int(summary.get("messages") or 0)
                session_ids = {
                    sid
                    for item in (summary.get("sessions") or ())
                    if (sid := _countable_session_id(item)) is not None
                }
            else:
                history = store.get_chat_history()
                message_count = len(history)
                session_ids = {
                    sid
                    for item in history
                    if (sid := _countable_session_id(item.get("session_id")))
                    is not None
                }
            archived = store.get_archived_sessions() or []
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _cli_fail(f"读取数据失败：{exc}", as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 与面板 archived_count 同口径：只统计仍有消息的归档会话，幽灵归档
    # （会话已删 / 从未落库）不计入，否则统计永久偏大且 CLI 无法清理；
    # 重复条目（整数 42 与字符串 "42" 并存）按字符串去重只计一次。
    # 首尾空白 strip 与 _session_summaries / session-show / Web _id_set
    # 一致（历史脏条目 " s1 " 在存储层也按已归档处理）；None 跳过，
    # 不能把 None 折成 "None" 误配真实会话
    archived_alive = {
        text
        for sid in archived
        if sid is not None and (text := str(sid).strip()) in session_ids
    }
    travel = summarize_travel(trips, today=today)
    # 与面板 / 状态接口同口径：null / 空白 / 全空列表与不可寻址脏键
    # 不计入偏好条数（与 webapp 的 /api/status 同一函数）
    visible = visible_preferences(preferences)
    payload: dict[str, Any] = {
        "user_id": user_id,
        "preferences": len(visible),
        "travel": travel,
        "sessions": {
            "total": len(session_ids),
            "messages": message_count,
            "archived": len(archived_alive),
        },
    }
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"用户 {user_id} 概览")
    print(f"  · 偏好 {payload['preferences']} 条")
    print(
        f"  · 行程 {travel['total_trips']} 条（出行 {travel['total_days']} 天 / "
        f"到访 {travel['cities']} 个城市 / 进行中 {travel['active']} / "
        f"即将出行 {travel['upcoming']}）"
    )
    print(
        f"  · 会话 {payload['sessions']['total']} 个"
        f"（消息 {payload['sessions']['messages']} 条，"
        f"归档 {payload['sessions']['archived']}）"
    )
    return 0


def run_user_export_standalone(
    user_id: str, target_dir: str | None = None, with_knowledge: bool = False
) -> int:
    """把用户长期记忆导出为 JSON + Markdown
    （`python cli.py user-export <user_id> [dir] [--with-knowledge]`）。

    ``--with-knowledge`` 把全局知识库片段一并写入 JSON（一体化备份，便于
    迁移到另一台机器后一次恢复）。知识库是全局存量、可被推到导出上限
    之外：仅知识轴超限（或分片计划暂无法核对）且用户数据本身仍可导出时，
    备份省略 ``knowledge`` 段继续写出（退出码 0，stderr 警告），知识库请
    单独使用 ``kb-export``；用户数据轴超限仍中止（退出码 1）。

    与交互模式的 export 命令输出同两份文件（utils.exporter.export_files）：
    偏好、历史行程、统计与全部对话历史；默认写入 `exports/`。

    Returns:
        0 导出成功；1 参数 / 读取 / 写入失败
    """
    from datetime import datetime
    from pathlib import Path

    from utils.exporter import export_files, write_export_files

    if not _valid_web_id(user_id):
        print("用户 ID 只能包含中文、字母、数字、下划线和短横线")
        return 1
    try:
        store = _open_cli_store(user_id)
    except _QuarantinedMemoryError as exc:
        # 与下方快照检查同一文案：脚本按「导出中止」识别中止原因
        print(_plain_safe(f"导出中止：{exc}（当前会导出空快照）"))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        print(f"打开长期记忆失败：{exc}")
        return 1
    try:
        try:
            # 损坏文件已被隔离时以空快照启动：继续导出会写出一份全空的
            # 「成功备份」，只按退出码判断的备份脚本会据此清理原数据
            quarantined = _recovered_corrupt_backup(store)
            if quarantined:
                print(
                    _plain_safe(
                        "导出中止：记忆文件损坏，已隔离备份到 "
                        f"{quarantined}（当前会导出空快照）"
                    )
                )
                return 1
            data: dict[str, Any] = {
                "version": 1,
                "user_id": user_id,
                "session_id": "",
                "exported_at": datetime.now().isoformat(),
            }
            snapshot = getattr(store, "export_snapshot", None)
            if callable(snapshot):
                # 一致快照：统计与列表同一版本（并发写入不会让备份对不上）
                data.update(snapshot())
            else:
                data.update(
                    {
                        "preferences": store.get_preference(),
                        "trip_history": store.get_trip_history(limit=None),
                        "chat_history": store.get_chat_history(),
                        "session_titles": store.get_session_titles(),
                        "pinned_sessions": store.get_pinned_sessions(),
                        "archived_sessions": store.get_archived_sessions(),
                        "statistics": store.get_statistics(),
                    }
                )
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            print(f"读取用户数据失败：{exc}")
            return 1
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if with_knowledge:
        from utils.knowledge_admin import export_documents

        try:
            data["knowledge"] = export_documents()
        except Exception as exc:  # noqa: BLE001 - 备份不完整时中止而不是静默
            print(f"读取知识库失败：{exc}")
            return 1

    from utils.exporter import sanitize_backup_data
    from utils.user_import import export_backup_limit_problem

    # 预检必须与落盘内容同口径：export_files 写盘前会 sanitize_backup_data
    # （孤立代理项转义 / 非有限数归一），Web /api/export 同样先清洗再预检。
    # 用原始行预检会把含代理项的知识行误判「恢复时会被跳过」（写出后其实
    # 是合法内容），计划体积轴也漏算这些行恢复时的重切分体积。
    data = sanitize_backup_data(data)
    # 与 Web GET /api/export 同一可见偏好口径：面板 / CLI 无法寻址或空值的
    # 隐形偏好在恢复时必被导入端跳过，不能计入上限预检、更不能让 CLI 备份
    # 因「原始行数超 200」中止（同一账号从面板导出却成功）
    prefs = data.get("preferences")
    if isinstance(prefs, dict):
        data["preferences"] = visible_preferences(prefs)
    # 导出文件固定 LF（exporter write_text_atomic newline="\n"）：体积轴
    # 按 LF 估算，CLI 与 Web 导出同字节、同口径。原始备份与「导入空库」
    # 的知识分片计划都要可导入：前者是导入端规划前的硬上限，后者覆盖
    # 长文档重切分后的真实恢复体积。
    warnings: dict[str, object] = {}
    reasons: dict[str, object] = {}
    # data 刚清洗过：体积轴直接复用这一份（pre_sanitized），并把按导出格式
    # 序列化出的字节回填到 prepared——通过后写盘用的就是同一串字节，
    # 不再清洗一遍、dumps 一遍
    prepared: dict[str, Any] = {}
    problem = export_backup_limit_problem(
        data,
        warning_out=warnings,
        reason_out=reasons,
        pre_sanitized=True,
        prepared_out=prepared,
    )
    knowledge_omitted = ""
    if problem and "knowledge" in data:
        # 知识库是全局存量：知识管理导入 / CLI kb-import 不受导出上限
        # 约束，可被推到超出上限。只让知识轴超限/无法规划时省略知识段
        # 继续导出（用户数据仍可恢复），而不是让备份永久无法产出。
        without_knowledge = {
            key: value for key, value in data.items() if key != "knowledge"
        }
        if (
            export_backup_limit_problem(
                without_knowledge,
                pre_sanitized=True,
                prepared_out=prepared,
            )
            is None
        ):
            data = without_knowledge
            if reasons.get("knowledge") == "planning-failed":
                knowledge_omitted = (
                    "知识库暂时无法核对分片体积，本次备份不含知识片段"
                    "（用户数据仍可恢复；请稍后重试获得含知识的备份）"
                )
            else:
                knowledge_omitted = (
                    "知识库整体超出导出上限，本次备份不含知识片段"
                    "（用户数据仍可恢复；知识库需先在源机把片段删除到导出"
                    "上限以内，再单独 kb-export / 迁移）"
                )
            problem = None
    if problem:
        print(
            f"导出中止：{problem}（该文件将无法再导入恢复，"
            "请先清理部分旧会话 / 行程后重试）"
        )
        return 1
    for warning_key in (
        "knowledge_skipped",
        "trips_skipped",
        "preferences_skipped",
    ):
        warning = str(warnings.get(warning_key) or "")
        if warning:
            print(f"警告：{warning}", file=sys.stderr)
    if knowledge_omitted:
        print(f"警告：{knowledge_omitted}", file=sys.stderr)

    out_dir = Path(target_dir) if target_dir else Path("exports")
    try:
        # 体积预检已按导出格式序列化过：直接写同一串字节（与预检同源），
        # 不再清洗 + indent=2 序列化一遍；文件命名口径由 exporter 统一
        if prepared.get("cleaned") is not None and "json_bytes" in prepared:
            paths = write_export_files(
                prepared["cleaned"], prepared["json_bytes"], out_dir
            )
        else:
            paths = export_files(data, out_dir)
    except (OSError, UnicodeEncodeError) as exc:
        print(f"写入失败：{_single_line_safe(exc)}")
        return 1
    for path in paths:
        print(f"已导出：{_single_line_safe(path)}")
    return 0


def run_user_import_standalone(
    user_id: str,
    json_path: str,
    as_json: bool = False,
    dry_run: bool = False,
    skip_knowledge: bool = False,
) -> int:
    """从 user-export 的 JSON 备份恢复用户数据
    （`python cli.py user-import <user_id> <json_path> [--dry-run] [--json]`）。

    恢复偏好、行程、聊天消息与会话元数据（标题 / 置顶 / 归档）；统计字段
    由存储层在写入时自行累计。重复导入幂等：行程按存储层去重，聊天消息按
    （会话, 角色, 内容）多重集去重。非法条目逐条跳过并列出。
    ``dry_run=True`` 只预览将新增 / 更新 / 跳过的数量，不写库。

    Returns:
        0 至少恢复一类数据（含部分条目被跳过）；1 参数 / 读取 / 写入失败
        或没有可恢复的数据
    """
    import io

    from utils.user_import import (
        MAX_BACKUP_BYTES,
        MAX_BACKUP_RAW_BYTES,
        import_user_data,
        merged_backup_limit_problem,
        parse_user_export,
        preview_user_import,
    )
    from utils.errors import PartialImportError

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not json_path or json_path.startswith("-"):
        return _fail("请提供 JSON 备份文件路径")
    try:
        # 原始字节预检按编码折算：UTF-16 / UTF-32 的 JSON 合法且可恢复，
        # 但同样的内容体积是 UTF-8 的 2 / 4 倍，按原始字节套 50MB 会误拒
        # 解码后远小于上限的备份（面板 /api/import 本身不限编码）。UTF-8
        # 分支给 ensure_ascii 转义留出膨胀空间（与 Web 64MB 请求体同口径），
        # 逻辑 50MB 上限在解析后按导出形状复核。
        budget = MAX_BACKUP_RAW_BYTES
        with io.open(json_path, "rb") as probe:
            head = probe.read(4)
        if head.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            budget = 4 * MAX_BACKUP_BYTES + 4
        elif head.startswith((b"\xff\xfe", b"\xfe\xff")):
            budget = 2 * MAX_BACKUP_BYTES + 2
        if os.path.getsize(json_path) > budget:
            return _fail(
                "备份文件原始体积超过读取上限，请拆分后恢复"
                "（逻辑导出上限 50 MB）"
            )
    except OSError:
        # 不存在 / 不可读交给下面的读取步骤给出具体原因
        pass
    try:
        # 与 /api/import 同一编码口径：按 BOM 识别 UTF-16 / UTF-32（记事本
        # 「另存为 Unicode」/ 第三方工具产物），其余按 UTF-8（剥 BOM）。
        # 非 UTF-8 的 GBK / ANSI 仍明确拒绝，不做静默替换
        with io.open(json_path, "rb") as fh:
            raw = fh.read()
        if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            text = raw.decode("utf-32")
        elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            text = raw.decode("utf-8-sig")
    except FileNotFoundError:
        return _fail(f"文件不存在：{json_path}")
    except UnicodeDecodeError as exc:
        return _fail(
            f"读取备份失败：{exc}（文件需为 UTF-8 / UTF-16 编码）"
        )
    except OSError as exc:
        return _fail(f"读取备份失败：{exc}")

    parse_stats: dict[str, int] = {}
    # 「已写入、仅作保真处理」的说明走独立列表：混进 errors 会被统一
    # 打印成「跳过：」，与计数（已恢复）自相矛盾
    parse_warnings: list[str] = []
    sections, errors = parse_user_export(
        text, stats_out=parse_stats, warnings_out=parse_warnings
    )
    if skip_knowledge:
        sections.pop("knowledge", None)
    # 只含 knowledge 段的备份在 --skip-knowledge 后没有用户数据可恢复：
    # sections 里仍有空列表键（truthy），必须按「内容是否为空」判断
    has_user_data = any(
        sections.get(key)
        for key in (
            "preferences",
            "trips",
            "messages",
            "titles",
            "pinned",
            "archived",
            "knowledge",
        )
    )
    if not sections or not has_user_data:
        hint = (
            "（备份只含知识片段，已按 --skip-knowledge 跳过）"
            if skip_knowledge
            else ""
        )
        detail = "；".join(errors[:5])
        return _fail(
            f"没有可恢复的数据{hint}{f'（{detail}）' if detail else ''}"
        )

    # 与 Web 面板的恢复路径同口径：墓碑期内刚被删除的会话不能在恢复里复活；
    # 保留字会话（如 export）在面板永远打不开，也一并跳过。CLI 进程只能读取
    # 共享 Redis 墓碑（Web 的进程内墓碑表不跨进程），未配置 REDIS_URL 时
    # 无法感知其它进程刚删除的会话。
    from utils.session_ids import RESERVED_SESSION_IDS
    from utils.tombstones import is_sessions_deleted, tombstone_checks_available
    from utils.user_import import (
        _require_import_baseline,
        drop_sessions,
        knowledge_only_limit_hint,
    )

    candidate_sessions = {
        message.get("session_id")
        for message in sections.get("messages") or []
        if message.get("session_id")
    } | {
        trip.get("session_id")
        for trip in sections.get("trips") or []
        if trip.get("session_id")
    }
    deleted_sessions = is_sessions_deleted(user_id, candidate_sessions)
    # 共享墓碑通道不可用（未配置 REDIS_URL / Redis 读取失败 / 冷却）时，
    # 上面的「未删除」结论只是 fail-open：必须提示用户，否则面板刚删除
    # 的会话会被备份静默恢复。提示性字段，不影响恢复结果与退出码
    tombstone_check_unavailable = not tombstone_checks_available()
    skipped_sessions = {
        session_id
        for session_id in candidate_sessions
        if session_id in RESERVED_SESSION_IDS
        or str(session_id) in deleted_sessions
    }
    active_sessions = set(candidate_sessions) - skipped_sessions
    skipped_emptied_sections = False
    # 迟到删除回滚失败的会话（消息已随恢复写回）：独立于「跳过」清单，
    # 并让整体 ok=false / 退出码 1——被删会话已复活，不能以成功汇报
    rollback_failures: list[str] = []
    if skipped_sessions:
        for session_id in sorted(skipped_sessions):
            if session_id in RESERVED_SESSION_IDS:
                errors.append(f"会话 {session_id} 使用了保留字，已跳过其消息")
            else:
                errors.append(f"会话 {session_id} 最近被删除，已跳过其消息")
        drop_sessions(sections, skipped_sessions)
        # has_user_data 是剔除前判定的：drop 后可能已无任何可恢复条目
        skipped_emptied_sections = not any(
            sections.get(key)
            for key in (
                "preferences",
                "trips",
                "messages",
                "titles",
                "pinned",
                "archived",
                "knowledge",
            )
        )

    # 与 Web /api/import 同口径复核「恢复后仍可导出」：真正的合并体积
    # 复核由 import_user_data 在导入互斥锁内用更新快照执行（且在任何
    # 写入之前）；解析并剔除后的 sections 已被截断到各条数上限，锁外的
    # 条数 / 体积预检恒为空操作，只会多付一次全量快照读取，不再执行
    try:
        # 隔离态允许恢复：user-import 是被隔离账号唯一的产品内恢复路径
        store = _open_cli_store(user_id, allow_quarantined=True)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        def _rollback_late_deleted(
            sessions: set[str] | None = None,
        ) -> tuple[set[str], set[str]]:
            """回滚写入期间被其它实例删除的会话，返回（已回滚, 已清元数据）。

            只删除本次导入实际写入的消息（``applied["added_messages"]``）：
            墓碑可能来自「删除失败、撤销墓碑又失败」的窗口，按整会话删除
            会连导入前既有历史一起抹掉。回滚后会话仍有历史时保留其余数据
            并如实报告；仅当会话已无消息时才清理导入带来的标题 / 置顶 /
            归档与行程链接。
            """
            target = (
                is_sessions_deleted(user_id, active_sessions)
                if sessions is None
                else sessions
            )
            added_messages = list(applied.get("added_messages") or [])
            rolled_back: set[str] = set()
            cleared_metadata: set[str] = set()
            for session_id in sorted(target):
                sid = str(session_id)
                mine = [
                    message
                    for message in added_messages
                    if str(message.get("session_id") or "") == sid
                ]
                try:
                    deleter = getattr(
                        store, "delete_imported_messages", None
                    )
                    if mine:
                        if not callable(deleter):
                            raise RuntimeError(
                                "存储后端不支持按导入批次回滚"
                            )
                        removed = int(deleter(mine) or 0)
                    else:
                        removed = 0
                    remaining = store.get_chat_history(session_id=sid)
                except Exception as exc:  # noqa: BLE001 - 尽力回滚
                    # 回滚失败：被删会话的消息仍在库中（已复活），不能
                    # 与成功回滚 / 常规跳过混在一起，也不能报成功
                    rollback_failures.append(
                        f"会话 {sid} 在恢复写入期间被删除，"
                        f"回滚失败：{exc}"
                    )
                    continue
                if not remaining:
                    # 会话已无消息（删除确实生效 / 只由本次导入写入）：
                    # 清掉导入带来的元数据与行程链接，避免面板残留幽灵
                    try:
                        clear_meta = getattr(
                            store, "clear_session_metadata", None
                        )
                        if callable(clear_meta):
                            clear_meta(sid)
                        clear_links = getattr(
                            store, "clear_session_trip_links", None
                        )
                        if callable(clear_links):
                            clear_links(sid)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(
                            f"会话 {sid} 的元数据清理失败：{exc}"
                        )
                    else:
                        cleared_metadata.add(sid)
                    rolled_back.add(sid)
                    errors.append(
                        f"会话 {sid} 在恢复写入期间被删除，"
                        f"已回滚 {removed} 条消息"
                    )
                elif removed:
                    rolled_back.add(sid)
                    errors.append(
                        f"会话 {sid} 在恢复写入期间被删除，"
                        f"已回滚本次导入的 {removed} 条消息，"
                        "导入前的历史保持不变"
                    )
                else:
                    # 墓碑存在但会话仍有历史：删除未生效或已被撤销，
                    # 不能把导入前的数据当回滚对象
                    errors.append(
                        f"会话 {sid} 曾被标记删除但仍有历史"
                        "（删除未生效或已撤销），未改动"
                    )
            return rolled_back, cleared_metadata

        try:
            # 合并体积复核只在预览时做：真正的写入由 import_user_data 在
            # 导入互斥锁内先用更新快照执行同一复核（且在任何写入之前），
            # 锁外再跑一次只会把全量知识库导出与序列化重复一遍。
            # 知识轴无法核对（现有库读不到 / 规划失败）时本次不写知识段、
            # 如实上报，绝不放行未核对的全局知识库增长
            knowledge_skip_reason = ""
            if dry_run:
                # 预览需要账号现有数据做基线豁免与合并复核；快照只全量
                # 读取一次。读取失败按可重试错误展示：预览与真实执行的
                # 结论必须一致（退化为只查备份自身会低估合并体积）
                snapshot = _require_import_baseline(store)
                knowledge_unverified: dict[str, str] = {}
                merged_problem = merged_backup_limit_problem(
                    store,
                    sections,
                    existing=snapshot,
                    crlf=False,
                    knowledge_unverified=knowledge_unverified,
                )
                if merged_problem:
                    hint = knowledge_only_limit_hint(
                        store, sections, existing=snapshot
                    )
                    if hint:
                        return _fail(f"恢复中止：{merged_problem}{hint}")
                    return _fail(
                        f"恢复中止：{merged_problem}"
                        "（恢复后账号导出的备份将超过导入上限，"
                        "请先清理数据或拆分备份）"
                    )
                knowledge_skip_reason = knowledge_unverified.get("reason", "")
                counts = preview_user_import(
                    store, sections, knowledge_unverified=knowledge_skip_reason
                )
            else:
                applied: dict[str, Any] = {}
                counts = import_user_data(
                    store,
                    sections,
                    knowledge_unverified=knowledge_skip_reason,
                    applied_out=applied,
                )
                # 写库期间其它实例可能删除某个会话：最后再查一次共享墓碑
                # 并回滚本次导入写入的消息，避免迟到的删除被恢复写回
                late_deleted = is_sessions_deleted(user_id, active_sessions)
                if not tombstone_checks_available():
                    # 写库期间墓碑通道失效：迟到复查同样是 fail-open，
                    # 输出口径与预检查阶段保持一致
                    tombstone_check_unavailable = True
                (
                    rolled_back_sessions,
                    cleared_metadata_sessions,
                ) = _rollback_late_deleted(late_deleted)
                if rolled_back_sessions:
                    # 按本次**实际生效**的集合扣减（与 Web /api/import 同
                    # 口径）：备份段会把从未恢复的会话也扣掉；消息数按实际
                    # 新增逐会话求和，避免「备份 N 条、只写入 M 条」多扣
                    messages_by_session = applied.get(
                        "messages_by_session"
                    ) or {}
                    deducted = sum(
                        int(messages_by_session.get(session_id, 0))
                        for session_id in rolled_back_sessions
                    )
                    if deducted:
                        counts["messages_added"] = max(
                            0,
                            int(counts.get("messages_added") or 0) - deducted,
                        )
                    for key in ("titles", "pinned", "archived"):
                        applied_keys = set(applied.get(key) or ())
                        counts[key] = max(
                            0,
                            int(counts.get(key) or 0)
                            - len(
                                cleared_metadata_sessions & applied_keys
                            ),
                        )
                # 净零导入（新增条数恰等于迟到回滚条数）会让 Web 侧
                # 「条数 + 首尾」指纹回到原值：推进跨进程版本，让其它
                # worker 的会话聚合 / 用量缓存立即失效（与 /api/import
                # finally 同口径）；force=True 保证故障冷却期也真实尝试
                from context.storage import bump_session_cache_version

                bump_session_cache_version(user_id, force=True)
        except PartialImportError as exc:
            # 部分成功（消息段已提交、后续段失败）也要执行迟到删除回滚：
            # 写入期间被其它实例 / CLI 删除的会话不能把消息永久写回。
            # applied 不计（异常路径未知），重跑幂等、失败文案口径不变
            if not dry_run:
                _rollback_late_deleted()
                # 已提交的部分改变了会话 / 用量数据：推进跨进程缓存版本，
                # 其它 worker 最多 30 分钟的旧聚合缓存立即失效（与成功
                # 路径同口径；失败只记 warning，未配置 Redis 时 no-op）
                from context.storage import bump_session_cache_version

                bump_session_cache_version(user_id, force=True)
            # 已提交的部分必须如实报告：只说「失败」会让用户以为整份
            # 没导入而换文件 / 丢弃备份，数据停留在半份状态
            action = "预览" if dry_run else "写入"
            return _fail(
                f"{action}失败：{exc}"
                f"（已提交 {exc.created} 条新增、{exc.updated} 条更新；"
                "重复导入按路线+日期去重，可安全重跑，请保留原备份）"
            )
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            action = "预览" if dry_run else "写入"
            return _fail(f"{action}失败：{exc}")
        except BaseException:
            # Ctrl-C / 进程终止（KeyboardInterrupt、SystemExit 等）：
            # 消息段可能已提交，写入期间被删的会话仍需回滚，否则已删
            # 会话的消息被永久写回。尽力而为：回滚失败只写 stderr，
            # 绝不掩盖原始中断；不汇报具体条数（中断时无法确认实际
            # 已持久化的部分），提示可安全重跑即可
            if not dry_run:
                try:
                    _rollback_late_deleted()
                except Exception:  # noqa: BLE001 - 不掩盖原始中断
                    rollback_failures.append(
                        "恢复被中断，迟到删除回滚失败"
                    )
                for failure in rollback_failures:
                    print(
                        f"警告：{_single_line_safe(failure)}",
                        file=sys.stderr,
                    )
            raise
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 解析阶段整组丢弃的残缺知识分片不会进入 import_documents：并入
    # knowledge_skipped（README 承诺这些行恢复时计入该计数）；
    # --skip-knowledge 是用户主动跳过，不把解析丢弃算作跳过
    dropped_knowledge = int(parse_stats.get("knowledge_dropped") or 0)
    if dropped_knowledge and not skip_knowledge:
        counts["knowledge_skipped"] = (
            int(counts.get("knowledge_skipped") or 0) + dropped_knowledge
        )
    knowledge_error = str(counts.pop("knowledge_error", "") or "")
    incomplete = bool(counts.pop("recovery_incomplete", False))
    rollback_failed = bool(rollback_failures)
    ok = not knowledge_error and not incomplete and not rollback_failed
    if ok and skipped_emptied_sections:
        # 备份条目全部落在墓碑期 / 保留字会话：本次没有恢复任何数据。
        # 函数契约：没有可恢复的数据返回 1，不能以「已恢复」+ 退出码 0
        # 让灾难恢复脚本把空恢复当成功
        detail = "；".join(errors[:5])
        return _fail(
            "没有可恢复的数据（备份中的会话均处于墓碑期或使用了保留字，"
            f"已全部跳过）{f'（{detail}）' if detail else ''}"
        )
    if tombstone_check_unavailable:
        # 并入「说明」区（不放进 skipped / errors：它不是被跳过的条目）
        parse_warnings = [
            *parse_warnings,
            "本次无法检查共享删除墓碑（REDIS_URL 未配置或读取失败），"
            "刚在 Web 面板删除的会话可能被备份恢复写回；"
            "如刚删除过会话，请刷新面板确认",
        ]
    if as_json:
        print(
            json.dumps(
                {
                    "ok": ok,
                    "user_id": user_id,
                    "path": json_path,
                    "dry_run": dry_run,
                    "skip_knowledge": skip_knowledge,
                    "tombstone_check_unavailable": tombstone_check_unavailable,
                    **counts,
                    **({"recovery_incomplete": True} if incomplete else {}),
                    **({"knowledge_error": knowledge_error} if knowledge_error else {}),
                    **({"rollback_failed": True} if rollback_failed else {}),
                    **(
                        {"rollback_errors": rollback_failures}
                        if rollback_failed
                        else {}
                    ),
                    **(
                        {"warnings": parse_warnings}
                        if parse_warnings
                        else {}
                    ),
                    "skipped": errors,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        if dry_run:
            prefix = "预览（未写入）："
        elif incomplete or rollback_failed:
            # 无写回用户数据（隔离证据尚在）/ 有会话回滚失败（消息已复活）：
            # 不能以「已恢复」汇报
            prefix = "已写入："
        else:
            prefix = "已恢复："
        summary = (
            f"{prefix}偏好 {counts['preferences']} 项，行程新增 "
            f"{counts['trips_created']} 条 / 更新 {counts['trips_updated']} 条，"
            f"聊天消息 {counts['messages_added']} 条"
            f"（跳过重复 / 提问已存在轮次的回答 {counts['messages_skipped']} 条），"
            f"标题 "
            f"{counts['titles']} 个，置顶 {counts['pinned']} 个，归档 "
            f"{counts['archived']} 个"
        )
        if dry_run:
            if "knowledge_imported" in counts:
                summary += (
                    f"，知识片段将新增 {counts['knowledge_imported']} 条"
                    f"（跳过 {counts['knowledge_skipped']} 条）"
                )
            else:
                summary += f"，知识片段 {counts.get('knowledge', 0)} 条"
        elif "knowledge_imported" in counts:
            summary += (
                f"，知识片段新增 {counts['knowledge_imported']} 条"
                f"（跳过 {counts['knowledge_skipped']} 条）"
            )
        print(summary)
        if knowledge_error:
            if dry_run:
                # 预览没有写入任何数据：不能声称「用户数据已恢复」
                print(f"❌ {knowledge_error}（预览未写入任何数据）")
            elif incomplete:
                print(f"❌ {knowledge_error}")
            else:
                print(
                    f"❌ {knowledge_error}"
                    "（用户数据已恢复，可稍后重跑补齐知识片段）"
                )
        if incomplete:
            print(
                "⚠ 用户数据未恢复：本次备份没有可写回的用户数据，"
                "账号仍处于记忆隔离状态；请使用含偏好 / 行程 / 消息的备份重试"
            )
        shown_rollback = rollback_failures[:10]
        for error in shown_rollback:
            print(
                f"  ❌ 回滚失败：{_plain_safe(error)}"
                "（被删会话的消息可能已复活，请再次删除该会话）"
            )
        if len(rollback_failures) > len(shown_rollback):
            print(
                f"  … 其余 {len(rollback_failures) - len(shown_rollback)} 条"
                "回滚失败未显示"
            )
        # 保真处理说明（条目已写入）：与「跳过：」区分开，避免用户把
        # 已恢复的行程 / 标题误认为没有导入
        shown_warnings = parse_warnings[:10]
        for warning in shown_warnings:
            print(f"  说明：{_plain_safe(warning)}")
        if len(parse_warnings) > len(shown_warnings):
            print(
                f"  … 其余 {len(parse_warnings) - len(shown_warnings)} 条"
                "说明未显示"
            )
        shown_errors = errors[:10]
        for error in shown_errors:
            print(f"  跳过：{_plain_safe(error)}")
        if len(errors) > len(shown_errors):
            # 截断必须明示：否则用户以为只有 10 处问题，漏修条目被静默丢弃
            print(
                f"  … 其余 {len(errors) - len(shown_errors)} 条跳过原因未显示"
                "（--json 查看完整 skipped 列表）"
            )
    return 0 if ok else 1


def _parse_kb_write_args(
    args: list[str],
) -> tuple[list[str], dict[str, str]] | None:
    """解析 kb-add / kb-update 的 ``<file> [--category X] [--title Y]``。

    返回 (位置参数, 元数据)；未知参数、缺值或位置参数数量不符由调用方检查。
    """
    positional: list[str] = []
    metadata: dict[str, str] = {}
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered in ("--category", "--title") or lowered.startswith(
            ("--category=", "--title=")
        ):
            key = "category" if lowered.startswith("--category") else "title"
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            if value.startswith("-"):
                return None
            # 显式空值（--category "" / --category=   ）是「清除该元数据
            # 键」的指令：与 trip-update 的 --end "" 同口径。判定提前到
            # 这里会让 kb-update 无法清空分类，而 Web 面板一直支持
            metadata[key] = value.strip()
        elif item.startswith("-"):
            return None
        elif not item.strip():
            # 纯空白位置参数（如脚本里 `$FILE` 未设置）按用法错误拒绝，
            # 与导出命令 / user-import 的 strip 口径一致
            return None
        else:
            positional.append(item)
        index += 1
    return positional, metadata


_KB_FILE_MAX_BYTES = 1024 * 1024


def _read_kb_file(path: str) -> str | None:
    from pathlib import Path

    # 体积预检先于读取：read_text 会整份读入内存再解码，GB 级文本 / 误传
    # 的数据库或压缩包会先占满内存才被内容上限拒绝（kb-import 已有同类
    # 预检）。UTF-8 下字节数恒 ≥ 字符数，超过 1 MiB 必然超过添加 / 更新
    # 的字符上限，不会误拒合法文件
    try:
        file_size = os.path.getsize(path)
    except OSError:
        file_size = 0
    if file_size > _KB_FILE_MAX_BYTES:
        print(
            f"读取文件失败：文件过大（{file_size} 字节），"
            "知识内容上限约 2 万字，请拆分后再添加/更新"
        )
        return None
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except MemoryError:
        print("读取文件失败：文件过大，内存不足以整体读入；请拆分后再添加/更新")
        return None
    except UnicodeDecodeError as exc:
        print(f"读取文件失败：{exc}（文件需为 UTF-8 编码）")
        return None
    except OSError as exc:
        print(f"读取文件失败：{exc}")
        return None
    if not text.strip():
        print("知识内容不能为空")
        return None
    return text


def run_knowledge_add_standalone(
    path: str, metadata: dict[str, str] | None = None
) -> int:
    """从文件新增知识片段（`python cli.py kb-add <file> [--category X] [--title Y]`）。

    长内容与 Web / 导入一致按语义边界自动拆分（返回 id 为最后一片）。

    Returns:
        0 添加成功；1 文件 / 知识库 / 写入失败
    """
    from utils.knowledge_admin import add_document
    from utils.knowledge_stats import knowledge_status

    status = knowledge_status()
    if not status.get("available"):
        print(f"知识库不可用：{status.get('reason', '未知原因')}")
        return 1
    text = _read_kb_file(path)
    if text is None:
        return 1
    # 显式空值在新增时无「清除」对象：与省略该参数同义，不能落一个
    # 只有键名的空元数据（面板不会显示、导出仍占体积）
    metadata = {key: value for key, value in (metadata or {}).items() if value} or None
    try:
        result = add_document(text, metadata)
    except FileNotFoundError:
        print("知识库未初始化")
        return 1
    except ValueError as exc:
        print(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        print(f"添加失败：{exc}")
        return 1
    parts = int(result.get("parts") or 1)
    total = result.get("total_count")
    suffix = f"，拆分为 {parts} 片" if parts > 1 else ""
    count = f"（共 {total} 条{suffix}）" if total is not None else ""
    print(f"已添加知识片段 #{result.get('id')}{count}")
    return 0


def run_knowledge_update_standalone(
    doc_id: int, path: str, metadata: dict[str, str] | None = None
) -> int:
    """从文件覆盖更新知识片段（`python cli.py kb-update <id> <file> [--category X] [--title Y]`）。

    带 group 的多分片记录按整组替换（与面板「编辑整份」同一实现）。

    Returns:
        0 更新成功；1 文件 / 知识库 / 更新失败
    """
    from utils.knowledge_admin import get_document, update_document
    from utils.knowledge_stats import knowledge_status

    status = knowledge_status()
    if not status.get("available"):
        print(f"知识库不可用：{status.get('reason', '未知原因')}")
        return 1
    text = _read_kb_file(path)
    if text is None:
        return 1
    # 只传 --category/--title 时 update_document 会整体重建 metadata：
    # 先读出现有记录，把库中已有的 category/title/source/parent_doc 等
    # 字段并入（本次显式提供的值覆盖），与面板整份编辑的语义一致
    try:
        existing = get_document(doc_id)
    except FileNotFoundError:
        print("知识库未初始化")
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        print(f"读取片段失败：{exc}")
        return 1
    if existing is None:
        print(f"知识片段 {doc_id} 不存在")
        return 1
    # 与面板整份编辑同一语义：显式提供的字段覆盖，其余原样保留。
    # 不能在这里截断旧值——update_document 的校验会明确拒绝超长元数据，
    # 静默截断会让「原样保存」重写记录并永久丢失超长值
    merged_metadata = {
        str(key): str(value)
        for key, value in (existing.get("metadata") or {}).items()
    }
    merged_metadata.update(metadata or {})
    # 显式空值 = 清除该键（与 Web 面板保存时 delete metadata.category 同
    # 口径）：update_document 按缺少的键删除，否则 CLI 永远无法清空分类 / 标题
    for key, value in (metadata or {}).items():
        if not value:
            merged_metadata.pop(key, None)
    try:
        result = update_document(doc_id, text, merged_metadata)
    except FileNotFoundError:
        print("知识库未初始化")
        return 1
    except ValueError as exc:
        print(str(exc))
        return 1
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        print(f"更新失败：{exc}")
        return 1
    except KeyboardInterrupt:
        # 中断可能落在整组替换中途：update_document 已在 BaseException
        # 分支尽力回滚新分片（旧片保留 / 新版完整时清旧片），这里明确
        # 提示状态，而不是静默以 130 退出让用户无从判断
        print("更新被中断，未完成的整组替换已尽力回滚；如仍有残留请重试或检查知识库")
        return 130
    parts = int(result.get("parts") or 1)
    suffix = f"，拆分为 {parts} 片" if parts > 1 else ""
    print(f"已更新知识片段 #{doc_id}{suffix}")
    leftover = result.get("leftover_ids") or []
    if leftover:
        ids = ", ".join(str(item) for item in leftover)
        print(f"注意：{len(leftover)} 个旧分片删除失败（id：{ids}），可稍后重试删除")
    return 0


def _parse_cli_int(value: str) -> int | None:
    """ASCII 十进制整数解析（用于 <id> / limit 参数）。

    ``str.isdigit()`` 对 '²' 等 Unicode 数字返回 True，直接 int() 会抛
    ValueError；超长数字串（>4300 位）在 Python 3.12 也会被拒绝。
    """
    if not value.isascii() or not value.isdigit():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _parse_kb_search_args(args: list[str]) -> tuple[str, int, bool] | None:
    """解析 kb-search 的 <关键词> [--top-k N] [--json]。

    关键词可由多个词组成（以空格拼接）；--top-k 取 1..50 的 ASCII 十进制
    整数；未知参数或缺关键词返回 None。
    """
    top_k = 5
    as_json = False
    words: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
        elif lowered == "--top-k" or lowered.startswith("--top-k="):
            if lowered == "--top-k":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = item[len("--top-k="):]
            parsed = _parse_cli_int(value)
            if parsed is None or not 1 <= parsed <= 50:
                return None
            top_k = parsed
        elif item.startswith("-"):
            return None
        else:
            words.append(item)
        index += 1
    query = " ".join(words).strip()
    if not query:
        return None
    return query, top_k, as_json


def run_knowledge_delete_standalone(doc_id: int, whole_group: bool = False) -> int:
    """删除一个知识片段（用于 `python cli.py kb-delete <id> [--group]`）。

    ``--group`` 时连同同组分片一起删除（仅新拆分、带 group 元数据的记录）。

    Returns:
        0 删除成功；1 片段不存在或删除失败
    """
    from utils.knowledge_admin import delete_document

    try:
        removed = delete_document(doc_id, whole_group=whole_group)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        print(f"删除失败：{exc}")
        return 1
    if not removed:
        print(f"片段不存在：#{doc_id}")
        return 1
    if whole_group and removed > 1:
        print(f"已删除整组分片 #{doc_id}（共 {removed} 片）")
    elif whole_group:
        print(f"该片段不是多分片记录，已删除单个片段 #{doc_id}")
    else:
        print(f"已删除知识片段 #{doc_id}")
    return 0


def run_knowledge_dedupe_standalone(
    dry_run: bool = False, as_json: bool = False
) -> int:
    """清理内容完全相同的独立知识片段组（`python cli.py kb-dedupe [--dry-run] [--json]`）。

    每组保留最小的 id，删除其余记录。只处理不带 group 的独立片段：多分片
    记录内部的相同段落是正常的，必须通过整份编辑 / 整组删除维护，按单条
    删除会破坏整篇文档。

    Returns:
        0 清理完成（含无重复 / dry-run）；1 读取 / 删除失败
    """
    from utils.knowledge_admin import cleanup_duplicate_contents

    def _fail(message: str, **extra: Any) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message, **extra},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    # 扫描与删除必须与 Web 的 /api/knowledge/duplicates/cleanup 走同一实现：
    # 在写锁内重扫并逐条复核「保留片段仍在、目标内容未变、不是多分片记录」，
    # 避免按过期 id 删掉并发编辑的新内容或仅剩的副本
    try:
        result = cleanup_duplicate_contents(dry_run=bool(dry_run))
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"读取知识库失败：{exc}")

    plan = [
        {
            "content": item.get("content", ""),
            "preview": item.get("preview", ""),
            "keep": item["keep"],
            "remove": list(item.get("remove") or []),
        }
        for item in result.get("plan") or []
    ]
    total_remove = int(result.get("planned") or 0)
    removed = int(result.get("removed") or 0)
    skipped = list(result.get("skipped") or [])
    failed = list(result.get("failed") or [])

    if dry_run or not plan:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "dry_run": bool(dry_run),
                        "groups": plan,
                        "planned": total_remove,
                        "would_remove": total_remove,
                        "removed": 0,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if not plan:
            print("没有重复内容的独立知识片段")
            return 0
        print(
            f"发现 {len(plan)} 组重复内容，将删除 {total_remove} 条"
            "（保留每组最小 id）："
        )
        for item in plan:
            preview = _plain_safe(" ".join(item["content"].split())[:60])
            id_text = "、".join(f"#{doc_id}" for doc_id in item["remove"])
            print(f"  保留 #{item['keep']}，删除 {id_text}  {preview}")
        print("去掉 --dry-run 即可执行删除")
        return 0

    if as_json:
        payload = {
            "ok": not failed,
            "dry_run": False,
            "groups": plan,
            "planned": total_remove,
            "would_remove": total_remove,
            "removed": removed,
            "skipped": skipped,
            "failed": failed,
        }
        if failed:
            payload["error"] = f"{len(failed)} 条删除失败（已删除 {removed} 条）"
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if failed else 0

    for item in skipped:
        print(
            _plain_safe(
                f"跳过 #{item.get('id')}：{item.get('reason') or '并发修改'}"
            )
        )
    if failed:
        for item in failed:
            print(_plain_safe(f"删除 #{item.get('id')} 失败：{item.get('error')}"))
        print(f"已删除 {removed} 条，{len(failed)} 条删除失败")
        return 1
    print(f"已删除 {removed} 条重复知识片段（{len(plan)} 组，保留每组最小 id）")
    return 0

def run_knowledge_duplicates_standalone(
    limit: int = 20, as_json: bool = False
) -> int:
    """列出内容完全相同的独立知识片段组（`python cli.py kb-duplicates [limit] [--json]`）。

    ``limit`` 为 0 时显示全部；只统计不带 group 的独立片段（多分片记录内部
    的相同段落属于同一篇文档，不能按单条重复处理）。``--json`` 输出结构化
    结果（total_groups / total_fragments / shown / groups），供脚本消费。

    Returns:
        0 扫描成功（有无重复都算成功）；1 读取失败
    """
    from utils.knowledge_admin import find_duplicate_contents

    try:
        groups = find_duplicate_contents()
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(f"读取失败：{_plain_safe(exc)}")
        return 1
    shown = groups if limit <= 0 else groups[:limit]
    entries = [
        {
            "content": content,
            "preview": " ".join(content.split())[:60],
            "ids": list(ids),
        }
        for content, ids in shown
    ]
    total = sum(len(ids) for _, ids in groups)
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "total_groups": len(groups),
                    "total_fragments": total,
                    "shown": len(shown),
                    "groups": entries,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not groups:
        print("没有重复内容的独立知识片段")
        return 0
    print(f"发现 {len(groups)} 组重复内容（共 {total} 条片段）：")
    for entry in entries:
        joined = "、".join(f"#{doc_id}" for doc_id in entry["ids"])
        # 预览来自知识正文：ESC / OSC 序列不能直达终端
        print(f"  {len(entry['ids'])} 条 · {joined}  {_plain_safe(entry['preview'])}")
    if len(groups) > len(shown):
        print(f"  … 其余 {len(groups) - len(shown)} 组未显示（limit=0 显示全部）")
    print("提示：以上均为未分组的独立片段，确认保留哪一份后可删除其余")
    return 0


def run_trips_dedupe_standalone(
    user_id: str, dry_run: bool = False, as_json: bool = False
) -> int:
    """清理历史行程中的完全重复记录
    （`python cli.py trips-dedupe <user_id> [--dry-run] [--json]`）。

    同路线 + 同起止日期视为重复：保留最早一条，删除其余记录（统计同步更新）。
    ``dry_run`` 仅列出将被删除的记录，不做修改；``--json`` 输出结构化结果
    （将删除 / 已删除条目与无法自动处理的 trip_id）。判定与执行与 Web
    ``POST /api/trips/dedupe`` 共用 ``utils.trip_dedupe``。

    Returns:
        0 清理完成（含无重复 / dry-run）；1 参数 / 读取 / 删除失败
    """
    from utils.log_redact import redact_paths

    def _fail(message: str, **extra: Any) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message, **extra},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    def _emit(payload: dict[str, Any], *, ok: bool = True) -> None:
        if as_json:
            print(
                json.dumps(
                    {"ok": ok, **payload},
                    ensure_ascii=False,
                    indent=2,
                )
            )

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")

    from utils.trip_dedupe import apply_trip_dedupe, plan_trip_dedupe

    try:
        # 与其它维护命令同一打开口径：PostgreSQL 配置但不可用时拒绝在
        # 过期本地 JSON 上「成功」，记忆文件隔离期间同样拒绝（隔离后的
        # 空快照会被当成「没有重复行程」报告成功）
        store = _open_cli_store(user_id)
    except _QuarantinedMemoryError as exc:
        return _fail(f"去重中止：{exc}")
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")

    try:
        try:
            plan = plan_trip_dedupe(store)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取行程失败：{exc}")

        duplicates = [entry["trip_id"] for entry in plan["duplicates"]]
        ambiguous = set(plan["ambiguous_ids"])
        if plan["groups_with_duplicates"] == 0:
            _emit(
                {
                    "user_id": user_id,
                    "dry_run": dry_run,
                    "total_trips": plan["total_trips"],
                    "duplicates": [],
                    "ambiguous_ids": sorted(ambiguous),
                    # 没有重复组也可能存在同 id 多行程（歧义）：同样要提醒
                    "needs_attention": bool(ambiguous),
                    "removed": 0,
                },
                # 退出码 1（存在歧义）时 --json 的 ok 必须同步为 false：
                # 「退出 1 ⇒ ok:false」是其它命令的共同契约
                ok=not ambiguous,
            )
            if not as_json:
                if ambiguous:
                    print(
                        "警告：以下 trip_id 同时属于多条不同行程，"
                        "无法安全自动删除，请人工处理："
                        + "、".join(sorted(ambiguous))
                    )
                print(
                    f"用户 {user_id}：没有重复行程（共 {plan['total_trips']} 条）"
                )
            return 1 if ambiguous else 0

        if ambiguous and not as_json:
            print(
                "警告：以下 trip_id 同时属于多条不同行程，无法安全自动删除，"
                "请人工处理：" + "、".join(sorted(ambiguous))
            )

        if dry_run:
            _emit(
                {
                    "user_id": user_id,
                    "dry_run": True,
                    "total_trips": plan["total_trips"],
                    "would_remove": len(duplicates),
                    "duplicates": plan["duplicates"],
                    "ambiguous_ids": sorted(ambiguous),
                    "needs_attention": bool(ambiguous),
                    "removed": 0,
                },
                ok=not ambiguous,
            )
            if as_json:
                # dry-run 与正式执行同一退出码语义：存在歧义 id 需人工处理
                return 1 if ambiguous else 0
            if not duplicates:
                if ambiguous:
                    # 歧义 id 可能把唯一重复组过滤掉：仍需人工处理，退出码
                    # 与 --json / 正式执行一致（README 承诺三处语义相同）
                    print(
                        f"用户 {user_id}：没有可自动删除的重复行程，但存在"
                        f"需人工处理的歧义 trip_id（共 {plan['total_trips']} 条）"
                    )
                    return 1
                print(
                    f"用户 {user_id}：没有需要删除的重复行程（共 {plan['total_trips']} 条）"
                )
                return 0
            print(
                f"用户 {user_id}：发现 {len(duplicates)} 条重复行程（--dry-run，不删除）："
            )
            for entry in plan["duplicates"]:
                route = (
                    f"{_single_line_safe(entry['origin'] or '—')} → "
                    f"{_single_line_safe(entry['destination'] or '—')}"
                )
                dates = _single_line_safe(
                    " ~ ".join(
                        part
                        for part in (entry["start_date"], entry["end_date"])
                        if part
                    )
                ) or "日期未记录"
                print(
                    f"  将删除 {_single_line_safe(entry['trip_id'])}"
                    f"（{route}，{dates}）"
                )
            print("去掉 --dry-run 即可执行删除")
            return 1 if ambiguous else 0

        removed, failure = apply_trip_dedupe(
            store, plan["duplicate_entries"], plan.get("verify")
        )
        if removed:
            _invalidate_trip_summaries_cli(user_id)
        if as_json:
            if failure is not None:
                # failure 是存储层原始异常文本（可能含锁文件 / 库文件绝对
                # 路径）：与 Web 端点同一含义的输出同样先脱敏
                return _fail(
                    f"删除过程中失败：{redact_paths(failure)}"
                    f"（已删除 {removed} 条）",
                    removed=removed,
                    duplicates=plan["duplicates"],
                )
            _emit(
                {
                    "user_id": user_id,
                    "dry_run": False,
                    "total_trips": plan["total_trips"],
                    "removed": removed,
                    "duplicates": plan["duplicates"],
                    "ambiguous_ids": sorted(ambiguous),
                    "needs_attention": bool(ambiguous),
                },
                ok=not ambiguous,
            )
            return 1 if ambiguous else 0
        if failure is not None:
            print(
                f"删除过程中失败：{redact_paths(failure)}"
                f"（已删除 {removed} 条）"
            )
            return 1
        if duplicates:
            print(f"用户 {user_id}：删除 {removed} 条重复行程（保留最早记录）")
        else:
            print(
                f"用户 {user_id}：没有需要删除的重复行程（共 {plan['total_trips']} 条）"
            )
        return 1 if ambiguous else 0
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def _recovered_corrupt_backup(store: Any) -> str | None:
    """损坏记忆文件的隔离备份路径（无此状态返回 None）。

    存储层在 JSON 损坏时会把文件改名为 ``.corrupt-*`` 并以空快照启动；
    备份 / 清理脚本必须能区分「用户没有数据」与「读不到用户数据」。
    除本次进程的 getter 外还要扫描同目录里更早进程留下的隔离备份：主文件
    缺失 + 存在 ``<user>.json.corrupt-*`` 时，本进程的空快照与「用户确实
    没有数据」无从区分，导出会把空数据写盘并以 0 退出。
    """
    getter = getattr(store, "get_recovered_corrupt_backup", None)
    if callable(getter):
        recovered = getter()
        if recovered:
            return str(recovered)
    db_path = getattr(store, "db_path", None)
    if not db_path:
        return None
    from pathlib import Path

    try:
        base = Path(db_path)
    except TypeError:
        return None
    try:
        if base.exists():
            return None
        matches = sorted(base.parent.glob(base.name + ".corrupt-*"))
        deleted_marker = base.with_name(base.name + ".deleted")
        if deleted_marker.exists():
            # 账号数据已删除：遗留的隔离备份是孤儿；晚于墓碑的新隔离
            # 备份说明删除后又发生损坏，仍按隔离处理。mtime 相等（同一
            # 时钟片）或无法 stat 时按隔离 fail-closed
            try:
                marker_mtime = deleted_marker.stat().st_mtime
            except OSError:
                marker_mtime = 0.0
            try:
                newest = max(
                    (m.stat().st_mtime for m in matches), default=0.0
                )
                stat_failed = False
            except OSError:
                newest = 0.0
                stat_failed = True
            if not stat_failed and newest < marker_mtime:
                return None
    except OSError:
        return None
    return str(matches[-1]) if matches else None


_QUARANTINE_PENDING_DISPLAY = "__quarantine_pending__"
# 与存储层 _QUARANTINE_NO_BACKUP_MARKER 同值：标记损坏且无可用备份
_QUARANTINE_NO_BACKUP_DISPLAY = "__quarantine_no_backup__"


def _interactive_quarantine_marker(store: Any) -> str | None:
    """交互模式的隔离标记：fresh / pending 无条件拦截；历史遗留备份仅在
    未配置 PostgreSQL 时拦截（PG 故障回退 JSON 的遗留 .corrupt-* 是孤儿）。"""
    from config import STORAGE_CONFIG

    try:
        fresh_getter = getattr(store, "get_fresh_quarantine_backup", None)
        if callable(fresh_getter):
            fresh = fresh_getter()
            if fresh:
                return str(fresh)
        pending_getter = getattr(
            store, "has_pending_corrupt_quarantine", None
        )
        if callable(pending_getter) and pending_getter():
            return _QUARANTINE_PENDING_DISPLAY
        marker_getter = getattr(
            store, "get_active_quarantine_backup", None
        )
        if callable(marker_getter):
            active = marker_getter()
            if active:
                # 落盘隔离标记：与 Web 探测同口径（含标记损坏无备份）
                return str(active)
    except Exception:  # noqa: BLE001 - 探测失败不阻断启动
        pass
    if STORAGE_CONFIG.get("postgres_dsn"):
        return None
    return _recovered_corrupt_backup(store)


def _manager_quarantine_marker(manager: Any) -> str | None:
    """从 MemoryManager 探测隔离标记；替身 / 探测失败一律视为无隔离。

    测试替身的 ``long_term`` 可能是故意抛错的 property；隔离探测失败不能
    阻断读命令与对话（与启动守卫的 try/except 同口径）。
    """
    try:
        return _interactive_quarantine_marker(getattr(manager, "long_term", None))
    except Exception:  # noqa: BLE001 - 探测失败不阻断
        return None


class _QuarantinedMemoryError(RuntimeError):
    """记忆文件损坏已被隔离：所有读写命令都必须先拒绝（含写命令）。

    写命令此前在隔离后的空快照上「成功」执行并重建主文件，之后导出 /
    损坏检测再也看不到隔离备份，原数据只剩无人提示的 ``.corrupt-*``。
    """

    def __init__(self, backup: str, *, message: str | None = None) -> None:
        self.backup = backup
        super().__init__(
            message
            or (
                f"记忆文件损坏，已隔离备份到 {backup}"
                "（当前会按空快照处理，请先用备份文件恢复）"
            )
        )


def _open_cli_store(user_id: str, allow_quarantined: bool = False):
    """打开长期记忆；PostgreSQL 配置错误回退 JSON 时拒绝执行维护命令。

    记忆文件损坏隔离期间同样拒绝（与 Web 的 _open_long_term 同口径）：
    读写命令都不能在隔离后的空快照上继续操作——写命令会重建主文件、
    让隔离备份从此不可见。``allow_quarantined=True`` 仅用于 ``user-import``：
    恢复备份是被隔离账号唯一的产品内恢复路径。
    """
    from config import STORAGE_CONFIG
    from context.long_term_memory import LongTermMemory
    from context.storage import create_long_term_memory

    store = create_long_term_memory(
        user_id,
        str(default_data_root() / "memory"),
        allow_quarantined=allow_quarantined,
    )
    if STORAGE_CONFIG.get("postgres_dsn") and isinstance(store, LongTermMemory):
        close = getattr(store, "close", None)
        if callable(close):
            close()
        raise RuntimeError(
            "PostgreSQL 已配置但连接失败（已回退本地 JSON），请检查数据库后重试"
        )
    if not allow_quarantined:
        fresh = None
        getter = getattr(store, "get_fresh_quarantine_backup", None)
        if callable(getter):
            fresh = getter()
        pending_getter = getattr(
            store, "has_pending_corrupt_quarantine", None
        )
        pending = bool(
            pending_getter() if callable(pending_getter) else False
        )
        if fresh or pending:
            close = getattr(store, "close", None)
            if callable(close):
                close()
            if pending and not fresh:
                raise _QuarantinedMemoryError(
                    "",
                    message=(
                        "记忆文件损坏且隔离备份尚未完成（文件可能被占用），"
                        "请稍后重试或联系维护"
                    ),
                )
            raise _QuarantinedMemoryError(str(fresh))
        marker_getter = getattr(
            store, "get_active_quarantine_backup", None
        )
        active = marker_getter() if callable(marker_getter) else None
        if active:
            # 落盘隔离标记（含标记损坏且无备份的 fail-closed 状态）：与
            # Web 的 _quarantine_marker_for 同口径拒绝写命令
            close = getattr(store, "close", None)
            if callable(close):
                close()
            if active == _QUARANTINE_NO_BACKUP_DISPLAY:
                # 没有可用备份：不能引导用户导入标记文件
                raise _QuarantinedMemoryError(
                    "",
                    message=(
                        "记忆文件损坏且未找到可用隔离备份（标记损坏或备份"
                        "已被清理），请稍后重试或联系维护"
                    ),
                )
            raise _QuarantinedMemoryError(str(active))
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            close = getattr(store, "close", None)
            if callable(close):
                close()
            raise _QuarantinedMemoryError(quarantined)
    return store


def _local_timestamp_text(value: str) -> str:
    """把 ISO 时间转换为本地时区的展示文本。

    PostgreSQL 返回带时区的 UTC 时间，JSON 后端存本地 naive 时间；直接截断
    ISO 字符串会让同一条会话在两种后端下显示相差数小时。
    """
    text = str(value or "")
    if not text:
        return ""
    # 走 utils.timestamps 的稳健解析：Python 3.10 的 fromisoformat 不接受
    # Z 后缀、+0800 / +08 偏移、逗号小数与无分隔符基本格式，而同一会话的
    # --json 与 Markdown 导出都按这些写法换算——文本列表不能显示未换算的
    # UTC 墙钟（差数小时、可能错日）
    from utils.timestamps import parse_iso_datetime

    parsed = parse_iso_datetime(text)
    if parsed is None:
        return text[:19].replace("T", " ")
    try:
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        # 极端年份（0001 / 9999 带偏移）astimezone 会 OverflowError：
        # 只回退到原字符串，不能让列表 / 详情整条命令崩溃
        return text[:19].replace("T", " ")


def _json_timestamp_text(value: str) -> str:
    """``--json`` 输出的时间戳归一为带偏移的 ISO（与 Web 列表同口径）。

    存储里可能混有 PG 读回的带时区时间与 JSON 后端的 naive 本地时间：
    原样输出会让同一响应同时出现两种形状，脚本按 tz-aware 解析会失败。
    无法解析的值原样保留（不丢数据）。
    """
    from utils.timestamps import to_aware

    text = str(value or "")
    if not text:
        return text
    aware = to_aware(text)
    return aware.isoformat() if aware is not None else text


def _json_trip_view(trip: dict, today: date | None = None) -> dict:
    """``trips --json`` 的行程视图：timestamp（含 conflicts 子项）归一。

    与 sessions --json 同口径：JSON 后端存 naive 本地时间、PG 存带偏移
    时间，原样输出会让脚本在迁移后端后解析失败 / 按字符串比较错序。
    ``today`` 与 --status 过滤 / 文本输出的状态口径一致（--today 对齐
    面板日期），缺省时按进程本地今天。
    """
    from utils.trip_conflicts import trip_state_label

    view = {**trip, "state": trip_state_label(trip, today)}
    if "timestamp" in view:
        view["timestamp"] = _json_timestamp_text(
            str(view.get("timestamp") or "")
        )
    conflicts = view.get("conflicts")
    if isinstance(conflicts, list):
        view["conflicts"] = [
            _json_trip_view(item, today) if isinstance(item, dict) else item
            for item in conflicts
        ]
    return view


def _session_summaries(store, *, needle: str = "") -> list[dict]:
    """聚合会话摘要（标题 / 消息数 / 最近时间 / 置顶 / 归档），按更新时间倒序。

    ``needle`` 非空时才构建关键词匹配文本（标题 + 归一后的消息正文）；
    会话一旦命中就不再为后续消息渲染 / 归一化。无搜索的列表展示不再为
    每条助手消息付一次编排 JSON 的渲染代价。
    """
    from utils.stored_message import render_stored_message

    history = store.get_chat_history()
    titles = store.get_session_titles() or {}
    pinned = {str(item).strip() for item in (store.get_pinned_sessions() or [])}
    archived = {
        str(item).strip() for item in (store.get_archived_sessions() or [])
    }
    grouped: dict[str, dict] = {}
    best_keys: dict[str, str] = {}
    # 未来异常时间戳（导入 / 备份恢复允许超前，年份上限 2100）不参与最近
    # 更新：与 Web /api/sessions 和合集导出同一口径，否则一条 2030 年的
    # 消息会让会话在 sessions 列表里永久排第一
    future_cutoff = future_cutoff_key()
    for message in history:
        # 整数 0 是合法会话 ID：只跳过 None / 空白串 / 保留字（与 Web 列表同口径）
        sid = _countable_session_id(message.get("session_id"))
        if sid is None:
            continue
        entry = grouped.setdefault(
            sid,
            {"session_id": sid, "title": "", "messages": 0, "updated_at": ""},
        )
        entry["messages"] += 1
        timestamp = str(message.get("timestamp") or "")
        if timestamp:
            parsed_key = chronological_key(timestamp)
            # 未来异常时间戳跳过（非法 / 空键仍按原行为参与）
            if not (parsed_key and parsed_key > future_cutoff):
                seen_key = best_keys.get(sid)
                # 保持 CLI 原 >= 语义（Web 列表用 >）：等键的不同原始串仍取
                # 后一条原文，--json 输出的 updated_at 不能变
                if seen_key is None or parsed_key >= seen_key:
                    best_keys[sid] = parsed_key
                    # 取转录里「最大时间戳」而不是最后一条：恢复备份按时间升序
                    # 追加，旧消息排在末尾时最近更新会被错误回拨
                    entry["updated_at"] = timestamp
        if not entry["title"] and message.get("role") == "user":
            entry["title"] = session_title_from_content(
                message.get("content", "")
            )
        if needle and not entry.get("_query_hit"):
            # 助手消息存的是编排 JSON：用渲染后的正文做关键词匹配（与 Web
            # 面板同口径），直接匹配原始 JSON 会把「回答里有没有某个词」判错
            if message.get("role") == "user":
                raw_text = str(message.get("content", ""))
            else:
                raw_text = render_stored_message(message)
            content = _collapsed_whitespace(raw_text)
            if content:
                entry.setdefault("_parts", []).append(content)
                if _ci_contains(content, needle):
                    entry["_query_hit"] = True
    for entry in grouped.values():
        entry.pop("_query_hit", None)
        # 真实标题（自定义 / 首条用户消息派生）与展示回退标题分开：
        # 合成的「新对话」只用于展示，不能成为 --query 的可搜索文本
        real_title = str(
            titles.get(entry["session_id"]) or entry["title"] or ""
        )
        entry["title"] = real_title or DEFAULT_SESSION_TITLE
        entry["pinned"] = entry["session_id"] in pinned
        entry["archived"] = entry["session_id"] in archived
        if needle:
            # 标题 + 消息内容（已归一空白）供 --query 关键词过滤与命中片段；
            # 标题同样折叠内部空白后再匹配，双空格不应让标题命中失效
            parts = [*entry.pop("_parts", [])]
            if real_title:
                parts.insert(0, " ".join(real_title.split()))
            entry["_parts"] = parts
    return sorted(
        grouped.values(),
        key=lambda item: chronological_key(item["updated_at"]),
        reverse=True,
    )


def run_sessions_list_standalone(
    user_id: str,
    archived_only: bool = False,
    include_all: bool = False,
    query: str = "",
    as_json: bool = False,
) -> int:
    """列出用户会话（`python cli.py sessions <user_id> [--archived|--all] [--query 关键词] [--json]`）。

    ``query`` 在标题与消息内容中做不区分大小写的包含匹配，命中时附带片段；
    ``as_json`` 输出机器可读的会话摘要列表（含命中片段）。

    Returns:
        0 列出成功（含无会话）；1 参数 / 读取失败
    """

    if not _valid_web_id(user_id):
        return _cli_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线",
            as_json,
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _cli_fail(f"打开长期记忆失败：{exc}", as_json)
    try:
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            return _cli_fail(
                f"记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前会按空快照处理，请先用备份文件恢复）",
                as_json,
            )
        # 查询内部空白折叠为单空格：双空格 / Tab 与正文单空格不应造成 0
        # 结果（正文已用 _collapsed_whitespace 归一，与 Web 搜索同口径）
        needle = " ".join(query.split())
        try:
            summaries = _session_summaries(store, needle=needle)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _cli_fail(f"读取会话失败：{exc}", as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    archived_total = sum(1 for item in summaries if item["archived"])
    total_all = len(summaries)
    if needle:
        matched = []
        for item in summaries:
            # 与 Web _match_snippet 同口径：剥离 Markdown 记号后的可见文本
            # 命中也算（`- **09:00** 出发` 这类跨记号词组），片段围绕命中
            # 位置截取并清洗记号；标题与正文共用同一 helper
            snippet = ""
            for part in item["_parts"]:
                snippet = _visible_match_snippet(part, needle, radius=20)
                if snippet:
                    break
            if snippet:
                item["_snippet"] = snippet
                matched.append(item)
        summaries = matched
    if include_all:
        visible = summaries
        scope = "全部"
    elif archived_only:
        visible = [item for item in summaries if item["archived"]]
        scope = "归档"
    else:
        visible = [item for item in summaries if not item["archived"]]
        scope = "未归档"
        # 与 Web 侧栏一致：置顶会话排在前面
        visible.sort(key=lambda item: not item["pinned"])

    keyword = f"（关键词：{_single_line_safe(needle)}）" if needle else ""
    if as_json:
        print(
            json.dumps(
                {
                    "user_id": user_id,
                    "total": len(visible),
                    "archived_total": archived_total,
                    "sessions": [
                        {
                            "session_id": item["session_id"],
                            "title": item["title"],
                            # ``messages`` 是历史字段；Web /api/sessions 用
                            # ``message_count``。同一账号两入口的机器契约
                            # 不能只有键名不同：并存别名，旧脚本不受影响
                            "messages": item["messages"],
                            "message_count": item["messages"],
                            "updated_at": _json_timestamp_text(
                                item["updated_at"]
                            ),
                            "pinned": item["pinned"],
                            "archived": item["archived"],
                            **(
                                {"snippet": item["_snippet"]}
                                if item.get("_snippet")
                                else {}
                            ),
                        }
                        for item in visible
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not visible:
        if needle:
            print(
                f"用户 {user_id}：没有匹配{keyword}的{scope}会话"
                f"（共 {total_all} 个，归档 {archived_total} 个）"
            )
        elif include_all:
            # scope 为「全部」时不能拼成「没有全部会话」：空账号就是
            # 任何会话都没有，与查询条件无关
            print(
                f"用户 {user_id}：没有任何会话"
                f"（共 {total_all} 个，归档 {archived_total} 个）"
            )
        else:
            print(
                f"用户 {user_id}：没有{scope}会话"
                f"（共 {total_all} 个，归档 {archived_total} 个）"
            )
        return 0

    print(
        f"用户 {user_id}：{len(visible)} 个{scope}会话{keyword}"
        f"（共 {total_all} 个，归档 {archived_total} 个）"
    )
    # 会话 ID 列宽动态取本页最长值（至少 16）：合法 ID 可达 64 个多字节
    # 字符，固定 16 宽会把后续列整体推开；也不截断——用户要能从列表复制 ID
    session_width = max(
        16,
        max(
            _display_width(_single_line_safe(item["session_id"]))
            for item in visible
        ),
    )
    for item in visible:
        if item["archived"]:
            status = "归档"
        elif item["pinned"]:
            status = "置顶"
        else:
            status = "—"
        updated = _local_timestamp_text(item["updated_at"]) or "—"
        # 标题 / 命中片段来自 Web 或 LLM 写入的内容：ESC / OSC 序列不能
        # 直达终端（OSC 8 伪造链接、OSC 52 覆盖剪贴板）
        title = _truncate_display(_single_line_safe(item["title"]), 30)
        session_cell = _single_line_safe(item["session_id"])
        # 中文 / emoji 每个占 2 列：按码点补空格会让消息数、时间列随
        # 标题语种漂移（默认中文提问派生的标题即触发）。状态列同样要
        # 定宽：置顶 / 归档（4 显示列）与「—」（1 列）混排时整行后续
        # 列会左移 3 列
        status_cell = _pad_display(f"[{status}]", 6)
        print(
            f"  {status_cell} {_pad_display(session_cell, session_width)}"
            f" {_pad_display(title, 32)}"
            f" {item['messages']:>3} 条  {updated}"
        )
        if item.get("_snippet"):
            print(f"       > {_single_line_safe(item['_snippet'])}")
    return 0


def run_session_archive_standalone(
    user_id: str, session_id: str, archived: bool = True, as_json: bool = False
) -> int:
    """归档 / 恢复一个会话
    （`python cli.py session-archive <user> <session> [--restore] [--json]`）。

    Returns:
        0 操作成功；1 参数 / 读取 / 写入失败
    """

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_session_id(session_id):
        return _fail("会话 ID 只能包含中文、字母、数字、下划线和短横线")
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            exists = bool(store.get_chat_history(session_id=session_id))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话失败：{exc}")
        if not exists:
            return _fail(f"会话 {session_id} 不存在或没有消息")
        try:
            applied = store.set_session_archived(session_id, archived)
            if applied is False:
                return _fail(f"会话 {session_id} 操作未生效（可能已被删除）")
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"操作失败：{exc}")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "session_id": session_id,
                    "archived": archived,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"已{'归档' if archived else '恢复'}会话 {session_id}")
    return 0


def run_session_delete_standalone(
    user_id: str, session_id: str, as_json: bool = False
) -> int:
    """删除一个会话的全部消息
    （`python cli.py session-delete <user> <session> [--json]`）。

    与面板 DELETE ``/api/sessions/{id}`` 同一语义：长期记忆中该会话的消息
    全部删除，并清理短期记忆（Redis 会话键与故障期重放登记）；配置
    ``REDIS_URL`` 时同时写入共享删除墓碑（与 Web 相同的 ``aligo:deleted``
    键，TTL 3600 秒），其它实例的旧标签页下一次请求即 404。CLI 是单次
    进程、不持有在途对话；若 Web 服务正在同一会话上流式回复，请先停止再
    删除（与其它 CLI 破坏性命令一致）。

    Returns:
        0 删除成功；1 参数 / 读取 / 删除失败（含会话不存在）
    """

    from context.storage import clear_short_term_session

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _deletable_session_id(session_id):
        return _fail(
            "会话 ID 不能为空、不能以短横线开头，长度不超过 512 且不含控制字符"
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            exists = bool(store.get_chat_history(session_id=session_id))
            trip_only = False
            if not exists:
                # 仅被行程引用的空会话（旧版本删除会话留下的死链）：仍然
                # 允许「删除」以清空行程链接，与 Web DELETE 行为一致
                try:
                    trip_only = any(
                        trip.get("session_id") is not None
                        and str(trip.get("session_id")) == session_id
                        for trip in store.get_trip_history(limit=None)
                    )
                except Exception:  # noqa: BLE001 - 读取失败按不存在处理
                    trip_only = False
                exists = trip_only
            metadata_only = False
            if not exists:
                # 仅剩元数据的幽灵会话（消息已删 / 从未落库，但标题 /
                # 置顶 / 归档引用仍在）：Web DELETE 会清理，CLI 此前直接
                # 报「不存在」，同一状态两入口结论相反。读取失败按命令
                # 失败上报（破坏性命令不能把读故障当成不存在）
                titles = store.get_session_titles() or {}
                pinned = store.get_pinned_sessions() or []
                archived = store.get_archived_sessions() or []
                exists = (
                    session_id in titles
                    or any(str(item).strip() == session_id for item in pinned)
                    or any(str(item).strip() == session_id for item in archived)
                )
                metadata_only = bool(exists)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话失败：{exc}")
        if not exists:
            # 仅剩执行检查点的空会话（消息已被删、检查点未过期）：Web
            # DELETE / last-turn 删空都会清理检查点，CLI 同口径清理后再
            # 报「不存在」。键按 user:session 精确匹配，不误删其它会话
            clear_short_term_session(session_id, user_id)
            from utils.execution_checkpoint import clear_session_checkpoints

            clear_session_checkpoints(user_id, session_id)
            return _fail(f"会话 {session_id} 不存在或没有消息")
        # 仅被行程引用 / 仅剩元数据的幽灵会话都没有可保护的会话内容：
        # 删除成功后撤销本进程墓碑，允许 ID 立即复用（与 Web DELETE
        # 对「已删空会话」的处理一致）；真实删除仍保留共享墓碑
        no_content_to_protect = trip_only or metadata_only
        # 先写共享墓碑再删库（与 Web DELETE 同一顺序）：删库与写墓碑之间
        # 其它实例的在途落库守卫看不到墓碑，会把已删除的会话写回。
        # 墓碑值用本进程唯一 token：并发 CLI 删除（脚本重试 / 双开）时，
        # SET NX 落败的一方不能把成功删除方的墓碑当成自己的回滚掉
        import uuid

        from utils.tombstones import (
            mark_session_deleted,
            reassert_session_deleted,
            unmark_session_deleted,
        )

        tombstone_token = f"cli-{uuid.uuid4().hex}"
        delete_completed = False
        shared_tombstone = False
        delete_uncertain = False
        delete_error: Exception | None = None
        removed = 0

        def _still_exists() -> bool:
            """删除失败后复核会话是否仍在（读失败向外抛，按结果未知处理）。"""
            if bool(store.get_chat_history(session_id=session_id)):
                return True
            if any(
                trip.get("session_id") is not None
                and str(trip.get("session_id")) == session_id
                for trip in store.get_trip_history(limit=None)
            ):
                return True
            titles = store.get_session_titles() or {}
            pinned = store.get_pinned_sessions() or []
            archived = store.get_archived_sessions() or []
            return (
                session_id in titles
                or any(str(item).strip() == session_id for item in pinned)
                or any(str(item).strip() == session_id for item in archived)
            )

        try:
            shared_tombstone = mark_session_deleted(
                user_id, session_id, source=tombstone_token, force=True
            )
            removed = store.delete_chat_session(session_id)
            delete_completed = True
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            # 删除抛错不等于删除未发生：PG 后端的 DELETE 用 replay_safe=False，
            # COMMIT 响应阶段断连时已在服务端提交、却按持久化失败上报。
            # 无条件撤墓碑会把已删会话的删除保护一起撤掉——重查存在性，
            # 与 Web DELETE 同一口径（仍存在才撤墓碑；已不存在保留保护并
            # 继续清理短期记忆 / 检查点；重查失败保守保留墓碑）
            try:
                still_exists = _still_exists()
            except Exception:  # noqa: BLE001 - 结果未知：保守保留墓碑
                return _fail(f"删除会话失败：{exc}")
            if still_exists:
                if shared_tombstone:
                    # 删除失败、会话仍在：撤销本进程写的墓碑恢复可写
                    # （其它实例 / 进程写的墓碑值不是本 token，不会被误删）
                    unmark_session_deleted(
                        user_id, session_id, source=tombstone_token, force=True
                    )
                return _fail(f"删除会话失败：{exc}")
            # 服务端已删除、仅提交确认丢失：保留删除保护，继续走收尾清理
            delete_uncertain = True
            delete_error = exc
        except BaseException:
            # Ctrl-C / SystemExit 等：删除未完成，撤销本进程墓碑。否则
            # 共享墓碑会保留 1 小时，其它实例把仍存在的会话当成已删除，
            # 用户在 Web 继续对话的整轮都不落库。source 是唯一 token，
            # CAS 撤销不会误删并发删除方 / 其它实例的墓碑；已成功删除
            # （delete_completed）时不撤销，删除保护必须保留
            if not delete_completed:
                try:
                    unmark_session_deleted(
                        user_id, session_id, source=tombstone_token, force=True
                    )
                except Exception:  # noqa: BLE001 - 不能掩盖原始中断
                    pass
            raise
        if not no_content_to_protect and not shared_tombstone:
            # 并发 CLI 删除时 SET NX 落败、但本进程也删成功了：以本请求
            # token 覆盖共享墓碑（与 Web DELETE 同一语义）。先到者若因
            # 「会话已不存在」回滚，按旧 token 不匹配，不会删掉唯一的
            # 删除保护
            shared_tombstone = reassert_session_deleted(
                user_id, session_id, tombstone_token, force=True
            )
        if no_content_to_protect and shared_tombstone:
            # 仅行程引用 / 仅元数据命中的「删除」没有会话内容可保护：
            # 撤销本进程刚写的墓碑，允许同一 session_id 立即复用（与
            # Web DELETE 对「从未存在 / 已删空会话」的处理一致；只按本
            # token 撤销，不会误删并发删除方 / 其它实例的墓碑）
            unmark_session_deleted(
                user_id, session_id, source=tombstone_token, force=True
            )
            shared_tombstone = False
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    # 短期记忆清理失败不阻断：长期记忆已删除，残留由故障重放 / 过期回收兜底
    clear_short_term_session(session_id, user_id)
    # 执行检查点含子智能体结果，会话删除后不等 TTL
    from utils.execution_checkpoint import clear_session_checkpoints

    clear_session_checkpoints(user_id, session_id)
    # 本进程的摘要缓存随会话对象释放；其它 worker 的长期总结与「刚删除
    # 会话」的滚动摘要需要共享版本失效——与 Web DELETE / 删除最后一轮同
    # 口径（用户级 + 会话级，force=True 让故障冷却期也真实尝试）。
    # 未配置 Redis 时为 no-op，函数自身不抛异常
    try:
        from context.storage import bump_session_cache_version

        bump_session_cache_version(user_id, force=True)
        bump_session_cache_version(
            user_id, session_id=session_id, force=True
        )
    except Exception:  # noqa: BLE001 - 版本推进失败不影响删除结果
        pass
    if delete_uncertain:
        # 会话已在服务端删除、仅提交确认丢失：删除保护与收尾清理都已完成，
        # 但按失败上报（退出码 1 + 明确文案），避免调用方把「结果未知」
        # 当成确定失败而放心继续写入旧会话
        return _fail(
            f"删除会话失败（服务端可能已删除，已保留删除保护）：{delete_error}"
        )
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "session_id": session_id,
                    "deleted": removed,
                    "shared_tombstone": shared_tombstone,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"已删除会话 {_plain_safe(session_id)}（{removed} 条消息）")
        if not shared_tombstone:
            print(
                "提示：共享删除墓碑未由本进程写入（REDIS_URL 未配置或已有其它"
                "墓碑），其它已打开的 Web 页面请刷新，避免继续向该会话发送消息"
            )
    return 0


def run_session_title_standalone(
    user_id: str,
    session_id: str,
    title: str,
    as_json: bool = False,
) -> int:
    """设置会话标题（`python cli.py session-title <user> <session> <标题|--reset> [--json]`）。

    空标题 / ``--reset`` 表示恢复自动标题（由第一条消息生成）。与面板
    PUT ``/api/sessions/{id}/title`` 同一限制：标题最多 60 个字符。

    Returns:
        0 设置成功；1 参数 / 读取 / 写入失败（含会话不存在）
    """

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_session_id(session_id):
        return _fail("会话 ID 只能包含中文、字母、数字、下划线和短横线")
    cleaned = title.strip()
    if len(cleaned) > 60:
        return _fail("标题最多 60 个字符")
    if cleaned and not has_visible_content(cleaned):
        # 空标题是「清除自定义标题」的合法语义；仅不可见字符的标题会渲染
        # 成空白并永久压掉自动标题回退
        return _fail("标题需要包含可见字符")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            exists = bool(store.get_chat_history(session_id=session_id))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话失败：{exc}")
        if not exists:
            return _fail(f"会话 {session_id} 不存在或没有消息")
        try:
            applied = store.set_session_title(session_id, cleaned)
            if applied is False:
                return _fail(f"会话 {session_id} 操作未生效（可能已被删除）")
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"操作失败：{exc}")
        try:
            saved = str((store.get_session_titles() or {}).get(session_id) or "")
        except Exception:  # noqa: BLE001 - 读回失败时按提交值展示
            saved = cleaned
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "session_id": session_id,
                    "title": saved,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if saved:
        print(f"已设置会话 {session_id} 标题：{_single_line_safe(saved)}")
    else:
        print(f"已恢复会话 {session_id} 的自动标题")
    return 0


def run_session_pin_standalone(
    user_id: str, session_id: str, pinned: bool = True, as_json: bool = False
) -> int:
    """置顶 / 取消置顶会话
    （`python cli.py session-pin <user> <session> [--off] [--json]`）。

    Returns:
        0 操作成功；1 参数 / 读取 / 写入失败（含会话不存在）
    """

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_session_id(session_id):
        return _fail("会话 ID 只能包含中文、字母、数字、下划线和短横线")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            exists = bool(store.get_chat_history(session_id=session_id))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话失败：{exc}")
        if not exists:
            return _fail(f"会话 {session_id} 不存在或没有消息")
        try:
            applied = store.set_session_pinned(session_id, pinned)
            if applied is False:
                return _fail(f"会话 {session_id} 操作未生效（可能已被删除）")
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"操作失败：{exc}")
        try:
            current = [
                str(item).strip()
                for item in store.get_pinned_sessions() or []
            ]
            saved = session_id in current
        except Exception:  # noqa: BLE001 - 读回失败时按提交值展示
            saved = pinned
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "session_id": session_id,
                    "pinned": saved,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(f"已{'置顶' if saved else '取消置顶'}会话 {session_id}")
    return 0


def run_session_show_standalone(
    user_id: str, session_id: str, as_json: bool = False
) -> int:
    """查看单个会话的消息与状态
    （`python cli.py session-show <user> <session> [--json]`）。

    文本输出按时间顺序列出消息（角色 + 本地时间 + 内容预览，助手消息先
    重新渲染为 Markdown），``--json`` 输出原始消息与标题 / 置顶 / 归档状态。

    Returns:
        0 查看成功；1 参数 / 读取失败（含会话不存在）
    """

    from utils.stored_message import render_stored_message

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _deletable_session_id(session_id):
        # 与 session-delete 同口径放宽：README 承诺可按完整 ID 打捞端点
        # 不可寻址的会话（含空格 / 超长 / 上标类字符），只读路径必须
        # 同样可达，否则旧备份脏会话「可删不可看」。读取经存储层精确
        # 相等匹配，不会误读其它会话
        return _fail(
            "会话 ID 不能为空、不能以短横线开头，长度不超过 512 且不含控制字符"
        )

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            messages = store.get_chat_history(session_id=session_id)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话失败：{exc}")
        if not messages:
            return _fail(f"会话 {session_id} 不存在或没有消息")
        try:
            # 标题 / 置顶 / 归档同样是存储读取：异常不能以裸 traceback 逃出
            # （--json 模式下 stdout 会没有任何 JSON）
            stored_title = str(
                (store.get_session_titles() or {}).get(session_id) or ""
            )
            pinned = session_id in [
                str(item).strip() for item in store.get_pinned_sessions() or []
            ]
            archived = session_id in [
                str(item).strip() for item in store.get_archived_sessions() or []
            ]
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取会话状态失败：{exc}")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 与 sessions 列表 / session-export / Web 详情同一口径：没有自定义标题
    # 时用首条用户提问派生，否则同一会话在单会话视图里显示为空 /
    # 「（自动标题）」，而列表与面板显示首条提问
    title = stored_title
    title_source = "custom" if stored_title else "auto"
    if not title:
        title = (
            " ".join(auto_title_from_messages(messages).split())
            or DEFAULT_SESSION_TITLE
        )

    if as_json:
        from utils.json_safe import sanitize_json

        # 与 `sessions --json` 同口径：存储里可能混有 PG 的带偏移时间与
        # JSON 后端的 naive 本地时间，原样输出会让脚本按 tz-aware 解析失败
        normalized_messages = []
        for message in messages:
            if isinstance(message, dict) and "timestamp" in message:
                message = {
                    **message,
                    "timestamp": _json_timestamp_text(
                        message.get("timestamp") or ""
                    ),
                }
            normalized_messages.append(message)

        print(
            json.dumps(
                sanitize_json(
                    {
                        "ok": True,
                        "user_id": user_id,
                        "session_id": session_id,
                        "title": title,
                        "title_source": title_source,
                        "pinned": pinned,
                        "archived": archived,
                        "messages": normalized_messages,
                    }
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    label = _single_line_safe(title or "（自动标题）")
    flags = [
        part
        for part in (("置顶" if pinned else ""), ("已归档" if archived else ""))
        if part
    ]
    suffix = f"（{' / '.join(flags)}）" if flags else ""
    print(
        f"会话 {_plain_safe(session_id)}：{label}{suffix} · {len(messages)} 条消息"
    )
    for message in messages:
        role = str(message.get("role") or "assistant")
        time_text = _local_timestamp_text(str(message.get("timestamp") or ""))
        # 预览只需前 80 字：对整条（最高 50MB）消息做 split 会生成
        # 数千万项中间列表，内存按消息词元数放大
        preview = normalized_preview_from_content(
            render_stored_message(message), 80
        )
        # 助手消息来自 LLM / 第三方内容：预览同样剥终端控制序列
        print(f"  [{time_text}] {_single_line_safe(role)}: {_single_line_safe(preview)}")
    return 0


def _parse_sessions_flags(args: list[str]) -> tuple[bool, bool, str, bool] | None:
    """解析 sessions 的 --archived / --all / --query 关键词 / --json。

    未知参数、同时使用 --archived 与 --all、或 --query 缺少非空值
    时返回 None。
    """
    archived_only = include_all = False
    query = ""
    as_json = False
    index = 0
    while index < len(args):
        flag = args[index].lower()
        if flag == "--archived":
            archived_only = True
        elif flag == "--all":
            include_all = True
        elif flag == "--json":
            as_json = True
        elif flag == "--query" or flag.startswith("--query="):
            if flag == "--query":
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            else:
                value = args[index][len("--query="):]
            if not value.strip() or value.startswith("-"):
                return None
            query = value
        else:
            return None
        index += 1
    if archived_only and include_all:
        return None
    return archived_only, include_all, query, as_json


def _parse_archive_flags(args: list[str]) -> tuple[bool, bool] | None:
    """解析 session-archive 的 --restore / --json；未知参数返回 None。"""
    restore = False
    as_json = False
    for item in args:
        lowered = item.lower()
        if lowered == "--restore":
            restore = True
        elif lowered == "--json":
            as_json = True
        else:
            return None
    return restore, as_json


def _split_positionals(
    args: list[str], value_options: frozenset[str] = frozenset()
) -> tuple[list[str], list[str]]:
    """把参数拆成 (位置参数, 选项参数)，选项可出现在位置参数之前或之后。

    ``value_options`` 里的带值选项连同其后一个 token 归入选项参数
    （兼容 ``--opt=值`` 写法），其余以 ``-`` 开头的 token 原样转交各命令
    现有的选项解析函数。此前 sessions / session-archive / *-export 等
    命令先按固定 argv 槽判用法，``sessions --json alice`` 这类与
    stats / trips 一致的前置选项写法会被误判成缺参数。
    """
    positionals: list[str] = []
    rest: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        if item.lower() in value_options:
            rest.append(item)
            index += 1
            if index < len(args):
                rest.append(args[index])
        elif item.startswith("-"):
            rest.append(item)
        else:
            positionals.append(item)
        index += 1
    return positionals, rest


def run_session_export_standalone(
    user_id: str,
    session_id: str,
    target: str | None = None,
    to_stdout: bool = False,
    force: bool = False,
    html: bool = False,
) -> int:
    """导出单个会话为 Markdown / HTML
    （`python cli.py session-export <user> <session> [path] [--stdout] [--force] [--html]`）。

    Returns:
        0 导出成功；1 参数 / 读取 / 写入失败或会话不存在
    """
    from datetime import datetime
    from pathlib import Path

    from utils.stored_message import render_stored_message

    if not _valid_web_id(user_id):
        return _export_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    if not _valid_session_id(session_id):
        return _export_fail(
            "会话 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _export_fail(f"打开长期记忆失败：{exc}", to_stdout)
    try:
        try:
            messages = store.get_chat_history(session_id=session_id)
            titles = store.get_session_titles()
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _export_fail(f"读取会话失败：{exc}", to_stdout)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 历史数据可能含孤立代理项 / 非有限数：渲染与写盘前统一清洗，
    # 否则 write_text 抛 UnicodeEncodeError（半截文件 + traceback）
    from utils.json_safe import sanitize_json

    messages = sanitize_json(messages)
    titles = sanitize_json(titles)

    if not messages:
        return _export_fail(f"会话 {session_id} 不存在或没有消息", to_stdout)

    title = str(titles.get(session_id) or "")
    if not title:
        # 与 Web 列表 / 导出同口径：首条用户消息为空白时继续找后续提问
        title = auto_title_from_messages(messages)
    # 换行会伪造导出结构：先折叠空白；尖括号的转义按出口区分——HTML 导出
    # 由 render_session_html 统一 _escape（预转义会双重转义成 &amp;lt;），
    # Markdown 导出用 sanitize_title
    title = " ".join(title.split()) or DEFAULT_SESSION_TITLE

    if html:
        from utils.session_html import render_session_html

        text = render_session_html(user_id, session_id, title, messages)
    else:
        from utils.session_markdown import sanitize_body, sanitize_title

        title = sanitize_title(title)
        lines = [
            f"# {title}",
            "",
            f"- 用户：{user_id}",
            f"- 会话：{session_id}",
            f"- 导出时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
            "",
        ]
        for message in messages:
            is_user = message.get("role") == "user"
            role = "用户" if is_user else "Aligo"
            content = (
                str(message.get("content", ""))
                if is_user
                else render_stored_message(message)
            )
            lines.extend(
                [f"## {role}", "", sanitize_body(content.strip()), ""]
            )
        text = "\n".join(lines)

    if to_stdout:
        _print_stdout(strip_terminal_controls(text))
        return 0

    suffix = ".html" if html else ".md"
    # 默认名带上用户：两个用户使用相同会话 ID 时不会互相覆盖（--force）；
    # 会话 ID 同样经清洗 + 短哈希：合法 ID 可达 64 个多字节字符（POSIX
    # NAME_MAX 溢出），大小写不同的会话（S1 / s1）在大小写不敏感文件
    # 系统上会解析到同一文件
    path = (
        Path(target)
        if target
        else Path("exports")
        / (
            f"aligo_{_safe_export_user(user_id)}_"
            f"{_safe_export_component(session_id)}{suffix}"
        )
    )
    # 超长 / 非法默认名在占名阶段也可能抛 OSError（ENAMETOOLONG）：
    # _write_export_target 与写入失败同一提示，而不是未捕获 traceback
    rc = _write_export_target(
        path, force, lambda target: write_text_atomic(target, text, newline="\n")
    )
    if rc:
        return rc
    print(f"已导出会话 {session_id} 到 {_single_line_safe(path)}（{len(messages)} 条消息）")
    return 0


def run_sessions_export_standalone(
    user_id: str,
    target: str | None = None,
    to_stdout: bool = False,
    force: bool = False,
    html: bool = False,
) -> int:
    """导出全部会话为单个 Markdown 或 HTML
    （`python cli.py sessions-export <user> [path] [--stdout] [--force] [--html]`）。

    ``html=True`` 时渲染为独立 HTML 合集（与单会话 `session-export --html`
    同一转义口径），默认后缀改为 ``.html``。

    Returns:
        0 导出成功；1 参数 / 读取 / 写入失败或没有会话
    """
    from pathlib import Path

    if not _valid_web_id(user_id):
        return _export_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _export_fail(f"打开长期记忆失败：{exc}", to_stdout)
    try:
        try:
            messages = store.get_chat_history()
            titles = store.get_session_titles()
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _export_fail(f"读取会话失败：{exc}", to_stdout)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    from utils.json_safe import sanitize_json

    messages = sanitize_json(messages)
    titles = sanitize_json(titles)

    from utils.session_markdown import group_sessions

    grouped = group_sessions(messages)
    # 无会话归属的历史消息（旧版本写入 / 手工备份）不会出现在会话导出里：
    # 静默跳过会让用户以为归档完整，明确提示并指向能完整备份的入口。
    # 先于空分组检查计算：全部消息都无归属时失败提示也要带上救济指引
    exported_messages = sum(len(items) for _, items in grouped)
    unassigned = max(0, len(messages) - exported_messages)

    def _unassigned_note() -> str:
        if not unassigned:
            return ""
        return (
            f"；另有 {unassigned} 条无会话归属的历史消息未包含，"
            "可用 user-export 完整备份"
        )

    if not grouped:
        # 旧版本写入的消息没有 session_id：渲染器会跳过它们，不能写出
        # 「会话数 0」的空文件并谎报成功（README 约定无会话返回 1）
        return _export_fail(
            f"用户 {user_id}：没有可导出的会话{_unassigned_note()}", to_stdout
        )

    if html:
        from utils.session_html import render_all_sessions_html

        text, count = render_all_sessions_html(
            user_id, messages, titles, sessions=grouped
        )
        suffix = ".html"
    else:
        from utils.session_markdown import render_all_sessions_markdown

        text, count = render_all_sessions_markdown(
            user_id, messages, titles, sessions=grouped
        )
        suffix = ".md"

    if to_stdout:
        # --stdout 也要经过终端清洗：正文里的 ESC / OSC 序列会在支持的
        # 终端里写剪贴板 / 清屏 / 伪造链接（交互 REPL 已统一处理）
        _print_stdout(strip_terminal_controls(text))
        # 数据通道保持纯净：提示走 stderr（与 --stdout 的其它诊断同口径）
        if unassigned:
            print(
                f"提示：另有 {unassigned} 条无会话归属的历史消息未包含，"
                "可用 user-export 完整备份",
                file=sys.stderr,
            )
        return 0

    safe_user = _safe_export_user(user_id)
    path = (
        Path(target)
        if target
        else Path("exports") / f"aligo_sessions_{safe_user}{suffix}"
    )
    rc = _write_export_target(
        path, force, lambda target: write_text_atomic(target, text, newline="\n")
    )
    if rc:
        return rc
    print(
        f"已导出 {count} 个会话到 {_single_line_safe(path)}（{exported_messages} 条消息）"
        f"{_unassigned_note()}"
    )
    return 0


def run_trips_export_standalone(
    user_id: str,
    target: str | None = None,
    to_stdout: bool = False,
    force: bool = False,
    ics: bool = False,
    query: str = "",
    html: bool = False,
    status: str = "",
    today: date | None = None,
) -> int:
    """导出全部行程
    （`python cli.py trips-export <user_id> [path] [--stdout] [--force] [--ics|--html] [--query 关键词] [--status S] [--today DATE]`）。

    ``ics=True`` 时导出 iCalendar（与 Web 的 /api/trips/calendar 同一实现），
    ``html=True`` 时导出可打印的 HTML 台账（与 Web 的 /api/trips/export?
    format=html 同一实现），否则导出带 BOM 的 CSV；``query`` / ``status``
    先按面板口径过滤再导出，``today`` 显式传入浏览器日期（缺省进程本地）。

    Returns:
        0 导出成功；1 参数 / 读取 / 写入失败
    """
    from pathlib import Path

    from utils.trip_conflicts import filter_trips_by_query, trip_state_label
    from utils.trip_export import (
        count_ics_events,
        duplicate_ics_uids,
        render_trips_csv,
        render_trips_html,
        render_trips_ics,
        trip_ics_end_before_start,
        trip_ics_end_unparsable,
        trip_ics_start_unparsable,
    )

    # 一次命令只取一次「今天」：--status 过滤与整份导出的状态判定必须
    # 共享同一日期，否则命令执行期间跨过午夜时两处会得出相反结论
    if today is None:
        from utils.clock import today as clock_today

        today = clock_today()

    if not _valid_web_id(user_id):
        return _export_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _export_fail(f"打开长期记忆失败：{exc}", to_stdout)
    try:
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            return _export_fail(
                f"导出中止：记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前会导出空文件，请先用备份文件恢复）",
                to_stdout,
            )
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _export_fail(f"读取行程失败：{exc}", to_stdout)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    needle = query.strip()
    if needle:
        trips = filter_trips_by_query(trips, needle)
    status_label = _TRIP_STATUS_FILTERS.get(status.strip(), "")
    if status_label:
        trips = [
            trip
            for trip in trips
            if trip_state_label(trip, today) == status_label
        ]

    skipped = 0
    bad_start = 0
    inverted_end = 0
    duplicate_uids = 0
    truncated_end = 0
    roundtrip_errors: list[tuple[int, str]] = []
    roundtrip_total = 0
    roundtrip_unit = "行"
    export_limit_level = ""
    safe_user = _safe_export_user(user_id)
    if ics:
        text = render_trips_ics(trips, user_id)
        default_name = f"aligo_{safe_user}_trips.ics"
        # 按展开折行后的整行统计：字段内容折行产生的 `` BEGIN:VEVENT``
        # 续行不能把导出条数放大、让"跳过 N 条"失真
        exported = count_ics_events(text)
        # 未生成事件的行程分两类：出发日期真缺失 / 存在但无法解析
        # （备份恢复保真的 2026-02-30 之类）——提示必须区分，用户才知道
        # 该补日期还是改非法日期
        unexported = max(0, len(trips) - exported)
        bad_start = sum(
            1 for trip in trips if trip_ics_start_unparsable(trip)
        )
        skipped = max(0, unexported - bad_start)
        inverted_end = sum(
            1 for trip in trips if trip_ics_end_before_start(trip)
        )
        truncated_end = sum(
            1 for trip in trips if trip_ics_end_unparsable(trip)
        )
        # 历史重复行程（同 trip_id、同路线日期的副本行）按旧公式得到同一
        # UID，日历客户端按同事件合并会丢一条：只告警、不改导出字节
        # （去重等价于 trips-dedupe，应由用户显式执行）
        duplicate_uids = duplicate_ics_uids(text)
        # 与 CSV 对称的回导自检：超长字段等会被导入端拒绝的事件同样要提前
        # 告警（ICS 的跳过单位是事件，不是物理行）
        from utils.trip_import import (
            trip_export_import_limit,
            trip_export_roundtrip_problems,
        )

        roundtrip_total, roundtrip_errors = trip_export_roundtrip_problems(
            text, is_ics=True
        )
        export_limit_level = trip_export_import_limit(text, rows=exported)
        roundtrip_unit = "个事件"
    elif html:
        text = render_trips_html(trips, user_id)
        default_name = f"aligo_{safe_user}_trips.html"
        exported = len(trips)
    else:
        text = render_trips_csv(trips)
        default_name = f"aligo_{safe_user}_trips.csv"
        exported = len(trips)
        # 用真实导入解析器检查回导：脏日期（格式非法 / 返程早于出发）与
        # 超长字段的行导入时会被整行跳过，导出侧必须提前告警，否则迁移 /
        # 换机恢复时静默丢行程。只读导出不受导入侧行数上限约束：超过
        # 5000 条也必须能导出——但会提示回导会被整份拒绝：拆分后仅能
        # 回导到同一已越限账号，新账号受总量 5000 上限约束
        from utils.trip_import import (
            trip_export_import_limit,
            trip_export_roundtrip_problems,
        )

        roundtrip_total, roundtrip_errors = trip_export_roundtrip_problems(
            text, is_ics=False
        )
        export_limit_level = trip_export_import_limit(text, rows=exported)
    if to_stdout:
        if ics:
            # ICS 行尾已是 \r\n：文本模式在 Windows 会再次翻译；优先写字节
            buffer = getattr(sys.stdout, "buffer", None)
            if buffer is not None:
                try:
                    sys.stdout.flush()
                    buffer.write(text.encode("utf-8"))
                    buffer.flush()
                except OSError as exc:
                    # 与 _print_stdout 一致：下游提前关闭（| head / 读端未读
                    # 即退出）时静默收尾——Windows 上是 Errno 22 而不是
                    # BrokenPipeError，只认 BrokenPipeError 会漏掉并打 traceback
                    if not is_pipe_error(exc):
                        raise
                    try:
                        devnull = os.open(os.devnull, os.O_WRONLY)
                        try:
                            os.dup2(devnull, sys.stdout.fileno())
                        finally:
                            # dup2 只复制描述符，源 fd 不关闭会一直留在
                            # fd 表里（同进程多次触发时逐次泄漏）
                            os.close(devnull)
                    except Exception:
                        pass
            else:
                _print_stdout(text, end="")
        else:
            _print_stdout(text, end="")
        # --stdout 下 stdout 只能有导出内容：跳过 / 回导告警走 stderr，
        # 否则空日历 + 退出码 0 会被脚本当成导出成功
        for note in _trip_export_notes(
            skipped,
            truncated_end,
            roundtrip_errors,
            roundtrip_total,
            roundtrip_unit,
            limit_level=export_limit_level,
            bad_start=bad_start,
            inverted_end=inverted_end,
            duplicate_uids=duplicate_uids,
        ):
            print(f"注意：{note}", file=sys.stderr)
        return 0

    path = Path(target) if target else Path("exports") / default_name
    if ics:
        rc = _write_export_target(
            path, force, lambda target: write_bytes_atomic(target, text.encode("utf-8"))
        )
    else:
        rc = _write_export_target(
            path,
            force,
            # 固定 LF 落盘：trip_export_import_limit 按渲染文本（LF）计量
            # 回导上限，Windows 文本模式的 CRLF 翻译会让同一文件在面板侧
            # 超限而 CLI 导出时零提示
            lambda target: write_text_atomic(target, text, newline="\n"),
        )
    if rc:
        return rc
    suffix = "（iCalendar）" if ics else ("（HTML）" if html else "")
    filter_note = (
        f"，筛选「{_single_line_safe(needle)}」" if needle else ""
    )
    if status_label:
        filter_note += f"，状态「{status_label}」"
    print(
        f"已导出 {exported} 条行程到 {_single_line_safe(path)}"
        f"{suffix}{filter_note}"
    )
    for note in _trip_export_notes(
        skipped,
        truncated_end,
        roundtrip_errors,
        roundtrip_total,
        roundtrip_unit,
        limit_level=export_limit_level,
        bad_start=bad_start,
        inverted_end=inverted_end,
        duplicate_uids=duplicate_uids,
    ):
        print(f"注意：{note}")
    return 0


def _trip_export_notes(
    skipped: int,
    truncated_end: int,
    roundtrip_errors: list[tuple[int, str]],
    roundtrip_total: int,
    roundtrip_unit: str = "行",
    limit_level: str = "",
    bad_start: int = 0,
    inverted_end: int = 0,
    duplicate_uids: int = 0,
) -> list[str]:
    """导出后的数据质量提示（跳过 / 截断 / 回导会被拒绝的条目）。

    ``skipped`` 只统计真正缺少出发日期的行程；出发日期存在但无法解析
    的走 ``bad_start``（备份恢复保真的 ``2026-02-30``），两者提示必须
    区分。``inverted_end`` 是起止均可解析但返程早于出发的行程（ICS 会
    静默按单日导出）；``duplicate_uids`` 是同一日历内重复的 UID 数
    （客户端会按同事件合并、丢行程，建议 trips-dedupe）。
    """
    notes: list[str] = []
    if limit_level:
        from utils.trip_import import trip_export_import_limit_note

        notes.append(trip_export_import_limit_note(limit_level))
    if skipped:
        notes.append(f"跳过 {skipped} 条缺少出发日期（日历中不会出现）")
    if bad_start:
        notes.append(
            f"跳过 {bad_start} 条出发日期无法解析（日历中不会出现）"
        )
    if truncated_end:
        notes.append(
            f"{truncated_end} 条行程的返程日期无法解析，日历按单日导出"
        )
    if inverted_end:
        notes.append(
            f"{inverted_end} 条行程的返程早于出发日期，日历按单日导出"
        )
    if duplicate_uids:
        notes.append(
            f"存在 {duplicate_uids} 个重复 UID，日历客户端会按同一事件"
            "合并、其中部分行程可能不显示；请先运行 trips-dedupe"
        )
    if roundtrip_total:
        if roundtrip_unit == "行":
            reasons = "；".join(
                f"第{row}行：{_single_line_safe(reason)}"
                for row, reason in roundtrip_errors[:3]
            )
        else:
            reasons = "；".join(
                f"事件{row}：{_single_line_safe(reason)}"
                for row, reason in roundtrip_errors[:3]
            )
        notes.append(
            f"导出文件回导时有 {roundtrip_total} {roundtrip_unit}会被跳过（{reasons}）"
        )
    return notes


_TRIP_ADD_FLAGS = ("--origin", "--destination", "--start", "--end", "--purpose")


def run_trip_calendar_standalone(
    user_id: str,
    trip_id: str,
    target: str | None = None,
    to_stdout: bool = False,
    force: bool = False,
) -> int:
    """导出一条行程为 iCalendar
    （`python cli.py trip-calendar <user_id> <trip_id> [path] [--stdout] [--force]`）。

    与 Web `GET /api/trips/{trip_id}/calendar` 同一渲染口径；历史重复
    trip_id 拒绝猜行（先 trips-dedupe），缺少出发日期的行程无法生成事件。

    Returns:
        0 导出成功；1 参数 / 读取 / 写入失败、行程不存在 / 歧义 / 缺出发日期
    """
    from pathlib import Path

    from utils.trip_export import (
        count_ics_events,
        render_trips_ics,
        trip_ics_end_before_start,
        trip_ics_end_unparsable,
        trip_ics_start_unparsable,
    )

    if not _valid_web_id(user_id):
        return _export_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    if not _valid_web_id(trip_id):
        return _export_fail(
            "行程 ID 只能包含中文、字母、数字、下划线和短横线", to_stdout
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _export_fail(f"打开长期记忆失败：{exc}", to_stdout)
    try:
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            return _export_fail(
                f"导出中止：记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前会导出空文件，请先用备份文件恢复）",
                to_stdout,
            )
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _export_fail(f"读取行程失败：{exc}", to_stdout)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    matches = [trip for trip in trips if trip_id_text(trip.get("trip_id")) == trip_id]
    if len(matches) > 1:
        return _export_fail(
            "该 trip_id 对应多条行程，请先运行 python cli.py trips-dedupe 清理",
            to_stdout,
        )
    if not matches:
        return _export_fail(f"行程 {trip_id} 不存在", to_stdout)
    text = render_trips_ics(matches, user_id)
    exported = count_ics_events(text)
    if not exported:
        # 区分「日期没填」与「填了但无法解析」（备份恢复保真的 2026-02-30
        # 之类）：用户才知道该补日期还是改非法日期
        if trip_ics_start_unparsable(matches[0]):
            return _export_fail(
                f"行程 {trip_id} 的出发日期无法解析，无法导出日历", to_stdout
            )
        return _export_fail(
            f"行程 {trip_id} 缺少出发日期，无法导出日历", to_stdout
        )
    if trip_ics_end_unparsable(matches[0]):
        truncated_note = "注意：返程日期无法解析，日历按单日导出"
    elif trip_ics_end_before_start(matches[0]):
        truncated_note = "注意：返程早于出发日期，日历按单日导出"
    else:
        truncated_note = ""
    if to_stdout:
        buffer = getattr(sys.stdout, "buffer", None)
        if buffer is not None:
            try:
                sys.stdout.flush()
                buffer.write(text.encode("utf-8"))
                buffer.flush()
            except OSError as exc:
                # 与 trips-export 一致：下游提前关闭（| head）时静默收尾
                if not is_pipe_error(exc):
                    raise
                try:
                    devnull = os.open(os.devnull, os.O_WRONLY)
                    try:
                        os.dup2(devnull, sys.stdout.fileno())
                    finally:
                        # dup2 只复制描述符：源 fd 不关闭会逐次泄漏
                        os.close(devnull)
                except Exception:
                    pass
        else:
            _print_stdout(text, end="")
        if truncated_note:
            print(truncated_note, file=sys.stderr)
        return 0
    # 不同用户的 trip_id 都是 trip_1 起步：默认文件名带上（清洗后的）用户 ID，
    # 与 sessions-export 同一做法，避免跨用户同名导出互相覆盖 / 误报已存在
    path = (
        Path(target)
        if target
        else Path("exports")
        / (
            f"aligo_{_safe_export_user(user_id)}_"
            f"{_safe_export_component(trip_id, 'trip')}.ics"
        )
    )
    rc = _write_export_target(
        path, force, lambda target: write_bytes_atomic(target, text.encode("utf-8"))
    )
    if rc:
        return rc
    print(
        f"已导出行程 {trip_id} 的日历到 {_single_line_safe(path)}（iCalendar）"
    )
    if truncated_note:
        print(truncated_note)
    return 0


def _parse_trip_add_args(args: list[str]) -> dict[str, Any] | None:
    """解析 trip-add 参数：``<user_id> --destination X --start YYYY-MM-DD [...]``。

    支持 ``--flag value`` 与 ``--flag=value`` 两种写法、``--json`` 任意位置；
    未知参数、缺值、位置参数数量不符或缺少必填项时返回 None。
    """
    values: dict[str, str] = {}
    positional: list[str] = []
    as_json = False
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
            index += 1
            continue
        flag = next(
            (
                name
                for name in _TRIP_ADD_FLAGS
                if lowered == name or lowered.startswith(name + "=")
            ),
            None,
        )
        if flag is None:
            if item.startswith("-"):
                return None
            positional.append(item)
            index += 1
            continue
        if "=" in item:
            value = item.split("=", 1)[1]
        else:
            index += 1
            if index >= len(args):
                return None
            value = args[index]
        if not value.strip() or value.startswith("-"):
            return None
        values[flag[2:]] = value.strip()
        index += 1
    if (
        len(positional) != 1
        or not values.get("destination")
        or not values.get("start")
    ):
        return None
    return {"user_id": positional[0], "values": values, "as_json": as_json}


def _trip_saved_read_unavailable(
    user_id: str, trip_id: str, exc: Exception, as_json: bool
) -> int:
    """行程已写入但重新读取失败：按成功返回（读取失败不等于保存失败）。

    返回 1 会让调用方以为需要重试；更糟的是 JSON 输出只有 ok:false 且
    不带 trip_id，调用方无从知道数据其实已经落库。
    """
    warning = f"读取行程失败，未能检查日期重叠：{exc}"
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "trip_id": trip_id,
                    "saved": True,
                    "created": None,
                    "conflicts": [],
                    "warning": warning,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        print(f"已保存行程 #{trip_id}（{warning}）")
    return 0


def _invalidate_trip_summaries_cli(user_id: str) -> None:
    """CLI 行程写成功后失效长期总结缓存并推进跨进程版本。

    长期总结的输入包含行程历史；摘要 LLM 失败进入冷却期后只比对共享
    会话版本，而行程写路径此前从不推进该版本——已删 / 已编辑的行程会
    继续进入意图上下文。``include_recent=False`` 保住各会话滚动摘要的
    跨窗口累积。失败只由 TTL 兜底，不影响已提交的行程写入。
    """
    try:
        from context.memory_manager import MemoryManager

        MemoryManager.invalidate_all_summary_caches(
            user_id, include_recent=False
        )
    except Exception:  # noqa: BLE001 - 缓存清理失败由 TTL 兜底
        pass
    try:
        from context.storage import bump_session_cache_version

        bump_session_cache_version(user_id, force=True)
    except Exception:  # noqa: BLE001 - 版本推进失败由 TTL 兜底
        pass


def run_trip_add_standalone(
    user_id: str,
    origin: str,
    destination: str,
    start_date: str,
    end_date: str | None = None,
    purpose: str | None = None,
    as_json: bool = False,
) -> int:
    """保存一条行程（`python cli.py trip-add ... [--json]`）。

    与 Web 面板 / 对话写入同一存储路径：同路线同日期视为同一趟行程（更新
    既有记录而不是追加），并提示与其它行程的日期重叠。``--purpose`` 未提供
    时不写目的字段——命中既有行程时保留用户此前的目的（与导入路径口径一致）。
    ``--json`` 输出结构化结果（trip_id / created / conflicts）。

    Returns:
        0 保存成功；1 参数 / 读取 / 写入失败
    """

    from utils.trip_conflicts import find_saved_trip, trip_conflicts

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    # 与 Web 请求模型同一上限：超长字段落库后，面板任何一次编辑保存都会
    # 因该记录确定 422，且无法从面板修正（只能改库）
    for label, value in (
        ("出发地", origin),
        ("目的地", destination),
        ("目的", purpose or ""),
    ):
        if len(value) > 100:
            return _fail(f"{label}不能超过 100 字（当前 {len(value)} 字）")
    start_dt = _parse_strict_date(start_date)
    if start_dt is None:
        return _fail(f"出发日期格式应为 YYYY-MM-DD：{start_date}")
    end_dt = None
    if end_date:
        end_dt = _parse_strict_date(end_date)
        if end_dt is None:
            return _fail(f"返程日期格式应为 YYYY-MM-DD：{end_date}")
        if end_dt < start_dt:
            return _fail("结束日期不能早于出发日期")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            before = len(store.get_trip_history(limit=None))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取行程失败：{exc}")
        # 上限交给存储写锁内判定：只拦「恰好在上限、本次确属新增」的
        # 写入（同身份重复按更新放行、已越限的历史账号继续可用）——
        # 锁外按存量 == 上限预检会把可去重更新误拒，且与写层口径分叉
        record = {
            "origin": origin,
            "destination": destination,
            "start_date": start_date,
            "end_date": end_date,
        }
        if purpose:
            record["purpose"] = purpose
        created_flag: list[bool] = []
        try:
            trip_id = store.save_trip_history(record, created_out=created_flag)
        except ValueError as exc:
            # 上限等用户可修正问题：原样给出可执行提示（不加通用前缀）
            return _fail(str(exc))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"保存行程失败：{exc}")
        _invalidate_trip_summaries_cli(user_id)
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            # 写入已提交：读取失败不能按失败返回（调用方会误判需要重试）
            return _trip_saved_read_unavailable(user_id, trip_id, exc, as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 写锁内确定的「新增 / 更新」优先：锁外按长度差判断会被窗口内其它
    # 进程的增删污染（假存储不支持 created_out 时退回长度差）
    created = created_flag[0] if created_flag else len(trips) > before
    # 按「id + 关键字段」定位本次保存的那条并按身份排除：历史里存在重复
    # trip_id 时，按 id 整条排除会连带隐藏其它行程的真实重叠
    saved_record = find_saved_trip(trips, trip_id, record)
    conflicts = trip_conflicts(
        trips,
        start_dt,
        end_dt or start_dt,
        exclude_id=trip_id,
        exclude_trip=saved_record,
    )
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "trip_id": trip_id,
                    "saved": True,
                    "created": created,
                    "conflicts": [
                        {
                            "trip_id": str(trip.get("trip_id") or ""),
                            "origin": str(trip.get("origin") or ""),
                            "destination": str(trip.get("destination") or ""),
                            "start_date": str(trip.get("start_date") or ""),
                            "end_date": str(trip.get("end_date") or ""),
                        }
                        for trip in conflicts
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    dates = (
        start_date
        if not end_date or end_date == start_date
        else f"{start_date} ~ {end_date}"
    )
    print(
        f"{'已添加' if created else '已更新'}行程 #{trip_id}"
        f"（{_single_line_safe(origin) or '—'} → {_single_line_safe(destination)}，{dates}）"
    )
    if conflicts:
        ids = "、".join(f"#{str(item.get('trip_id') or '')}" for item in conflicts)
        print(f"注意：与 {len(conflicts)} 条行程日期重叠：{ids}")
    return 0


def run_trip_delete_standalone(
    user_id: str, trip_id: str, as_json: bool = False
) -> int:
    """删除一条行程（`python cli.py trip-delete <user_id> <trip_id> [--json]`）。

    与 Web 面板同一保护：同一 trip_id 对应多条行程（历史数据异常）时拒绝
    自动删除，提示先运行 trips-dedupe 清理。

    Returns:
        0 删除成功；1 参数 / 读取 / 删除失败（含行程不存在）
    """

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_web_id(trip_id):
        return _fail("行程 ID 只能包含中文、字母、数字、下划线和短横线")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取行程失败：{exc}")
        matches = [trip for trip in trips if trip_id_text(trip.get("trip_id")) == trip_id]
        if len(matches) > 1:
            return _fail(
                "该 trip_id 对应多条行程，请先运行 python cli.py trips-dedupe 清理"
            )
        if not matches:
            return _fail(f"行程 {trip_id} 不存在")
        try:
            deleted = store.delete_trip(trip_id)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"删除行程失败：{exc}")
        _invalidate_trip_summaries_cli(user_id)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if not deleted:
        return _fail(f"行程 {trip_id} 不存在")

    trip = matches[0]
    origin = str(trip.get("origin") or "") or "—"
    destination = str(trip.get("destination") or "") or "—"
    start_date = str(trip.get("start_date") or "")
    end_date = str(trip.get("end_date") or "")
    # 日期来自存储（可能经备份恢复写入控制序列）：print 前同样单行清洗
    dates = (
        _single_line_safe(start_date)
        if not end_date or end_date == start_date
        else f"{_single_line_safe(start_date)} ~ {_single_line_safe(end_date)}"
    ) or "日期未记录"
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "trip_id": trip_id,
                    "deleted": True,
                    "origin": "" if origin == "—" else origin,
                    "destination": "" if destination == "—" else destination,
                    "start_date": start_date,
                    "end_date": end_date,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(
        f"已删除行程 #{trip_id}"
        f"（{_single_line_safe(origin)} → {_single_line_safe(destination)}，{dates}）"
    )
    return 0


def _parse_trip_update_args(args: list[str]) -> dict[str, Any] | None:
    """解析 trip-update 参数：``<user_id> <trip_id> [--origin X ...] [--json]``。

    至少提供一个可更新字段；未知参数、缺值或位置参数数量不符返回 None。
    """
    values: dict[str, str] = {}
    positional: list[str] = []
    as_json = False
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
            index += 1
            continue
        flag = next(
            (
                name
                for name in _TRIP_ADD_FLAGS
                if lowered == name or lowered.startswith(name + "=")
            ),
            None,
        )
        if flag is None:
            if item.startswith("-"):
                return None
            positional.append(item)
            index += 1
            continue
        if "=" in item:
            value = item.split("=", 1)[1]
        else:
            index += 1
            if index >= len(args):
                return None
            value = args[index]
        key = flag[2:]
        if value.startswith("-"):
            return None
        # 与 Web PUT 一致：origin / purpose / end 允许空串（清空该字段，
        # 其中 --end "" 等价于 Web 的 end_date: null，把多日行程改回单日）；
        # 目的地 / 出发日期为空仍是非法输入
        if not value.strip() and key not in {"origin", "purpose", "end"}:
            return None
        values[key] = value.strip()
        index += 1
    if len(positional) != 2 or not values:
        return None
    return {
        "user_id": positional[0],
        "trip_id": positional[1],
        "values": values,
        "as_json": as_json,
    }


def run_trip_update_standalone(
    user_id: str,
    trip_id: str,
    fields: dict[str, Any],
    as_json: bool = False,
) -> int:
    """按字段更新一条行程（`python cli.py trip-update ... [--json]`）。

    与 Web 面板同一语义：只修改提供的字段；日期按合并后的行程校验；更新后
    提示与其它行程的日期重叠；同一 trip_id 对应多条行程时拒绝操作。

    Returns:
        0 更新成功；1 参数 / 读取 / 写入失败（含行程不存在）
    """

    from utils.trip_conflicts import trip_conflicts

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_web_id(trip_id):
        return _fail("行程 ID 只能包含中文、字母、数字、下划线和短横线")
    mapped = {
        {"start": "start_date", "end": "end_date"}.get(key, key): value
        for key, value in fields.items()
    }
    # 空串 --end 表示清空返程日期：与 Web PUT 的 end_date:null 同形落库，
    # 避免 JSON 后端存 "" 而 PostgreSQL 存 NULL 的新分叉
    if mapped.get("end_date") == "":
        mapped["end_date"] = None
    if not mapped:
        return _fail("没有需要更新的字段")
    if "destination" in mapped and not has_visible_content(
        str(mapped.get("destination") or "")
    ):
        return _fail("目的地不能为空")
    for label, key in (("出发地", "origin"), ("目的地", "destination"), ("目的", "purpose")):
        value = mapped.get(key)
        if value is not None and len(value) > 100:
            return _fail(f"{label}不能超过 100 字（当前 {len(value)} 字）")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"读取行程失败：{exc}")
        matches = [trip for trip in trips if trip_id_text(trip.get("trip_id")) == trip_id]
        if len(matches) > 1:
            return _fail(
                "该 trip_id 对应多条行程，请先运行 python cli.py trips-dedupe 清理"
            )
        if not matches:
            return _fail(f"行程 {trip_id} 不存在")
        merged = {**matches[0], **mapped}

        # 只严格校验本次提交的日期字段：合并结果里的历史脏日期不能阻断
        # 仅修改目的 / 出发地等其它字段的请求（与 Web PUT 同口径）
        from datetime import datetime

        from utils.trip_import import normalize_identity_date

        start_dt = end_dt = None
        for key, label in (("start_date", "出发日期"), ("end_date", "返程日期")):
            raw = str(merged.get(key) or "")
            if not raw:
                continue
            parsed = _parse_strict_date(raw)
            if parsed is None and key not in mapped:
                # 存量未补零日期（2026-1-5）：按归一日历解析用于冲突判断，
                # 不能因历史写法让 --end 被误拒、或仅改目的时 conflicts 恒空。
                # 本次提交的新日期仍严格校验：接受未补零写法会让后续状态 /
                # 冲突解析失败
                try:
                    parsed = datetime.strptime(
                        normalize_identity_date(raw), "%Y-%m-%d"
                    )
                except ValueError:
                    parsed = None
            if parsed is None:
                if key in mapped:
                    return _fail(f"{label}格式应为 YYYY-MM-DD：{raw}")
                continue
            if key == "start_date":
                start_dt = parsed
            else:
                end_dt = parsed
        if mapped.get("end_date") and start_dt is None:
            return _fail("填写返程日期前请先设置出发日期")
        # 倒置复核只针对本次提交的日期字段：备份恢复带入的倒置历史日期
        # 不能阻断仅修改目的 / 出发地等其它字段（与 Web PUT 和存储层
        # update_trip 同口径，见 7982-7983 的注释）
        if (
            ("start_date" in mapped or "end_date" in mapped)
            and start_dt is not None
            and end_dt is not None
            and end_dt < start_dt
        ):
            return _fail("结束日期不能早于出发日期")

        try:
            updated = store.update_trip(trip_id, mapped)
        except ValueError as exc:
            return _fail(str(exc))
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"更新行程失败：{exc}")
        if not updated:
            return _fail(f"行程 {trip_id} 不存在")
        _invalidate_trip_summaries_cli(user_id)
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            # 更新已提交：读取失败不能按失败返回（调用方会误判需要重试）
            return _trip_saved_read_unavailable(user_id, trip_id, exc, as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    saved = next(
        (trip for trip in trips if trip_id_text(trip.get("trip_id")) == trip_id),
        {"trip_id": trip_id, **merged},
    )
    conflicts = (
        trip_conflicts(trips, start_dt, end_dt or start_dt, exclude_id=trip_id)
        if start_dt is not None
        else []
    )
    origin = str(saved.get("origin") or "")
    destination = str(saved.get("destination") or "")
    start_text = str(saved.get("start_date") or "")
    end_text = str(saved.get("end_date") or "")
    # 与 trip-delete 同口径：打印前清洗存储日期里的控制序列
    dates = (
        _single_line_safe(start_text)
        if not end_text or end_text == start_text
        else f"{_single_line_safe(start_text)} ~ {_single_line_safe(end_text)}"
    ) or "日期未记录"
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "trip_id": trip_id,
                    "updated": True,
                    "origin": origin,
                    "destination": destination,
                    "start_date": start_text,
                    "end_date": end_text,
                    "conflicts": [
                        {
                            "trip_id": str(trip.get("trip_id") or ""),
                            "origin": str(trip.get("origin") or ""),
                            "destination": str(trip.get("destination") or ""),
                            "start_date": str(trip.get("start_date") or ""),
                            "end_date": str(trip.get("end_date") or ""),
                        }
                        for trip in conflicts
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(
        f"已更新行程 #{trip_id}"
        f"（{_single_line_safe(origin) or '—'} → {_single_line_safe(destination) or '—'}，{dates}）"
    )
    if conflicts:
        ids = "、".join(f"#{str(item.get('trip_id') or '')}" for item in conflicts)
        print(f"注意：与 {len(conflicts)} 条行程日期重叠：{ids}")
    return 0


# 行程状态过滤：英文键与面板标签都接受（active/upcoming/past ↔ 进行中/…）
_TRIP_STATUS_FILTERS = {
    "active": "进行中",
    "upcoming": "即将出行",
    "past": "已结束",
    "进行中": "进行中",
    "即将出行": "即将出行",
    "已结束": "已结束",
}


def _parse_trips_list_args(
    args: list[str],
) -> tuple[str, str, bool, str, date | None] | None:
    """解析 trips 的 ``<user_id> [--query 关键词] [--status S] [--json]``。

    ``--query`` / ``--status`` 支持 ``--x 值`` 与 ``--x=值``，``--json``
    不限位置；``--today YYYY-MM-DD`` 与面板的浏览器日期对齐状态徽标；
    未知参数、缺值、非法用户 ID、非法状态或位置参数过多返回 None。
    """

    user_id: str | None = None
    query = ""
    status = ""
    as_json = False
    today: date | None = None
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--json":
            as_json = True
            index += 1
            continue
        if lowered == "--today" or lowered.startswith("--today="):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            parsed_today = _parse_cli_today(value)
            if parsed_today is None:
                return None
            today = parsed_today
            index += 1
            continue
        if lowered == "--status" or lowered.startswith("--status="):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            label = _TRIP_STATUS_FILTERS.get(value.strip())
            if not label:
                return None
            status = value.strip()
            index += 1
            continue
        if lowered == "--query" or lowered.startswith("--query="):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            if not value.strip() or value.startswith("-"):
                return None
            query = value.strip()
            index += 1
            continue
        if item.startswith("-") or user_id is not None:
            return None
        user_id = item
        index += 1
    if (
        user_id is None
        or not _valid_web_id(user_id)
        or user_id.startswith("-")
    ):
        return None
    return user_id, query, as_json, status, today


def run_trips_import_standalone(
    user_id: str,
    csv_path: str,
    as_json: bool = False,
    as_ics: bool = False,
    dry_run: bool = False,
) -> int:
    """从 CSV / iCalendar 导入行程
    （`python cli.py trips-import <user_id> <path> [--ics] [--dry-run] [--json]`）。

    ``dry_run=True`` 只预览将新增 / 更新 / 跳过的数量，不写库。

    解析 ``trips-export`` 导出的 CSV（UTF-8 BOM，中英文字段名均可）或
    ``trips-export --ics`` 导出的事件（``--ics`` 或内容以 BEGIN:VCALENDAR
    开头时自动识别），逐条校验；重复行程沿用存储层去重语义（同路线 +
    同起止日期更新目的）。非法行 / 事件收集后在输出里列出，不中断其余项。

    Returns:
        0 至少导入一行（含部分项被跳过）；1 参数 / 读取 / 写入失败或没有可导入行
    """
    import io

    from utils.errors import PartialImportError
    from utils.trip_import import import_trips_from_text, trip_skip_label

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not csv_path or csv_path.startswith("-"):
        return _fail("请提供 CSV / ICS 文件路径")
    # 大小预检在读入之前：误选大文件时不能让整个文件先占满内存再报错
    try:
        file_size = os.path.getsize(csv_path)
    except OSError:
        file_size = 0
    max_bytes = 25 * 1024 * 1024
    if file_size > max_bytes:
        return _fail(
            f"导入文件过大（{file_size} 字节 > {max_bytes}），请拆分后再导入"
        )
    try:
        text = io.open(csv_path, "r", encoding="utf-8-sig").read()
    except FileNotFoundError:
        return _fail(f"文件不存在：{csv_path}")
    except UnicodeDecodeError as exc:
        return _fail(f"读取导入文件失败：{exc}（文件需为 UTF-8 编码）")
    except OSError as exc:
        return _fail(f"读取导入文件失败：{exc}")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            result = import_trips_from_text(
                store, text, dry_run=dry_run, force_ics=as_ics
            )
        except ValueError as exc:
            return _fail(str(exc))
        except PartialImportError as exc:
            # 已提交的部分必须如实报告：只说「导入失败」会让用户以为
            # 整份文件没导入，换文件 / 丢弃备份后数据停留在半份状态
            if not dry_run and (exc.created or exc.updated):
                _invalidate_trip_summaries_cli(user_id)
            return _fail(
                f"导入行程失败：{exc}"
                f"（已提交 {exc.created} 条新增、{exc.updated} 条更新；"
                "重试会按同路线同日期去重，可安全重跑）"
            )
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"导入行程失败：{exc}")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if not dry_run and result["rows"]:
        # 非预览真正写入了行程：长期总结的冷却期缓存同样要失效
        _invalidate_trip_summaries_cli(user_id)
    is_ics = result["format"] == "ics"
    skipped = result["skipped"]
    skipped_total = int(result.get("skipped_total", len(skipped)))
    warnings = result.get("warnings") or []
    warnings_total = int(result.get("warnings_total", len(warnings)))
    if not result["rows"]:
        # 与 Web 400 共用同一标签口径：CSV 物理行 / ICS 事件序号。原因串
        # 来自不可信文件（多行 CSV 字段可带入换行 / ESC 伪造输出行），
        # 与下方跳过列表同口径单行化
        detail = "；".join(
            (
                f"{label}：{_single_line_safe(item['reason'])}"
                if (label := trip_skip_label(item.get("line", 0), result["format"]))
                else str(_single_line_safe(item["reason"]))
            )
            for item in skipped[:5]
        )
        return _fail(f"没有可导入的行程{f'（{detail}）' if detail else ''}")

    created = result["created"]
    updated = result["updated"]
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "path": csv_path,
                    "format": result["format"],
                    "dry_run": dry_run,
                    "rows": result["rows"],
                    "created": created,
                    "updated": updated,
                    "skipped": skipped,
                    "skipped_total": skipped_total,
                    "warnings": warnings,
                    "warnings_total": warnings_total,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        unit = "个事件" if is_ics else "行"
        skipped_note = f"，跳过 {skipped_total} 项" if skipped_total else ""
        head = (
            f"预览（未写入）：将从 {csv_path} 导入 {result['rows']} {unit}"
            if dry_run
            else f"已从 {csv_path} 导入 {result['rows']} {unit}"
        )
        print(f"{head}：新增 {created} 条，更新 {updated} 条{skipped_note}")
        for item in skipped:
            label = trip_skip_label(item.get("line", 0), result["format"])
            # 解析错误原因来自不可信文件（可能带 ESC / 换行伪造输出行）
            print(
                f"  跳过{_single_line_safe(label)}："
                f"{_single_line_safe(item['reason'])}"
            )
        # 合法但可疑的跨行记录（疑似错位引号把下一条行程吞进本行）：
        # 不拦截导入，但必须让用户看到
        for item in warnings:
            label = trip_skip_label(item.get("line", 0), result["format"])
            print(
                f"  注意{_single_line_safe(label)}："
                f"{_single_line_safe(item['reason'])}"
            )
    return 0


def run_trips_list_standalone(
    user_id: str,
    as_json: bool = False,
    query: str = "",
    status_filter: str = "",
    today: date | None = None,
) -> int:
    """列出用户行程
    （`python cli.py trips <user_id> [--query 关键词] [--status S] [--json] [--today DATE]`）。

    ``query`` 按路线 / 起止日期 / 目的做不区分大小写的过滤（与面板关键词
    筛选一致，冲突提示仍按完整历史计算）；``status_filter`` 接受
    active / upcoming / past（或面板标签 进行中 / 即将出行 / 已结束），
    与面板状态徽标同一口径，无日期的行程在按状态过滤时不出现；
    ``today`` 显式传入浏览器日期（缺省按进程本地日期）；``as_json``
    输出原始行程（含冲突列表与状态标签）。

    Returns:
        0 列出成功（含无行程 / 无匹配）；1 参数 / 读取失败
    """

    from utils.trip_conflicts import (
        filter_trips_by_query,
        trip_state_label,
        trips_with_conflicts,
    )
    from utils.trip_sort import trip_sort_key

    # --status 过滤、文本徽标与 --json 的 state 共用同一个「今天」：
    # 缺省在入口冻结一次，避免输出循环里再读系统时钟（跨午夜自相矛盾）
    if today is None:
        from utils.clock import today as clock_today

        today = clock_today()

    if not _valid_web_id(user_id):
        return _cli_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线",
            as_json,
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _cli_fail(f"打开长期记忆失败：{exc}", as_json)
    try:
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            return _cli_fail(
                f"记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前会按空快照处理，请先用备份文件恢复）",
                as_json,
            )
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _cli_fail(f"读取行程失败：{exc}", as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if not trips:
        if as_json:
            # 与有行程时同一形状：query / status 始终存在，脚本读 .status
            # 不因「恰好没有任何行程」而拿到 null / KeyError
            print(
                json.dumps(
                    {
                        "user_id": user_id,
                        "query": query.strip(),
                        "status": _TRIP_STATUS_FILTERS.get(
                            status_filter.strip(), ""
                        ),
                        "count": 0,
                        "trips": [],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        print(f"用户 {user_id}：还没有行程记录")
        return 0

    # 与 Web 记忆面板一致：新→旧展示，并标注状态与日期重叠。
    # 按出发日期排序而不是插入序倒排：备份恢复追加的旧行程不能排到
    # 真实近期行程之前（与 /api/status、/api/trips?order=desc 同口径）
    from utils.json_safe import sanitize_json

    views = trips_with_conflicts(trips)
    views.sort(key=trip_sort_key, reverse=True)
    needle = query.strip()
    status_label = _TRIP_STATUS_FILTERS.get(status_filter.strip(), "")
    if status_label:
        views = [
            trip
            for trip in views
            if trip_state_label(trip, today) == status_label
        ]
    if needle:
        views = filter_trips_by_query(views, needle)
        if not views:
            if as_json:
                print(
                    json.dumps(
                        {
                            "user_id": user_id,
                            "query": query.strip(),
                            "status": status_label,
                            "count": 0,
                            "trips": [],
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0
            notes = []
            if status_label:
                notes.append(f"状态为「{status_label}」")
            if needle:
                notes.append(f"匹配「{_single_line_safe(needle)}」")
            print(f"用户 {user_id}：没有{'且'.join(notes)}的行程")
            return 0
    if as_json:
        print(
            json.dumps(
                sanitize_json(
                    {
                        "user_id": user_id,
                        "query": query.strip(),
                        "status": status_label,
                        "count": len(views),
                        "trips": [_json_trip_view(trip, today) for trip in views],
                    }
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if needle or status_label:
        notes = []
        if status_label:
            notes.append(f"状态为「{status_label}」")
        if needle:
            notes.append(f"匹配「{_single_line_safe(needle)}」")
        header = (
            f"用户 {user_id}：共 {len(views)} 条{'且'.join(notes)}的行程（新→旧）"
        )
    else:
        header = f"用户 {user_id}：共 {len(views)} 条行程（新→旧）"
    print(header)
    for trip in views:
        start = _single_line_safe(trip.get("start_date") or "日期未记录")
        end = _single_line_safe(trip.get("end_date") or "")
        dates = f"{start} ~ {end}" if end and end != start else str(start)
        route = (
            f"{_single_line_safe(trip.get('origin') or '—')} → "
            f"{_single_line_safe(trip.get('destination') or '—')}"
        )
        marks = []
        state = trip_state_label(trip, today)
        if state:
            marks.append(f"[{state}]")
        conflicts = trip.get("conflicts") or []
        conflict_total = int(trip.get("conflict_count") or len(conflicts))
        if conflict_total:
            shown = conflicts[:3]
            routes = "、".join(
                f"{_single_line_safe(item.get('origin') or '—')} → "
                f"{_single_line_safe(item.get('destination') or '—')}"
                for item in shown
            )
            more = "等" if conflict_total > len(shown) else ""
            marks.append(f"⚠ 与 {conflict_total} 条行程日期重叠（{routes}{more}）")
        purpose = _single_line_safe(trip.get("purpose") or "出行")
        line = f"  {dates}  {route}  {' '.join(marks)}".rstrip()
        print(f"{line}  {purpose}")
    return 0


def run_preferences_list_standalone(user_id: str, as_json: bool = False) -> int:
    """列出用户偏好（`python cli.py preferences <user_id> [--json]`）。

    ``as_json`` 输出机器可读的原始偏好值（列表 / 布尔值保持原类型）。

    Returns:
        0 列出成功（含无偏好）；1 参数 / 读取失败
    """

    from utils.result_formatter import preference_label

    if not _valid_web_id(user_id):
        return _cli_fail(
            "用户 ID 只能包含中文、字母、数字、下划线和短横线",
            as_json,
        )
    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _cli_fail(f"打开长期记忆失败：{exc}", as_json)
    try:
        quarantined = _recovered_corrupt_backup(store)
        if quarantined:
            return _cli_fail(
                f"记忆文件损坏，已隔离备份到 {quarantined}"
                "（当前会按空快照处理，请先用备份文件恢复）",
                as_json,
            )
        try:
            preferences = store.get_preference()
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _cli_fail(f"读取偏好失败：{exc}", as_json)
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    # 与面板 / 导出同一可见口径：null / 空白 / 全空列表与不可寻址脏键
    # 不列出，列表内的 null 与空白项逐项剔除（此前渲染成「东航、None」）
    visible = visible_preferences(preferences)

    # --json 与文本同口径：列表里的 null / 空白项 / 空容器逐项剔除（机器
    # 消费方不应拿到空项，模型 prompt 也不会把 None 拼进偏好值）
    payload_preferences = {
        key: (
            [
                item
                for item in visible[key]
                if not is_blank_pref_item(item)
            ]
            if isinstance(visible[key], list)
            else visible[key]
        )
        for key in sorted(visible)
    }

    if as_json:
        from utils.json_safe import sanitize_json

        print(
            json.dumps(
                sanitize_json(
                    {
                        "user_id": user_id,
                        "count": len(visible),
                        "preferences": payload_preferences,
                    }
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not visible:
        print(f"用户 {user_id}：还没有偏好记录")
        return 0

    print(f"用户 {user_id}：{len(visible)} 条偏好")
    # 与 --json / /api/status 面板 / REPL 同口径按类型键排序：文本模式此前
    # 按中文标签排序，同一账号在 CLI 文本与面板里的行序对不上
    for pref_type in sorted(visible):
        value = visible[pref_type]
        text = _preference_value_text(value)
        print(
            f"  {_single_line_safe(preference_label(pref_type))}："
            f"{_single_line_safe(text)}"
        )
    return 0


def _pref_value_problem(value: Any, depth: int = 0) -> str | None:
    """CLI 偏好值的形状门禁：空值 / 非有限数 / 过深嵌套（与 Web PUT 对齐）。"""
    if depth > 16:
        return "偏好值嵌套过深（超过 16 层）"
    if not has_preference_value(value):
        # 顶层空值拒绝；列表 / 字典内部的空项由调用方按忽略处理
        # （recursion 前已 skip），这里只兜底顶层
        return "偏好值不能为空（清空请使用 pref-delete）" if depth == 0 else None
    if isinstance(value, float) and not math.isfinite(value):
        return "偏好值不能包含 NaN / Infinity（非有限数）"
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and abs(value) > JSON_SAFE_INT_MAX
    ):
        # 与 Web PUT / 存储层同口径：超过浏览器安全整数的值在面板
        # JSON.parse 后会被舍入，行内编辑的 expect 永远对不上（409）
        return "偏好值整数超出安全表示范围（绝对值大于 2^53-1）"
    if isinstance(value, str):
        # Web PUT 会 422：NUL 在 PostgreSQL 必然写入失败、JSON 后端写出后
        # 导出又被静默清空；孤立代理项在 UTF-8 序列化时抛错
        if "\x00" in value:
            return "偏好值不能包含 NUL 字符"
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return "偏好值包含无法编码的字符（孤立代理项）"
    if isinstance(value, (list, tuple)):
        for item in value:
            if not has_preference_value(item):
                # 与 has_preference_value / 存储合并口径一致：列表里的空项
                # 只忽略，不能把整条偏好判成非法
                continue
            problem = _pref_value_problem(item, depth + 1)
            if problem:
                return problem
    elif isinstance(value, dict):
        for key, item in value.items():
            # 键同样会被 Web PUT / 备份恢复校验：含 NUL 的键能落库却无法在
            # 面板原样保存，导出时还会被 strip_nul 静默改名（备份不再是原值）
            key_problem = _pref_value_problem(str(key), depth + 1)
            if key_problem:
                return key_problem
            if not has_preference_value(item):
                continue
            problem = _pref_value_problem(item, depth + 1)
            if problem:
                return problem
    return None


def run_preference_set_standalone(
    user_id: str,
    pref_type: str,
    value: str,
    as_json: bool = False,
    json_value: bool = False,
) -> int:
    """新增 / 覆盖一条偏好
    （`python cli.py pref-set <user_id> <type> <value|JSON> [--json-value] [--json]`）。

    与 Web 面板的 PUT ``/api/preferences/{type}`` 同一存储语义：值按原样
    保存；列表类偏好可重复设置（对话侧按合并语义追加去重）。默认按字符串
    保存（``"3"`` 就是字符串）；``--json-value`` 按 JSON 解析，可写入列表
    （``'["汉庭","如家"]'``）、数字（``3``）、布尔等带类型值（上限：序列化
    后 10000 字符，与 Web 同一口径）。

    Returns:
        0 保存成功；1 参数 / 读写失败
    """

    from utils.result_formatter import preference_label

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    # 与 Web PUT 同口径：先 strip 再校验。精确键消费方读不到「 hotel_brands 」
    # 这类首尾带空格的影子键，而列表回显会折叠空白、看不出问题。
    pref_type = pref_type.strip()
    if not pref_type:
        return _fail("偏好类型不能为空白")
    if not _valid_pref_type(pref_type) or pref_type.startswith("-"):
        return _fail("偏好类型不能包含控制字符或斜杠（最多 64 字符）")
    if pref_type == "preferences":
        # 与 Web PUT/DELETE /api/preferences/{type} 的 422 同口径：存储层
        # 加载时会把该键按旧格式展开，写入会静默改动其它偏好
        return _fail("preferences 是保留的偏好类型，请使用具体类型名")
    if pref_type in (".", ".."):
        # 面板用 /api/preferences/{encodeURIComponent(type)} 寻址，浏览器会把
        # "." / ".." 规范化为别的路径；存储层加载也会按不可管理记录丢弃并
        # 生成 .migrate-backup——本进程报成功、下一个进程偏好就消失。
        # 与导入端 / 加载端同口径直接拒绝；pref-delete 仍放行，保留清理
        # 历史脏行的入口
        return _fail("偏好类型不能是 . 或 ..（面板路径无法寻址）")
    # 值按原样保存（与 Web PUT / --json-value 同口径）：此前文本模式先
    # strip，同一偏好经 CLI 与面板得到不同存储值，合并去重会把「汉庭」
    # 与「 汉庭 」当成两项；纯空白仍由下面的空值校验拒绝
    saved_value: Any = value
    if not has_preference_value(saved_value):
        return _fail("偏好值不能为空（清空请使用 pref-delete）")
    if json_value:
        from utils.json_parser import reject_json_constant

        try:
            parsed = json.loads(value, parse_constant=reject_json_constant)
        except RecursionError:
            return _fail("偏好值嵌套过深")
        except (json.JSONDecodeError, ValueError) as exc:
            # 解析器把 1e999 这类溢出字面量按「非有限数」拒绝（与字面量
            # NaN/Infinity 同口径）：沿用既有提示文案
            if "非法 JSON 数值" in str(exc):
                return _fail("偏好值不能包含 NaN / Infinity（非有限数）")
            return _fail(f"--json-value 需要合法的 JSON 值：{exc}")
        problem = _pref_value_problem(parsed)
        if problem:
            return _fail(problem)
        saved_value = parsed
    # 与 Web PUT /api/preferences 同一序列化上限（10000 字符）：文本模式
    # 同样按序列化长度判断，--json-value 不能成为绕过通道
    try:
        # 与服务端 / 前端一致的紧凑分隔符口径（见 preference_value_problem）
        serialized = json.dumps(saved_value, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        return _fail(f"偏好值无法序列化：{exc}")
    if len(serialized) > 10000:
        return _fail("偏好值过大（序列化后超过 10000 字符）")
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError:
        return _fail("偏好值包含无法编码的字符（孤立代理项）")

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            # 与 Web PUT /api/preferences 同一上限：只新增类型时检查，
            # 已有类型的值更新不受影响；越过上限后面板新增会被 409 挡住
            from utils.user_import import _MAX_PREFERENCES

            existing_prefs = visible_preferences(store.get_preference() or {})
            shadow_keys = shadow_preference_types(existing_prefs, pref_type)
            # 只拦「恰好在上限、本次新增类型」：已越限的历史账号继续
            # 可用，与存储写层 / 导入基线豁免同口径；清理影子键属于替换
            if (
                pref_type not in existing_prefs
                and len(existing_prefs) == _MAX_PREFERENCES
                and not shadow_keys
            ):
                return _fail(
                    f"偏好条目已达上限（{_MAX_PREFERENCES}），请先删除旧偏好"
                )
            store.save_preference(pref_type, saved_value)
            # 写规范键时清掉仅差首尾空白的影子行（历史备份导入保留键）：
            # 否则面板 / prompt 同时显示两条矛盾的值，还占用类型名额
            for shadow in shadow_keys:
                try:
                    store.delete_preference(shadow)
                except Exception:  # noqa: BLE001 - 清理失败不阻断本次写入
                    break
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"保存偏好失败：{exc}")
        try:
            saved = store.get_preference(pref_type)
        except Exception:  # noqa: BLE001 - 读回失败时按提交值展示（写入已提交）
            # PG 主备切换窗口：UPSERT 已 autocommit，随后 SELECT 失败不能
            # 把已成功的写入报成失败（与 session-title / session-pin 同口径）
            saved = saved_value
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

    if as_json:
        from utils.json_safe import sanitize_json

        print(
            json.dumps(
                sanitize_json(
                    {
                        "ok": True,
                        "user_id": user_id,
                        "type": pref_type,
                        "value": saved,
                    }
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if isinstance(saved, list):
        display = (
            "、".join(
                _pref_display_item(item)
                for item in saved
                if not (
                    item is None
                    or (isinstance(item, str) and not item.strip())
                )
            )
            or "—"
        )
    elif isinstance(saved, bool):
        display = "是" if saved else "否"
    elif saved is None or saved == "":
        display = "—"
    else:
        # 顶层对象偏好按 JSON 展示（与 preferences / --json 同口径），
        # str() 会给出 Python repr，复制回 --json-value 解析失败
        display = _pref_display_item(saved)
    print(
        f"已设置偏好 {_single_line_safe(preference_label(pref_type))}："
        f"{_single_line_safe(display)}"
    )
    return 0


def run_preference_delete_standalone(
    user_id: str, pref_type: str, as_json: bool = False
) -> int:
    """删除一条偏好（`python cli.py pref-delete <user_id> <type> [--json]`）。

    Returns:
        0 删除成功；1 参数 / 读写失败（含偏好未设置）
    """

    from utils.result_formatter import preference_label

    def _fail(message: str) -> int:
        if as_json:
            print(
                json.dumps(
                    {"ok": False, "error": message},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            print(_plain_safe(message))
        return 1

    if not _valid_web_id(user_id):
        return _fail("用户 ID 只能包含中文、字母、数字、下划线和短横线")
    if not _valid_pref_type(pref_type) or pref_type.startswith("-"):
        return _fail("偏好类型不能包含控制字符或斜杠（最多 64 字符）")
    # ``preferences`` 是旧版嵌套偏好容器：pref-set 拒绝（写入会被下次
    # 加载展开 / 丢弃），pref-delete 放行——历史脏数据里的该类型行只能
    # 经删除清掉（Web DELETE /api/preferences/{type} 同口径）

    try:
        store = _open_cli_store(user_id)
    except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
        return _fail(f"打开长期记忆失败：{exc}")
    try:
        try:
            try:
                existing = store.get_preference()
            except Exception:  # noqa: BLE001 - 读不到就只删精确键
                existing = None
            removed = store.delete_preference(pref_type)
            # 删除规范键后同时清理首尾空白影子行（best-effort）：否则被删
            # 偏好仍以「 home_location」形态回显并占用类型名额
            if removed and isinstance(existing, dict):
                shadows = shadow_preference_types(existing, pref_type)
                if shadows:
                    delete_many = getattr(store, "delete_preferences", None)
                    try:
                        if callable(delete_many):
                            delete_many(shadows)
                        else:
                            for shadow in shadows:
                                store.delete_preference(shadow)
                    except Exception:  # noqa: BLE001 - 清理失败不阻断删除
                        pass
        except Exception as exc:  # noqa: BLE001 - CLI 场景直接展示原因
            return _fail(f"删除偏好失败：{exc}")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()
    if not removed:
        hint = ""
        if pref_type.strip() and pref_type.strip() != pref_type:
            # 与 Web DELETE 同口径只删精确键；首尾空白类型无法命中规范键，
            # 给出可操作提示而不是笼统「未设置」（pref-set 写入时会 strip）
            hint = "（类型含首尾空白；请去掉首尾空白后重试）"
        return _fail(f"偏好 {pref_type} 未设置或已删除{hint}")
    if as_json:
        print(
            json.dumps(
                {
                    "ok": True,
                    "user_id": user_id,
                    "type": pref_type,
                    "deleted": True,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(f"已删除偏好 {_single_line_safe(preference_label(pref_type))}")
    return 0


def _parse_kb_export_args(args: list[str]) -> tuple[str | None, bool, bool] | None:
    """解析 kb-export 的 [path] [--stdout] [--force]；冲突 / 未知参数返回 None。"""
    target: str | None = None
    force = False
    to_stdout = False
    for item in args:
        lowered = item.lower()
        if lowered == "--force":
            force = True
        elif lowered == "--stdout":
            to_stdout = True
        elif item.startswith("-"):
            return None
        elif not has_visible_content(item):
            # 显式空路径 / 纯空白 / 仅不可见字符（如脚本里 `$OUT` 未设置
            # 或被零宽字符污染）不是「未提供」：静默写默认 exports/ 会让
            # 脚本以为写到了指定目录
            return None
        elif target is None:
            target = item
        else:
            return None
    if to_stdout and target is not None:
        return None
    return target, force, to_stdout


def _parse_session_export_args(
    args: list[str],
) -> tuple[str | None, bool, bool, bool] | None:
    """解析 session-export 的 [path] [--stdout] [--force] [--html]；非法返回 None。"""
    to_stdout = False
    force = False
    html = False
    paths: list[str] = []
    for item in args:
        lowered = item.lower()
        if lowered == "--stdout":
            to_stdout = True
        elif lowered == "--force":
            force = True
        elif lowered == "--html":
            html = True
        elif item.startswith("-"):
            return None
        elif not has_visible_content(item):
            # 显式空路径 / 纯空白 / 仅不可见字符按用法错误拒绝（同 _parse_kb_export_args）
            return None
        else:
            paths.append(item)
    if len(paths) > 1 or (to_stdout and paths):
        return None
    return (paths[0] if paths else None), to_stdout, force, html


def _parse_export_args(
    args: list[str], allow_ics: bool = False
) -> tuple[str | None, bool, bool, bool, str, str, date | None] | None:
    """解析导出命令的 [path] [--stdout] [--force] [--ics] [--query 关键词] [--status S] [--today DATE]。

    ``--ics`` / ``--query`` / ``--status`` / ``--today`` 只在
    ``allow_ics=True``（trips-export）时接受；冲突 / 未知参数 / 非法状态 /
    非法日期返回 None。
    """
    to_stdout = False
    force = False
    ics = False
    query = ""
    status = ""
    today: date | None = None
    paths: list[str] = []
    index = 0
    while index < len(args):
        item = args[index]
        lowered = item.lower()
        if lowered == "--stdout":
            to_stdout = True
        elif lowered == "--force":
            force = True
        elif lowered == "--ics" and allow_ics:
            ics = True
        elif allow_ics and (
            lowered == "--today" or lowered.startswith("--today=")
        ):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            parsed_today = _parse_cli_today(value)
            if parsed_today is None:
                return None
            today = parsed_today
        elif allow_ics and (
            lowered == "--query" or lowered.startswith("--query=")
        ):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            if not value.strip() or value.startswith("-"):
                return None
            query = value.strip()
        elif allow_ics and (
            lowered == "--status" or lowered.startswith("--status=")
        ):
            if "=" in item:
                value = item.split("=", 1)[1]
            else:
                index += 1
                if index >= len(args):
                    return None
                value = args[index]
            if value.strip() not in _TRIP_STATUS_FILTERS:
                return None
            status = value.strip()
        elif item.startswith("-"):
            return None
        elif not has_visible_content(item):
            # 显式空路径 / 纯空白 / 仅不可见字符按用法错误拒绝（同 _parse_kb_export_args）
            return None
        else:
            paths.append(item)
        index += 1
    if len(paths) > 1 or (to_stdout and paths):
        return None
    return (
        paths[0] if paths else None,
        to_stdout,
        force,
        ics,
        query,
        status,
        today,
    )


_COMMANDS_HINT = (
    "可用命令：health / doctor / skills / weather / stats / kb / eval / eval-cases / "
    "eval-agent / "
    "kb-init / "
    "kb-export / "
    "kb-import / kb-list / kb-search / kb-show / kb-add / kb-update / "
    "kb-categories / kb-delete / kb-duplicates / kb-dedupe / "
    "preferences / pref-set / pref-delete / "
    "trips / trip-add / trip-update / trip-delete / trip-calendar / trips-dedupe / sessions / session-archive / session-delete / session-title / session-pin / session-show / session-export / "
    "sessions-export / trips-export / trips-import / user-export / user-import"
)


def _safe_export_user(user_id: str) -> str:
    """导出文件名里的用户 ID（与 user-export 共用 utils.exporter 同一实现）。"""
    from utils.exporter import safe_export_user

    return safe_export_user(user_id)


def _safe_export_component(value: str, fallback: str = "user") -> str:
    """导出文件名里的会话 / 行程 ID（同一清洗 + 短哈希实现）。"""
    from utils.exporter import safe_export_component

    return safe_export_component(value, fallback)


def _claim_export_target(path: Path, force: bool) -> bool:
    """非 ``--force`` 导出的原子占名；已存在返回 False。

    「先 ``exists()`` 检查、再原子替换」在并发下是 TOCTOU：两个实例都
    可能通过检查，后者静默覆盖先写者的完整快照。改与 user-export 同一
    实现（``O_CREAT|O_EXCL`` 占名），已存在就按原有文案拒绝。
    """
    from utils.exporter import claim_export_path

    if force:
        return True
    return claim_export_path(path)


def _remove_export_placeholder(
    path: Path, force: bool, identity: tuple[int, int, int] | None = None
) -> None:
    """写入失败时清掉非 ``--force`` 导出占下的空占位文件。

    否则正式导出名上会留下 0 字节文件，后续导出永远报「文件已存在」，
    并发读取者（备份脚本 / rsync）还可能把它当成有效备份。

    ``identity`` 是占名后立即取到的 ``(st_dev, st_ino, st_size)``：写入
    失败时若名字已被另一进程 ``--force`` 用完整快照替换，不能删别人的文件。
    """
    if force:
        return
    if identity is not None:
        try:
            stat = path.stat()
        except OSError:
            return
        if (stat.st_dev, stat.st_ino, stat.st_size) != identity:
            return
    try:
        path.unlink()
    except OSError:
        pass


def _export_placeholder_identity(path: Path) -> tuple[int, int, int] | None:
    """占名后记录占位文件身份（删除前据此确认仍是本次占下的空文件）。"""
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino, stat.st_size)


def _write_export_target(
    path: Path, force: bool, write: Callable[[Path], object]
) -> int:
    """占名 + 原子写入单个导出文件；任何失败（含 Ctrl-C）都清理本次占位。

    此前清理只写在 ``except (OSError, UnicodeEncodeError)``：大导出时
    Ctrl-C / MemoryError 会把 0 字节占位留在正式导出名上，后续导出永远
    报「文件已存在」。

    Returns:
        0 写入成功；1 目标已存在 / 占名或写入失败（消息已打印）
    """
    # 一次性的导出目标名（带时间戳 / 用户指定路径）不会命中
    # write_text_atomic 的同目标名清理，崩溃残留的完整数据临时文件会
    # 永久滞留；按本模块临时名的完整形状清扫过期孤儿（只删超龄条目）
    cleanup_orphan_temp_files(path.parent)
    cleanup_legacy_export_temp_files(path.parent)
    try:
        if not _claim_export_target(path, force):
            # 硬杀（SIGKILL / 断电 / 关终端）发生在上次占名与原子替换之间
            # 时会留下 0 字节占位：提示与真实备份区分开，否则默认名导出
            # 会一直被「文件已存在」挡住，备份脚本也可能把它当有效备份。
            # 不自动删除：与并发写者的 os.replace 存在竞态
            hint = ""
            try:
                if path.stat().st_size == 0:
                    hint = (
                        "；该文件为 0 字节，可能是上次导出异常中断"
                        "（强杀进程 / 断电）留下的占位文件，"
                        "确认后可删除或使用 --force"
                    )
            except OSError:
                pass
            print(
                f"文件已存在：{_single_line_safe(path)}"
                f"（使用 --force 覆盖或指定其它路径）{hint}"
            )
            return 1
    except (OSError, UnicodeEncodeError) as exc:
        # claim_export_path 占名失败会自清，本次没有占位可删
        print(f"写入失败：{_single_line_safe(exc)}")
        return 1
    identity = None if force else _export_placeholder_identity(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write(path)
    except (OSError, UnicodeEncodeError) as exc:
        _remove_export_placeholder(path, force, identity)
        print(f"写入失败：{_single_line_safe(exc)}")
        return 1
    except BaseException:
        _remove_export_placeholder(path, force, identity)
        raise
    return 0


def _export_fail(message: str, to_stdout: bool) -> int:
    """导出失败输出：``--stdout`` 是数据通道，错误走 stderr，避免污染产物。

    失败文案常回显用户提供的目标路径 / OSError 文本：与其它把不可信
    文本送上终端的路径同口径，先剥终端控制序列。
    """
    message = _plain_safe(message)
    if to_stdout:
        print(message, file=sys.stderr)
    else:
        print(message)
    return 1


def _usage_fail(message: str, args: list[str], code: int = 2) -> None:
    """分派层用法错误：``--stdout`` 是数据通道，用法文案走 stderr。

    导出命令的运行期失败已走 ``_export_fail``，唯独分派层此前无条件
    ``print(usage)``：`session-export … --stdout > out.md` 出错时中文用法
    会被写进重定向产物。用法错误发生时 flag 尚未解析，直接看原始参数。
    """
    if any(item.lower() == "--stdout" for item in args):
        print(message, file=sys.stderr)
    else:
        print(message)
    raise SystemExit(code)


def _print_stdout(text: str, end: str = "\n") -> None:
    """输出导出内容；下游提前关闭（如 `| head`）时静默收尾，不抛 traceback。"""
    try:
        print(text, end=end)
    except OSError as exc:
        # 仅吞掉管道类错误，真实的写失败（磁盘满等）照常抛出
        if not is_pipe_error(exc):
            raise
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull, sys.stdout.fileno())
            finally:
                # dup2 只复制描述符：源 fd 不关闭会逐次泄漏
                os.close(devnull)
        except Exception:
            pass


def _configure_cli_logging() -> None:
    """CLI 进程的根日志：共享模块的 WARNING / ERROR 带时间、级别与来源。

    此前 CLI 从不配置 logging：INFO 诊断全部丢失，WARNING / ERROR 由
    ``logging.lastResort`` 裸写 stderr（无时间、无级别、无 logger 名），
    与 Web 进程的格式不一致，排障时无法定位来源。
    """
    root = logging.getLogger()
    if root.handlers:
        # config 的导入期告警可能早于现有 handler 入队：配置就绪后重放
        flush_early_warnings()
        return

    class _StderrHandler(logging.StreamHandler):
        # 动态解析 sys.stderr：与 lastResort 同口径，避免 handler 持有
        # PipeSafeTextIO 包装前的旧流，也避免 pytest capsys 换流后日志
        # 写到已失效的捕获对象
        @property
        def stream(self):
            return sys.stderr

        @stream.setter
        def stream(self, value):  # noqa: ARG002 - 与 StreamHandler 签名一致
            pass

    handler = _StderrHandler()
    # 与 Web 入口同口径：LOG_FORMAT=json 时根日志（含重放的导入期告警）
    # 也必须是合法 JSON 行，按行采集的管道才能解析
    from utils.access_log import JsonLogFormatter, access_log_format

    json_mode = access_log_format(warn=False) == "json"
    handler.setFormatter(
        JsonLogFormatter()
        if json_mode
        else logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    root.addHandler(handler)
    # 默认 WARNING：不把共享模块的 INFO 灌进 Rich 交互界面
    root.setLevel(logging.WARNING)
    # 重新探测触发「LOG_FORMAT 非法」的一次性告警：此刻 handler 已装好，
    # 告警带时间 / 级别 / 来源（JSON 模式下为合法 JSON 行）
    access_log_format()
    # config 在导入期（handler 安装前）暂存的校验告警在此时重放
    flush_early_warnings()


def main():
    """主函数：一次 Ctrl-C 中断交互外的命令时干净退出（无 traceback）。"""
    try:
        _main_impl()
    except KeyboardInterrupt:
        raise SystemExit(130) from None


def _main_impl():
    """原有入口实现（测试直接调用 main，包装层保证 Ctrl-C 语义一致）。"""
    from utils.skill_paths import cli_command_prefix

    # 一次性命令不读 stdin：跳过编码探测，避免已连接但无数据的管道卡住启动
    configure_stdio(probe_stdin=len(sys.argv) == 1)
    if len(sys.argv) > 1:
        # 一次性命令同样可能被下游（| head）提前关闭：stdout / stderr 全部
        # 走管道安全包装（导出「注意：」等告警也写 stderr），否则解释器
        # 退出 flush 失败会以 120 结束，成功命令在脚本 / CI 中被判为失败
        if not isinstance(sys.stdout, PipeSafeTextIO):
            sys.stdout = PipeSafeTextIO(sys.stdout)
        if not isinstance(sys.stderr, PipeSafeTextIO):
            sys.stderr = PipeSafeTextIO(sys.stderr)
    # 日志初始化放在管道包装之后：一次性命令的告警也经 PipeSafeTextIO
    # 保护（下游 | head 关闭时静默丢弃，不以 120 退出）
    _configure_cli_logging()
    if len(sys.argv) > 1:
        arg = sys.argv[1].strip().lower()
        if arg in {"--version", "-v"}:
            print(f"Aligo 差旅助手 {APP_VERSION}")
            sys.exit(0)
        if arg == "health":
            health_json = _parse_json_flag(
                sys.argv[2:], f"{cli_command_prefix()} health [--json]"
            )
            if health_json is None:
                sys.exit(2)
            sys.exit(run_health_check_standalone(as_json=health_json))
        if arg == "doctor":
            doctor_args = _parse_doctor_args(sys.argv[2:])
            if doctor_args is None:
                _cli_fail(
                    f"用法：{cli_command_prefix()} doctor [--json] [--offline]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            doctor_json, doctor_network = doctor_args
            sys.exit(
                run_doctor_standalone(
                    as_json=doctor_json, include_network=doctor_network
                )
            )
        if arg == "skills":
            skills_json = _parse_json_flag(
                sys.argv[2:], f"{cli_command_prefix()} skills [--json]"
            )
            if skills_json is None:
                sys.exit(2)
            sys.exit(run_skills_standalone(as_json=skills_json))
        if arg == "weather":
            weather_args = sys.argv[2:]
            # 与 _parse_json_flag 同一口径：flag 大小写不敏感，`--` 之后的
            # --json 是位置参数（不能翻转用法错误的输出格式）
            lowered = [item.lower() for item in weather_args]
            weather_json = _args_have_json(weather_args)
            cities = [
                item
                for item, flag in zip(weather_args, lowered)
                if flag != "--json"
            ]
            if (
                len(cities) != 1
                or cities[0].startswith("-")
                or not cities[0].strip()
            ):
                _cli_fail(
                    "用法：python cli.py weather <城市> [--json]",
                    weather_json,
                )
                sys.exit(2)
            sys.exit(run_weather_standalone(cities[0], as_json=weather_json))
        if arg == "kb":
            kb_json = _parse_json_flag(sys.argv[2:], "python cli.py kb [--json]")
            if kb_json is None:
                sys.exit(2)
            sys.exit(run_knowledge_status_standalone(as_json=kb_json))
        if arg == "eval":
            parsed_eval = _parse_eval_args(sys.argv[2:])
            if parsed_eval is None:
                _cli_fail(
                    "用法：python cli.py eval [--json] [--min-hit5 0.8]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            eval_json, eval_min_hit5 = parsed_eval
            sys.exit(
                run_rag_eval_standalone(
                    as_json=eval_json, min_hit5=eval_min_hit5
                )
            )
        if arg == "eval-cases":
            parsed_cases = _parse_eval_cases_args(sys.argv[2:])
            if parsed_cases is None:
                _cli_fail(
                    "用法：python cli.py eval-cases "
                    "[--count 500] [--seed 7] [--out PATH] [--force] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            (
                cases_count,
                cases_seed,
                cases_out,
                cases_json,
                cases_force,
            ) = parsed_cases
            sys.exit(
                run_eval_cases_standalone(
                    count=cases_count,
                    seed=cases_seed,
                    out_path=cases_out,
                    as_json=cases_json,
                    force=cases_force,
                )
            )
        if arg == "eval-agent":
            parsed_agent = _parse_eval_agent_args(sys.argv[2:])
            if parsed_agent is None:
                _cli_fail(
                    "用法：python cli.py eval-agent "
                    "[--count 20] [--seed 7] [--min-pass 0.0] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            agent_count, agent_seed, agent_min_pass, agent_json = parsed_agent
            sys.exit(
                run_agent_eval_standalone(
                    count=agent_count,
                    seed=agent_seed,
                    min_pass=agent_min_pass,
                    as_json=agent_json,
                )
            )
        if arg == "kb-init":
            documents = None
            valid = True
            items = sys.argv[2:]
            index = 0
            while index < len(items):
                item = items[index]
                lowered = item.lower()
                if lowered == "--documents":
                    # 目录值不能以 - 开头（避免吞掉下一个选项），也不能是
                    # 空串（与 --documents= 空值同口径；否则空串会被当成
                    # 未提供、静默改用内置文档目录初始化）
                    if (
                        index + 1 >= len(items)
                        or items[index + 1].startswith("-")
                        or not items[index + 1]
                    ):
                        valid = False
                        break
                    documents = items[index + 1]
                    index += 2
                    continue
                if lowered.startswith("--documents="):
                    documents = item.split("=", 1)[1]
                    # 与空格形式同口径：目录值不能以 - 开头（下游 argparse
                    # 会把独立 token 当选项）也不能是空串
                    if not documents or documents.startswith("-"):
                        valid = False
                        break
                else:
                    valid = False
                    break
                index += 1
            if not valid:
                _cli_fail("用法：python cli.py kb-init [--documents DIR]", False)
                sys.exit(2)
            sys.exit(run_knowledge_init_standalone(documents=documents))
        if arg == "kb-export":
            parsed_kb_export = _parse_kb_export_args(sys.argv[2:])
            if parsed_kb_export is None:
                _usage_fail(
                    "用法：python cli.py kb-export [path] [--stdout] [--force]",
                    sys.argv[2:],
                )
            kb_target, kb_force, kb_stdout = parsed_kb_export
            sys.exit(
                run_knowledge_export_standalone(
                    kb_target, force=kb_force, to_stdout=kb_stdout
                )
            )
        if arg == "kb-import":
            target = None
            dry_run = False
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                lowered = item.lower()
                if lowered == "--dry-run":
                    dry_run = True
                elif lowered == "--json":
                    as_json = True
                elif item.startswith("-") or target is not None:
                    valid = False
                    break
                else:
                    target = item
            if not valid or target is None or not target.strip():
                _cli_fail(
                    "用法：python cli.py kb-import <file.json> [--dry-run] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_knowledge_import_standalone(
                    target, dry_run=dry_run, as_json=as_json
                )
            )
        if arg == "kb-list":
            positional: list[str] = []
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                if item.lower() == "--json":
                    as_json = True
                elif item.startswith("-") or len(positional) >= 1:
                    valid = False
                    break
                else:
                    positional.append(item)
            if not valid:
                _cli_fail(
                    "用法：python cli.py kb-list [关键词] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_knowledge_list_standalone(
                    positional[0] if positional else "", as_json=as_json
                )
            )
        if arg == "kb-search":
            parsed_search = _parse_kb_search_args(sys.argv[2:])
            if parsed_search is None:
                _cli_fail(
                    "用法：python cli.py kb-search <关键词> [--top-k N] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            search_query, search_top_k, search_json = parsed_search
            sys.exit(
                run_knowledge_search_standalone(
                    search_query, top_k=search_top_k, as_json=search_json
                )
            )
        if arg == "kb-show":
            show_args = sys.argv[2:]
            show_json = "--json" in [item.lower() for item in show_args]
            ids = [
                item
                for item in show_args
                if item.lower() != "--json"
            ]
            doc_id = _parse_cli_int(ids[0]) if len(ids) == 1 else None
            if doc_id is None or any(item.startswith("-") for item in ids):
                _cli_fail(
                    "用法：python cli.py kb-show <id> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(run_knowledge_show_standalone(doc_id, as_json=show_json))
        if arg in ("kb-add", "kb-update"):
            usage = (
                "用法：python cli.py kb-add <file> [--category X] [--title Y]"
                "；kb-update <id> <file> [--category X] [--title Y]"
            )
            parsed_write = _parse_kb_write_args(sys.argv[2:])
            if parsed_write is None:
                print(usage)
                sys.exit(2)
            write_pos, write_meta = parsed_write
            if arg == "kb-add" and len(write_pos) == 1:
                sys.exit(
                    run_knowledge_add_standalone(write_pos[0], write_meta or None)
                )
            if arg == "kb-update" and len(write_pos) == 2:
                write_id = _parse_cli_int(write_pos[0])
                if write_id is not None:
                    sys.exit(
                        run_knowledge_update_standalone(
                            write_id, write_pos[1], write_meta or None
                        )
                    )
            print(usage)
            sys.exit(2)
        if arg == "kb-categories":
            kb_categories_json = _parse_json_flag(
                sys.argv[2:], "python cli.py kb-categories [--json]"
            )
            if kb_categories_json is None:
                sys.exit(2)
            sys.exit(run_knowledge_categories_standalone(as_json=kb_categories_json))
        if arg == "kb-delete":
            args = sys.argv[2:]
            doc_id = _parse_cli_int(args[0]) if args else None
            if (
                doc_id is None
                or len(args) > 2
                or any(extra.lower() != "--group" for extra in args[1:])
            ):
                print("用法：python cli.py kb-delete <id> [--group]")
                sys.exit(2)
            sys.exit(
                run_knowledge_delete_standalone(
                    doc_id,
                    whole_group="--group" in [extra.lower() for extra in args[1:]],
                )
            )
        if arg == "kb-duplicates":
            limit = 20
            as_json = False
            seen_limit = False
            valid = True
            for item in sys.argv[2:]:
                if item.lower() == "--json":
                    as_json = True
                    continue
                parsed = _parse_cli_int(item) if not seen_limit else None
                if parsed is None:
                    valid = False
                    break
                seen_limit = True
                limit = parsed
            if not valid:
                _cli_fail(
                    "用法：python cli.py kb-duplicates [limit] [--json]（0 显示全部，默认 20）",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_knowledge_duplicates_standalone(limit, as_json=as_json)
            )
        if arg == "kb-dedupe":
            dry_run = False
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                lowered = item.lower()
                if lowered == "--dry-run":
                    dry_run = True
                elif lowered == "--json":
                    as_json = True
                else:
                    valid = False
                    break
            if not valid:
                _cli_fail(
                    "用法：python cli.py kb-dedupe [--dry-run] [--json]（每组保留最小 id）",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_knowledge_dedupe_standalone(
                    dry_run=dry_run, as_json=as_json
                )
            )
        if arg == "stats":
            parsed_stats = _parse_stats_args(sys.argv[2:])
            if parsed_stats is None:
                # 参数错误也遵守 --json 契约：stdout 只输出合法 JSON，
                # 否则 `... | jq .error` 在真实进程入口直接解析失败
                _cli_fail(
                    "用法：python cli.py stats <user_id> [--json] "
                    "[--today YYYY-MM-DD]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            stats_user, stats_json, stats_today = parsed_stats
            sys.exit(
                run_stats_standalone(
                    stats_user, as_json=stats_json, today=stats_today
                )
            )
        if arg == "preferences":
            parsed_pref = _parse_user_and_json_args(sys.argv[2:])
            if parsed_pref is None:
                _cli_fail(
                    "用法：python cli.py preferences <user_id> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            pref_user, pref_json = parsed_pref
            sys.exit(
                run_preferences_list_standalone(pref_user, as_json=pref_json)
            )
        if arg == "pref-set":
            as_json = False
            json_value = False
            valid = True
            positional: list[str] = []
            rest_positional = False
            for item in sys.argv[2:]:
                if rest_positional:
                    positional.append(item)
                    continue
                if item == "--":
                    # 与 argparse 同语义：-- 之后全部按位置参数处理，
                    # 负数偏好 / 以 '-' 开头的 JSON 字符串不再被当成选项
                    rest_positional = True
                    continue
                lowered = item.lower()
                if lowered == "--json":
                    as_json = True
                elif lowered == "--json-value":
                    json_value = True
                elif item.startswith("--"):
                    # 未知长选项仍按用法错误拒绝（单个 '-' 开头的值合法，
                    # 如 -5；含 '--' 前缀的值请用 -- 分隔）
                    valid = False
                    break
                else:
                    positional.append(item)
            target = other = value = None
            if len(positional) == 3:
                target, other, value = positional
            else:
                valid = False
            if (
                not valid
                or value is None
                # README 口径：非法用户 / 偏好 ID 是用法错误（退出码 2），
                # 不能落到 run_* 被当成执行失败（退出码 1）
                or not _valid_user_id(target)
                or not _valid_pref_type(other.strip())
            ):
                _cli_fail(
                    "用法：python cli.py pref-set <user_id> <偏好类型> <值> [--json-value] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_preference_set_standalone(
                    target,
                    other,
                    value,
                    as_json=as_json,
                    json_value=json_value,
                )
            )
        if arg == "pref-delete":
            target = other = None
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                if item.lower() == "--json":
                    as_json = True
                elif item.startswith("-") or other is not None:
                    valid = False
                    break
                elif target is None:
                    target = item
                else:
                    other = item
            if (
                not valid
                or other is None
                or not _valid_user_id(target)
                or not _valid_pref_type(other)
            ):
                _cli_fail(
                    "用法：python cli.py pref-delete <user_id> <偏好类型> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_preference_delete_standalone(
                    target, other, as_json=as_json
                )
            )
        if arg == "trip-add":
            parsed_trip_add = _parse_trip_add_args(sys.argv[2:])
            if parsed_trip_add is None or not _valid_user_id(
                parsed_trip_add["user_id"]
            ):
                _cli_fail(
                    "用法：python cli.py trip-add <user_id> --destination X "
                    "--start YYYY-MM-DD [--origin X] [--end YYYY-MM-DD] "
                    "[--purpose X] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            trip_values = parsed_trip_add["values"]
            sys.exit(
                run_trip_add_standalone(
                    parsed_trip_add["user_id"],
                    trip_values.get("origin", ""),
                    trip_values["destination"],
                    trip_values["start"],
                    trip_values.get("end"),
                    trip_values.get("purpose"),
                    as_json=parsed_trip_add["as_json"],
                )
            )
        if arg == "trip-update":
            parsed_trip_update = _parse_trip_update_args(sys.argv[2:])
            if (
                parsed_trip_update is None
                or not _valid_user_id(parsed_trip_update["user_id"])
                or not _valid_web_id(parsed_trip_update["trip_id"])
            ):
                _cli_fail(
                    "用法：python cli.py trip-update <user_id> <trip_id> "
                    "[--origin X] [--destination X] [--start YYYY-MM-DD] "
                    "[--end YYYY-MM-DD] [--purpose X] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_trip_update_standalone(
                    parsed_trip_update["user_id"],
                    parsed_trip_update["trip_id"],
                    parsed_trip_update["values"],
                    as_json=parsed_trip_update["as_json"],
                )
            )
        if arg == "trip-delete":
            target = None
            other = None
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                if item.lower() == "--json":
                    as_json = True
                elif item.startswith("-") or other is not None:
                    valid = False
                    break
                elif target is None:
                    target = item
                else:
                    other = item
            if (
                not valid
                or target is None
                or other is None
                or not _valid_user_id(target)
                or not _valid_web_id(other)
            ):
                _cli_fail(
                    "用法：python cli.py trip-delete <user_id> <trip_id> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_trip_delete_standalone(target, other, as_json=as_json)
            )
        if arg == "trips":
            parsed_trips_list = _parse_trips_list_args(sys.argv[2:])
            if parsed_trips_list is None:
                _cli_fail(
                    "用法：python cli.py trips <user_id> [--query 关键词] "
                    "[--status active|upcoming|past] [--json] "
                    "[--today YYYY-MM-DD]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            (
                trips_user,
                trips_query,
                trips_list_json,
                trips_status,
                trips_today,
            ) = parsed_trips_list
            sys.exit(
                run_trips_list_standalone(
                    trips_user,
                    as_json=trips_list_json,
                    query=trips_query,
                    status_filter=trips_status,
                    today=trips_today,
                )
            )
        if arg == "trips-dedupe":
            usage = "用法：python cli.py trips-dedupe <user_id> [--dry-run] [--json]"
            dedupe_positional, dedupe_flags = _split_positionals(sys.argv[2:])
            if len(dedupe_positional) != 1 or not _valid_user_id(
                dedupe_positional[0]
            ):
                _cli_fail(usage, _args_have_json(sys.argv[2:]))
                sys.exit(2)
            dry_run = False
            as_json = False
            valid = True
            for item in dedupe_flags:
                lowered = item.lower()
                if lowered == "--dry-run":
                    dry_run = True
                elif lowered == "--json":
                    as_json = True
                else:
                    valid = False
                    break
            if not valid:
                _cli_fail(usage, _args_have_json(sys.argv[2:]))
                sys.exit(2)
            sys.exit(
                run_trips_dedupe_standalone(
                    dedupe_positional[0], dry_run=dry_run, as_json=as_json
                )
            )
        if arg == "sessions":
            usage = (
                "用法：python cli.py sessions <user_id> "
                "[--archived|--all] [--query 关键词] [--json]"
            )
            sessions_positional, sessions_flags = _split_positionals(
                sys.argv[2:], frozenset({"--query"})
            )
            if len(sessions_positional) != 1 or not _valid_user_id(
                sessions_positional[0]
            ):
                _cli_fail(
                    usage,
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            parsed = _parse_sessions_flags(sessions_flags)
            if parsed is None:
                _cli_fail(
                    usage,
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            archived_only, include_all, query, sessions_json = parsed
            sys.exit(
                run_sessions_list_standalone(
                    sessions_positional[0],
                    archived_only=archived_only,
                    include_all=include_all,
                    query=query,
                    as_json=sessions_json,
                )
            )
        if arg == "session-archive":
            usage = (
                "用法：python cli.py session-archive <user_id> <session_id> "
                "[--restore] [--json]"
            )
            archive_positional, archive_flags = _split_positionals(sys.argv[2:])
            if (
                len(archive_positional) != 2
                or not _valid_user_id(archive_positional[0])
                or not _valid_session_id(archive_positional[1])
            ):
                _cli_fail(usage, _args_have_json(sys.argv[2:]))
                sys.exit(2)
            parsed_archive = _parse_archive_flags(archive_flags)
            if parsed_archive is None:
                _cli_fail(usage, _args_have_json(sys.argv[2:]))
                sys.exit(2)
            restore, as_json = parsed_archive
            sys.exit(
                run_session_archive_standalone(
                    archive_positional[0],
                    archive_positional[1],
                    archived=not restore,
                    as_json=as_json,
                )
            )
        if arg == "session-delete":
            positional = []
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                lowered = item.lower()
                if lowered == "--json":
                    as_json = True
                elif item.startswith("-") or len(positional) >= 2:
                    valid = False
                    break
                else:
                    positional.append(item)
            if (
                not valid
                or len(positional) != 2
                or not _valid_user_id(positional[0])
                or not _deletable_session_id(positional[1])
            ):
                _cli_fail(
                    "用法：python cli.py session-delete <user_id> <session_id> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_session_delete_standalone(
                    positional[0], positional[1], as_json=as_json
                )
            )
        if arg == "session-title":
            positional: list[str] = []
            as_json = False
            reset = False
            valid = True
            rest_positional = False
            for item in sys.argv[2:]:
                if rest_positional:
                    positional.append(item)
                    continue
                if item == "--":
                    rest_positional = True
                    continue
                lowered = item.lower()
                if lowered == "--json":
                    as_json = True
                elif lowered == "--reset":
                    reset = True
                elif item.startswith("--") or len(positional) >= 3:
                    # 单个 '-' 开头的标题合法（如 "- 北京"）；以 '--' 开头的
                    # 标题用 -- 分隔（与 argparse 同语义），未知长选项仍拒绝
                    valid = False
                    break
                else:
                    positional.append(item)
            if (
                not valid
                or len(positional) < 2
                or (reset and len(positional) != 2)
                or (not reset and len(positional) != 3)
                or not _valid_user_id(positional[0])
                or not _valid_session_id(positional[1])
            ):
                _cli_fail(
                    "用法：python cli.py session-title <user_id> <session_id> <标题|--reset> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            title = "" if reset else positional[2]
            sys.exit(
                run_session_title_standalone(
                    positional[0], positional[1], title, as_json=as_json
                )
            )
        if arg == "session-pin":
            positional = []
            as_json = False
            unpin = False
            valid = True
            for item in sys.argv[2:]:
                lowered = item.lower()
                if lowered == "--json":
                    as_json = True
                elif lowered == "--off":
                    unpin = True
                elif item.startswith("-") or len(positional) >= 2:
                    valid = False
                    break
                else:
                    positional.append(item)
            if (
                not valid
                or len(positional) != 2
                or not _valid_user_id(positional[0])
                or not _valid_session_id(positional[1])
            ):
                _cli_fail(
                    "用法：python cli.py session-pin <user_id> <session_id> [--off] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_session_pin_standalone(
                    positional[0],
                    positional[1],
                    pinned=not unpin,
                    as_json=as_json,
                )
            )
        if arg == "session-show":
            positional = []
            as_json = False
            valid = True
            for item in sys.argv[2:]:
                if item.lower() == "--json":
                    as_json = True
                elif item.startswith("-") or len(positional) >= 2:
                    valid = False
                    break
                else:
                    positional.append(item)
            if (
                not valid
                or len(positional) != 2
                or not _valid_user_id(positional[0])
                or not _deletable_session_id(positional[1])
            ):
                _cli_fail(
                    "用法：python cli.py session-show <user_id> <session_id> [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_session_show_standalone(
                    positional[0], positional[1], as_json=as_json
                )
            )
        if arg == "trip-calendar":
            usage = (
                "用法：python cli.py trip-calendar <user_id> <trip_id> "
                "[path] [--stdout] [--force]"
            )
            calendar_positional, calendar_flags = _split_positionals(
                sys.argv[2:]
            )
            if not 2 <= len(calendar_positional) <= 3 or not _valid_user_id(
                calendar_positional[0]
            ) or not _valid_web_id(calendar_positional[1]):
                _usage_fail(usage, sys.argv[2:])
            parsed_calendar = _parse_session_export_args(
                calendar_positional[2:] + calendar_flags
            )
            if parsed_calendar is None or parsed_calendar[3]:
                _usage_fail(usage, sys.argv[2:])
            target, to_stdout, force, _html = parsed_calendar
            sys.exit(
                run_trip_calendar_standalone(
                    calendar_positional[0],
                    calendar_positional[1],
                    target=target,
                    to_stdout=to_stdout,
                    force=force,
                )
            )
        if arg == "session-export":
            usage = (
                "用法：python cli.py session-export <user_id> <session_id> "
                "[path] [--stdout] [--force] [--html]"
            )
            export_positional, export_flags = _split_positionals(sys.argv[2:])
            if not 2 <= len(export_positional) <= 3 or not _valid_user_id(
                export_positional[0]
            ) or not _valid_session_id(export_positional[1]):
                _usage_fail(usage, sys.argv[2:])
            parsed_export = _parse_session_export_args(
                export_positional[2:] + export_flags
            )
            if parsed_export is None:
                _usage_fail(usage, sys.argv[2:])
            target, to_stdout, force, html = parsed_export
            sys.exit(
                run_session_export_standalone(
                    export_positional[0],
                    export_positional[1],
                    target=target,
                    to_stdout=to_stdout,
                    force=force,
                    html=html,
                )
            )
        if arg == "sessions-export":
            usage = (
                "用法：python cli.py sessions-export <user_id> [path] "
                "[--stdout] [--force] [--html]"
            )
            batch_positional, batch_flags = _split_positionals(sys.argv[2:])
            if not 1 <= len(batch_positional) <= 2 or not _valid_user_id(
                batch_positional[0]
            ):
                _usage_fail(usage, sys.argv[2:])
            raw_export_args = batch_positional[1:] + batch_flags
            export_args = [
                item for item in raw_export_args if item.lower() != "--html"
            ]
            parsed_export = _parse_export_args(export_args)
            if parsed_export is None:
                _usage_fail(usage, sys.argv[2:])
            target, to_stdout, force, _, _, _, _ = parsed_export
            sys.exit(
                run_sessions_export_standalone(
                    batch_positional[0],
                    target=target,
                    to_stdout=to_stdout,
                    force=force,
                    html=len(export_args) != len(raw_export_args),
                )
            )
        if arg == "user-export":
            # 与其它选项同一口径（_parse_json_flag 等均大小写不敏感）
            with_knowledge = any(
                item.lower() == "--with-knowledge" for item in sys.argv[2:]
            )
            export_args = [
                item
                for item in sys.argv[2:]
                if item.lower() != "--with-knowledge"
            ]
            if (
                not 1 <= len(export_args) <= 2
                or not _valid_user_id(export_args[0])
                or (len(export_args) == 2 and export_args[1].startswith("-"))
                or (len(export_args) == 2 and not has_visible_content(export_args[1]))
                or any(item.startswith("-") for item in export_args)
            ):
                print(
                    "用法：python cli.py user-export <user_id> [dir] "
                    "[--with-knowledge]"
                )
                sys.exit(2)
            sys.exit(
                run_user_export_standalone(
                    export_args[0],
                    export_args[1] if len(export_args) == 2 else None,
                    with_knowledge=with_knowledge,
                )
            )
        if arg == "user-import":
            positional = []
            as_json = False
            dry_run = False
            skip_knowledge = False
            valid = True
            for item in sys.argv[2:]:
                lowered = item.lower()
                if lowered == "--json":
                    as_json = True
                elif lowered == "--dry-run":
                    dry_run = True
                elif lowered == "--skip-knowledge":
                    skip_knowledge = True
                elif item.startswith("-") or len(positional) >= 2:
                    valid = False
                    break
                else:
                    positional.append(item)
            if (
                not valid
                or len(positional) != 2
                or not _valid_user_id(positional[0])
                or not positional[1].strip()
            ):
                _cli_fail(
                    "用法：python cli.py user-import <user_id> <json_path> "
                    "[--dry-run] [--skip-knowledge] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_user_import_standalone(
                    positional[0],
                    positional[1],
                    as_json=as_json,
                    dry_run=dry_run,
                    skip_knowledge=skip_knowledge,
                )
            )
        if arg == "trips-export":
            trips_usage = (
                "用法：python cli.py trips-export <user_id> [path] "
                "[--stdout] [--force] [--ics|--html] [--query 关键词] "
                "[--status active|upcoming|past] [--today YYYY-MM-DD]"
            )
            trips_positional, trips_flags = _split_positionals(
                sys.argv[2:], frozenset({"--query", "--status", "--today"})
            )
            if not 1 <= len(trips_positional) <= 2 or not _valid_user_id(
                trips_positional[0]
            ):
                _usage_fail(trips_usage, sys.argv[2:])
            raw_export_args = trips_positional[1:] + trips_flags
            export_args = [
                item for item in raw_export_args if item.lower() != "--html"
            ]
            html_flag = len(export_args) != len(raw_export_args)
            parsed_export = _parse_export_args(export_args, allow_ics=True)
            if parsed_export is None:
                _usage_fail(trips_usage, sys.argv[2:])
            (
                target,
                to_stdout,
                force,
                ics,
                export_query,
                export_status,
                export_today,
            ) = parsed_export
            if html_flag and ics:
                # 两种格式互斥：同时指定时不能静默只导一种
                _usage_fail(trips_usage, sys.argv[2:])
            sys.exit(
                run_trips_export_standalone(
                    trips_positional[0],
                    target=target,
                    to_stdout=to_stdout,
                    force=force,
                    ics=ics,
                    query=export_query,
                    html=html_flag,
                    status=export_status,
                    today=export_today,
                )
            )
        if arg == "trips-import":
            lowered_args = [item.lower() for item in sys.argv[2:]]
            import_args = [
                a
                for a, lowered in zip(sys.argv[2:], lowered_args)
                if lowered not in {"--json", "--ics", "--dry-run"}
            ]
            want_json = "--json" in lowered_args
            want_ics = "--ics" in lowered_args
            want_dry_run = "--dry-run" in lowered_args
            if (
                len(import_args) != 2
                or not _valid_user_id(import_args[0])
                or import_args[1].startswith("-")
                or not import_args[1].strip()
            ):
                _cli_fail(
                    "用法：python cli.py trips-import <user_id> <csv_path> "
                    "[--ics] [--dry-run] [--json]",
                    _args_have_json(sys.argv[2:]),
                )
                sys.exit(2)
            sys.exit(
                run_trips_import_standalone(
                    import_args[0],
                    import_args[1],
                    as_json=want_json,
                    as_ics=want_ics,
                    dry_run=want_dry_run,
                )
            )
        if arg in {"help", "--help", "-h"}:
            print(_COMMANDS_HINT)
            print("不带参数进入交互模式；--version 查看版本")
            sys.exit(0)
        unknown_message = f"未知命令：{_single_line_safe(sys.argv[1])}"
        if _args_have_json(sys.argv[1:]):
            # 已知子命令的用法错误在 --json 下都输出 {ok:false}：探测 /
            # 包装脚本对未知子命令也应按同一契约解析
            _cli_fail(f"{unknown_message}（可用命令见 help）", True)
        else:
            print(unknown_message)
            print(_COMMANDS_HINT)
            print("不带参数进入交互模式；--version 查看版本")
        sys.exit(2)
    # 交互模式需要完整运行时依赖（agentscope / rich / 模型配置）
    if _RUNTIME_IMPORT_ERROR is not None:
        from utils.skill_paths import dependency_install_command

        print(f"缺少运行时依赖：{_RUNTIME_IMPORT_ERROR}")
        print(
            f"请先安装依赖（{dependency_install_command()}）后重试"
        )
        sys.exit(1)

    cli = AligoCLI()
    try:
        asyncio.run(cli.run())
    except KeyboardInterrupt:
        # 查询进行中按 Ctrl-C：asyncio.run 会取消任务后抛到这里
        print()
        print("已退出")
        raise SystemExit(130) from None


if __name__ == "__main__":
    main()
