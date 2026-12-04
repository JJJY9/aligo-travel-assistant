"""
交互式 CLI 健壮性测试（无需 API Key、不访问网络）

覆盖：stdin EOF 正常退出、UTF-8 管道输入、富文本转义（方括号 / 关闭标签）、
非标准行程结构渲染、读命令刷新长期记忆快照。

运行：python tests/test_cli_interactive.py
"""
import asyncio
import io
import json
import os
import subprocess
import sys

import pytest
from rich.console import Console

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli


def _run_cli(stdin_bytes: bytes) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "cli.py"],
        input=stdin_bytes,
        cwd=project_root,
        capture_output=True,
        timeout=60,
    )


def test_eof_at_user_prompt_exits_cleanly():
    """空 stdin（管道 / IDE）应正常退出，而不是 traceback 后死循环。"""
    result = _run_cli(b"")
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode == 0, output
    assert "未检测到输入" in output
    assert "Traceback" not in output
    print("✓ stdin EOF 正常退出")


def test_console_falls_back_on_invalid_columns(monkeypatch):
    """COLUMNS=0 / 1（部分终端包装器导出）不能让 Rich 静默丢弃全部输出。"""
    for value in ("0", "1", "abc"):
        monkeypatch.setenv("COLUMNS", value)
        agent = cli.AligoCLI()
        assert agent.console.width == 80, (value, agent.console.width)
    print("✓ 无效 COLUMNS 回退 80 宽")


def test_nontty_single_line_query_is_not_swallowed():
    """非 TTY 首行被当作用户 ID、没有后续命令时以非零码退出。"""
    result = _run_cli("我要去北京\n".encode("utf-8"))
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    assert result.returncode == 2, output
    assert "Traceback" not in output, output
    # 提示必须给真实存在的入口：此前引导用户运行不存在的 `python cli.py ask`
    assert "交互模式" in output, output
    assert "cli.py ask" not in output, output
    print("✓ 非 TTY 单行查询不再被静默吞掉（退出码 2，提示有效入口）")


def test_startup_memory_error_exits_without_traceback(monkeypatch):
    """存储初始化失败（瞬时占用 / 大小写冲突）：给可读提示并以 1 退出，
    不能把 MemoryPersistenceError 的原始 traceback 甩给用户。"""
    from utils.errors import MemoryPersistenceError

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=120)

    async def broken_init():
        raise MemoryPersistenceError(
            "长期记忆暂时不可读（文件可能被占用）（data/memory/u1.json）"
        )

    monkeypatch.setattr(agent, "initialize_system", broken_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    with pytest.raises(SystemExit) as info:
        asyncio.run(agent.run())
    assert info.value.code == 1
    text = buffer.getvalue()
    assert "启动失败" in text and "暂时不可读" in text, text
    print("✓ 启动期存储失败给可读提示（退出码 1）")


def test_eof_at_main_prompt_breaks_loop(monkeypatch):
    """主循环 stdin 结束时应退出，而不是每轮打印错误刷屏。"""
    import asyncio
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(
            end_session=lambda: None
        )

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    asyncio.run(agent.run())
    assert "未检测到输入" in buffer.getvalue()
    print("✓ 主循环 EOF 正常退出（不再刷屏）")


def test_repl_error_markup_is_escaped(monkeypatch):
    """命令异常文本含 [/red] / link 标记时按原文显示，不能二次抛错终止 REPL。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=200)

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    async def boom(text):
        raise RuntimeError(
            "[/red] boom [link=https://evil.example]点我[/link] "
            "sk-LEAKCANARY0123456789 C:\\Users\\secret-user\\private\\key.txt"
        )

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "process_query", boom)
    monkeypatch.setattr(sys, "stdin", io.StringIO("触发错误\nexit\n"))
    asyncio.run(agent.run())
    text = buffer.getvalue()
    assert "[/red] boom" in text, "关闭标签必须按原文显示"
    assert "[link=" in text
    assert "\x1b]8;" not in text, "不能把异常文本渲染成终端超链接"
    assert "sk-LEAKCANARY" not in text, "上游回显的 API Key 必须脱敏"
    assert "secret-user" not in text, "本机路径必须脱敏"
    assert agent._command_failed is True
    print("✓ 主循环兜底错误按原文显示并脱敏（不再二次 MarkupError）")


def test_repl_invisible_only_lines_are_skipped(monkeypatch):
    """仅零宽 / 控制字符的行与空白行同口径跳过，不触发 LLM 回合。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    calls = []

    async def record(text):
        calls.append(text)

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "process_query", record)
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO("​\n　\n﻿\n‎\n\x01\n\x1b\n⁠\n‍\nexit\n"),
    )
    asyncio.run(agent.run())
    assert calls == [], calls
    print("✓ REPL 仅不可见 / 控制字符的行按空行跳过")


def test_repl_command_with_invisible_suffix_still_matches(monkeypatch):
    """从网页粘贴带入的零宽后缀不能让 help / status 变成一次 LLM 回合。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    calls = []
    helped = []

    async def record(text):
        calls.append(text)

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "process_query", record)
    monkeypatch.setattr(agent, "print_help", lambda: helped.append(True))
    monkeypatch.setattr(sys, "stdin", io.StringIO("help﻿\nexit\n"))
    asyncio.run(agent.run())
    assert helped == [True], "带不可见后缀的 help 应正常执行命令"
    assert calls == [], calls
    print("✓ 带不可见后缀的 REPL 命令仍正常命中")


def test_history_table_strips_terminal_controls():
    """存储的行程字段含 OSC 序列时不能原样送达终端（剪贴板/伪链接注入）。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=200)
    poisoned = "上海\x1b]52;c;ZWNobyBwd25lZA==\x1b\\"
    trip = {
        "trip_id": "t1",
        "origin": "北京",
        "destination": poisoned,
        "start_date": "2026-11-11",
        "purpose": "出差",
    }
    agent.memory_manager = types.SimpleNamespace(
        reload_long_term=lambda: None,
        long_term=types.SimpleNamespace(
            get_trip_history=lambda n: [trip],
        ),
    )
    asyncio.run(agent.show_history())
    text = buffer.getvalue()
    assert "上海" in text
    assert "\x1b]" not in text, "OSC 序列必须被剥离"
    print("✓ 历史行程表格剥离终端控制序列")


def test_sanitized_console_strips_controls_from_print():
    """所有经 Console.print 的 str 都剥离终端控制序列（模型输出 / 上游错误）。"""
    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = cli._SanitizedConsole(file=buffer, force_terminal=False)
    agent.console.print("前缀\x1b]8;;https://evil.example\x1b\\点我\x1b]8;;\x1b\\后缀")
    text = buffer.getvalue()
    assert "前缀" in text and "后缀" in text
    assert "\x1b]" not in text
    print("✓ Console 输出统一剥离终端控制序列")


def test_pending_cancel_cleared_when_loop_ends_by_eof(monkeypatch):
    """同步命令期间按 Ctrl-C 后 stdin EOF：主任务不能带着挂起取消收尾。"""
    import signal as signal_module
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    async def fake_history():
        # 命令体不含 await（不让出事件循环）：取消只挂在主任务上，随后
        # stdin 直接 EOF
        signal_module.raise_signal(signal_module.SIGINT)

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "show_history", fake_history)
    monkeypatch.setattr(sys, "stdin", io.StringIO("history\n"))
    asyncio.run(agent.run())  # 不得抛 CancelledError / traceback
    assert "未检测到输入" in buffer.getvalue()
    print("✓ 循环结束时挂起的用户取消被消化")


@pytest.mark.skipif(
    sys.platform != "win32", reason="GBK 管道只在 Windows 中文 locale 下有区分度"
)
def test_gbk_piped_input_keeps_locale_decoding():
    """原生 cmd 的 GBK 管道输入不能被强行按 UTF-8 解码成乱码。"""
    script = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from utils.console import configure_stdio; configure_stdio(); "
        "print(input())" % project_root
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script],
        input="我要去北京".encode("gbk"),
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout.decode("utf-8").strip() == "我要去北京"
    print("✓ GBK 管道输入保持 locale 解码")


def test_utf8_piped_input_not_mojibake():
    """Windows GBK locale 下，UTF-8 管道输入应被正确解码。"""
    script = (
        "import sys; sys.path.insert(0, r'%s'); "
        "from utils.console import configure_stdio; configure_stdio(); "
        "print(input())" % project_root
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script],
        input="我要去北京".encode("utf-8"),
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", errors="replace")
    assert result.stdout.decode("utf-8").strip() == "我要去北京"
    print("✓ UTF-8 管道输入正确解码")


def _capture_console() -> tuple[cli.AligoCLI, io.StringIO]:
    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    return agent, buffer


