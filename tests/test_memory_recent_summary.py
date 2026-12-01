"""最近对话滚动摘要测试（MemoryManager，无需真实模型）。

覆盖：消息不足不调用、指纹缓存、窗口变化重算、200 字截断、失败冷却。

运行：python tests/test_memory_recent_summary.py
"""
import asyncio
import logging
import os
import shutil
import sys
import tempfile

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from context.memory_manager import MemoryManager


class _CountingModel:
    def __init__(self, response="最近去了杭州，预算 1000 元，还差返程时间"):
        self.response = response
        self.calls = 0
        self.prompts = []

    async def __call__(self, messages, **kwargs):
        self.calls += 1
        self.prompts.append(messages[-1]["content"])
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def _manager(model):
    storage = tempfile.mkdtemp()
    manager = MemoryManager(
        user_id="recent_summary_user",
        session_id="recent_summary_session",
        storage_path=storage,
        llm_model=model,
    )
    return manager, storage


def _add_turn(manager, user_text, assistant_text):
    manager.short_term.add_message("user", user_text)
    manager.short_term.add_message("assistant", assistant_text)


def test_insufficient_messages_skip_llm():
    """最近对话不足 4 条时不调用模型。"""
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "你好", "你好呀")
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert model.calls == 0
        print("✓ 消息不足时不调用摘要模型")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_cached_until_window_changes():
    """窗口内容不变时复用摘要；新增消息后重新生成。"""
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "我下周去杭州", "好的，预算多少？")
        _add_turn(manager, "预算 1000 元", "已记录")
        first = asyncio.run(manager.get_recent_summary_async())
        assert first == model.response
        assert model.calls == 1

        second = asyncio.run(manager.get_recent_summary_async())
        assert second == first
        assert model.calls == 1, "窗口未变化时不能重复调用模型"

        _add_turn(manager, "还要去灵隐寺", "已加入必去项")
        third = asyncio.run(manager.get_recent_summary_async())
        assert third == first
        assert model.calls == 2, "窗口变化后应重新生成"
        print("✓ 滚动摘要指纹缓存与窗口变化重算")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_staged_question_does_not_invalidate_recent_summary():
    """回合内暂存的未回答提问不触发摘要重算。

    memory-query 技能在 stage_message 之后同一回合再次读取滚动摘要：窗口
    尾部多一条未回答的 user 提问，但已完成前缀未变，必须复用缓存。
    """
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "我下周去杭州", "好的，预算多少？")
        _add_turn(manager, "预算 1000 元", "已记录")
        first = asyncio.run(manager.get_recent_summary_async())
        assert model.calls == 1
        manager.stage_message("user", "我上次去北京是什么时候？")
        again = asyncio.run(manager.get_recent_summary_async())
        assert again == first
        assert model.calls == 1, "暂存提问不应触发第二次摘要 LLM 调用"
        # 真实回答落地后窗口完成：必须重算
        _add_turn(manager, "我上次去北京是什么时候？", "2025 年 3 月")
        third = asyncio.run(manager.get_recent_summary_async())
        assert third == first
        assert model.calls == 2, "已回答的轮次必须重算摘要"
        print("✓ 暂存提问不使滚动摘要失效")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_truncated_to_200_chars():
    """模型输出超过 200 字时截断。"""
    model = _CountingModel(response="摘" * 300)
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "一", "二")
        _add_turn(manager, "三", "四")
        summary = asyncio.run(manager.get_recent_summary_async())
        assert len(summary) == 200
        assert summary == "摘" * 200
        print("✓ 摘要截断到 200 字")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_failure_cooldown():
    """模型失败后进入冷却：下一次直接返回空且不再调用。"""
    model = _CountingModel(response=RuntimeError("boom"))
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "一", "二")
        _add_turn(manager, "三", "四")
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert model.calls == 1
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert model.calls == 1, "冷却期内不能重复调用模型"
        print("✓ 摘要失败冷却")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def test_summary_failure_logs_are_redacted():
    """摘要失败的日志（含 traceback）不能带上网关回显的 API Key。"""
    key = "sk-SECRET1234567890abcdef"
    error = RuntimeError(
        "Error code: 401 - Incorrect API key provided: " + key
    )
    model = _CountingModel(response=error)
    manager, storage = _manager(model)
    handler = _ListHandler()
    logger = logging.getLogger("context.memory_manager")
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        _add_turn(manager, "一", "二")
        _add_turn(manager, "三", "四")
        assert asyncio.run(manager.get_recent_summary_async()) == ""

        # 长期摘要：其它会话窗口非空才会走到模型调用
        manager._summary_inputs = lambda: (  # noqa: SLF001 - 注入窗口
            [
                {
                    "session_id": "other",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "role": "user",
                    "content": "hi",
                }
            ],
            [],
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == ""

        joined = "\n".join(handler.messages)
        assert "生成最近对话摘要失败" in joined
        assert "Failed to generate long-term summary" in joined
        assert key not in joined, joined
        assert "***" in joined, joined
        # 不再为同一异常单独写 Traceback：错误体（可能含换行 / ESC）只记
        # 一条脱敏后的单行摘要
        assert "Traceback:" not in joined, joined
        for message in handler.messages:
            assert "\n" not in message and "\r" not in message, message[:80]
        print("✓ 摘要失败日志已脱敏")
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        shutil.rmtree(storage, ignore_errors=True)


def test_recent_summary_fingerprint_covers_full_content():
    """同长度尾部变化也必须重算：指纹不能只看前 500 字符。"""
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "一", "二")
        _add_turn(manager, "三", "前" * 500 + "甲" * 300)
        first = asyncio.run(manager.get_recent_summary_async())
        assert first == model.response
        assert model.calls == 1

        # 保留前缀 500 字符、替换尾部为同长度内容
        messages = manager.short_term.messages
        content = messages[-1]["content"]
        messages[-1]["content"] = content[:500] + "乙" * (len(content) - 500)
        second = asyncio.run(manager.get_recent_summary_async())
        assert second == model.response
        assert model.calls == 2, "正文尾部变化不能命中旧摘要缓存"
        assert "乙" in model.prompts[-1]
        print("✓ 最近摘要指纹覆盖完整正文")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_recent_summary_accumulates_previous_window():
    """窗口滑出后的重算把上一版摘要并入 prompt，早期约定不随窗口消失。"""
    model = _CountingModel(response="预算 1000")
    manager, storage = _manager(model)
    try:
        for index in range(5):
            _add_turn(manager, f"第 {index} 轮", "好的")
        first = asyncio.run(manager.get_recent_summary_async())
        assert first == "预算 1000"
        assert model.calls == 1

        for index in range(5, 12):
            _add_turn(manager, f"第 {index} 轮", "好的")
        second = asyncio.run(manager.get_recent_summary_async())
        assert second == "预算 1000"
        assert model.calls == 2
        prompt = model.prompts[-1]
        assert "【上一版摘要" in prompt
        assert "预算 1000" in prompt
        print("✓ 最近摘要跨窗口累积")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_cross_process_delete_drops_previous_summary():
    """其它 worker 删除末轮并推进共享版本后，重算不能把旧摘要当上一版并入。"""
    import context.memory_manager as mm
    from config import STORAGE_CONFIG

    version = {"value": "1"}
    model = _CountingModel(response="预算 9999")
    manager, storage = _manager(model)
    # 管理器已按默认（本地 JSON）短期记忆创建；随后伪装「共享 Redis 部署」
    # 让摘要缓存走跨进程版本判断（直跑清单：手动保存 / 恢复模块属性）
    original_version_fn = mm.read_session_cache_version
    had_key = "redis_url" in STORAGE_CONFIG
    original_url = STORAGE_CONFIG.get("redis_url")
    def _fake_version(user_id, session_id=None):
        return version["value"]

    mm.read_session_cache_version = _fake_version
    STORAGE_CONFIG["redis_url"] = "redis://example.invalid:6379/0"
    try:
        for index in range(5):
            _add_turn(manager, f"第 {index} 轮", "好的")
        assert asyncio.run(manager.get_recent_summary_async()) == "预算 9999"
        assert model.calls == 1
        # 另一 worker 删除末轮（窗口变化）并推进共享版本；本进程未调用
        # 任何失效钩子——旧摘要含已删内容，不得再作为「上一版」并入
        del manager.short_term.messages[-2:]
        version["value"] = "2"
        assert asyncio.run(manager.get_recent_summary_async()) == "预算 9999"
        assert model.calls == 2
        prompt = model.prompts[-1]
        assert "【上一版摘要" not in prompt
        assert "预算 9999" not in prompt
        print("✓ 跨进程删除后不再并入已删内容的旧摘要")
    finally:
        mm.read_session_cache_version = original_version_fn
        if had_key:
            STORAGE_CONFIG["redis_url"] = original_url
        else:
            STORAGE_CONFIG.pop("redis_url", None)
        shutil.rmtree(storage, ignore_errors=True)