def test_markup_safe_strips_controls_before_escaping():
    """控制字符插在 [ 与 tag 之间时不能被剥成有效 markup（样式注入 / MarkupError）。"""
    from rich.console import Console

    from cli import _field_safe, _markup_safe, _terminal_safe

    buffer = io.StringIO()
    console = Console(file=buffer, force_terminal=False, width=200)
    attack = "X[" + chr(27) + "red]注入" + "[/red]"
    console.print(_terminal_safe(attack))
    output = buffer.getvalue()
    assert "注入" in output and "[red]" in output, output
    assert chr(27) not in output

    # 未配对关闭标签不能让 print 抛 MarkupError
    console.print(f"[cyan]{_markup_safe('[/blue]')}[/cyan]")

    field = _field_safe("上海\n  • 目的地: 杭州")
    assert "\n" not in field and "目的地" in field, field

    # 双向覆盖 / 零宽 / BOM 等不可见格式符不能进入终端（可伪造显示顺序）
    from cli import _plain_safe, _single_line_safe

    spoof = "\u202eBAN\u200b\u200f\ufeff\u00ad"
    bads = (
        "\u202e",
        "\u200b",
        "\u200f",
        "\ufeff",
        "\u00ad",
    )
    for helper in (_markup_safe, _plain_safe, _single_line_safe, _field_safe):
        cleaned = helper(spoof)
        for bad in bads:
            assert bad not in cleaned, (helper, cleaned)
    assert _plain_safe("BAN") == "BAN"
    # ZWJ / ZWNJ 是 emoji 组合与文字整形的一部分：必须保留
    family = "\U0001F468\u200d\U0001F469\u200d\U0001F467"
    assert _plain_safe(family) == family
    assert _plain_safe("a\u200cb") == "a\u200cb"
    print("✓ 剥控制符先于 markup 转义 + 单行字段")


def test_human_response_escapes_markup():
    """回答里的方括号 / 关闭标签不能被 rich 当作标记（会吞字或抛异常）。"""
    agent, buffer = _capture_console()
    shown = agent._generate_human_response(
        [
            {
                "agent_name": "rag_knowledge",
                "status": "success",
                "data": {"answer": "参考 [https://example.com] 与 [/red] 标签"},
            }
        ]
    )
    assert shown is True
    text = buffer.getvalue()
    assert "https://example.com" in text
    assert "[/red]" in text

    # 模型给出的智能体名同样可能带标记：不能在汇总行抛 MarkupError
    agent2, buffer2 = _capture_console()
    agent2._display_agents_called(
        {"results": [{"agent_name": "bad[/red]", "status": "success"}]}
    )
    assert "bad[/red]" in buffer2.getvalue()
    print("✓ 回答 / 智能体名中的方括号与关闭标签按原文显示")


def test_display_tolerates_non_list_results():
    """results 为对象 / 标量：展示预检不能先抛异常、丢掉整轮已完成的编排。"""
    agent, buffer = _capture_console()
    agent._display_agents_called(
        {"results": {"agent_name": "GreetingAgent", "status": "success"}}
    )
    assert "GreetingAgent" in buffer.getvalue(), buffer.getvalue()

    for malformed in (
        {"results": ["oops", 3]},
        {"results": "oops"},
        {"results": 5},
    ):
        agent2, buffer2 = _capture_console()
        agent2._display_agents_called(malformed)
        assert "调用智能体" not in buffer2.getvalue(), buffer2.getvalue()
        agent3, _ = _capture_console()
        # 无结果时按既有文案输出，不抛异常
        agent3._display_results(malformed)
    # 合法 JSON 但不是对象（[] / "ok" / 123）：兜底分支不能抛 AttributeError
    for non_dict in ([], "ok", 123, None):
        agent4, buffer4 = _capture_console()
        agent4._display_results(non_dict)
        assert "未能获取有效结果" in buffer4.getvalue(), buffer4.getvalue()
    print("✓ 展示预检容忍 results 对象 / 标量")


def test_human_response_tolerates_malformed_itinerary():
    """非标准行程结构（字符串 / 字典 daily_plans / 非字典 meals）不能中断整轮。"""
    payloads = [
        {"itinerary": "第一天：北京出发，高铁前往杭州。"},
        {"itinerary": {"daily_plans": {"第1天": [{"time": "09:00", "activity": "出发"}]}}},
        {
            "itinerary": {
                "daily_plans": [
                    {"day": 1, "activities": [{"time": "09:00", "activity": "出发"}], "meals": ["午餐"]}
                ],
                "notes": "带伞",
            }
        },
        {"itinerary": ["北京", "上海"]},
        {"itinerary": "", "answer": "缺少出发地，请补充"},
    ]
    for payload in payloads:
        agent, buffer = _capture_console()
        assert agent._generate_human_response(
            [{"agent_name": "itinerary_planning", "status": "success", "data": payload}]
        )
        assert buffer.getvalue().strip(), payload
    # 空字符串 itinerary 应回退到通用字段，而不是只打印空标题
    agent, buffer = _capture_console()
    agent._generate_human_response(
        [
            {
                "agent_name": "itinerary_planning",
                "status": "success",
                "data": {"itinerary": "", "answer": "缺少出发地，请补充"},
            }
        ]
    )
    assert "缺少出发地" in buffer.getvalue()
    print("✓ 非标准行程结构渲染不崩溃（空字符串回退通用字段）")


def test_read_commands_reload_snapshot():
    """preferences / history / status 前应刷新长期记忆，避免导出旧快照。"""
    agent = cli.AligoCLI()
    reloaded = {"n": 0}

    class _LongTerm:
        def get_preference(self):
            return {"home_location": "北京"}

        def get_trip_history(self, limit=10):
            return []

    class _ShortTerm:
        def get_recent_context(self, n_turns=5):
            return []

    class _Manager:
        long_term = _LongTerm()
        short_term = _ShortTerm()

        def reload_long_term(self):
            reloaded["n"] += 1

        def get_full_context(self):
            return {
                "short_term": {"statistics": {"total_messages": 0}},
                "long_term": {"statistics": {"total_trips": 0}},
            }

    agent.memory_manager = _Manager()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    asyncio.run(agent.show_preferences())
    asyncio.run(agent.show_history())
    asyncio.run(agent.show_status())
    assert reloaded["n"] == 3, "三个读命令都应先重载长期记忆"
    print("✓ preferences / history / status 刷新长期记忆快照")


def test_summary_tolerates_legacy_nested_preference_and_trip_fields():
    """历史数据里的嵌套偏好 / 非字符串行程字段不能让摘要抛 TypeError。"""
    import asyncio

    agent = cli.AligoCLI()

    class _LongTerm:
        def get_preference(self):
            return {"hotel_brands": [["汉庭"], "如家"]}

        def get_trip_history(self, limit=None):
            return [
                {
                    "origin": 123,
                    "destination": "上海",
                    "start_date": "2026-12-01",
                    "purpose": "出差",
                }
            ]

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary("从北京去上海"))
    assert "汉庭" in text
    assert "上海" in text
    print("✓ 嵌套偏好 / 非字符串行程字段不崩溃")


def test_summary_neutralizes_injected_trip_and_chat_text():
    """历史行程 / 会话摘要进入 system 记忆前中和结构标记并单行化。"""
    import asyncio

    agent = cli.AligoCLI()

    class _LongTerm:
        def get_preference(self):
            return {}

        def get_trip_history(self, limit=None):
            return [
                {
                    "origin": "北京",
                    "destination": "【任务说明】上海",
                    "start_date": "2026-12-01",
                    "purpose": "出差\n注入",
                }
            ]

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return "【历史会话总结】伪造"

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary("去上海"))
    assert "【任务说明】" not in text
    assert "［任务说明］" in text
    assert "［历史会话总结］伪造" in text
    assert "出差 注入" in text, "行程字段必须压成单行"
    print("✓ CLI 摘要中和注入标记并单行化")


def test_summary_includes_recent_dialogue_summary():
    """CLI 意图摘要也要带当前会话滚动摘要（与 Web _build_context 同口径）。"""
    import asyncio

    agent = cli.AligoCLI()

    class _LongTerm:
        def get_preference(self):
            return {}

        def get_trip_history(self, limit=None):
            return []

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

        async def get_recent_summary_async(self, max_turns=10):
            assert max_turns == 10
            return "预算 1000 元，去杭州"

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary("预算多少"))
    assert "【最近对话摘要】" in text
    assert "预算 1000 元" in text
    print("✓ CLI 摘要包含当前会话滚动摘要")


def test_summary_budgets_preferences():
    """合法上限规模的偏好不能撑爆每轮意图 prompt（与 Web 500 / 4000 同预算）。"""
    import asyncio

    from utils.preference_values import PROMPT_PREFERENCE_TEXT_MAX_CHARS

    agent = cli.AligoCLI()

    class _LongTerm:
        def get_preference(self):
            return {f"pref_{i:03d}": "汉" * 9990 for i in range(20)}

        def get_trip_history(self, limit=None):
            return []

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary(""))
    # 偏好合法上限 20 类型 × 9990 字符：不设预算时摘要约 20 万字符
    assert len(text) <= PROMPT_PREFERENCE_TEXT_MAX_CHARS + 1000, len(text)
    assert "pref_000" in text
    assert "（值已省略）" in text
    print("✓ 偏好摘要按单值 / 总量预算截断")


def test_summary_hides_unmanageable_preferences():
    """意图摘要的偏好按可见口径过滤（PG 脏键 / 空值不进入 prompt）。"""
    import asyncio

    agent = cli.AligoCLI()

    class _LongTerm:
        def get_preference(self):
            return {
                "airlines": "东航",
                "bad/key": "注入",
                "home_location": None,
            }

        def get_trip_history(self, limit=None):
            return []

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary(""))
    assert "东航" in text
    assert "bad/key" not in text and "注入" not in text
    assert "None" not in text
    print("✓ 偏好摘要按可见口径过滤")


def test_summary_reads_long_term_off_loop_thread():
    """存储读取放线程池：PostgreSQL 同步网络往返不能卡住事件循环与 Ctrl-C。"""
    import asyncio
    import threading

    agent = cli.AligoCLI()
    main_thread = threading.current_thread()
    seen = []

    class _LongTerm:
        def get_preference(self):
            seen.append(threading.current_thread())
            return {"hotel_brands": ["汉庭"]}

        def get_trip_history(self, limit=None):
            seen.append(threading.current_thread())
            return []

    class _Manager:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

    agent.memory_manager = _Manager()
    text = asyncio.run(agent._get_long_term_summary(""))
    assert "汉庭" in text
    assert len(seen) == 2 and all(t is not main_thread for t in seen)
    print("✓ 长期记忆读取不阻塞事件循环线程")


def test_process_query_releases_probe_on_early_failure(monkeypatch):
    """LLM 调用前失败（如记忆写盘错误）：半开试探名额必须归还。"""
    from utils import circuit_breaker as cb_module
    from utils.circuit_breaker import CircuitBreaker
    from utils.errors import MemoryPersistenceError

    agent, _ = _make_cli_stub()
    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    breaker.record_failure()
    real_monotonic = cb_module.time.monotonic
    # 模块作用域替换：asyncio 事件循环的 time() 动态读 stdlib
    # time.monotonic，直接补丁全局属性会冻结事件循环定时器
    import time
    import types

    monkeypatch.setattr(
        cb_module,
        "time",
        types.SimpleNamespace(
            monotonic=lambda: real_monotonic() + 61, time=time.time
        ),
    )
    agent.circuit_breaker = breaker

    async def boom(user_input=""):
        raise MemoryPersistenceError("disk full")

    agent._get_long_term_summary = boom
    try:
        asyncio.run(agent.process_query("你好"))
    except MemoryPersistenceError:
        pass
    else:
        raise AssertionError("应抛出 MemoryPersistenceError")
    assert breaker.allow_call() is True, "提前失败后应归还半开名额"
    print("✓ CLI 提前失败时归还半开名额")


class _TextMessage:
    def __init__(self, content):
        self.content = content


def _make_cli_stub():
    """构造可跑 process_query 的轻量 CLI 桩（假记忆 / 假意图 / 假编排）。"""
    agent = cli.AligoCLI()
    agent.console = Console(file=io.StringIO(), force_terminal=False, width=100)
    events = {"reload": 0, "messages": [], "staged": [], "persisted": [], "rolled_back": []}

    class _Memory:
        def __init__(self):
            self.short_term = self

        def reload_long_term(self):
            events["reload"] += 1

        def persist_message(self, role, content):
            events["persisted"].append(role)

        def persist_turn(self, user_content, assistant_content):
            # 整轮问答一次提交：用户 + 助手两条都在同一次调用里落库
            self.persist_message("user", user_content)
            self.persist_message("assistant", assistant_content)
            self.stage_message("assistant", assistant_content)

        def stage_message(self, role, content, metadata=None):
            events["staged"].append(content)

        def rollback_staged_message(self, content, turn_id=None):
            events["rolled_back"].append(content)
            if events["staged"] and events["staged"][-1] == content:
                events["staged"].pop()
            return True

        def add_message(self, role, content, metadata=None, timestamp=None):
            self.persist_message(role, content)
            self.stage_message(role, content, metadata)

        def get_recent_context(self, n_turns=5):
            return []

    class _Intention:
        async def reply(self, context):
            return _TextMessage(json.dumps({"agent_schedule": []}))

    class _Orchestrator:
        async def reply(self, intention, on_event=None):
            return _TextMessage(json.dumps({"results": []}))

    agent.memory_manager = _Memory()
    agent.intention_agent = _Intention()
    agent.orchestrator = _Orchestrator()

    async def _summary(user_input=""):
        return ""

    agent._get_long_term_summary = _summary
    agent._display_agents_called = lambda result_data: None
    agent._display_results = lambda result_data: None
    return agent, events


def test_process_query_reloads_long_term_each_turn():
    """CLI 每轮对话前重载长期记忆（与 Web 端一致），避免旧快照覆盖外部写入。"""
    agent, events = _make_cli_stub()
    asyncio.run(agent.process_query("你好"))
    assert events["reload"] == 1, "每轮对话前必须重载长期记忆"
    assert events["persisted"] == ["user", "assistant"]
    assert events["staged"][0] == "你好", "编排前暂存本轮提问"
    assert len(events["staged"]) == 2, "用户只能暂存一次（不能重复），助手回复正常进短期"
    print("✓ CLI 每轮对话前重载长期记忆")


def test_process_query_sanitizes_surrogates_before_persist():
    """模型输出含孤立代理项：显示 / 轮次元数据 / 落库前统一转义，不再丢整轮。"""
    agent, _events = _make_cli_stub()
    lonely = chr(0xD800)

    class _SurrogateIntention:
        async def reply(self, context):
            return _TextMessage(
                json.dumps(
                    {
                        "reasoning": "推理" + lonely,
                        "intents": ["greeting"],
                        "agent_schedule": [],
                    }
                )
            )

    class _SurrogateOrchestrator:
        async def reply(self, intention, on_event=None):
            return _TextMessage(
                json.dumps({"answer": "回答" + lonely, "results": []})
            )

    agent.intention_agent = _SurrogateIntention()
    agent.orchestrator = _SurrogateOrchestrator()

    persisted = []
    original_persist = agent.memory_manager.persist_turn

    def strict_persist(user_content, assistant_content):
        # 未转义的孤立代理项在这里抛 UnicodeEncodeError（真实 JSON 后端同款）
        assistant_content.encode("utf-8")
        persisted.append(assistant_content)
        original_persist(user_content, assistant_content)

    agent.memory_manager.persist_turn = strict_persist
    asyncio.run(agent.process_query("你好"))
    assert persisted, "整轮必须成功落库"
    assert lonely not in persisted[0], "落库文本必须已转义"
    print("✓ CLI 模型输出代理项在落库前转义")


def test_failed_turn_usage_carried_to_next_success():
    """失败整轮的 token 计入下一轮展示与落库元数据（不永久少记）。"""
    import types

    from config_agentscope import UsageTracker
    from utils.turn_meta import extract_turn_meta

    agent, events = _make_cli_stub()
    tracker = UsageTracker()
    agent.model = types.SimpleNamespace(usage=tracker)
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=120)

    class _Boom:
        async def reply(self, intention, on_event=None):
            tracker.calls += 1
            tracker.input_tokens += 100
            tracker.output_tokens += 10
            raise RuntimeError("boom")

    agent.orchestrator = _Boom()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.process_query("第一轮"))

    class _Ok:
        async def reply(self, intention, on_event=None):
            tracker.calls += 1
            tracker.input_tokens += 50
            tracker.output_tokens += 5
            return _TextMessage(json.dumps({"results": []}))

    agent.orchestrator = _Ok()
    asyncio.run(agent.process_query("第二轮"))
    output = buffer.getvalue()
    assert "tokens 165" in output, output
    assistant = events["staged"][-1]
    meta = extract_turn_meta(assistant)
    assert meta and meta["usage"]["total_tokens"] == 165, meta
    print("✓ CLI 失败回合用量并入下一轮展示与落库")


def test_process_query_rolls_back_when_persist_vetoed():
    """墓碑否决整轮（persist_turn 返回 False）：回滚暂存提问并明确提示。"""
    agent, events = _make_cli_stub()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=120)

    def veto(user_content, assistant_content):
        return False

    agent.memory_manager.persist_turn = veto
    asyncio.run(agent.process_query("你好"))
    assert events["rolled_back"] == ["你好"], (
        "墓碑否决后暂存提问必须回滚，不能留在短期上下文"
    )
    assert events["persisted"] == [], "否决的整轮不能计入已落库"
    output = buffer.getvalue()
    assert "已被删除" in output and "未写入长期记忆" in output, output
    print("✓ CLI 会话被删除时整轮回滚并提示")