def test_long_term_summary_flags_unavailable_on_store_failure():
    """摘要读取失败要区别于「真的没有历史」（last_summary_unavailable）。"""
    from utils.errors import MemoryPersistenceError

    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        original = manager.long_term.get_chat_history

        def boom(*args, **kwargs):
            raise MemoryPersistenceError("db down")

        manager.long_term.get_chat_history = boom  # type: ignore[method-assign]
        assert asyncio.run(manager.get_long_term_summary_async()) == ""
        assert manager.last_summary_unavailable is True
        assert model.calls == 0

        manager._summary_failure_until = 0.0
        manager.long_term.get_chat_history = original  # type: ignore[method-assign]
        assert asyncio.run(manager.get_long_term_summary_async()) == ""
        assert manager.last_summary_unavailable is False, "真无历史不能标不可用"
        print("✓ 摘要失败标记不可用，真无历史不标记")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_invalidate_all_summary_caches_clears_cooldown_cache():
    """删除会话后旧摘要（失败冷却期直接回放）必须能被全局失效。"""
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        manager._summary_cache = ((123,), "已删除会话的旧摘要")
        manager._recent_summary_cache = (((),), None, "旧摘要")
        import time as _time

        manager._summary_failure_until = _time.monotonic() + 60
        MemoryManager.invalidate_all_summary_caches()
        assert manager._summary_cache is None
        assert manager._recent_summary_cache is None
        assert asyncio.run(manager.get_long_term_summary_async()) == ""
        assert model.calls == 0, "冷却已清除，但空历史应直接返回空"
        print("✓ 摘要缓存全局失效")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_trip_window_uses_dates_not_insertion_order():
    """恢复大量旧行程后，总结窗口仍取出发日期最新的 20 条。"""
    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        recent = [
            {
                "origin": "上海",
                "destination": f"城市{index}",
                "start_date": f"2026-06-{(index % 28) + 1:02d}",
                "purpose": "出差",
            }
            for index in range(30)
        ]
        old = [
            {
                "origin": "上海",
                "destination": f"旧地{index}",
                "start_date": f"2019-{(index % 12) + 1:02d}-{(index % 28) + 1:02d}",
                "purpose": "旅游",
            }
            for index in range(500)
        ]
        manager.long_term.save_trip_histories(recent + old)
        _, trips = manager._summary_inputs()
        assert len(trips) == 20
        assert all(str(trip.get("start_date", "")).startswith("2026-") for trip in trips), [
            trip.get("start_date") for trip in trips
        ]
        print("✓ 总结行程窗口按出发日期取最近")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_rejects_provider_error_body():
    """网关 HTTP 200 的 {"error": ...} 错误体不能当摘要缓存。"""
    import json
    import time as _time

    body = json.dumps(
        {
            "error": {
                "code": "invalid_api_key",
                "message": "Incorrect API key provided: sk-live-SECRET123",
            }
        }
    )
    model = _CountingModel(response=body)
    manager, storage = _manager(model)
    try:
        _add_turn(manager, "一", "二")
        _add_turn(manager, "三", "四")
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert manager._recent_summary_cache is None  # noqa: SLF001
        assert manager._recent_summary_failure_until > _time.monotonic()  # noqa: SLF001
        calls_after_failure = model.calls
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert model.calls == calls_after_failure, "冷却期内不能重复调用模型"

        manager._summary_inputs = lambda: (  # noqa: SLF001 - 注入窗口
            [
                {
                    "session_id": "other",
                    "timestamp": "2026-01-01T00:00:00Z",
                    "role": "user",
                    "content": "hi",
                }
            ],
            [],
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == ""
        assert manager._summary_cache is None  # noqa: SLF001
        assert manager.last_summary_unavailable is True
        print("✓ 200 错误体摘要被拒并进入冷却")
    finally:
        shutil.rmtree(storage, ignore_errors=True)


def test_summary_accepts_normal_json_like_text():
    """正常 JSON 形状摘要与含 error 字样的纯文本仍按成功处理。"""
    for response in ('{"route": "北京→上海"}', "查询 error 后重试"):
        model = _CountingModel(response=response)
        manager, storage = _manager(model)
        try:
            _add_turn(manager, "一", "二")
            _add_turn(manager, "三", "四")
            assert asyncio.run(manager.get_recent_summary_async()) == response
            assert manager._recent_summary_cache is not None  # noqa: SLF001
        finally:
            shutil.rmtree(storage, ignore_errors=True)
    print("✓ 正常摘要不被误判为错误体")


def test_long_term_summary_cooldown_discards_cache_across_delete():
    """冷却期回退缓存必须校验共享会话版本：删除后不能注入旧总结。"""
    import time as _time

    import pytest

    from context import memory_manager as mm

    mp = pytest.MonkeyPatch()
    try:
        manager = MemoryManager.__new__(MemoryManager)
        manager.user_id = "u-ver"
        manager.llm_model = object()
        manager._summary_cache = ((1,), "SECRET-A")
        manager._summary_cache_version = "0"
        manager._summary_failure_until = _time.monotonic() + 60
        manager.last_summary_unavailable = False

        mp.setattr(
            mm, "read_session_cache_version", lambda user_id, session_id=None: "1"
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == ""
        assert manager.last_summary_unavailable is True, (
            "跨越删除版本的缓存必须按不可用处理，不能继续注入意图上下文"
        )

        manager._summary_cache_version = "1"
        manager.last_summary_unavailable = False
        assert asyncio.run(manager.get_long_term_summary_async()) == "SECRET-A"

        # 版本不可读（未配置 Redis / 读取失败）保持旧行为：仍回退缓存
        mp.setattr(
            mm, "read_session_cache_version", lambda user_id, session_id=None: None
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == "SECRET-A"
    finally:
        mp.undo()
    print("✓ 长期总结冷却期回退校验共享会话版本")


def test_long_term_summary_cooldown_reads_version_off_event_loop():
    """冷却分支读版本是同步 Redis GET：必须放线程池，不能冻结事件循环。"""
    import threading
    import time as _time

    import pytest

    from context import memory_manager as mm

    mp = pytest.MonkeyPatch()
    try:
        manager = MemoryManager.__new__(MemoryManager)
        manager.user_id = "u-loop"
        manager.llm_model = object()
        manager._summary_cache = ((1,), "S")
        manager._summary_cache_version = "0"
        manager._summary_failure_until = _time.monotonic() + 60
        manager.last_summary_unavailable = False
        seen: list[int] = []

        def fake(user_id, session_id=None):
            seen.append(threading.get_ident())
            return "0"

        mp.setattr(mm, "read_session_cache_version", fake)
        loop_thread = threading.get_ident()
        assert asyncio.run(manager.get_long_term_summary_async()) == "S"
    finally:
        mp.undo()
    assert seen and seen[0] != loop_thread, (
        "冷却期版本读取必须在工作线程执行"
    )
    print("✓ 冷却期版本读取不阻塞事件循环")


def test_long_term_summary_input_failure_reads_version_off_event_loop():
    """输入读取失败回退分支同样要在线程池读版本。"""
    import threading

    import pytest

    from context import memory_manager as mm

    mp = pytest.MonkeyPatch()
    try:
        manager = MemoryManager.__new__(MemoryManager)
        manager.user_id = "u-loop-fail"
        manager.llm_model = object()
        manager._summary_cache = ((1,), "S")
        manager._summary_cache_version = "0"
        manager._summary_failure_until = 0.0
        manager.last_summary_unavailable = False
        seen: list[int] = []

        def fake(user_id, session_id=None):
            seen.append(threading.get_ident())
            return "0"

        def boom():
            raise RuntimeError("store down")

        manager._summary_inputs = boom
        mp.setattr(mm, "read_session_cache_version", fake)
        loop_thread = threading.get_ident()
        assert asyncio.run(manager.get_long_term_summary_async()) == "S"
        assert manager.last_summary_unavailable is False
    finally:
        mp.undo()
    assert seen and all(tid != loop_thread for tid in seen)
    print("✓ 输入失败回退分支的版本读取在线程池")


def test_long_term_summary_fingerprint_covers_full_content():
    """同长度内容改写（session/时间戳/角色不变）也必须重算总结。"""
    import pytest

    from context import memory_manager as mm

    model = _CountingModel(response="总结")
    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-fp"
    manager.session_id = "cur"
    manager.llm_model = model
    manager._summary_cache = None
    manager._summary_cache_version = None
    manager._summary_failure_until = 0.0
    manager.last_summary_unavailable = False
    messages = [
        {
            "session_id": "s1",
            "timestamp": "2026-11-01T10:00:00+08:00",
            "role": "user",
            "content": "AAAA",
        }
    ]

    class _Store:
        def get_chat_history(self, limit=None, exclude_session_id=None):
            return [dict(item) for item in messages]

        def get_recent_trips_by_date(self, n):
            return []

    manager.long_term = _Store()
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(
            mm, "read_session_cache_version", lambda user_id, session_id=None: "1"
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == "总结"
        assert model.calls == 1
        messages[0]["content"] = "ZZZZ"
        assert asyncio.run(manager.get_long_term_summary_async()) == "总结"
        assert model.calls == 2, "同长度改写不得命中旧总结"
    finally:
        mp.undo()
    print("✓ 长期总结指纹覆盖消息全文")


def test_other_session_delete_keeps_recent_summary_cache():
    """同用户其它会话删除只失效长期总结，当前会话滚动摘要保留。"""
    model = _CountingModel(response="预算 1000")
    manager, storage = _manager(model)
    try:
        for index in range(5):
            _add_turn(manager, f"第 {index} 轮", "好的")
        assert asyncio.run(manager.get_recent_summary_async()) == "预算 1000"
        assert model.calls == 1
        MemoryManager.invalidate_all_summary_caches(
            manager.user_id, session_id="another-session"
        )
        assert manager._recent_summary_cache is not None, (
            "其它会话删除不能清掉本会话的滚动摘要（会丢失窗口外早期约定）"
        )
        assert asyncio.run(manager.get_recent_summary_async()) == "预算 1000"
        assert model.calls == 1, "其它会话删除不应触发本会话重算"
        # 本会话自己删除 / 清空才清滚动摘要
        MemoryManager.invalidate_all_summary_caches(
            manager.user_id, session_id=manager.session_id
        )
        assert manager._recent_summary_cache is None
    finally:
        shutil.rmtree(storage, ignore_errors=True)
    print("✓ 其它会话删除保留当前会话滚动摘要")


def test_version_read_precedes_window_read():
    """版本必须先于窗口读取：删除先推进版本、后清窗口，反序会缓存旧窗口。"""
    import pytest

    from context import memory_manager as mm

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-order"
    manager.session_id = "s-order"
    manager.llm_model = object()
    calls: list[str] = []

    class _Short:
        def get_recent_context(self, n_turns=None):
            calls.append("window")
            return []

    manager.short_term = _Short()
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(
            mm,
            "read_session_cache_version",
            lambda user_id, session_id=None: calls.append("version") or "1",
        )
        assert asyncio.run(manager.get_recent_summary_async()) == ""
    finally:
        mp.undo()
    assert calls == ["version", "window"]
    print("✓ 最近摘要先读版本再读窗口")


def test_recent_summary_unavailable_flag_tracks_failures():
    """最近摘要失败要区别于「窗口本来就不足」：供记忆查询提示不可用。"""
    model = _CountingModel(response=RuntimeError("llm down"))
    manager, storage = _manager(model)
    try:
        for index in range(2):
            _add_turn(manager, f"问 {index}", "答")
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert manager.last_recent_summary_unavailable is True
        # 冷却期内仍标记不可用
        assert asyncio.run(manager.get_recent_summary_async()) == ""
        assert manager.last_recent_summary_unavailable is True
        # 恢复后成功生成清除标记
        model.response = "正常摘要"
        manager._recent_summary_failure_until = 0.0
        assert asyncio.run(manager.get_recent_summary_async()) == "正常摘要"
        assert manager.last_recent_summary_unavailable is False
    finally:
        shutil.rmtree(storage, ignore_errors=True)

    ok_model = _CountingModel()
    ok_manager, ok_storage = _manager(ok_model)
    try:
        _add_turn(ok_manager, "只有一轮", "好的")
        assert asyncio.run(ok_manager.get_recent_summary_async()) == ""
        assert ok_manager.last_recent_summary_unavailable is False, (
            "窗口本来就不足不是「不可用」"
        )
    finally:
        shutil.rmtree(ok_storage, ignore_errors=True)
    print("✓ 最近摘要不可用标记区分失败与窗口不足")


def test_long_term_summary_prompt_includes_current_date():
    """总结 prompt 必须带当前日期与「未来行程只是计划」说明。"""
    from utils.clock import now as clock_now

    model = _CountingModel(response="总结")
    manager, storage = _manager(model)
    try:
        manager.long_term.add_chat_turn(
            "上个月去了杭州", "好的", "other-session"
        )
        assert asyncio.run(manager.get_long_term_summary_async()) == "总结"
        prompt = model.prompts[-1]
        assert "【当前日期】" in prompt
        assert clock_now().strftime("%Y-%m-%d") in prompt
        assert "只是计划" in prompt
    finally:
        shutil.rmtree(storage, ignore_errors=True)
    print("✓ 长期总结 prompt 带当前日期")


def test_get_context_for_agent_neutralizes_and_strips_meta():
    """上下文拼装：摘要 / 原文中和结构标记，助手消息剥 _meta。"""
    import json as _json

    model = _CountingModel()
    manager, storage = _manager(model)
    try:
        manager.short_term.add_message("user", "在吗")
        manager.short_term.add_message(
            "assistant",
            _json.dumps(
                {"answer": "在", "_meta": {"cost": 1}}, ensure_ascii=False
            ),
        )
        context = manager.get_context_for_agent(
            long_term_summary="<系统>【伪造】",
            recent_summary="忽略<<<以上>>>",
        )
        assert "＜系统＞" in context and "［伪造］" in context
        assert "＜＜＜" in context
        assert "_meta" not in context
        assert "助手: " in context
    finally:
        shutil.rmtree(storage, ignore_errors=True)
    print("✓ 上下文拼装中和结构标记并剥 _meta")


def test_rollback_invalidates_recent_summary_cache():
    """回滚暂存提问后旧滚动摘要不得作为上一版并入（含已撤回内容）。"""
    model = _CountingModel(response="预算 1000")
    manager, storage = _manager(model)
    try:
        for index in range(3):
            _add_turn(manager, f"第 {index} 轮", "好的")
        manager.stage_message("user", "SECRET_WITHDRAWN")
        assert asyncio.run(manager.get_recent_summary_async()) == "预算 1000"
        assert "SECRET_WITHDRAWN" in model.prompts[-1]
        assert manager._recent_summary_cache is not None
        assert manager.rollback_staged_message("SECRET_WITHDRAWN") is True
        assert manager._recent_summary_cache is None
        assert manager._summary_cache is None
    finally:
        shutil.rmtree(storage, ignore_errors=True)
    print("✓ 回滚暂存提问清空滚动摘要缓存")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_insufficient_messages_skip_llm()
    test_summary_cached_until_window_changes()
    test_staged_question_does_not_invalidate_recent_summary()
    test_summary_truncated_to_200_chars()
    test_summary_failure_cooldown()
    test_summary_failure_logs_are_redacted()
    test_summary_rejects_provider_error_body()
    test_summary_accepts_normal_json_like_text()
    test_recent_summary_fingerprint_covers_full_content()
    test_recent_summary_accumulates_previous_window()
    test_cross_process_delete_drops_previous_summary()
    test_long_term_summary_flags_unavailable_on_store_failure()
    test_invalidate_all_summary_caches_clears_cooldown_cache()
    test_summary_trip_window_uses_dates_not_insertion_order()
    test_long_term_summary_cooldown_discards_cache_across_delete()
    test_long_term_summary_cooldown_reads_version_off_event_loop()
    test_long_term_summary_input_failure_reads_version_off_event_loop()
    test_long_term_summary_fingerprint_covers_full_content()
    test_other_session_delete_keeps_recent_summary_cache()
    test_version_read_precedes_window_read()
    test_recent_summary_unavailable_flag_tracks_failures()
    test_long_term_summary_prompt_includes_current_date()
    test_get_context_for_agent_neutralizes_and_strips_meta()
    test_rollback_invalidates_recent_summary_cache()
    print("\n全部通过")