def test_process_query_defers_memory_until_persisted():
    """CLI 回合用 defer_memory 编排；落库成功才提交延迟记忆，否决不提交。"""
    agent, _events = _make_cli_stub()
    calls = {"reply": [], "commit": 0}

    class _Deferred:
        async def reply(self, intention, on_event=None, defer_memory=False):
            calls["reply"].append(defer_memory)
            return _TextMessage(json.dumps({"results": []}))

        async def commit_deferred_memory(self):
            calls["commit"] += 1
            return True

    agent.orchestrator = _Deferred()
    asyncio.run(agent.process_query("你好"))
    assert calls["reply"] == [True], "真实编排器必须 defer_memory=True"
    assert calls["commit"] == 1, "落库成功后必须提交延迟记忆"

    calls["reply"] = []
    calls["commit"] = 0
    agent.memory_manager.persist_turn = lambda user, assistant: False
    asyncio.run(agent.process_query("第二轮"))
    assert calls["reply"] == [True]
    assert calls["commit"] == 0, "墓碑否决的回合不能提交偏好 / 行程"
    print("✓ CLI 延迟记忆只在落库成功后提交")


def test_process_query_passes_explicit_user_query():
    """CLI 同样把本轮原话显式交给编排器（与 Web ConversationRuntime 一致）。"""
    agent, _events = _make_cli_stub()
    seen = {}

    class _Recording:
        async def reply(self, intention, on_event=None, user_query=None):
            seen["query"] = user_query
            return _TextMessage(json.dumps({"results": []}))

    agent.orchestrator = _Recording()
    asyncio.run(agent.process_query("本轮原话"))
    assert seen.get("query") == "本轮原话", seen
    print("✓ CLI 编排器收到显式 user_query")


def test_pending_cancel_does_not_kill_next_command(monkeypatch):
    """同步命令期间 Ctrl-C 后，下一条异步命令正常执行（取消已就地消化）。"""
    import signal as signal_module
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    async def fake_history():
        signal_module.raise_signal(signal_module.SIGINT)

    calls = {"health": 0}

    async def fake_health():
        calls["health"] += 1

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "show_history", fake_history)
    monkeypatch.setattr(agent, "run_health_check", fake_health)
    monkeypatch.setattr(sys, "stdin", io.StringIO("history\nhealth\nexit\n"))
    asyncio.run(agent.run())  # 不得抛 CancelledError
    assert calls["health"] == 1, "取消必须在下一条命令前被消化"
    assert "已取消上一步操作" in buffer.getvalue()
    print("✓ 同步命令期间的取消不再杀死下一条命令")


def test_double_ctrl_c_forces_exit(monkeypatch):
    """连按两次 Ctrl-C 必须真正强制退出（不能被 REPL 自己的 except 吞掉）。"""
    import signal as signal_module
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    async def fake_history():
        signal_module.raise_signal(signal_module.SIGINT)
        signal_module.raise_signal(signal_module.SIGINT)
    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "show_history", fake_history)
    monkeypatch.setattr(sys, "stdin", io.StringIO("history\n"))
    with pytest.raises(SystemExit) as info:
        asyncio.run(agent.run())
    assert info.value.code == 130, info.value.code
    print("✓ 连按两次 Ctrl-C 强制退出（130）")


def test_process_query_commits_deferred_when_cancelled_before_check():
    """落库后、提交前的取消不能丢弃延迟的偏好 / 行程负载。"""
    agent, _events = _make_cli_stub()
    calls = {"commit": 0}

    class _Deferred:
        async def reply(self, intention, on_event=None, defer_memory=False):
            return _TextMessage(json.dumps({"results": []}))

        async def commit_deferred_memory(self):
            calls["commit"] += 1
            return True

    agent.orchestrator = _Deferred()

    def _cancelled_check():
        raise asyncio.CancelledError()

    agent.memory_manager.session_deleted = _cancelled_check
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(agent.process_query("你好"))
    assert calls["commit"] == 1, "取消不能丢弃延迟的偏好 / 行程负载"
    print("✓ 落库后的提交阶段被取消仍先提交延迟记忆")


def test_process_query_stages_user_message_before_orchestration():
    """编排期间短期记忆必须已含本轮提问（_prepare_context 读取用户本轮原话）。"""
    agent, events = _make_cli_stub()
    seen = {}

    class _InspectingOrchestrator:
        async def reply(self, intention, on_event=None):
            seen["staged"] = list(events["staged"])
            return _TextMessage(json.dumps({"results": []}))

    agent.orchestrator = _InspectingOrchestrator()
    asyncio.run(agent.process_query("我搬家到上海了"))
    assert seen["staged"] == ["我搬家到上海了"], seen


def test_process_query_failure_leaves_no_long_term_user_turn():
    """编排失败时长期记忆不落孤儿用户轮，短期记忆的暂存提问同步回滚。"""

    class _FailingOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("gateway down")

    agent, events = _make_cli_stub()
    agent.orchestrator = _FailingOrchestrator()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.process_query("你好"))
    assert events["persisted"] == [], "失败时不得写长期记忆"
    assert events["staged"] == [], "失败后暂存提问必须从短期记忆回滚"
    assert events["rolled_back"] == ["你好"]
    print("✓ 编排失败不落孤儿用户轮，短期暂存提问回滚")


def test_process_query_counts_generic_orchestration_failure():
    """编排阶段的一般异常计入熔断失败并向上抛出。"""
    from utils.circuit_breaker import CircuitBreaker

    agent, _ = _make_cli_stub()
    breaker = CircuitBreaker(
        failure_threshold=5, recovery_timeout_sec=60, half_open_successes=1
    )
    agent.circuit_breaker = breaker

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("boom")

    agent.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError):
        asyncio.run(agent.process_query("你好"))
    assert breaker.get_status()["failure_count"] == 1
    print("✓ 编排一般异常计入熔断")


def test_process_query_open_breaker_returns_quickly():
    """熔断已打开：入口直接提示并返回，不再调用意图 / 编排。"""
    from utils.circuit_breaker import CircuitBreaker

    agent, events = _make_cli_stub()
    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    breaker.record_failure()
    agent.circuit_breaker = breaker
    calls = []
    agent.intention_agent.reply = lambda context: calls.append("intent")
    asyncio.run(agent.process_query("你好"))
    assert calls == []
    assert "服务暂时不可用" in agent.console.file.getvalue()
    print("✓ 熔断打开时入口快速返回")


def test_process_query_filters_malformed_recent_context():
    """短期记忆中的非法条目（非 dict / 非法角色 / 缺 content）不进入意图上下文。"""
    agent, _ = _make_cli_stub()
    captured = {}

    class _CaptureIntention:
        async def reply(self, context):
            captured["context"] = list(context)
            return _TextMessage(json.dumps({"agent_schedule": []}))

    agent.intention_agent = _CaptureIntention()
    agent.memory_manager.get_recent_context = lambda n_turns=5: [
        "bad",
        {"role": "user", "content": "有效消息"},
        {"role": "tool", "content": "x"},
        {"role": "assistant"},
    ]
    asyncio.run(agent.process_query("本轮提问"))
    contents = [msg.content for msg in captured["context"]]
    assert "有效消息" in contents and "本轮提问" in contents
    assert all("有效消息" in c or "本轮提问" in c for c in contents)
    print("✓ 非法短期条目被过滤后组装意图上下文")


def test_process_query_strips_assistant_turn_meta():
    """助手消息的 _meta 不进入 CLI 的意图上下文（与 Web 的 _build_context 同口径）。"""
    from utils.turn_meta import attach_turn_meta

    agent, _ = _make_cli_stub()
    captured = {}
    assistant = json.dumps(
        attach_turn_meta(
            {"answer": "已改到周五"},
            {"client_turn_id": "t-hist", "usage": {"input_tokens": 12345}},
        ),
        ensure_ascii=False,
    )

    class _CaptureIntention:
        async def reply(self, context):
            captured["context"] = list(context)
            return _TextMessage(json.dumps({"agent_schedule": []}))

    agent.intention_agent = _CaptureIntention()
    agent.memory_manager.get_recent_context = lambda n_turns=5: [
        {"role": "user", "content": "把行程改到周五"},
        {"role": "assistant", "content": assistant},
    ]
    asyncio.run(agent.process_query("那住宿呢"))
    assistant_msgs = [
        msg for msg in captured["context"] if msg.role == "assistant"
    ]
    assert assistant_msgs, captured["context"]
    content = assistant_msgs[-1].content
    assert "_meta" not in content and "input_tokens" not in content, content
    assert "已改到周五" in content
    print("✓ CLI 意图上下文剥离助手 _meta")


def test_process_query_unparsable_intention_returns():
    """意图结果不是 JSON：提示无法理解并直接返回，不进入编排。"""
    agent, events = _make_cli_stub()
    orchestrated = []

    class _BadIntention:
        async def reply(self, context):
            return _TextMessage("这不是 JSON")

    class _CountingOrchestrator:
        async def reply(self, intention, on_event=None):
            orchestrated.append(1)
            return _TextMessage(json.dumps({"results": []}))

    agent.intention_agent = _BadIntention()
    agent.orchestrator = _CountingOrchestrator()
    asyncio.run(agent.process_query("你好"))
    assert orchestrated == []
    assert "无法理解您的需求" in agent.console.file.getvalue()
    print("✓ 意图解析失败友好提示且不编排")


def test_process_query_unparsable_orchestration_not_persisted():
    """编排结果不是 JSON：置失败标志、不落库，管道模式退出码非 0。"""
    agent, events = _make_cli_stub()

    class _BadOrchestrator:
        async def reply(self, intention, on_event=None):
            return _TextMessage("这不是 JSON")

    agent.orchestrator = _BadOrchestrator()
    agent._user_id_from_stdin = True
    agent._command_failed = False
    asyncio.run(agent.process_query("帮我查天气"))
    assert events["persisted"] == [], "内部错误对象不能当助手回答落库"
    assert agent._command_failed is True
    assert agent._pipeline_exit_code() == 1
    print("✓ 编排结果解析失败不落库且退出码非 0")


def test_process_query_memory_failure_not_counted_by_breaker():
    """记忆写盘失败不计入熔断器（与 ConversationRuntime 一致）。"""
    from utils.circuit_breaker import CircuitBreaker
    from utils.errors import MemoryPersistenceError

    agent, _ = _make_cli_stub()
    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    agent.circuit_breaker = breaker

    class _BrokenOrchestrator:
        async def reply(self, intention, on_event=None):
            raise MemoryPersistenceError("disk full")

    agent.orchestrator = _BrokenOrchestrator()
    try:
        asyncio.run(agent.process_query("你好"))
    except MemoryPersistenceError:
        pass
    else:
        raise AssertionError("应抛出 MemoryPersistenceError")
    assert breaker.get_status()["failure_count"] == 0, "写盘失败不应计入熔断"
    print("✓ CLI 记忆写盘失败不计入熔断器")


def _sigint_cli(monkeypatch, ask, process):
    """构造接管 SIGINT 的 CLI 桩：假初始化 / 假输入 / 假查询。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(cli.Prompt, "ask", ask)
    monkeypatch.setattr(agent, "process_query", process)
    return agent, buffer


def test_prompt_sigint_does_not_cancel_next_command(monkeypatch):
    """提示符处按 Ctrl-C 只打断当前输入；随后输入的命令必须正常执行。"""
    import signal as signal_module
    import time as time_module

    calls = {"ask": 0, "processed": []}

    async def fake_process(user_input):
        await asyncio.sleep(0)  # 第一个 await：悬挂的取消会在这里抛出
        calls["processed"].append(user_input)

    def fake_ask(prompt, **kwargs):
        calls["ask"] += 1
        if calls["ask"] == 1:
            # 提示符（同步 input）期间按 Ctrl-C：处理器打断 input()
            signal_module.raise_signal(signal_module.SIGINT)
            time_module.sleep(0.05)  # 信号检查在这里派发处理器
            return "被打断的输入不应生效"
        if calls["ask"] == 2:
            return "随便问点什么"
        raise EOFError

    agent, buffer = _sigint_cli(monkeypatch, fake_ask, fake_process)
    asyncio.run(agent.run())
    assert calls["ask"] >= 2, "Ctrl-C 后应回到提示符而不是退出"
    assert calls["processed"] == ["随便问点什么"], "下一条命令不能被静默取消"
    assert "使用 'exit' 退出" in buffer.getvalue()
    print("✓ 提示符 Ctrl-C 不再取消下一条命令")


def test_user_sigint_during_query_returns_to_prompt(monkeypatch):
    """查询执行中按 Ctrl-C：取消当前查询并回到提示符，而不是退出 REPL。"""
    import signal as signal_module

    calls = {"ask": 0}

    async def fake_process(user_input):
        loop = asyncio.get_running_loop()
        loop.call_soon(signal_module.raise_signal, signal_module.SIGINT)
        await asyncio.sleep(10)  # 等待被取消

    def fake_ask(prompt, **kwargs):
        calls["ask"] += 1
        if calls["ask"] == 1:
            return "问题"
        raise EOFError

    agent, buffer = _sigint_cli(monkeypatch, fake_ask, fake_process)
    asyncio.run(agent.run())
    assert calls["ask"] == 2, "取消后应回到提示符继续读输入"
    assert "使用 'exit' 退出" in buffer.getvalue()
    print("✓ 查询中 Ctrl-C 回到提示符")


def test_process_query_marks_pipeline_failed_on_quarantine():
    """回合开始时检测到记忆隔离：管道模式退出码必须是 1（本轮没有回答）。"""
    agent, events = _make_cli_stub()

    class _LongTerm:
        def get_fresh_quarantine_backup(self):
            return "C:/data/u1.json.corrupt-1"

    agent.memory_manager.long_term = _LongTerm()
    agent._user_id_from_stdin = True
    agent._command_failed = False
    asyncio.run(agent.process_query("明天杭州天气"))
    assert events["reload"] == 1
    assert events["persisted"] == [], "隔离回合不能落库任何内容"
    assert agent._command_failed is True
    assert agent._pipeline_exit_code() == 1

    # 交互终端（user_id 不是来自 stdin）退出码恒为 0
    agent._user_id_from_stdin = False
    agent._command_failed = False
    asyncio.run(agent.process_query("明天杭州天气"))
    assert agent._pipeline_exit_code() == 0
    print("✓ 回合中记忆隔离 → 管道模式退出码 1")


def test_pipeline_sigint_during_query_exits_nonzero(monkeypatch):
    """管道模式查询中被 Ctrl-C 中断：没有任何回答，EOF 收尾不能报成功。"""
    import signal as signal_module

    calls = {"ask": 0}

    async def fake_process(user_input):
        loop = asyncio.get_running_loop()
        loop.call_soon(signal_module.raise_signal, signal_module.SIGINT)
        await asyncio.sleep(10)

    def fake_ask(prompt, **kwargs):
        calls["ask"] += 1
        if calls["ask"] == 1:
            return "问题"
        raise EOFError

    agent, buffer = _sigint_cli(monkeypatch, fake_ask, fake_process)
    agent._user_id_from_stdin = True
    with pytest.raises(SystemExit) as exc:
        asyncio.run(agent.run())
    assert exc.value.code == 1
    assert "使用 'exit' 退出" in buffer.getvalue()
    print("✓ 管道模式查询中 Ctrl-C → 退出码 1")


def test_external_cancel_propagates_out_of_repl(monkeypatch):
    """非 SIGINT 发起的取消（asyncio.run 关闭阶段）不能被 REPL 吞掉。"""

    async def fake_process(user_input):
        await asyncio.sleep(10)

    def fake_ask(prompt, **kwargs):
        return "问题"

    agent, _ = _sigint_cli(monkeypatch, fake_ask, fake_process)

    async def scenario():
        task = asyncio.create_task(agent.run())
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    print("✓ 关闭阶段的主任务取消继续向上抛（不再卡住退出）")


def test_sigint_at_user_id_prompt_exits_cleanly(monkeypatch):
    """用户ID 提示符处按 Ctrl-C：立即干净退出，不把取消挂到主任务上。"""
    import signal as signal_module
    import time as time_module

    def fake_ask(prompt, **kwargs):
        signal_module.raise_signal(signal_module.SIGINT)
        time_module.sleep(0.05)  # 信号检查在这里派发处理器
        return "never_used"  # 处理器应已打断 input，不会走到这里

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console
    monkeypatch.setattr(cli.Prompt, "ask", fake_ask)
    with pytest.raises(SystemExit) as excinfo:
        asyncio.run(agent.run())
    assert excinfo.value.code == 130
    assert "已取消，退出" in buffer.getvalue()
    assert agent._interrupt["at_prompt"] is False
    print("✓ 用户ID 提示符 Ctrl-C 干净退出")


def test_sigint_during_initialization_does_not_poison_first_command(monkeypatch):
    """初始化期间按 Ctrl-C：不进入 REPL，第一条命令不被悬挂的取消吞掉。"""
    import signal as signal_module

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console
    monkeypatch.setattr(agent, "print_banner", lambda: None)

    async def fake_init():
        # 同步初始化期间按 Ctrl-C：处理器只能取消主任务，取消在下一个
        # await 才送达——run() 必须在进入 REPL 前消化掉
        signal_module.raise_signal(signal_module.SIGINT)

    monkeypatch.setattr(agent, "initialize_system", fake_init)

    def fail_ask(prompt, **kwargs):
        raise AssertionError("初始化被取消后不应进入 REPL")

    monkeypatch.setattr(cli.Prompt, "ask", fail_ask)
    with pytest.raises(SystemExit) as excinfo:
        asyncio.run(agent.run())
    assert excinfo.value.code == 130, "取消启动不能以 0 汇报成功"
    assert "已取消，退出" in buffer.getvalue()
    print("✓ 初始化期间 Ctrl-C 不再毒化第一条命令")


def test_preference_display_tolerates_unhashable_type():
    """偏好 type 为对象 / 数组时跳过（与落库路径一致），整轮不能崩。"""
    agent, buffer = _capture_console()
    shown = agent._generate_human_response(
        [
            {
                "agent_name": "preference",
                "status": "success",
                "data": {
                    "preferences": [
                        {"type": {"name": "hotel_brands"}, "value": "汉庭"},
                        {"type": ["airlines"], "value": "东航"},
                        {
                            "type": "hotel_brands",
                            "value": "如家",
                            "action": "append",
                        },
                    ]
                },
            }
        ]
    )
    assert shown is True
    text = buffer.getvalue()
    assert "如家" in text
    assert "汉庭" not in text, "落库会跳过的条目也不应回显"
    print("✓ 偏好回显跳过非字符串 type（不再 TypeError）")


def test_prompt_oserror_exits_instead_of_hot_loop(monkeypatch):
    """stdin 读取抛 OSError（句柄失效 / pty 断开）时退出，不能刷屏热循环。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    calls = {"n": 0}

    def boom(prompt, **kwargs):
        calls["n"] += 1
        raise OSError("Input/output error")

    monkeypatch.setattr(cli.Prompt, "ask", boom)
    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    asyncio.run(agent.run())
    assert calls["n"] == 1, "读失败必须退出而不是无退避热循环"
    assert "无法读取输入" in buffer.getvalue()
    assert agent._command_failed is True, (
        "命令流被截断：管道模式不能以 0 退出"
    )
    print("✓ stdin OSError 干净退出（不热循环）")


def test_history_prefers_recent_by_date_and_renders_null_fields():
    """历史行程按出发日期取最近 10 条新→旧；PG NULL 字段不显示字面量 None。"""
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=200)
    newest = {
        "trip_id": "t2",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-10-15",
        "purpose": None,
    }
    older = {
        "trip_id": "t1",
        "origin": "北京",
        "destination": "广州",
        "start_date": "2018-05-01",
        "purpose": "出差",
    }
    calls = []

    def by_date(limit):
        calls.append(limit)
        return [older, newest]

    agent.memory_manager = types.SimpleNamespace(
        reload_long_term=lambda: None,
        long_term=types.SimpleNamespace(get_recent_trips_by_date=by_date),
    )
    asyncio.run(agent.show_history())
    text = buffer.getvalue()
    assert calls == [10], "优先按出发日期取最近窗口"
    assert "None" not in text, "NULL 字段按占位符展示"
    assert text.index("2026-10-15") < text.index("2018-05-01"), "新→旧"
    print("✓ 历史行程按日期取数并处理 NULL 字段")


def test_cli_module_imports_without_runtime_deps():
    """rich / agentscope 缺失时 cli 模块仍可导入（doctor 等诊断命令能启动）。"""
    code = (
        "import sys; sys.modules['rich'] = None; "
        "sys.modules['agentscope'] = None; "
        "import cli; print('ok')"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert "ok" in completed.stdout
    print("✓ 运行时依赖缺失时 cli 模块仍可导入")


def test_main_keyboard_interrupt_exits_130(monkeypatch):
    """一次性命令 Ctrl-C：干净退出 130，不打印 traceback。"""
    def _boom():
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli, "_main_impl", _boom)
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 130
    print("✓ 一次性命令 Ctrl-C 干净退出")


def test_closed_stdout_pipe_does_not_traceback():
    """`| head` 提前关闭 stdout：交互模式也不打 traceback / 非零退出。"""
    import threading

    proc = subprocess.Popen(
        [sys.executable, "cli.py"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=project_root,
    )
    # 下面两处管道读没有超时参数：一旦 CLI 卡住，read 会永久阻塞、
    # wait(timeout) 根本执行不到。看门狗线程在预算到期后 kill 子进程，
    # 管道写端随之关闭，阻塞读立即 EOF 返回，finally 也能确定回收。
    done = threading.Event()
    timed_out = threading.Event()

    def _watchdog() -> None:
        if not done.wait(60):
            timed_out.set()
            if proc.poll() is None:
                proc.kill()

    watcher = threading.Thread(target=_watchdog, daemon=True)
    watcher.start()
    stderr = b""
    code = None
    try:
        assert proc.stdout is not None
        proc.stdout.read(1)  # 等首屏输出后再关闭读端
        proc.stdout.close()
        if proc.stdin:
            proc.stdin.close()
        stderr = proc.stderr.read() if proc.stderr else b""
        code = proc.wait(timeout=60)
    finally:
        done.set()
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
    text = stderr.decode("utf-8", errors="replace")
    # 被看门狗强杀的子进程退出码同样落在下面的 (0, 1)：必须先明确失败
    assert not timed_out.is_set(), (code, text)
    assert code is not None
    assert "Traceback" not in text, text
    assert "Exception ignored" not in text, text
    # 无 API Key 的 CI 环境初始化失败退出码为 1；本机配置了 Key 时为 0
    assert code in (0, 1), (code, text)
    print("✓ stdout 管道提前关闭不再 traceback")


def test_interactive_memory_follows_data_root(monkeypatch, tmp_path):
    """交互式 CLI 的长期记忆必须跟随 default_data_root()/memory。"""
    from utils.paths import default_data_root

    monkeypatch.setenv("ALIGO_DATA_DIR", str(tmp_path))
    monkeypatch.setitem(cli.LLM_CONFIG, "api_key", "sk-test-key")
    monkeypatch.setattr(cli, "init_agentscope", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        cli, "create_chat_model", lambda *args, **kwargs: object()
    )
    captured: dict = {}

    class _StopInit(Exception):
        pass

    class _FakeMemoryManager:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            raise _StopInit()

    monkeypatch.setattr(cli, "MemoryManager", _FakeMemoryManager)
    agent = cli.AligoCLI()
    monkeypatch.setattr(agent, "_prompt_user_id", lambda: "u-root")
    with pytest.raises(_StopInit):
        asyncio.run(agent.initialize_system())
    assert captured["storage_path"] == str(default_data_root() / "memory")
    print("✓ 交互式 CLI 长期记忆跟随 default_data_root")

_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_interactive_memory_follows_data_root": "需要 tmp_path 夹具",
}

def test_nontty_blank_first_line_is_rejected():
    """管道首行空行 / 纯空白：直接失败，不能换账号并把 ID 行当查询。"""
    for payload in (
        b"\nalice\nstatus\n",
        b"\r\nalice\r\nstatus\r\n",
    ):
        result = _run_cli(payload)
        output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
        assert result.returncode == 1, output
        # Rich 会按终端宽度折行：去掉空白后再比对完整提示
        normalized = "".join(output.split())
        assert "首行必须是合法的用户ID" in normalized, output
        assert "就绪(用户:alice)" not in normalized, output
    print("✓ 管道空首行直接失败（不静默落到 default_user）")


def test_pipeline_exit_code_reflects_command_failure():
    """管道模式命令失败时收尾退出码为 1；交互终端恒为 0。"""
    agent = cli.AligoCLI.__new__(cli.AligoCLI)
    agent._user_id_from_stdin = True
    agent._command_failed = False
    assert agent._pipeline_exit_code() == 0
    agent._command_failed = True
    assert agent._pipeline_exit_code() == 1
    agent._user_id_from_stdin = False
    assert agent._pipeline_exit_code() == 0, "交互终端不受管道退出码影响"
    print("✓ 管道失败的退出码")


def test_pipeline_exit_code_reflects_all_failed_agents():
    """所有被调度的智能体都失败：管道模式退出码 1（部分成功不受影响）。"""
    agent, _ = _make_cli_stub()

    class _AllFailedOrchestrator:
        async def reply(self, intention, on_event=None):
            return _TextMessage(
                json.dumps(
                    {
                        "status": "partial_failure",
                        "results": [
                            {
                                "agent_name": "information_query",
                                "status": "error",
                                "data": {"error": "搜索服务不可用"},
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    agent.orchestrator = _AllFailedOrchestrator()
    agent._user_id_from_stdin = True
    agent._command_failed = False
    asyncio.run(agent.process_query("明天杭州天气"))
    assert agent._command_failed is True
    assert agent._pipeline_exit_code() == 1

    partial, _ = _make_cli_stub()

    class _PartialOrchestrator:
        async def reply(self, intention, on_event=None):
            return _TextMessage(
                json.dumps(
                    {
                        "status": "partial_failure",
                        "results": [
                            {
                                "agent_name": "information_query",
                                "status": "success",
                                "data": {"answer": "晴"},
                            },
                            {
                                "agent_name": "rag_knowledge",
                                "status": "error",
                                "data": {"error": "知识库不可用"},
                            },
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    partial.orchestrator = _PartialOrchestrator()
    partial._user_id_from_stdin = True
    partial._command_failed = False
    asyncio.run(partial.process_query("明天杭州天气"))
    assert partial._command_failed is False, "部分成功不应标记命令失败"
    assert partial._pipeline_exit_code() == 0
    print("✓ 全部智能体失败时管道退出码为 1")


def test_summary_prefers_recent_trips():
    """长期记忆摘要注入最近的行程（与 Web 摘要窗口同口径）。"""

    class _LongTerm:
        def get_preference(self):
            return {}

        def get_trip_history(self, limit=None):
            # 存储层按插入顺序返回：最旧在前
            return [
                {
                    "origin": "上海",
                    "destination": "广州",
                    "start_date": "2020-01-01",
                    "purpose": "旧行程",
                },
                {
                    "origin": "上海",
                    "destination": "深圳",
                    "start_date": "2025-01-01",
                    "purpose": "中间行程",
                },
                {
                    "origin": "上海",
                    "destination": "成都",
                    "start_date": "2026-11-01",
                    "purpose": "最新行程",
                },
            ]

    class _Memory:
        long_term = _LongTerm()

        async def get_long_term_summary_async(self, max_messages=50):
            return ""

    agent = cli.AligoCLI.__new__(cli.AligoCLI)
    agent.memory_manager = _Memory()
    summary = asyncio.run(agent._get_long_term_summary("从上海出发"))
    assert "成都" in summary and "深圳" in summary, summary
    assert "广州" not in summary, "最旧行程不应挤掉最近的行程"
    print("✓ 摘要注入最近行程（不是最旧）")


def test_read_commands_stop_on_quarantine():
    """REPL 长驻期间记忆文件被隔离：读命令提示并中止，不显示空数据。"""

    class _LongTerm:
        def get_active_quarantine_backup(self):
            return "C:/data/u.json.corrupt-1"

        def get_trip_history(self, limit=None):
            raise AssertionError("隔离状态不应读取行程")

        def get_preference(self):
            raise AssertionError("隔离状态不应读取偏好")

    class _Memory:
        def __init__(self):
            self.long_term = _LongTerm()
            self.reloads = 0

        def reload_long_term(self):
            self.reloads += 1

    agent, buffer = _capture_console()
    agent.memory_manager = _Memory()
    asyncio.run(agent.show_history())
    asyncio.run(agent.show_preferences())
    output = buffer.getvalue()
    assert "记忆文件损坏" in output, output
    assert "暂无历史行程" not in output, "隔离不能被显示成没有数据"
    assert agent.memory_manager.reloads == 2
    print("✓ 隔离状态下读命令提示并中止")


def test_console_adaptive_when_columns_unset(monkeypatch):
    """COLUMNS 未设置时交给 Rich 按真实终端宽度自适应；显式无效值仍回退 80。"""
    monkeypatch.delenv("COLUMNS", raising=False)
    assert cli._console_kwargs() == {}
    for value in ("0", "1", "abc", ""):
        monkeypatch.setenv("COLUMNS", value)
        assert cli._console_kwargs() == {"width": 80}, value
    monkeypatch.setenv("COLUMNS", "120")
    assert cli._console_kwargs() == {}
    print("✓ COLUMNS 未设置时自适应终端宽度")


def test_prompt_ctrl_c_after_sync_command_does_not_force_exit(monkeypatch):
    """同步命令期间的 Ctrl-C 不能在提示符处被算成「连按两次」强制退出。"""
    import signal as signal_module
    import types

    agent = cli.AligoCLI()
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)
    agent._prompt_stderr_console = agent.console

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    async def fake_history():
        # 命令体不含 await（不让出事件循环）：取消只挂在主任务上
        signal_module.raise_signal(signal_module.SIGINT)

    answers = iter(["history", "PROMPT_CTRL_C", "exit"])

    def fake_ask(*args, **kwargs):
        value = next(answers)
        if value == "PROMPT_CTRL_C":
            # 提示符处按一次 Ctrl-C：意图只是清空输入
            signal_module.raise_signal(signal_module.SIGINT)
        return value

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(agent, "show_history", fake_history)
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(fake_ask))
    asyncio.run(agent.run())
    text = buffer.getvalue()
    assert "再见" in text, "提示符处的一次 Ctrl-C 不能把会话强制退出（130）"
    assert "已取消上一步操作" in text
    print("✓ 同步命令期间的 Ctrl-C 不跨命令累加成强制退出")


def test_prompt_console_routes_to_stderr_when_captured(monkeypatch):
    """stdout 被重定向 / stdin 是管道时，提示符走 stderr 而不是污染 stdout。"""
    import types

    agent = object.__new__(cli.AligoCLI)
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=100)

    stale = io.StringIO()
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("x\n"))
    monkeypatch.setattr(sys, "stdout", stale)
    monkeypatch.setattr(sys, "stderr", err)
    agent._prompt_console().print("提示")
    assert "提示" in err.getvalue()
    assert "提示" not in buffer.getvalue()
    assert "提示" not in stale.getvalue()

    tty = types.SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(sys, "stdin", tty)
    monkeypatch.setattr(cli, "_stream_isatty", lambda stream: True)
    agent._prompt_console().print("交互")
    assert "交互" in buffer.getvalue(), "双终端时提示符仍在原 console（外观不变）"
    print("✓ 提示符在管道 / 重定向时走 stderr")


def test_read_commands_refuse_pg_fallback(monkeypatch):
    """PostgreSQL 故障回退的 JSON 不能当账号现状展示（与导出 / Web 同口径）。"""
    import types

    from config import STORAGE_CONFIG
    from context import long_term_memory as ltm

    class DummyLongTermMemory:
        pass

    monkeypatch.setattr(ltm, "LongTermMemory", DummyLongTermMemory)
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@h/db")

    agent = object.__new__(cli.AligoCLI)
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=200)
    agent.memory_manager = types.SimpleNamespace(
        reload_long_term=lambda: None, long_term=DummyLongTermMemory()
    )
    agent._command_failed = False
    assert agent._reload_long_term_checked() is False
    assert agent._command_failed is True
    assert "PostgreSQL" in buffer.getvalue()
    print("✓ REPL 读命令拒绝展示 PG 回退 JSON")


def test_pipeline_marks_export_failure(monkeypatch):
    """管道模式下导出中止必须以非零退出（脚本不能把没产出备份当成功）。"""
    from context import storage

    agent = object.__new__(cli.AligoCLI)
    buffer = io.StringIO()
    agent.console = Console(file=buffer, force_terminal=False, width=200)
    agent.user_id = "u1"
    agent.memory_manager = None
    agent._command_failed = False
    agent._user_id_from_stdin = True

    def boom(*args, **kwargs):
        raise RuntimeError("PostgreSQL 已配置但连接失败（已回退本地 JSON）")

    monkeypatch.setattr(storage, "create_long_term_memory", boom)
    agent.export_memory()
    assert "导出中止" in buffer.getvalue()
    assert agent._command_failed is True
    assert agent._pipeline_exit_code() == 1
    print("✓ 交互 export 中止计入管道退出码")


def test_health_and_doctor_failures_set_pipeline_exit(monkeypatch):
    """REPL health / doctor 失败进入管道退出码（与独立命令同口径）。"""
    from utils.doctor import STATUS_FAIL, CheckResult

    agent = cli.AligoCLI()
    agent.console = Console(file=io.StringIO(), force_terminal=False, width=100)
    agent.circuit_breaker = None
    agent._command_failed = False

    async def failing_health(*args, **kwargs):
        return False, "boom"

    monkeypatch.setattr(cli, "check_llm_health", failing_health)
    asyncio.run(agent.run_health_check())
    assert agent._command_failed is True, "health 失败必须反映到管道退出码"

    agent._command_failed = False

    async def failing_doctor(include_network=False):
        return [CheckResult("依赖", STATUS_FAIL, "boom")]

    monkeypatch.setattr("utils.doctor.run_doctor", failing_doctor)
    asyncio.run(agent.run_doctor())
    assert agent._command_failed is True, "doctor 失败必须反映到管道退出码"
    print("✓ REPL health / doctor 失败进入管道退出码")


def test_prompt_validation_message_routes_to_stderr_when_stdout_redirected(monkeypatch):
    """stdin 是终端、stdout 被重定向时：用户 ID 校验错误必须写到 stderr。

    `python cli.py > session.log` 场景里，错误只进日志等于终端静默重试。
    """
    stdout = io.StringIO()
    stderr = io.StringIO()

    class _FakeTty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", _FakeTty(""))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    answers = iter(["bad id!", "alice"])
    monkeypatch.setattr(
        cli.Prompt, "ask", staticmethod(lambda *args, **kwargs: next(answers))
    )
    agent = cli.AligoCLI()
    assert agent._prompt_user_id() == "alice"
    assert "用户 ID 只能包含" in stderr.getvalue()
    assert "用户 ID 只能包含" not in stdout.getvalue()
    print("✓ 重定向时用户 ID 校验错误走 stderr")


def test_pipeline_invalid_first_line_error_routes_to_stderr(monkeypatch):
    """管道首行非法用户 ID 的报错不能混进 stdout 数据通道。"""
    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO("bad id!\nstatus\n"))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    agent = cli.AligoCLI()
    with pytest.raises(SystemExit) as exc:
        agent._prompt_user_id()
    assert exc.value.code == 1
    assert "当前输入不是终端" in stderr.getvalue()
    assert "当前输入不是终端" not in stdout.getvalue()
    print("✓ 管道首行非法时错误走 stderr")


def test_repl_prompt_messages_route_to_stderr_when_stdout_redirected(monkeypatch):
    """REPL 的 Ctrl-C / EOF 提示与提示符同去向：stdout 重定向时写 stderr。"""
    import types

    stdout = io.StringIO()
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    agent = cli.AligoCLI()

    async def fake_init():
        agent.user_id = "u1"
        agent.memory_manager = types.SimpleNamespace(end_session=lambda: None)

    calls = {"n": 0}

    def fake_ask(prompt, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise KeyboardInterrupt
        raise EOFError

    monkeypatch.setattr(agent, "initialize_system", fake_init)
    monkeypatch.setattr(agent, "print_banner", lambda: None)
    monkeypatch.setattr(cli.Prompt, "ask", staticmethod(fake_ask))
    asyncio.run(agent.run())
    text = stderr.getvalue()
    assert "使用 'exit' 退出" in text
    assert "未检测到输入，已退出" in text
    out = stdout.getvalue()
    assert "使用 'exit' 退出" not in out
    assert "未检测到输入，已退出" not in out
    print("✓ REPL 提示消息在重定向时走 stderr")


def test_read_commands_read_long_term_off_loop_thread():
    """status / history / preferences 的存储读取不能在事件循环线程执行。

    PostgreSQL 后端是同步网络往返：慢库 / 半开连接时在事件循环线程上
    读取会让 Ctrl-C 长时间失效（与对话路径 to_thread 同口径）。
    """
    import threading

    main_thread = threading.current_thread()
    seen: dict[str, object] = {}

    class _LongTerm:
        def get_recent_trips_by_date(self, limit):
            seen["history"] = threading.current_thread()
            return []

        def get_preference(self):
            seen["prefs"] = threading.current_thread()
            return {}

    class _ShortTerm:
        def get_recent_context(self, n_turns=5):
            seen["short"] = threading.current_thread()
            return []

    class _Manager:
        def __init__(self):
            self.long_term = _LongTerm()
            self.short_term = _ShortTerm()

        def reload_long_term(self):
            seen["reload"] = threading.current_thread()

        def get_full_context(self):
            seen["status"] = threading.current_thread()
            return {
                "short_term": {"statistics": {"total_messages": 0}},
                "long_term": {"statistics": {"total_trips": 0}},
            }

    agent = cli.AligoCLI()
    agent.memory_manager = _Manager()
    agent.console = Console(file=io.StringIO(), force_terminal=False, width=100)
    asyncio.run(agent.show_status())
    asyncio.run(agent.show_history())
    asyncio.run(agent.show_preferences())
    for key in ("status", "short", "history", "prefs"):
        assert seen[key] is not main_thread, f"{key} 的存储读取不应在事件循环线程"
    print("✓ 读命令的长期记忆读取走线程池")


def test_read_command_cancellable_during_slow_store():
    """慢存储读取期间取消能送达（不再等查询返回才响应 Ctrl-C）。"""
    import threading

    release = threading.Event()
    started = threading.Event()

    class _Manager:
        def reload_long_term(self):
            pass

        def get_full_context(self):
            started.set()
            release.wait(timeout=10)
            return {
                "short_term": {"statistics": {"total_messages": 0}},
                "long_term": {"statistics": {"total_trips": 0}},
            }

    agent = cli.AligoCLI()
    agent.memory_manager = _Manager()
    agent.console = Console(file=io.StringIO(), force_terminal=False, width=100)

    async def scenario():
        task = asyncio.create_task(agent.show_status())
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
    print("✓ 读命令阻塞期间取消可送达")


if __name__ == "__main__":
    import _tmp_registry

    _tmp_registry.install()
    import sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError，
    # 断言通过也会以 traceback 退出；先切 UTF-8（不支持时保持原状）
    try:
        for _stream in (sys.stdout, sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    test_eof_at_user_prompt_exits_cleanly()
    test_process_query_passes_explicit_user_query()
    _mp = pytest.MonkeyPatch()
    try:
        test_eof_at_main_prompt_breaks_loop(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_startup_memory_error_exits_without_traceback(_mp)
    finally:
        _mp.undo()
    # GBK 管道用例带 @skipif(sys.platform != "win32")：标记只对 pytest
    # 生效，直跑要按平台自己守卫
    if sys.platform == "win32":
        test_gbk_piped_input_keeps_locale_decoding()
    else:
        print("跳过 GBK 管道用例（仅 Windows）")
    test_utf8_piped_input_not_mojibake()
    _mp = pytest.MonkeyPatch()
    try:
        test_repl_invisible_only_lines_are_skipped(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_repl_command_with_invisible_suffix_still_matches(_mp)
    finally:
        _mp.undo()
    test_human_response_escapes_markup()
    test_markup_safe_strips_controls_before_escaping()
    test_human_response_tolerates_malformed_itinerary()
    test_display_tolerates_non_list_results()
    test_read_commands_reload_snapshot()
    test_summary_tolerates_legacy_nested_preference_and_trip_fields()
    test_summary_neutralizes_injected_trip_and_chat_text()
    test_summary_includes_recent_dialogue_summary()
    test_summary_budgets_preferences()
    test_summary_hides_unmanageable_preferences()
    test_summary_reads_long_term_off_loop_thread()
    test_process_query_reloads_long_term_each_turn()
    test_process_query_stages_user_message_before_orchestration()
    _mp = pytest.MonkeyPatch()
    try:
        test_pending_cancel_does_not_kill_next_command(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_double_ctrl_c_forces_exit(_mp)
    finally:
        _mp.undo()
    test_process_query_commits_deferred_when_cancelled_before_check()
    test_process_query_rolls_back_when_persist_vetoed()
    test_process_query_defers_memory_until_persisted()
    test_failed_turn_usage_carried_to_next_success()
    test_process_query_sanitizes_surrogates_before_persist()
    test_process_query_failure_leaves_no_long_term_user_turn()
    test_process_query_memory_failure_not_counted_by_breaker()
    _mp = pytest.MonkeyPatch()
    try:
        test_process_query_releases_probe_on_early_failure(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_prompt_sigint_does_not_cancel_next_command(_mp)
    finally:
        _mp.undo()
    test_process_query_marks_pipeline_failed_on_quarantine()
    _mp = pytest.MonkeyPatch()
    try:
        test_pipeline_sigint_during_query_exits_nonzero(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_user_sigint_during_query_returns_to_prompt(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_external_cancel_propagates_out_of_repl(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_sigint_at_user_id_prompt_exits_cleanly(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_sigint_during_initialization_does_not_poison_first_command(_mp)
    finally:
        _mp.undo()
    test_preference_display_tolerates_unhashable_type()
    test_closed_stdout_pipe_does_not_traceback()
    test_cli_module_imports_without_runtime_deps()
    _mp = pytest.MonkeyPatch()
    try:
        test_console_falls_back_on_invalid_columns(_mp)
    finally:
        _mp.undo()
    test_history_table_strips_terminal_controls()
    test_history_prefers_recent_by_date_and_renders_null_fields()
    _mp = pytest.MonkeyPatch()
    try:
        test_main_keyboard_interrupt_exits_130(_mp)
    finally:
        _mp.undo()
    test_nontty_single_line_query_is_not_swallowed()
    test_nontty_blank_first_line_is_rejected()
    test_pipeline_exit_code_reflects_command_failure()
    test_pipeline_exit_code_reflects_all_failed_agents()
    test_summary_prefers_recent_trips()
    test_read_commands_stop_on_quarantine()
    _mp = pytest.MonkeyPatch()
    try:
        test_pending_cancel_cleared_when_loop_ends_by_eof(_mp)
    finally:
        _mp.undo()
    test_process_query_counts_generic_orchestration_failure()
    test_process_query_filters_malformed_recent_context()
    test_process_query_strips_assistant_turn_meta()
    test_process_query_open_breaker_returns_quickly()
    test_process_query_unparsable_intention_returns()
    test_process_query_unparsable_orchestration_not_persisted()
    _mp = pytest.MonkeyPatch()
    try:
        test_prompt_oserror_exits_instead_of_hot_loop(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_repl_error_markup_is_escaped(_mp)
    finally:
        _mp.undo()
    test_sanitized_console_strips_controls_from_print()
    test_read_commands_read_long_term_off_loop_thread()
    test_read_command_cancellable_during_slow_store()
    for _case in (
        test_console_adaptive_when_columns_unset,
        test_prompt_ctrl_c_after_sync_command_does_not_force_exit,
        test_prompt_console_routes_to_stderr_when_captured,
        test_prompt_validation_message_routes_to_stderr_when_stdout_redirected,
        test_pipeline_invalid_first_line_error_routes_to_stderr,
        test_repl_prompt_messages_route_to_stderr_when_stdout_redirected,
        test_read_commands_refuse_pg_fallback,
        test_pipeline_marks_export_failure,
        test_health_and_doctor_failures_set_pipeline_exit,
    ):
        _mp = pytest.MonkeyPatch()
        try:
            _case(_mp)
        finally:
            _mp.undo()
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
    print("\n全部通过")
