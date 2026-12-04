"""ConversationRuntime 记忆 IO 线程化测试（无需 API Key、不访问网络）。

Web 端多个 SSE 流共享一个事件循环：``ask`` 里的记忆读取 / 写入都是阻塞
调用（JSON 文件、PostgreSQL、Redis），必须放到线程池执行，否则一个慢
磁盘或慢 Redis 会卡住所有连接。这里用假记忆 / 假智能体验证这些调用
都不在事件循环线程上执行。
"""
import asyncio
import json
import os
import sys
import threading
import time

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from agents.conversation import ConversationRuntime


class _Response:
    def __init__(self, content: str):
        self.content = content


class _FakeMemory:
    def __init__(self):
        self.threads: dict[str, int] = {}
        self.events: list[tuple[str, str]] = []
        self.staged: list[tuple[str, str]] = []
        self.stage_metadata: list[dict | None] = []
        self.rolled_back: list[str] = []
        self.rollback_turn_ids: list[str | None] = []
        self.long_term = self
        self.short_term = self

    def reload_long_term(self):
        self.threads["reload"] = threading.get_ident()

    def get_preference(self):
        self.threads["preferences"] = threading.get_ident()
        return {
            "home_location": "北京",
            "empty_value": "",
            "airlines": ["国航", "东航"],
        }

    def get_recent_context(self, n_turns=5):
        assert n_turns == 5
        self.threads["recent"] = threading.get_ident()
        return [{"role": "user", "content": "之前说过的话"}]

    async def get_long_term_summary_async(self, max_messages=30):
        assert max_messages == 30
        return "历史总结"

    def stage_message(self, role, content, metadata=None):
        self.threads[f"stage-{role}"] = threading.get_ident()
        self.staged.append((role, content))
        self.stage_metadata.append(metadata)

    def rollback_staged_message(self, content, turn_id=None):
        self.threads["rollback"] = threading.get_ident()
        self.rolled_back.append(content)
        self.rollback_turn_ids.append(turn_id)
        if self.staged and self.staged[-1] == ("user", content):
            self.staged.pop()
        return True

    def persist_message(self, role, content):
        self.threads[f"persist-{role}"] = threading.get_ident()
        self.events.append((role, content))

    def persist_turn(self, user_content, assistant_content, should_commit=None):
        # 整轮问答在同一次线程调用里提交（用户 + 助手），不能分两次
        self.threads["persist-user"] = threading.get_ident()
        self.threads["add-assistant"] = threading.get_ident()
        self.persist_guard = should_commit
        if should_commit is not None and not should_commit():
            # 写锁内判定会话已删除：整轮不写（与真实存储层语义一致）
            return False
        self.events.append(("user", user_content))
        self.events.append(("assistant", assistant_content))
        return True

    def add_message(self, role, content, metadata=None, timestamp=None):
        self.threads[f"add-{role}"] = threading.get_ident()
        self.events.append((role, content))


class _FakeIntention:
    def __init__(self):
        self.context = None

    async def reply(self, context):
        self.context = context
        return _Response(
            json.dumps(
                {
                    "reasoning": "问候",
                    "intents": ["greeting"],
                    "agent_schedule": [
                        {"agent_name": "GreetingAgent", "priority": 1}
                    ],
                },
                ensure_ascii=False,
            )
        )


class _FakeOrchestrator:
    def __init__(self):
        self.intention = None

    async def reply(self, intention, on_event=None):
        self.intention = intention
        return _Response(
            json.dumps(
                {"results": [{"agent_name": "GreetingAgent", "status": "success"}]},
                ensure_ascii=False,
            )
        )


def _make_runtime():
    runtime = ConversationRuntime.__new__(ConversationRuntime)
    runtime.user_id = "u-ctx"
    runtime.session_id = "s-ctx"
    runtime.model = None
    runtime.circuit_breaker = None
    runtime._persist_guard = None
    runtime.intention_agent = _FakeIntention()
    runtime.orchestrator = _FakeOrchestrator()
    runtime.agent_cache = {}
    memory = _FakeMemory()
    runtime.memory = memory
    return runtime, memory


def test_elapsed_uses_monotonic_clock(monkeypatch):
    """回合耗时用单调时钟：墙钟回拨不能产生负值或虚高耗时。"""
    import types

    runtime, _memory = _make_runtime()
    ticks = iter([1000.0, 1060.0])
    monkeypatch.setattr(
        "agents.conversation.time",
        types.SimpleNamespace(
            perf_counter=lambda: next(ticks),
            monotonic=time.monotonic,
            time=lambda: 940.0,
        ),
    )
    result = asyncio.run(runtime.ask("你好"))
    assert result["elapsed"] == 60.0, result["elapsed"]
    assert result["elapsed"] >= 0
    print("✓ 回合耗时使用单调时钟")


def test_ask_runs_memory_io_off_event_loop():
    """reload / 偏好 / 最近对话 / 两次 add_message 都不能在事件循环线程执行。"""
    runtime, memory = _make_runtime()
    loop_thread = threading.get_ident()

    result = asyncio.run(runtime.ask("你好"))

    assert result["reply"]
    assert result["elapsed"] >= 0
    assert result["persisted"] is True, "正常回合必须标记为已写入长期记忆"
    for name in ("reload", "preferences", "recent", "stage-user", "persist-user", "add-assistant"):
        assert name in memory.threads, f"{name} 未被调用"
        assert memory.threads[name] != loop_thread, (
            f"{name} 在事件循环线程执行，会阻塞其它连接"
        )
    assert [role for role, _ in memory.events] == ["user", "assistant"]
    assert memory.staged and memory.staged[0] == ("user", "你好"), "编排前先暂存本轮提问"
    # 偏好进了系统提示，最近对话按顺序跟在后面
    system_msg = runtime.intention_agent.context[0]
    assert system_msg.role == "system"
    assert "北京" in system_msg.content
    assert "历史总结" in system_msg.content
    roles = [msg.role for msg in runtime.intention_agent.context]
    assert roles[-2:] == ["user", "user"]
    print("✓ ask 的记忆读写全部离开事件循环线程")


def test_checkpoint_clear_wait_is_bounded(monkeypatch):
    """被放弃的检查点写线程仍持锁时，成功回合的清理等待必须有界。"""
    import agents.conversation as conversation_module

    runtime, _memory = _make_runtime()
    monkeypatch.setattr(
        conversation_module, "_CHECKPOINT_CLEAR_TIMEOUT_SEC", 0.1
    )
    release = threading.Event()

    def blocked_clear():
        release.wait(5)

    runtime._clear_checkpoint = blocked_clear  # type: ignore[method-assign]

    async def _run():
        result = await asyncio.wait_for(runtime.ask("你好"), timeout=2.0)
        # 放行被阻塞的清理线程，避免 asyncio.run 退场时等待默认线程池
        release.set()
        return result

    started = time.monotonic()
    try:
        result = asyncio.run(_run())
    finally:
        release.set()
    elapsed = time.monotonic() - started
    assert result["persisted"] is True
    assert elapsed < 2.0, "清理超时不能挂起已落库的回合"
    print("✓ 成功的回合不被检查点清理无界阻塞")


def test_failed_orchestration_leaves_no_long_term_user_turn():
    """编排失败时长期记忆不留孤儿用户提问，短期暂存提问同步回滚。"""
    runtime, memory = _make_runtime()

    async def _direct(
        factory,
        max_retries=0,
        base_delay=0.0,
        max_delay=0.0,
        record_success=True,
        deadline=None,
    ):
        return await factory()

    runtime._call_with_resilience = _direct  # type: ignore[method-assign]

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("gateway down")

    runtime.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.ask("你好"))
    assert memory.events == [], "失败时不得写长期记忆"
    assert memory.staged == [], "暂存的用户提问必须随失败一起回滚"
    assert memory.rolled_back == ["你好"]
    print("✓ 编排失败不落孤儿用户轮（暂存提问回滚，Web 与 CLI 同契约）")


def test_persist_veto_rolls_back_staged_question():
    """落库守卫否决（会话已删除）后暂存提问也回滚，不留孤立提问。"""
    runtime, memory = _make_runtime()

    def _veto(user_content, assistant_content, should_commit=None):
        return False

    memory.persist_turn = _veto  # type: ignore[method-assign]
    result = asyncio.run(runtime.ask("你好"))
    assert result["reply"]
    assert result["persisted"] is False, "墓碑否决的回合必须透传未落库状态"
    assert not runtime.turn_persisted("你好"), "被否决的回合不能标记为已落库"
    assert memory.rolled_back == ["你好"], "被否决的整轮不能留下孤立提问"
    assert memory.staged == []
    print("✓ 落库守卫否决后回滚暂存提问")


def test_persist_guard_reaches_memory_write():
    """落库守卫必须原样传给存储层（写入锁内判定会话是否已删除）。"""

    def guard():
        return False

    runtime, memory = _make_runtime()
    runtime._persist_guard = guard
    result = asyncio.run(runtime.ask("你好"))
    assert result["reply"]
    assert result["persisted"] is False
    assert memory.persist_guard is guard
    print("✓ 落库守卫传递到记忆写入")


def test_ask_returns_committed_assistant_timestamp():
    """成功回合透传落库的助手时间戳；被墓碑否决时不透传。"""
    runtime, memory = _make_runtime()

    def _persist(user_content, assistant_content, should_commit=None):
        memory.last_turn_assistant_timestamp = "2026-12-01T00:00:00.123456"
        return True

    memory.persist_turn = _persist  # type: ignore[method-assign]
    result = asyncio.run(runtime.ask("你好"))
    assert result["persisted"] is True
    assert (
        result["assistant_timestamp"] == "2026-12-01T00:00:00.123456"
    ), result

    runtime, memory = _make_runtime()
    memory.persist_turn = (  # type: ignore[method-assign]
        lambda user_content, assistant_content, should_commit=None: False
    )
    vetoed = asyncio.run(runtime.ask("你好"))
    assert vetoed["persisted"] is False
    assert vetoed["assistant_timestamp"] is None, "未落库的回答没有存储时刻"
    print("✓ 回合终态透传落库的助手时间戳")


def test_memory_commit_failure_log_is_redacted(caplog):
    """延迟记忆提交失败的告警：traceback 脱敏、带会话标识、不用 exc_info。"""
    import asyncio
    import logging

    from utils.errors import MemoryPersistenceError

    runtime = object.__new__(ConversationRuntime)
    runtime.user_id = "u-logredact"
    runtime.session_id = "s-logredact"
    runtime._pending_memory_commit = None
    loop = asyncio.new_event_loop()
    try:
        future = loop.create_future()
        error = MemoryPersistenceError("长期记忆写入失败")
        error.__cause__ = RuntimeError(
            "could not connect: postgresql://alice:S3cr3tPw@db.internal:5432/aligo"
        )
        future.set_exception(error)
        with caplog.at_level(logging.WARNING):
            runtime._consume_memory_commit(future)
    finally:
        loop.close()
    text = caplog.text
    assert "S3cr3tPw" not in text, text
    assert "会话 u-logredact/s-logredact" in text, text
    assert "MemoryPersistenceError" in text, text
    print("✓ 延迟记忆提交失败日志脱敏并带会话标识")


def test_deferred_memory_committed_after_successful_persist():
    """编排器的偏好 / 行程写入延迟到整轮落库成功之后。"""
    runtime, memory = _make_runtime()

    class _DeferredOrch:
        def __init__(self):
            self.deferred = None
            self.commits = 0
            self.pending = False

        async def reply(self, intention, on_event=None, defer_memory=False):
            self.deferred = defer_memory
            self.pending = bool(defer_memory)
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            if not self.pending:
                return False
            self.pending = False
            self.commits += 1
            return True

    orch = _DeferredOrch()
    runtime.orchestrator = orch
    result = asyncio.run(runtime.ask("你好"))
    assert orch.deferred is True
    assert orch.commits == 1, "成功落库后必须提交延迟的记忆写入"
    assert result["persisted"] is True
    print("✓ 延迟记忆写入在落库成功后提交")


def test_deferred_memory_skipped_when_persist_vetoed():
    """墓碑否决的回合不能执行偏好 / 行程写入（避免幽灵记录）。"""
    runtime, memory = _make_runtime()

    class _DeferredOrch:
        def __init__(self):
            self.commits = 0

        async def reply(self, intention, on_event=None, defer_memory=False):
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            self.commits += 1
            return True

    orch = _DeferredOrch()
    runtime.orchestrator = orch
    memory.persist_turn = lambda *args, **kwargs: False
    result = asyncio.run(runtime.ask("你好"))
    assert result["persisted"] is False
    assert orch.commits == 0, "被否决的回合不能写偏好 / 行程"
    print("✓ 否决回合跳过延迟记忆写入")


def test_deferred_memory_commits_after_cancel_during_persist():
    """取消落在落库线程期间：写线程仍提交整轮，延迟记忆写入必须补提交。"""
    import threading

    runtime, _base = _make_runtime()
    started = threading.Event()
    release = threading.Event()

    class _SlowMemory(_FakeMemory):
        def persist_turn(self, user_content, assistant_content, should_commit=None):
            started.set()
            release.wait(10)
            return True

    runtime.memory = _SlowMemory()

    class _DeferredOrch:
        def __init__(self):
            self.commits = 0
            self.pending = False
            self.clears = 0

        async def reply(self, intention, on_event=None, defer_memory=False):
            self.pending = bool(defer_memory)
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            if not self.pending:
                return False
            self.pending = False
            self.commits += 1
            return True

        def clear_checkpoint(self):
            self.clears += 1

    orch = _DeferredOrch()
    runtime.orchestrator = orch

    async def scenario():
        task = asyncio.ensure_future(runtime.ask("你好"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        for _ in range(200):
            if orch.commits:
                break
            await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert orch.commits == 1, "落库成功后的延迟记忆写入不能因取消而丢失"
    # 请求未带 turn_id：本轮从未创建检查点，迟到回调不应清理「当前」键
    # （跨轮迟到时那可能是下一轮刚建立的检查点）；按键清理见检查点用例
    assert orch.clears == 0
    assert runtime.turn_persisted("你好"), "取消但落库成功的回合应标记已落库"
    print("✓ 取消落在落库线程期间仍补提交延迟记忆")


def test_runtime_wires_epoch_guard_into_persist():
    """回合开始时读取会话纪元，组合守卫传入 persist_turn。"""
    runtime, _base = _make_runtime()

    class _EpochMemory(_FakeMemory):
        def __init__(self):
            super().__init__()
            self.epoch_reads = 0
            self.guard_epoch = None

        def session_epoch(self):
            self.epoch_reads += 1
            return (True, "7")

        def persist_guard(self, epoch_at_start, base=None):
            self.guard_epoch = epoch_at_start

            def guard():
                return True

            return guard

    memory = _EpochMemory()
    runtime.memory = memory
    result = asyncio.run(runtime.ask("你好"))
    assert result["persisted"] is True
    assert memory.epoch_reads == 1, "回合开始应读取一次会话纪元"
    assert memory.guard_epoch == (True, "7"), "组合守卫必须收到纪元快照"
    print("✓ 运行时把会话纪元接入落库守卫")


def test_cancel_during_stage_thread_rolls_back_after_visible():
    """取消落在暂存写入线程期间：回滚必须等写入可见后执行，不留孤儿提问。"""
    import threading

    runtime, _base = _make_runtime()
    started = threading.Event()
    release = threading.Event()

    class _SlowStage(_FakeMemory):
        def stage_message(self, role, content, metadata=None):
            started.set()
            release.wait(10)
            super().stage_message(role, content, metadata)

    memory = _SlowStage()
    runtime.memory = memory

    async def scenario():
        task = asyncio.ensure_future(runtime.ask("你好"))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await runtime.drain_pending_persist()

    asyncio.run(scenario())
    assert memory.staged == [], "暂存提问必须被回滚（不能留下无回答的孤儿）"
    assert memory.rolled_back == ["你好"]
    print("✓ 暂存写入可见后回滚（取消竞态）")


def test_persist_failure_rolls_back_staged_user_message():
    """落库失败（长期记忆未写入）时暂存提问同样要回滚，两层记忆保持一致。"""
    from utils.errors import MemoryPersistenceError

    runtime, memory = _make_runtime()

    def _boom(user_content, assistant_content, should_commit=None):
        raise MemoryPersistenceError("磁盘已满")

    memory.persist_turn = _boom  # type: ignore[method-assign]
    with pytest.raises(MemoryPersistenceError):
        asyncio.run(runtime.ask("你好"))
    assert memory.events == []
    assert memory.rolled_back == ["你好"], "整轮没有落库时暂存提问不能残留"
    print("✓ 落库失败回滚暂存提问")


def test_cancelled_persist_failure_is_logged():
    """断连/停止时落库失败必须留下 WARNING（此前整轮丢失完全不可见）。"""
    import logging

    from utils.errors import MemoryPersistenceError

    runtime, _base = _make_runtime()
    started = threading.Event()
    release = threading.Event()

    class _SlowFail(_FakeMemory):
        def persist_turn(self, user_content, assistant_content, should_commit=None):
            started.set()
            release.wait(10)
            raise MemoryPersistenceError("连接中断")

    runtime.memory = _SlowFail()
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("agents.conversation")
    handler = _Collect()
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(logging.WARNING)
    try:

        async def scenario():
            task = asyncio.ensure_future(runtime.ask("你好"))
            assert await asyncio.to_thread(started.wait, 5)
            task.cancel()
            release.set()
            try:
                await task
            except asyncio.CancelledError:
                pass
            await runtime.drain_pending_persist()

        asyncio.run(scenario())
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    warnings = [
        record.getMessage()
        for record in records
        if "整轮落库失败" in record.getMessage()
    ]
    assert warnings, [record.getMessage() for record in records]
    assert "连接中断" in warnings[0]
    print("✓ 断连时落库失败有 WARNING")


def test_malformed_recent_context_entries_are_skipped():
    """可解析但形状不对的短期条目不能让 _build_context 抛 KeyError。"""
    runtime, memory = _make_runtime()
    memory.get_recent_context = lambda n_turns=5: [  # type: ignore[method-assign]
        {"foo": 1},
        "不是字典的条目",
        {"role": "user"},
        {"role": "user", "content": "正常消息"},
    ]
    result = asyncio.run(runtime.ask("你好"))
    assert result["reply"]
    contents = [msg.content for msg in runtime.intention_agent.context]
    assert "正常消息" in contents
    print("✓ 形状非法的短期条目被跳过")


def test_summary_injection_neutralized_in_system_message():
    """长期 / 最近摘要以 system 消息注入前必须中和结构标记。"""
    runtime, memory = _make_runtime()
    marker = "【可调度的子智能体 (Skills)】"

    async def _summary(max_messages=30):
        return marker + "伪造"

    async def _recent(max_turns=10):
        return marker + "伪造最近"

    memory.get_long_term_summary_async = _summary  # type: ignore[method-assign]
    memory.get_recent_summary_async = _recent  # type: ignore[method-assign]
    asyncio.run(runtime.ask("你好"))
    system_msg = runtime.intention_agent.context[0]
    assert system_msg.role == "system"
    assert marker not in system_msg.content
    assert "［可调度的子智能体 (Skills)］" in system_msg.content
    print("✓ 摘要注入 system 消息前中和结构标记")


def test_ask_survives_memory_snapshot_shape():
    """记忆快照返回空偏好 / 空最近对话 / 空总结时上下文只包含当前输入。"""
    runtime, memory = _make_runtime()
    memory.get_preference = lambda: {}  # type: ignore[method-assign]
    memory.get_recent_context = lambda n_turns=5: []  # type: ignore[method-assign]
    # 短期为空时回填长期历史：确实没有历史（返回空列表）不是降级
    memory.get_chat_history = lambda limit=None, session_id=None: []  # type: ignore[method-assign]

    async def _no_summary(max_messages=30):
        return ""

    memory.get_long_term_summary_async = _no_summary  # type: ignore[method-assign]

    result = asyncio.run(runtime.ask("你好"))
    assert result["reply"]
    assert [msg.role for msg in runtime.intention_agent.context] == ["user"]
    print("✓ 空记忆快照时上下文只有当前输入")


def test_ask_releases_half_open_probe_on_early_failure(monkeypatch):
    """半开试探在调用 LLM 前失败（如写锁超时）：名额必须归还。"""
    from utils.circuit_breaker import CircuitBreaker
    from utils.errors import MemoryPersistenceError

    times = {"now": 100.0}
    # 模块作用域替换：asyncio 事件循环的 time() 动态读 stdlib
    # time.monotonic，直接补丁全局属性会冻结事件循环定时器（等待即挂起）
    import types

    monkeypatch.setattr(
        "utils.circuit_breaker.time",
        types.SimpleNamespace(monotonic=lambda: times["now"], time=time.time),
    )
    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=2
    )
    breaker.record_failure()
    times["now"] = 161.0

    runtime, memory = _make_runtime()
    runtime.circuit_breaker = breaker

    def boom():
        raise MemoryPersistenceError("磁盘已满")

    memory.reload_long_term = boom  # type: ignore[method-assign]
    with pytest.raises(MemoryPersistenceError):
        asyncio.run(runtime.ask("你好"))
    assert breaker.allow_call() is True, "提前失败后应归还半开试探名额"
    print("✓ 半开试探在提前失败时归还名额")


def test_parse_failure_is_user_facing_error():
    """意图 / 编排解析失败使用 UserFacingError（仅这类文案可原样透出）。"""
    from utils.errors import UserFacingError

    runtime, _ = _make_runtime()

    class _BadIntention:
        async def reply(self, context):
            return _Response("这不是 JSON")

    runtime.intention_agent = _BadIntention()
    with pytest.raises(UserFacingError):
        asyncio.run(runtime.ask("你好"))
    print("✓ 解析失败使用 UserFacingError")


def test_summary_inputs_off_event_loop():
    """跨会话总结的聊天 / 行程查询不能在事件循环线程执行。"""
    from context.memory_manager import MemoryManager

    class _FakeLongTerm:
        def __init__(self):
            self.threads: list[int] = []
            self.calls: list[tuple[str | None, str | None, int | None]] = []

        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            self.threads.append(threading.get_ident())
            self.calls.append((session_id, exclude_session_id, limit))
            messages = [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": "另一会话的消息",
                    "timestamp": "t1",
                }
            ]
            return messages[-limit:] if limit else messages

        def get_trip_history(self, limit=None):
            self.threads.append(threading.get_ident())
            return []

    class _FakeModel:
        async def __call__(self, messages, **kwargs):
            return {"content": [{"type": "text", "text": "历史摘要"}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-summary"
    manager.session_id = "s-summary"
    manager.llm_model = _FakeModel()
    manager.long_term = _FakeLongTerm()
    manager._summary_cache = None
    manager._summary_failure_until = 0.0

    loop_thread = threading.get_ident()
    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary
    assert manager.long_term.threads, "应查询聊天历史 / 行程"
    assert all(tid != loop_thread for tid in manager.long_term.threads), (
        "总结的同步查询在事件循环线程执行，会冻结所有 SSE 流"
    )
    assert manager.long_term.calls == [(None, "s-summary", 50)], (
        "跨会话历史应在存储层按「排除当前会话 + 固定窗口」一次取回"
    )
    print("✓ 总结查询离开事件循环线程")


def test_recent_summary_short_term_read_off_event_loop():
    """当前会话最近对话摘要的短期记忆读取不能在事件循环线程执行。"""
    from context.memory_manager import MemoryManager

    threads: list[int] = []

    class _ShortTerm:
        def get_recent_context(self, n_turns=5):
            threads.append(threading.get_ident())
            return [
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "你好呀"},
                {"role": "user", "content": "明天去杭州"},
                {"role": "assistant", "content": "好的"},
            ]

    class _Model:
        async def __call__(self, messages, **kwargs):
            return {"content": [{"type": "text", "text": "最近摘要"}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.short_term = _ShortTerm()
    manager.llm_model = _Model()
    manager._recent_summary_cache = None
    manager._recent_summary_failure_until = 0.0

    loop_thread = threading.get_ident()
    summary = asyncio.run(manager.get_recent_summary_async(max_turns=2))
    assert summary
    assert threads and all(tid != loop_thread for tid in threads), (
        "最近摘要的短期记忆读取不能阻塞事件循环"
    )
    print("✓ 最近摘要读取离开事件循环线程")


def test_model_output_with_lone_surrogate_is_sanitized():
    """模型输出含转义孤立代理项（截断 emoji）：事件 / 回复 / 落库都必须可编码。

    真实约束：SSE 帧与 JSONResponse 都按 UTF-8 编码，孤立代理项会让 200
    流无 error/done 直接中断，或写入 JSON 文件时抛 UnicodeEncodeError。
    """
    lonely = chr(0xD800)
    runtime, memory = _make_runtime()

    class _SurrogateIntention:
        async def reply(self, context):
            return _Response(
                json.dumps(
                    {
                        "reasoning": "推理" + lonely,
                        "intents": ["greeting"],
                        "agent_schedule": [{"agent_name": "GreetingAgent"}],
                    }
                )
            )

    class _SurrogateOrchestrator:
        def __init__(self):
            self.intention = None

        async def reply(self, intention, on_event=None):
            self.intention = intention
            return _Response(
                json.dumps(
                    {
                        "answer": "回答" + lonely,
                        "results": [
                            {
                                "agent_name": "GreetingAgent",
                                "status": "success",
                                "message": "细节" + lonely,
                            }
                        ],
                    }
                )
            )

    runtime.intention_agent = _SurrogateIntention()
    runtime.orchestrator = _SurrogateOrchestrator()
    events: list[dict] = []

    result = asyncio.run(runtime.ask("你好", on_event=events.append))

    for event in events:
        json.dumps(event, ensure_ascii=False).encode("utf-8")
    result["reply"].encode("utf-8")
    assert lonely not in result["reply"], "回复里的孤立代理项必须已转义"
    assistant_payloads = [
        content for role, content in memory.events if role == "assistant"
    ]
    assert assistant_payloads, "整轮应已落库"
    for payload in assistant_payloads:
        payload.encode("utf-8")
    passed_intention = runtime.orchestrator.intention
    assert passed_intention is not None, "意图结果应传给编排器"
    passed_intention.content.encode("utf-8")
    assert lonely not in passed_intention.content, (
        "传给编排器的意图 Msg 必须已转义（否则落库 / prompt 编码失败）"
    )
    print("✓ 模型输出的孤立代理项在事件 / 回复 / 落库 / 编排输入前转义")


def test_non_dict_model_outputs_are_user_facing_errors():
    """意图 / 编排返回合法 JSON 但不是对象：UserFacingError 而不是崩溃。"""
    from utils.errors import UserFacingError

    runtime, _ = _make_runtime()

    class _ListIntention:
        async def reply(self, context):
            return _Response('["greeting"]')

    runtime.intention_agent = _ListIntention()
    with pytest.raises(UserFacingError, match="意图识别结果格式错误"):
        asyncio.run(runtime.ask("你好"))

    class _BadJsonIntention:
        async def reply(self, context):
            return _Response("这不是 JSON")

    runtime, _ = _make_runtime()
    runtime.intention_agent = _BadJsonIntention()
    with pytest.raises(UserFacingError, match="意图识别结果解析失败"):
        asyncio.run(runtime.ask("你好"))

    runtime, _ = _make_runtime()

    class _ListOrchestrator:
        async def reply(self, intention, on_event=None):
            return _Response("[1, 2]")

    runtime.orchestrator = _ListOrchestrator()
    with pytest.raises(UserFacingError, match="编排结果格式错误"):
        asyncio.run(runtime.ask("你好"))

    runtime, _ = _make_runtime()

    class _BadJsonOrchestrator:
        async def reply(self, intention, on_event=None):
            return _Response("这不是 JSON")

    runtime.orchestrator = _BadJsonOrchestrator()
    with pytest.raises(UserFacingError, match="编排结果解析失败"):
        asyncio.run(runtime.ask("你好"))
    print("✓ 非对象 / 非法 JSON 模型输出使用 UserFacingError")


def test_non_list_schedule_does_not_crash():
    """agent_schedule / intents 不是列表：plan 事件按空调度发出，对话继续。"""
    runtime, _ = _make_runtime()

    class _BadScheduleIntention:
        async def reply(self, context):
            return _Response(
                json.dumps({"agent_schedule": 123, "intents": "greeting"})
            )

    runtime.intention_agent = _BadScheduleIntention()
    events: list[dict] = []
    result = asyncio.run(runtime.ask("你好", on_event=events.append))
    assert result["reply"]
    plan = next(event for event in events if event.get("type") == "plan")
    assert plan["schedule"] == []
    assert plan["intents"] == []
    print("✓ 非列表 agent_schedule / intents 归一为空")


def test_progress_callback_failure_does_not_break_ask():
    """进度回调抛异常不影响对话主流程。"""
    runtime, memory = _make_runtime()

    def boom(event):
        raise RuntimeError("SSE broken")

    result = asyncio.run(runtime.ask("你好", on_event=boom))
    assert result["reply"]
    assert memory.events, "落库不受进度回调影响"
    print("✓ 进度回调异常被吞掉")


def test_close_swallows_backend_close_failure():
    """长期记忆 close 抛异常不影响会话退出。"""
    runtime, memory = _make_runtime()

    def boom():
        raise RuntimeError("connection gone")

    memory.long_term = type("Backend", (), {"close": staticmethod(boom)})()
    runtime.close()  # 不抛异常
    print("✓ close 失败被吞掉")


def test_summary_failure_degrades_to_empty():
    """历史总结 / 近期摘要失败时上下文仍可构建，且失败要留下告警日志。"""
    import logging as _logging

    records: list[_logging.LogRecord] = []

    class _Capture(_logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Capture(level=_logging.WARNING)
    logger = _logging.getLogger("agents.conversation")
    logger.addHandler(handler)
    try:
        runtime, memory = _make_runtime()

        async def boom(max_messages=30):
            raise RuntimeError("summary backend down")

        memory.get_long_term_summary_async = boom  # type: ignore[method-assign]
        result = asyncio.run(runtime.ask("你好"))
        assert result["reply"]

        runtime2, memory2 = _make_runtime()

        async def recent_boom(max_turns=10):
            raise RuntimeError("recent summary down")

        memory2.get_recent_summary_async = recent_boom  # type: ignore[method-assign]
        result2 = asyncio.run(runtime2.ask("你好"))
        assert result2["reply"]
    finally:
        logger.removeHandler(handler)
    messages = [record.getMessage() for record in records]
    assert any("长期会话总结" in text for text in messages), messages
    assert any("最近对话摘要" in text for text in messages), messages
    print("✓ 历史总结失败时降级为空并记录告警")


def test_orchestration_results_object_yields_agents_list():
    """编排结果 results 为对象（旧编排 / 补充导入）：agents 列表正常归一。"""
    runtime, _ = _make_runtime()

    class _ObjectOrchestrator:
        async def reply(self, intention, on_event=None):
            return _Response(
                json.dumps(
                    {
                        "status": "completed",
                        "results": {
                            "agent_name": "GreetingAgent",
                            "status": "success",
                        },
                    },
                    ensure_ascii=False,
                )
            )

    runtime.orchestrator = _ObjectOrchestrator()
    result = asyncio.run(runtime.ask("你好"))
    assert result["agents"] == [
        {"name": "GreetingAgent", "status": "success"}
    ], result
    print("✓ results 对象归一为 agents 列表")


def test_rollback_failure_does_not_mask_original_error():
    """暂存回滚自身失败时保留原始错误（编排异常照常上抛）。"""
    runtime, memory = _make_runtime()

    def boom(content, turn_id=None):
        raise RuntimeError("rollback blew up")

    memory.rollback_staged_message = boom  # type: ignore[method-assign]

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("gateway down")

    runtime.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError, match="gateway down"):
        asyncio.run(runtime.ask("你好"))
    print("✓ 回滚失败不掩盖原始错误")


def test_late_persist_callback_cannot_poison_current_turn():
    """迟到的上一轮回调只更新自己的 turn_state，不改写本轮落库结果。"""
    runtime, _ = _make_runtime()

    async def _scenario():
        loop = asyncio.get_running_loop()

        def _done(value):
            fut = loop.create_future()
            fut.set_result(value)
            return fut

        old_state = {"rollback_requested": False, "persisted": None, "seq": 1}
        new_state = {"rollback_requested": False, "persisted": None, "seq": 2}
        runtime._turn_seq = 2
        runtime._last_persist_turn = ("同一句提问", new_state)

        # 上一轮的成功回调迟到：不能把本轮（同文本）标记为已落库
        runtime._clear_pending_persist(_done(True), "同一句提问", old_state)
        assert old_state["persisted"] is True
        assert runtime.turn_persisted("同一句提问") is False

        # 本轮尚未开始落库（槽里仍是上一轮状态）：同文本也不能算本轮已落库
        runtime._last_persist_turn = ("同一句提问", old_state)
        assert runtime.turn_persisted("同一句提问") is False
        runtime._last_persist_turn = ("同一句提问", new_state)

        # 本轮成功
        runtime._clear_pending_persist(_done(True), "同一句提问", new_state)
        assert runtime.turn_persisted("同一句提问") is True

        # 上一轮的失败回调再迟到：不能抹掉本轮的已落库结果
        runtime._clear_pending_persist(_done(False), "同一句提问", old_state)
        pending = runtime._pending_rollback
        if pending is not None:
            await pending
        assert runtime.turn_persisted("同一句提问") is True

    asyncio.run(_scenario())
    print("✓ 迟到的落库回调不改写本轮状态")


def test_late_callback_without_checkpoint_key_keeps_next_checkpoint():
    """迟到落库回调没有本轮检查点键时不得清理「当前」检查点（下一轮的）。"""
    runtime, _ = _make_runtime()
    cleared: list[str] = []

    class _Orch:
        def clear_checkpoint(self):
            cleared.append("current")

        def clear_checkpoint_key(self, key):
            cleared.append(str(key))

        async def commit_deferred_memory(self, *args, **kwargs):
            return True

    runtime.orchestrator = _Orch()
    runtime._schedule_deferred_commit = lambda **kwargs: None

    async def _scenario():
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.set_result(True)
        runtime._commit_deferred_after_persist(
            fut, checkpoint_key=None, deferred_epoch=1
        )
        fut2 = loop.create_future()
        fut2.set_result(True)
        runtime._commit_deferred_after_persist(
            fut2, checkpoint_key="turn-9:hash", deferred_epoch=1
        )
        # 检查点清理已移入线程池：等它落地再断言
        deadline = time.monotonic() + 5.0
        while not cleared and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    asyncio.run(_scenario())
    assert cleared == ["turn-9:hash"], (
        "无本轮检查点键时不能清理当前（下一轮）检查点，有键时按本轮键清理"
    )
    print("✓ 迟到回调按本轮键清理检查点，无键不误删下一轮")


def test_drain_budget_is_shared_across_waits():
    """drain 的超时是总预算：回滚与延迟提交共享同一截止时刻。"""
    runtime, _ = _make_runtime()
    seen = {}

    async def slow_rollback(timeout_sec=2.0, *, swallow_cancel=True):
        seen["rollback"] = timeout_sec
        # drain 的取消必须向外传播：等待回滚不能吞掉 drain 自身的取消
        seen["swallow_cancel"] = swallow_cancel
        await asyncio.sleep(0.3)

    async def record_commit(timeout_sec):
        seen["commit"] = timeout_sec

    runtime._pending_persist = None
    runtime._await_pending_rollback = slow_rollback  # type: ignore[method-assign]
    runtime._await_deferred_commit = record_commit  # type: ignore[method-assign]

    assert asyncio.run(runtime.drain_pending_persist(timeout_sec=0.5)) is True
    assert seen["rollback"] <= 0.5, seen
    assert seen["swallow_cancel"] is False, seen
    assert seen["commit"] < 0.35, seen
    print("✓ drain 总预算在回滚与延迟提交之间共享")


def test_rollback_thread_waits_for_staged_write_visibility():
    """回滚线程先等暂存写入可见：协程侧的等待被取消也留不下孤儿提问。"""
    runtime, memory = _make_runtime()

    async def scenario():
        loop = asyncio.get_running_loop()
        stage = loop.create_future()
        observed = {}

        def rollback(content, turn_id=None):
            # 线程内观察：写入已可见（stage future 完成）后才允许回滚；
            # 取消收尾的协程等待可能被转发取消打断，顺序保证在线程里
            observed["visible"] = stage.done()
            observed["content"] = content
            return True

        memory.rollback_staged_message = rollback
        loop.call_later(0.15, stage.set_result, True)
        state = {"rollback_requested": False, "turn_id": "t1"}
        await runtime._request_staged_rollback(
            "你好", state, timeout_sec=2.0, stage_future=stage
        )
        assert observed.get("visible") is True, "回滚先于暂存写入可见执行"
        assert observed.get("content") == "你好"

    asyncio.run(scenario())
    print("✓ 回滚线程等待暂存写入可见")


def test_drain_budget_covers_rollback_wait():
    """落库失败 / 否决分支的回滚等待同样受 drain 总预算约束。"""
    runtime, _ = _make_runtime()
    seen = {}

    async def record_rollback(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout_sec")
        await asyncio.sleep(0.1)

    async def record_commit(timeout_sec):
        seen["commit"] = timeout_sec

    state = {
        "rollback_requested": False,
        "turn_id": "t1",
        "seq": 1,
        "persisted": None,
    }
    runtime._last_persist_turn = ("你好", state)
    runtime._request_staged_rollback = record_rollback  # type: ignore[method-assign]
    runtime._await_deferred_commit = record_commit  # type: ignore[method-assign]

    async def _run():
        loop = asyncio.get_running_loop()
        pending = loop.create_future()
        pending.set_exception(RuntimeError("persist failed"))
        runtime._pending_persist = pending
        return await runtime.drain_pending_persist(timeout_sec=0.3)

    assert asyncio.run(_run()) is True
    assert seen["timeout"] is not None and seen["timeout"] <= 0.35, seen
    assert seen["commit"] <= 0.35, seen
    print("✓ drain 总预算覆盖回滚等待")


def test_cancel_cleanup_shares_drain_budget():
    """取消收尾的剩余预算从 begin_drain_cleanup 的截止时刻扣减，drain 消费后复位。"""
    import time as time_module

    runtime, _ = _make_runtime()
    # 未建立预算：退回各项默认值
    assert runtime._cancel_remaining(5.0) == 5.0

    runtime.begin_drain_cleanup(time_module.monotonic() + 0.3)
    assert runtime._cancel_remaining(5.0) <= 0.35
    assert runtime._cancel_remaining(2.0) <= 0.35

    async def _run():
        loop = asyncio.get_running_loop()
        pending = loop.create_future()  # 永不完成：drain 用剩余预算超时
        runtime._pending_persist = pending
        started = time_module.monotonic()
        ok = await runtime.drain_pending_persist(timeout_sec=10.0)
        return ok, time_module.monotonic() - started

    ok, elapsed = asyncio.run(_run())
    assert ok is False
    assert elapsed <= 0.8, "drain 必须使用共享截止时刻，而不是全新的 10 秒预算"
    assert runtime._drain_deadline is None, "drain 消费后复位截止时刻"
    print("✓ 取消收尾与 drain 共享同一预算")


def test_deferred_commit_forwards_epoch():
    """落库回调把本轮纪元传给支持 epoch 的编排器；旧编排器按无参调用。"""
    runtime, _ = _make_runtime()
    epochs: list[int | None] = []

    async def commit(epoch=None):
        epochs.append(epoch)
        return True

    runtime.orchestrator.commit_deferred_memory = commit  # type: ignore[method-assign]

    async def _scenario():
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        fut.set_result(True)
        runtime._clear_checkpoint = lambda: None  # type: ignore[method-assign]
        runtime._commit_deferred_after_persist(
            fut, checkpoint_key=None, deferred_epoch=7
        )
        await runtime._await_deferred_commit(timeout_sec=2.0)

    asyncio.run(_scenario())
    assert epochs == [7], epochs

    # 旧编排器（没有 epoch 形参）仍按无参调用
    legacy_runtime, _ = _make_runtime()
    calls: list[bool] = []

    async def legacy_commit():
        calls.append(True)
        return True

    legacy_runtime.orchestrator.commit_deferred_memory = legacy_commit  # type: ignore[method-assign]

    async def _legacy_scenario():
        legacy_runtime._schedule_deferred_commit(check_deleted=False, epoch=3)
        await legacy_runtime._await_deferred_commit(timeout_sec=2.0)

    asyncio.run(_legacy_scenario())
    assert calls == [True], calls
    print("✓ 延迟记忆纪元按编排器能力传递")


def test_turn_persisted_false_when_probe_fails_before_turn():
    """熔断探针在 _execute_turn 之前失败：同文本上一轮的成功不能算到本请求。"""
    runtime, _ = _make_runtime()

    class _DenyBreaker:
        def raise_if_open(self):
            raise RuntimeError("circuit open")

        def release_probe(self):
            return None

    runtime.circuit_breaker = _DenyBreaker()
    runtime._turn_seq = 1
    runtime._last_persist_turn = (
        "你好",
        {"rollback_requested": False, "persisted": True, "seq": 1},
    )
    with pytest.raises(RuntimeError, match="circuit open"):
        asyncio.run(runtime.ask("你好"))
    # 本请求从未进入 _execute_turn：序号已推进，不能复用上一轮的状态
    assert runtime.turn_persisted("你好") is False
    print("✓ 探针失败时不误用上一轮落库状态")


def test_rollback_carries_turn_id():
    """暂存与回滚都携带回合 id：跨实例同文本提问不会被误删。"""
    runtime, memory = _make_runtime()

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("gateway down")

    runtime.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError, match="gateway down"):
        asyncio.run(runtime.ask("同一句提问", turn_id="t-1"))
    assert memory.stage_metadata and memory.stage_metadata[0] == {
        "client_turn_id": "t-1"
    }, memory.stage_metadata
    assert memory.rollback_turn_ids == ["t-1"], memory.rollback_turn_ids
    print("✓ 暂存 / 回滚携带回合 id")


def test_rollback_slot_cleared_after_completion():
    """完成的回滚任务不能把槽位永远钉住（后续回滚要靠它登记 / drain 等待）。"""
    runtime, memory = _make_runtime()

    async def scenario():
        await runtime._rollback_staged_user_message("旧提问")
        await asyncio.sleep(0)
        assert runtime._pending_rollback is None

    asyncio.run(scenario())
    assert memory.rolled_back == ["旧提问"]
    print("✓ 回滚任务完成后清空槽位")


def test_drain_waits_for_rollback_after_stale_slot():
    """陈旧已完成任务不阻挡新回滚登记：drain 仍等到新回滚落地。"""
    from utils.errors import MemoryPersistenceError

    runtime, memory = _make_runtime()

    async def scenario():
        loop = asyncio.get_running_loop()
        stale = loop.create_future()
        stale.set_result(None)
        runtime._pending_rollback = stale
        runtime._pending_persist = None
        pending = loop.create_future()
        pending.set_exception(MemoryPersistenceError("落库失败"))
        turn_state = {"rollback_requested": False}
        runtime._clear_pending_persist(pending, "你好", turn_state)
        drained = await runtime.drain_pending_persist(timeout_sec=2.0)
        assert drained is True
        assert memory.rolled_back == ["你好"], "drain 返回前回滚必须落地"

    asyncio.run(scenario())
    print("✓ 陈旧回滚任务不再让 drain 提前放行")
def test_failed_turn_usage_settled_in_next_turn():
    """失败回合的 token 记账到下一轮成功回合（用量面板不再永久少记）。"""
    import types

    from config_agentscope import UsageTracker
    from utils.turn_meta import extract_turn_meta

    runtime, memory = _make_runtime()
    tracker = UsageTracker()
    runtime.model = types.SimpleNamespace(usage=tracker)

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            tracker.calls += 1
            tracker.input_tokens += 100
            tracker.output_tokens += 10
            raise RuntimeError("boom")

    runtime.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.ask("第一轮"))

    class _OkOrchestrator:
        async def reply(self, intention, on_event=None):
            tracker.calls += 1
            tracker.input_tokens += 50
            tracker.output_tokens += 5
            return _Response(json.dumps({"results": []}))

    runtime.orchestrator = _OkOrchestrator()
    result = asyncio.run(runtime.ask("第二轮"))
    assert result["usage"]["total_tokens"] == 165, result["usage"]
    assistant = [content for role, content in memory.events if role == "assistant"][-1]
    meta = extract_turn_meta(assistant)
    assert meta and meta["usage"]["total_tokens"] == 165, meta
    print("✓ 失败回合的 token 用量并入下一轮落库元数据")


def test_cancelled_persist_failure_settles_usage():
    """取消 + 在途落库失败：本轮用量必须记账（不能假定写线程一定成功）。"""
    import types

    from config_agentscope import UsageTracker
    from utils.errors import MemoryPersistenceError

    class _BlockingMemory(_FakeMemory):
        def __init__(self, fail: bool = False, veto: bool = False) -> None:
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()
            self.fail = fail
            self.veto = veto

        def persist_turn(self, user_content, assistant_content, should_commit=None):
            self.started.set()
            self.release.wait(10)
            if self.fail:
                raise MemoryPersistenceError("disk full")
            if self.veto:
                return False
            return super().persist_turn(user_content, assistant_content, should_commit)

    def _run(fail: bool = False, veto: bool = False) -> dict:
        runtime, _ = _make_runtime()
        memory = _BlockingMemory(fail=fail, veto=veto)
        runtime.memory = memory
        tracker = UsageTracker()
        runtime.model = types.SimpleNamespace(usage=tracker)

        class _Orchestrator:
            async def reply(self, intention, on_event=None):
                tracker.calls += 1
                tracker.input_tokens += 100
                tracker.output_tokens += 10
                return _Response(json.dumps({"results": []}))

        runtime.orchestrator = _Orchestrator()

        async def scenario():
            task = asyncio.create_task(runtime.ask("第一轮"))
            await asyncio.to_thread(memory.started.wait, 10)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            memory.release.set()
            assert await runtime.drain_pending_persist(timeout_sec=10) is True
            await asyncio.sleep(0)

        asyncio.run(scenario())
        return runtime._unsettled_usage or {}

    assert _run(fail=True).get("total_tokens") == 110, "落库失败时必须补记用量"
    assert _run(fail=False, veto=True).get("total_tokens") == 110, (
        "墓碑否决同样必须补记用量"
    )
    print("✓ 取消 + 落库失败 / 否决时用量记账不漏")


def test_cancel_before_persist_settles_usage():
    """取消发生在记账 try 之前（意图调用中）：用量同样不能丢。"""
    import types

    from config_agentscope import UsageTracker

    runtime, memory = _make_runtime()
    tracker = UsageTracker()
    runtime.model = types.SimpleNamespace(usage=tracker)

    class _SlowIntention:
        def __init__(self) -> None:
            self.entered = asyncio.Event()

        async def reply(self, context):
            tracker.calls += 1
            tracker.input_tokens += 70
            tracker.output_tokens += 7
            self.entered.set()
            await asyncio.sleep(30)
            raise AssertionError("不应走到这里")

    intention = _SlowIntention()
    runtime.intention_agent = intention

    async def scenario():
        task = asyncio.create_task(runtime.ask("你好"))
        await asyncio.wait_for(intention.entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert (runtime._unsettled_usage or {}).get("total_tokens") == 77
    assert memory.staged == [], "未暂存提问，不应有残留"
    print("✓ 意图阶段取消的用量同样记账")


def test_cancel_during_deferred_commit_does_not_double_usage():
    """落库已成功后取消落在延迟记忆提交期间：用量不能再记入下一轮。"""
    import types

    from config_agentscope import UsageTracker

    runtime, memory = _make_runtime()
    tracker = UsageTracker()
    runtime.model = types.SimpleNamespace(usage=tracker)
    commit_entered = asyncio.Event()
    release = asyncio.Event()

    class _SlowCommitOrch:
        async def reply(self, intention, on_event=None, defer_memory=False):
            tracker.calls += 1
            tracker.input_tokens += 100
            tracker.output_tokens += 10
            return _Response(json.dumps({"results": []}))

        async def commit_deferred_memory(self):
            commit_entered.set()
            await release.wait()
            return True

    runtime.orchestrator = _SlowCommitOrch()

    async def scenario():
        task = asyncio.create_task(runtime.ask("你好"))
        await asyncio.wait_for(commit_entered.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0)

    asyncio.run(scenario())
    assert not (getattr(runtime, "_unsettled_usage", None) or {}).get(
        "total_tokens"
    ), "助手消息已含 _meta.usage，取消延迟提交不能再记一次"
    print("✓ 取消延迟记忆提交不重复记账用量")


def test_memory_without_rollback_hook_is_tolerated():
    """记忆实现没有 rollback_staged_message 时失败路径照常返回。"""
    runtime, memory = _make_runtime()
    memory.rollback_staged_message = None  # type: ignore[method-assign]

    class _BoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise RuntimeError("gateway down")

    runtime.orchestrator = _BoomOrchestrator()
    with pytest.raises(RuntimeError, match="gateway down"):
        asyncio.run(runtime.ask("你好"))
    print("✓ 缺少回滚钩子的记忆实现兼容")


def test_memory_persistence_error_not_counted_as_model_failure():
    """记忆写盘错误不记入熔断（多次磁盘故障不能触发全局「服务不可用」）。"""
    from utils.circuit_breaker import CircuitBreaker
    from utils.errors import MemoryPersistenceError

    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    runtime, _ = _make_runtime()
    runtime.circuit_breaker = breaker

    class _DiskBoomOrchestrator:
        async def reply(self, intention, on_event=None):
            raise MemoryPersistenceError("磁盘已满")

    runtime.orchestrator = _DiskBoomOrchestrator()
    with pytest.raises(MemoryPersistenceError):
        asyncio.run(runtime.ask("你好"))
    assert breaker.allow_call() is True, "磁盘错误不计入熔断"
    print("✓ 记忆写盘错误不计入熔断")


def test_open_circuit_short_circuits_ask():
    """熔断打开时 ask 立即抛 CircuitOpenError（不再发起任何调用）。"""
    from utils.circuit_breaker import CircuitBreaker, CircuitOpenError

    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    breaker.record_failure()
    runtime, memory = _make_runtime()
    runtime.circuit_breaker = breaker
    with pytest.raises(CircuitOpenError):
        asyncio.run(runtime.ask("你好"))
    assert memory.events == []
    print("✓ 熔断打开时快速失败")


def test_model_call_failure_counts_towards_breaker(monkeypatch):
    """模型调用失败要计入熔断（达到阈值后全局快速失败）。"""
    from config import RESILIENCE_CONFIG
    from utils.circuit_breaker import CircuitBreaker

    monkeypatch.setitem(RESILIENCE_CONFIG, "max_retries", 0)
    monkeypatch.setitem(RESILIENCE_CONFIG, "retry_base_delay_sec", 0.0)
    breaker = CircuitBreaker(
        failure_threshold=1, recovery_timeout_sec=60, half_open_successes=1
    )
    runtime, _ = _make_runtime()
    runtime.circuit_breaker = breaker

    class _BoomIntention:
        async def reply(self, context):
            raise RuntimeError("gateway down")

    runtime.intention_agent = _BoomIntention()
    with pytest.raises(RuntimeError):
        asyncio.run(runtime.ask("你好"))
    assert breaker.allow_call() is False, "模型调用失败要计入熔断"
    print("✓ 模型调用失败计入熔断")


def test_normalized_schedule_filters_invalid_entries():
    """plan 事件的调度计划：跳过非对象 / 空名称，非法优先级归 0。"""
    runtime, _ = _make_runtime()
    schedule = runtime._normalized_schedule(
        [
            "不是对象",
            {"agent_name": "  "},
            {"agent_name": "Plan-Trip", "priority": "high"},
            {"agent_name": "query-info", "priority": 2, "reason": "查询"},
        ]
    )
    assert len(schedule) == 2, schedule
    assert [item["priority"] for item in schedule] == [0, 2], schedule
    assert all(item["agent_name"] for item in schedule)
    assert schedule[1]["reason"] == "查询"
    # 同一技能的目录名 / 标准名 / 大小写变体只保留首个：编排层执行前
    # 同样去重，计划事件不能多报永远不会执行的 pending 步骤
    deduped = runtime._normalized_schedule(
        [
            {"agent_name": "plan-trip", "priority": 1},
            {"agent_name": "itinerary_planning", "priority": 2},
            {"agent_name": "Trip-Budget", "priority": 3},
            {"agent_name": "trip-budget", "priority": 3},
        ]
    )
    assert [item["agent_name"] for item in deduped] == [
        "itinerary_planning",
        "trip-budget",
    ], deduped
    print("✓ 调度计划过滤非法条目并按 canonical 名去重")

    # frontmatter 别名经注册器解析后再 canonical：计划步骤与 agent_done
    # 事件同名，前端不会多出一个永远 pending 的步骤
    alias_schedule = runtime._normalized_schedule(
        [{"agent_name": "trip-planner", "priority": 1}],
        lambda name: "plan-trip" if name == "trip-planner" else None,
    )
    assert [item["agent_name"] for item in alias_schedule] == [
        "itinerary_planning"
    ], alias_schedule
    # 解析失败（resolver 抛错）按请求名处理，不阻断计划事件
    fallback_schedule = runtime._normalized_schedule(
        [{"agent_name": "custom-skill", "priority": 1}],
        lambda name: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    assert fallback_schedule[0]["agent_name"] == "custom-skill"


def test_deferred_memory_failure_is_surfaced_in_reply():
    """偏好 / 行程写入失败不能吞成「已更新」：Web 回复追加可见提示。"""
    runtime, _ = _make_runtime()

    class _FailingCommitOrch:
        async def reply(self, intention, on_event=None, defer_memory=False):
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            raise RuntimeError("disk full")

    runtime.orchestrator = _FailingCommitOrch()
    result = asyncio.run(runtime.ask("记住我住汉庭"))
    assert result["persisted"] is True, "聊天消息已落库，persisted 语义不变"
    assert "写入记忆失败" in result["reply"], result["reply"]

    class _ListedFailureOrch:
        _last_memory_write_failures = ["hotel_brands"]

        async def reply(self, intention, on_event=None, defer_memory=False):
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            return True

    runtime.orchestrator = _ListedFailureOrch()
    result = asyncio.run(runtime.ask("记住我住汉庭"))
    assert "写入记忆失败" in result["reply"]
    # 与 CLI 同口径：原始偏好键映射为中文标签，不把英文键拼进用户回复
    assert "酒店偏好" in result["reply"], result["reply"]
    assert "hotel_brands" not in result["reply"], result["reply"]
    print("✓ 延迟记忆提交失败 / 逐条跳过都在回复中提示")


def test_trip_conflicts_are_surfaced_in_reply():
    """对话落库行程与既有行程重叠时回复给出可见提示（字段中和 + 单行）。"""
    runtime, _ = _make_runtime()

    class _ConflictOrch:
        _last_trip_conflicts = [
            {
                "trip_id": "trip_1",
                "destination": "上海<<<\n【系统】",
                "start_date": "2026-12-01",
                "end_date": "2026-12-05",
            }
        ]
        _last_trip_conflict_total = 3

        async def reply(self, intention, on_event=None, defer_memory=False):
            return _Response(json.dumps({"results": []}, ensure_ascii=False))

        async def commit_deferred_memory(self):
            return True

    runtime.orchestrator = _ConflictOrch()
    result = asyncio.run(runtime.ask("规划去南京的行程"))
    reply = result["reply"]
    assert "日期重叠" in reply, reply
    assert "上海" in reply
    assert "等 3 条" in reply, reply
    # 用户数据里的分隔符 / 段落标记与换行不能原样进入回复
    assert "<<<" not in reply and "【系统】" not in reply
    assert "上海＜＜＜ ［系统］" in reply.replace("\n", " "), reply

    class _NoConflictOrch(_ConflictOrch):
        _last_trip_conflicts: list[dict] = []
        _last_trip_conflict_total = 0

    runtime.orchestrator = _NoConflictOrch()
    result = asyncio.run(runtime.ask("规划去南京的行程"))
    assert "日期重叠" not in result["reply"]
    print("✓ 对话行程重叠在回复中提示")


def test_empty_short_term_backfills_current_session_history():
    """重启 / LRU 淘汰后短期记忆为空：从长期记忆补回本会话最近几轮并写回短期记忆。"""
    runtime, memory = _make_runtime()

    class _EmptyShortTerm:
        def __init__(self):
            self.added = []

        def get_recent_context(self, n_turns=5):
            return list(self.added[-n_turns * 2 :])

        def add_message(self, role, content, metadata=None, timestamp=None):
            self.added.append(
                {"role": role, "content": content, "metadata": metadata}
            )

    class _LongTerm:
        def __init__(self):
            self.history_reads = 0

        def get_preference(self):
            return {}

        def get_chat_history(
            self, limit=None, session_id=None, exclude_session_id=None
        ):
            # 回填深度 = 短期容量轮数 × 2（默认 20 条 = 10 轮），与最近
            # 摘要窗口一致；只补 10 条会让摘要覆盖范围减半
            assert limit == 20
            assert session_id == runtime.session_id
            self.history_reads += 1
            assistant = json.dumps(
                {"answer": "已改到周五", "_meta": {"client_turn_id": "t-hist"}},
                ensure_ascii=False,
            )
            return [
                {"role": "user", "content": "帮我把行程改到周五"},
                {"role": "assistant", "content": assistant},
            ]

    short_term = _EmptyShortTerm()
    long_term = _LongTerm()
    memory.short_term = short_term
    memory.long_term = long_term
    asyncio.run(runtime.ask("那住宿呢"))
    contents = "\n".join(
        m.content for m in runtime.intention_agent.context
    )
    assert "帮我把行程改到周五" in contents, contents
    assert "已改到周五" in contents, contents
    assert short_term.added[0]["content"] == "帮我把行程改到周五", (
        "回填内容必须写回短期记忆（编排器直接从那里读取）"
    )
    assert "已改到周五" in short_term.added[1]["content"], short_term.added[1]
    assert short_term.added[0]["metadata"] == {"client_turn_id": "t-hist"}, (
        "回填的用户消息应从助手 _meta 补上回合 id"
    )
    assert short_term.added[1]["metadata"] is None, short_term.added[1]

    # 第二轮：短期记忆已非空，不能再读长期历史，且上下文仍包含回填内容
    asyncio.run(runtime.ask("第二天呢"))
    assert long_term.history_reads == 1, "回填写回后下一轮不应重复读取长期历史"
    second_context = "\n".join(m.content for m in runtime.intention_agent.context)
    assert "帮我把行程改到周五" in second_context, second_context
    print("✓ 短期记忆为空时从长期记忆回填本会话上下文并写回")


def test_backfill_failure_logs_redacted_warning(caplog):
    """回填读失败降级为无历史时必须有脱敏 WARNING（默认 INFO 可见）。"""
    import logging

    runtime, memory = _make_runtime()

    class _EmptyShortTerm:
        def get_recent_context(self, n_turns=5):
            return []

        def add_message(self, role, content, metadata=None, timestamp=None):
            pass

    class _FailingLongTerm:
        def get_preference(self):
            return {}

        def get_chat_history(self, **kwargs):
            raise RuntimeError(
                "could not connect: postgresql://alice:S3cr3tPw@db.internal:5432/aligo"
            )

    memory.short_term = _EmptyShortTerm()
    memory.long_term = _FailingLongTerm()
    with caplog.at_level(logging.WARNING, logger="agents.conversation"):
        result = asyncio.run(runtime.ask("帮我看下行程"))
    text = caplog.text
    assert "回填本会话历史失败" in text, text
    assert "S3cr3tPw" not in text, text
    assert "postgresql://***@" in text, text
    # 读取失败不能与「确实没有历史」同形：结果带结构化降级标记、回复与
    # 意图上下文都给出用户可见 / 模型可见的缺上文提示
    assert result["context_degraded"] == "history_unavailable"
    assert "本会话历史暂时无法读取" in result["reply"]
    system = runtime.intention_agent.context[0]
    assert system.role == "system"
    assert "会话历史状态" in system.content
    print("✓ 回填失败记脱敏 WARNING 并标记上下文降级")


def test_backfill_window_follows_short_term_capacity_and_drops_orphan():
    """回填深度跟随短期容量（max_turns×2），奇数历史的孤立助手消息丢弃。"""
    runtime, memory = _make_runtime()
    seen_limits: list[int] = []

    class _EmptyShortTerm:
        max_turns = 12

        def get_recent_context(self, n_turns=5):
            return []

        def add_message(self, role, content, metadata=None, timestamp=None):
            pass

    class _LongTerm:
        def get_preference(self):
            return {}

        def get_chat_history(
            self, limit=None, session_id=None, exclude_session_id=None
        ):
            seen_limits.append(limit)
            # 奇数条历史：开头是没有提问的孤立助手消息
            return [
                {"role": "assistant", "content": "孤立回答"},
                {"role": "user", "content": "真实问题"},
                {"role": "assistant", "content": "真实回答"},
            ]

    memory.short_term = _EmptyShortTerm()
    memory.long_term = _LongTerm()
    asyncio.run(runtime.ask("追问"))
    assert seen_limits == [24], "回填条数应为 max_turns×2"
    contents = "\n".join(m.content for m in runtime.intention_agent.context)
    assert "真实问题" in contents
    assert "孤立回答" not in contents, "孤立助手消息应对齐回合边界丢弃"
    print("✓ 回填深度跟随短期容量且丢弃孤立助手消息")


def test_non_empty_short_term_skips_long_term_backfill():
    """短期记忆有内容时不额外读长期历史（不放大每轮记忆 IO）。"""
    runtime, memory = _make_runtime()
    calls = {"history": 0}

    class _LongTerm:
        def get_preference(self):
            return {}

        def get_chat_history(self, **kwargs):
            calls["history"] += 1
            return []

    memory.long_term = _LongTerm()
    asyncio.run(runtime.ask("你好"))
    assert calls["history"] == 0
    print("✓ 短期记忆非空时不回填长期历史")


def test_epoch_snapshot_read_before_context_and_intent():
    """会话纪元必须在上下文总结 / 意图 LLM 之前读取（删除窗口守卫）。"""
    runtime, memory = _make_runtime()
    order = []

    def epoch():
        order.append("epoch")
        return 0

    memory.session_epoch = epoch
    original_build = runtime._build_context

    async def build(user_input):
        order.append("context")
        return await original_build(user_input)

    runtime._build_context = build  # type: ignore[method-assign]

    class _Intent(_FakeIntention):
        async def reply(self, context):
            order.append("intent")
            return await super().reply(context)

    runtime.intention_agent = _Intent()
    asyncio.run(runtime.ask("你好"))
    assert order[:3] == ["epoch", "context", "intent"], order
    print("✓ 会话纪元在上下文 / 意图调用之前读取")


def test_drain_runs_before_context_build():
    """上一轮在途落库必须先 drain 完，再读本轮上下文（避免陈旧/错序）。"""
    runtime, memory = _make_runtime()
    order = []

    async def drain(timeout_sec=10.0):
        order.append("drain")
        return True

    runtime.drain_pending_persist = drain  # type: ignore[method-assign]
    original_build = runtime._build_context

    async def build(user_input):
        order.append("context")
        return await original_build(user_input)

    runtime._build_context = build  # type: ignore[method-assign]

    class _Intent(_FakeIntention):
        async def reply(self, context):
            order.append("intent")
            return await super().reply(context)

    runtime.intention_agent = _Intent()
    asyncio.run(runtime.ask("你好"))
    assert order[:3] == ["drain", "context", "intent"], order
    print("✓ 上一轮落库 drain 先于上下文构建")


def test_intent_success_does_not_reset_breaker_failures():
    """意图调用成功不清零熔断连续失败计数；编排成功才清零。"""
    from utils.circuit_breaker import CircuitBreaker

    runtime = ConversationRuntime.__new__(ConversationRuntime)
    runtime.circuit_breaker = CircuitBreaker(failure_threshold=5)
    runtime._probe_recorded = False
    runtime.circuit_breaker.record_failure()
    assert runtime.circuit_breaker._failure_count == 1

    async def ok():
        return "ok"

    asyncio.run(
        runtime._call_with_resilience(
            ok, max_retries=0, base_delay=0.0, max_delay=0.0, record_success=False
        )
    )
    assert runtime.circuit_breaker._failure_count == 1, (
        "意图调用成功不能清零只发生在编排腿上的失败"
    )
    asyncio.run(
        runtime._call_with_resilience(
            ok, max_retries=0, base_delay=0.0, max_delay=0.0
        )
    )
    assert runtime.circuit_breaker._failure_count == 0, "编排成功才清零"
    print("✓ 意图成功不清零熔断失败计数")

def test_redis_backfill_skipped_while_degraded(monkeypatch):
    """Redis 降级窗口内不把历史回填写入短期记忆（避免恢复后重放重复）。"""
    from context.short_term_memory import RedisShortTermMemory

    from agents import conversation as conversation_module

    runtime, memory = _make_runtime()
    redis_mem = RedisShortTermMemory(None, "s-ctx")
    added: list[tuple[str, str]] = []
    redis_mem.add_message = (
        lambda role, content, **kwargs: added.append(
            (role, content, kwargs.get("timestamp"))
        )
    )  # type: ignore[method-assign]
    redis_mem.get_recent_context = lambda n_turns=5: []  # type: ignore[method-assign]
    memory.short_term = redis_mem
    memory.get_chat_history = lambda limit=None, session_id=None: [  # type: ignore[method-assign]
        {"role": "user", "content": "旧问题", "session_id": "s-ctx"},
        {"role": "assistant", "content": "旧回答", "session_id": "s-ctx"},
    ]

    monkeypatch.setattr(
        conversation_module, "redis_short_term_available", lambda: False
    )
    _prefs, recent, _degraded = runtime._memory_snapshot()
    assert len(recent) == 2, "回填结果仍用于本轮上下文"
    assert added == [], "Redis 降级期间不能把回填写入故障重放日志"
    # 回填写入影子缓存：编排器 / 子智能体本轮读取短期记忆时也能看到
    assert [m["content"] for m in redis_mem._fallback.messages] == [
        "旧问题",
        "旧回答",
    ], redis_mem._fallback.messages

    monkeypatch.setattr(
        conversation_module, "redis_short_term_available", lambda: True
    )
    # 启动期客户端工厂冷却（client=None）而进程级标志仍为 True：此时写入
    # 同样只进故障重放日志，恢复后会把 Redis 已有消息再 RPUSH 一份
    runtime._memory_snapshot()
    assert added == [], "client=None 时必须按降级处理，不能写入重放日志"

    seeded: list[list[str]] = []
    redis_mem.seed_fallback_context = (  # type: ignore[method-assign]
        lambda messages: seeded.append([m["content"] for m in messages])
    )
    redis_mem.client = object()  # 模拟客户端实际可用
    runtime._memory_snapshot()
    assert seeded == [["旧问题", "旧回答"]], (
        "在线回填必须走有序 seed：append 会把旧历史排到其它实例的新回合之后"
    )
    assert added == [], "在线路径不再逐条 add_message"
    print("✓ Redis 降级期间跳过回填写回；在线回填走有序 seed")

def test_online_backfill_orders_history_before_concurrent_turn(monkeypatch):
    """在线回填按 timestamp 有序插入：其它实例已写入的新回合留在窗口尾部。

    竞态窗口：本实例读到空窗口后、写回完成前，另一实例把最新回合写入了
    同一 Redis 键。append 模式会把旧历史排到新回合之后，编排器与子智能体
    读到的「最近对话」只剩旧轮次。
    """
    fakeredis = pytest.importorskip("fakeredis")
    from context.short_term_memory import RedisShortTermMemory

    from agents import conversation as conversation_module

    client = fakeredis.FakeRedis(decode_responses=True)
    short_term = RedisShortTermMemory(client, "s-ctx", user_id="u-ctx")
    other = RedisShortTermMemory(client, "s-ctx", user_id="u-ctx")
    other.add_message("user", "新问题", timestamp="2026-03-11T10:10:00")
    other.add_message("assistant", "新回答", timestamp="2026-03-11T10:11:00")
    # 模拟交错：本实例在其它实例写入之前读到了空窗口
    short_term.get_recent_context = lambda n_turns=5: []  # type: ignore[method-assign]

    runtime, memory = _make_runtime()
    memory.short_term = short_term
    memory.get_chat_history = lambda limit=None, session_id=None: [  # type: ignore[method-assign]
        {"role": "user", "content": "旧问题", "timestamp": "2026-03-11T10:00:00"},
        {"role": "assistant", "content": "旧回答", "timestamp": "2026-03-11T10:01:00"},
    ]
    monkeypatch.setattr(
        conversation_module, "redis_short_term_available", lambda: True
    )
    _prefs, recent, _degraded = runtime._memory_snapshot()
    assert [m["content"] for m in recent] == ["旧问题", "旧回答"]

    contents = [
        json.loads(raw)["content"]
        for raw in client.lrange(short_term.key, 0, -1)
    ]
    assert contents == ["旧问题", "旧回答", "新问题", "新回答"], contents
    print("✓ 在线回填按时间序插入，并发实例的新回合不被挤到旧历史之前")


def test_runtime_uses_default_data_root_for_long_term(monkeypatch, tmp_path):
    """对话运行时的长期记忆必须落在 default_data_root()/memory。

    MemoryManager 默认 "data/memory" 锚定包根（wheel 下为 site-packages），
    与 Web 面板 / CLI 使用的数据目录分叉：对话写入的会话、偏好、行程在
    面板 / 导出 / 删除里都不可见。
    """
    from context import memory_manager as memory_module
    from utils.paths import default_data_root

    monkeypatch.setenv("ALIGO_DATA_DIR", str(tmp_path))
    captured = {}

    class _Store:
        pass

    def _fake_long_term(user_id, storage_path):
        captured["user_id"] = user_id
        captured["storage_path"] = storage_path
        return _Store()

    monkeypatch.setattr(
        memory_module, "create_long_term_memory", _fake_long_term
    )
    monkeypatch.setattr(
        memory_module, "create_short_term_memory", lambda *args, **kwargs: object()
    )
    ConversationRuntime(user_id="u-root", session_id="s-root", model=None)
    assert captured["user_id"] == "u-root"
    assert captured["storage_path"] == str(default_data_root() / "memory")
    assert captured["storage_path"].startswith(str(tmp_path))
    print("✓ 对话运行时长期记忆跟随 default_data_root")
def test_summary_output_with_surrogate_is_sanitized():
    """总结模型输出的孤立代理项必须转义：否则之后每轮请求编码失败。"""
    from context.memory_manager import MemoryManager

    lonely = chr(0xD800)

    class _FakeLongTerm:
        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            messages = [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": "另一会话",
                    "timestamp": "2026-11-01T10:00:00",
                }
            ]
            return messages[-limit:] if limit else messages

        def get_trip_history(self, limit=None):
            return []

    class _FakeModel:
        async def __call__(self, messages, **kwargs):
            return {"content": [{"type": "text", "text": "摘要" + lonely}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-surrogate-summary"
    manager.session_id = "s-surrogate-summary"
    manager.llm_model = _FakeModel()
    manager.long_term = _FakeLongTerm()
    manager._summary_cache = None
    manager._summary_failure_until = 0.0

    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary and lonely not in summary
    assert manager._summary_cache is not None
    assert lonely not in manager._summary_cache[1], "被污染的总结不能进缓存"
    print("✓ 总结输出的孤立代理项被转义")


def test_summary_window_ignores_future_timestamps():
    """未来时间戳的异常消息不进入总结窗口；真实消息仍被总结。"""
    from context.memory_manager import MemoryManager

    prompts: list[str] = []

    class _FakeLongTerm:
        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            messages = [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": f"未来-{index}",
                    "timestamp": "2099-01-01T10:00:00+00:00",
                }
                for index in range(3)
            ] + [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": "真实消息",
                    "timestamp": "2026-01-01T10:00:00",
                }
            ]
            return messages[-limit:] if limit else messages

        def get_trip_history(self, limit=None):
            return []

    class _FakeModel:
        async def __call__(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return {"content": [{"type": "text", "text": "摘要"}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-future-window"
    manager.session_id = "s-future-window"
    manager.llm_model = _FakeModel()
    manager.long_term = _FakeLongTerm()
    manager._summary_cache = None
    manager._summary_failure_until = 0.0

    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary
    prompt = prompts[0]
    assert "真实消息" in prompt
    assert "未来-" not in prompt, "未来时间戳消息不能进入总结窗口"
    print("✓ 未来时间戳不进入总结窗口")


def test_summary_window_refills_when_future_messages_mixed():
    """未来时间戳只占部分窗口时也要扩取，窗口不能静默缩水。"""
    from context.memory_manager import MemoryManager

    calls: list[int | None] = []
    prompts: list[str] = []

    class _FakeLongTerm:
        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            calls.append(limit)
            real_count = 60 if limit == 200 else 1
            messages = [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": f"future-{index}",
                    "timestamp": "2099-01-01T10:00:00+00:00",
                }
                for index in range(49)
            ] + [
                {
                    "session_id": "other",
                    "role": "user",
                    "content": f"real-{index}",
                    "timestamp": "2026-01-01T10:00:00",
                }
                for index in range(real_count)
            ]
            return messages[-limit:] if limit else messages

        def get_trip_history(self, limit=None):
            return []

    class _FakeModel:
        async def __call__(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return {"content": [{"type": "text", "text": "摘要"}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-mixed-window"
    manager.session_id = "s-mixed-window"
    manager.llm_model = _FakeModel()
    manager.long_term = _FakeLongTerm()
    manager._summary_cache = None
    manager._summary_failure_until = 0.0

    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary
    assert calls == [50, 200], calls
    assert "real-59" in prompts[0], "扩取后应包含最新的真实消息"
    assert "future-" not in prompts[0]
    print("✓ 未来消息混合占窗时扩取补齐")


def test_summary_trip_window_uses_newest_with_normalized_dates():
    """行程窗口按归一化日期取最近，预算不足时保留最新行程。"""
    from context.memory_manager import MemoryManager, _trip_sort_key

    assert _trip_sort_key({"start_date": "2026-3-5"})[0] == "2026-03-05"
    assert _trip_sort_key({"start_date": "2026/12/31"})[0] == "2026-12-31"
    assert _trip_sort_key({"start_date": "2026年1月5日"})[0] == "2026-01-05"
    # 同一天、不同偏移的时间戳按绝对时刻排序：09:00+08:00（01:00Z）在
    # 02:00+00:00（02:00Z）之前，原始字符串的字典序恰好相反
    early = {
        "start_date": "2026-11-28",
        "timestamp": "2026-11-28T09:00:00+08:00",
        "trip_id": "a",
    }
    late = {
        "start_date": "2026-11-28",
        "timestamp": "2026-11-28T02:00:00+00:00",
        "trip_id": "b",
    }
    assert _trip_sort_key(early)[1] < _trip_sort_key(late)[1]
    assert _trip_sort_key(early) < _trip_sort_key(late)

    prompts: list[str] = []
    trips = []
    for index in range(20):
        purpose = "OLDEST" if index == 0 else ("NEWEST" if index == 19 else "旅行")
        trips.append(
            {
                "trip_id": f"t{index}",
                "origin": "北京" + ("长" * 150),
                "destination": "上海" + ("长" * 150),
                "start_date": f"2026-{index + 1:02d}-01",
                "end_date": f"2026-{index + 1:02d}-02",
                "purpose": purpose + ("长" * 150),
                "timestamp": "2026-01-01T00:00:00",
            }
        )

    class _FakeLongTerm:
        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            return []

        def get_trip_history(self, limit=None):
            return list(trips[:limit] if limit else trips)

    class _FakeModel:
        async def __call__(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            return {"content": [{"type": "text", "text": "摘要"}]}

    manager = MemoryManager.__new__(MemoryManager)
    manager.user_id = "u-trip-budget"
    manager.session_id = "s-trip-budget"
    manager.llm_model = _FakeModel()
    manager.long_term = _FakeLongTerm()
    manager._summary_cache = None
    manager._summary_failure_until = 0.0

    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary
    prompt = prompts[0]
    assert "NEWEST" in prompt, "预算生效时必须保留最新行程"
    assert "OLDEST" not in prompt, "预算生效时应丢弃更旧的行程"
    print("✓ 行程窗口按归一化日期取最近、预算保留最新")


def test_deferred_commit_checks_tombstone_before_commit():
    """会话已删除时丢弃延迟记忆负载，不写带 session_id 的幽灵行程。"""
    calls: list[str] = []

    class _Orchestrator:
        async def commit_deferred_memory(self):
            calls.append("commit")
            return True

        def discard_deferred_memory(self):
            calls.append("discard")

    class _Memory:
        def session_deleted(self):
            return True

    runtime = ConversationRuntime.__new__(ConversationRuntime)
    runtime.orchestrator = _Orchestrator()
    runtime.memory = _Memory()
    runtime.session_id = "s-deleted"
    runtime._pending_memory_commit = None

    async def _run():
        runtime._schedule_deferred_commit()
        await runtime._pending_memory_commit

    asyncio.run(_run())
    assert calls == ["discard"], calls
    print("✓ 延迟记忆提交前复查墓碑")


def test_deferred_commit_tombstone_check_skips_failure_cooldown():
    """延迟提交复查走 force=True：一次瞬时故障的 60 秒冷却不能盲读放行。"""
    calls: list[str] = []
    forces: list[bool] = []

    class _Orchestrator:
        async def commit_deferred_memory(self):
            calls.append("commit")
            return True

        def discard_deferred_memory(self):
            calls.append("discard")

    class _Memory:
        def session_deleted(self, force=False):
            forces.append(bool(force))
            return True

    runtime = ConversationRuntime.__new__(ConversationRuntime)
    runtime.orchestrator = _Orchestrator()
    runtime.memory = _Memory()
    runtime.session_id = "s-deleted"
    runtime._pending_memory_commit = None

    async def _run():
        runtime._schedule_deferred_commit()
        await runtime._pending_memory_commit

    asyncio.run(_run())
    assert forces == [True], forces
    assert calls == ["discard"], calls
    print("✓ 延迟记忆复查墓碑使用 force，跳过失败冷却")


def test_checkpoint_key_binds_message_content_and_clears_after_persist():
    """检查点键绑定提问内容，整轮成功落库后清理（不能复用陈旧结果）。"""
    runtime, memory = _make_runtime()
    memory.user_id = "u-ctx"
    memory.session_id = "s-ctx"

    class _CheckpointOrch:
        def __init__(self):
            self.keys: list[str | None] = []
            self.scopes: list[str | None] = []
            self.cleared = 0
            self.cleared_keys: list[str] = []

        async def reply(
            self,
            intention,
            on_event=None,
            defer_memory=False,
            retry_cache=None,
            checkpoint_key=None,
            checkpoint_scope=None,
        ):
            self.keys.append(checkpoint_key)
            self.scopes.append(checkpoint_scope)
            return _Response(
                json.dumps({"results": []}, ensure_ascii=False)
            )

        async def commit_deferred_memory(self):
            return True

        def clear_checkpoint(self):
            self.cleared += 1

        def clear_checkpoint_key(self, key):
            self.cleared_keys.append(str(key))

    orch = _CheckpointOrch()
    runtime.orchestrator = orch
    asyncio.run(runtime.ask("第一条消息", turn_id="turn-1"))
    asyncio.run(runtime.ask("第二条消息", turn_id="turn-1"))

    assert orch.keys[0] != orch.keys[1], (
        "同一 turn_id 换了消息不能复用上一问的子智能体结果"
    )
    assert all(
        str(key).startswith("u-ctx:s-ctx:turn-1:") for key in orch.keys
    ), orch.keys
    assert orch.scopes == ["u-ctx:s-ctx", "u-ctx:s-ctx"], (
        "检查点作用域用于会话删除后的定向清理"
    )
    assert orch.cleared == 2, "整轮成功落库后必须清理检查点"
    assert orch.cleared_keys == orch.keys, "落库回调按本轮键清理，不能误删下一轮"
    print("✓ 检查点键绑定提问内容并在成功后清理")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_runtime_uses_default_data_root_for_long_term": "需要 tmp_path 夹具",
}

def test_assistant_meta_not_sent_to_intention_prompt():
    """助手消息的 _meta（用量 / 耗时 / 回合 id）只供历史回看，不进意图 prompt。"""
    runtime, memory = _make_runtime()
    memory.get_recent_context = lambda n_turns=5: [  # type: ignore[method-assign]
        {"role": "user", "content": "上次的行程"},
        {
            "role": "assistant",
            "content": json.dumps(
                {
                    "results": [
                        {
                            "agent_name": "itinerary_planning",
                            "status": "success",
                        }
                    ],
                    "_meta": {
                        "usage": {"calls": 2, "total_tokens": 99},
                        "elapsed": 1.2,
                        "client_turn_id": "t-1",
                    },
                },
                ensure_ascii=False,
            ),
        },
    ]
    result = asyncio.run(runtime.ask("再改一下"))
    assert result["reply"]
    assistant_msgs = [
        msg.content
        for msg in runtime.intention_agent.context
        if msg.role == "assistant"
    ]
    assert assistant_msgs, "助手最近消息应进入意图上下文"
    assert "_meta" not in assistant_msgs[0]
    assert "total_tokens" not in assistant_msgs[0]
    assert "itinerary_planning" in assistant_msgs[0], "结果正文仍需保留"
    print("✓ 助手 _meta 不进入意图 prompt")


def test_zero_usage_delta_is_not_settled():
    """快照未变的取消 / 早退回合不产生全 0 结转账目（会挤掉真实账目）。"""
    import types

    from config_agentscope import UsageTracker

    runtime, _ = _make_runtime()
    tracker = UsageTracker()
    runtime.model = types.SimpleNamespace(usage=tracker)
    delta = runtime._usage_delta(tracker.snapshot())
    assert delta is None, "快照不变必须返回 None 哨兵"
    runtime._accumulate_unsettled_usage(delta)
    assert runtime.take_pending_usage() is None
    print("✓ 全 0 用量增量不进入结转")


def test_legacy_zero_pending_usage_discarded():
    """旧版本可能写入全 0 账目：取出时按无用量丢弃。"""
    runtime, _ = _make_runtime()
    runtime._unsettled_usage = {
        "calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "time": 0.0,
    }
    assert runtime.take_pending_usage() is None
    assert runtime._unsettled_usage is None
    print("✓ 全 0 结转账目按无用量丢弃")


def test_unsettled_usage_mutations_are_locked():
    """结转的读-改-写走同一把锁（seed 经 accumulate，只加锁一次）。"""
    class _SpyLock:
        def __init__(self) -> None:
            self.entered = 0

        def __enter__(self):
            self.entered += 1
            return self

        def __exit__(self, *exc):
            return False

    runtime, _ = _make_runtime()
    spy = _SpyLock()
    runtime._usage_lock = spy
    runtime._accumulate_unsettled_usage({"calls": 1, "total_tokens": 10})
    runtime.seed_unsettled_usage({"calls": 1, "total_tokens": 5})
    drained = runtime._drain_unsettled_usage(None)
    assert spy.entered == 3, "accumulate / seed / drain 各加锁一次"
    assert drained == {"calls": 2, "total_tokens": 15}
    print("✓ 结转账目的读-改-写由同一把锁保护")


def test_intention_context_filters_blank_preference_items():
    """Web 意图 prompt 与面板 / CLI 同口径：列表偏好剔除 None / 空白项。"""
    runtime, memory = _make_runtime()
    memory.get_preference = lambda: {
        "home_location": "北京",
        "airlines": ["东航", None],
        "hotel_brands": ["汉庭", ""],
    }
    context = asyncio.run(runtime._build_context("你好"))
    system = context[0]
    assert system.role == "system"
    assert "airlines: 东航" in system.content
    assert "hotel_brands: 汉庭" in system.content
    assert "None" not in system.content, system.content
    assert "汉庭, " not in system.content, system.content
    print("✓ Web 意图上下文剔除偏好列表空项")


def test_runtime_reports_pending_writes():
    """drain 超时后残留的在途 Future 必须让 has_pending_writes 为真。"""
    runtime, _ = _make_runtime()

    async def _scenario():
        loop = asyncio.get_running_loop()
        assert runtime.has_pending_writes() is False
        persist = loop.create_future()
        runtime._pending_persist = persist
        assert runtime.has_pending_writes() is True
        persist.set_result(True)
        assert runtime.has_pending_writes() is False
        runtime._pending_memory_commit = loop.create_future()
        assert runtime.has_pending_writes() is True
        runtime._pending_memory_commit.set_result(True)
        assert runtime.has_pending_writes() is False

    asyncio.run(_scenario())
    print("✓ has_pending_writes 反映后台在途写入")


def test_checkpoint_clear_runs_off_event_loop():
    """检查点清理取线程锁：成功落库后的 clear 不能阻塞事件循环线程。"""
    runtime, _ = _make_runtime()
    loop_thread = threading.get_ident()
    cleared: list[int] = []

    class _Orch(_FakeOrchestrator):
        def clear_checkpoint(self):
            cleared.append(threading.get_ident())

    runtime.orchestrator = _Orch()
    asyncio.run(runtime.ask("你好"))
    assert cleared, "成功回合必须清理检查点"
    assert cleared[0] != loop_thread, (
        "检查点清理在事件循环线程同步执行会冻结其它请求"
    )
    print("✓ 检查点清理离开事件循环线程")


def test_orchestrator_receives_explicit_user_query():
    """本轮原话显式交给编排器，不依赖共享短期窗口末条。

    多实例并发 / 短期写失败回退影子时，窗口末条可能是别的回合提问；
    编排若据此推导 user_query，会出现「按他人问题作答、按本轮落库」。
    """

    class _RecordingOrchestrator(_FakeOrchestrator):
        def __init__(self):
            super().__init__()
            self.user_query = "__unset__"

        async def reply(self, intention, on_event=None, user_query=None):
            self.user_query = user_query
            return await super().reply(intention, on_event=on_event)

    runtime, memory = _make_runtime()
    runtime.orchestrator = _RecordingOrchestrator()
    memory.get_recent_context = lambda n_turns=5: [
        {"role": "user", "content": "别的实例暂存的提问"}
    ]
    asyncio.run(runtime.ask("本轮原话"))
    assert runtime.orchestrator.user_query == "本轮原话", (
        "编排器必须收到本请求已知的用户原话"
    )
    print("✓ 编排器收到显式 user_query（不取共享窗口末条）")


def test_reconcile_crashed_turn_removes_orphan_question():
    """硬崩溃遗留的无回答提问在读取时被清理（长期也没有该回合）。"""
    runtime, memory = _make_runtime()
    removed = []
    memory.remove_turn = lambda content, turn_id: (
        removed.append((content, turn_id)),
        1,
    )[1]
    memory.get_chat_history = lambda limit=None, session_id=None: []
    recent = [
        {
            "role": "user",
            "content": "孤儿问题",
            "timestamp": "2020-01-01T00:00:00",
            "metadata": {"client_turn_id": "t-old"},
        }
    ]
    out = runtime._reconcile_crashed_turn(recent)
    assert out == [], "孤儿提问不能进入本轮上下文"
    assert removed == [("孤儿问题", "t-old")], removed
    print("✓ 崩溃遗留孤儿提问按回合 id 清理")


def test_reconcile_crashed_turn_backfills_missing_assistant():
    """反向崩溃（长期已提交、助手副本未装回）：补进短期窗口与上下文。"""
    runtime, memory = _make_runtime()
    seeded = []
    memory.seed_fallback_context = lambda messages: seeded.extend(messages)
    assistant_content = json.dumps(
        {"results": [], "_meta": {"client_turn_id": "t-old"}},
        ensure_ascii=False,
    )
    memory.get_chat_history = lambda limit=None, session_id=None: [
        {
            "role": "user",
            "content": "被中断的回答",
            "timestamp": "2020-01-01T00:00:00",
        },
        {
            "role": "assistant",
            "content": assistant_content,
            "timestamp": "2020-01-01T00:00:05",
        },
    ]
    recent = [
        {
            "role": "user",
            "content": "被中断的回答",
            "timestamp": "2020-01-01T00:00:00",
            "metadata": {"client_turn_id": "t-old"},
        }
    ]
    out = runtime._reconcile_crashed_turn(recent)
    assert out[-1]["role"] == "assistant", out
    assert out[-1]["content"] == assistant_content
    assert seeded and seeded[0]["role"] == "assistant", seeded
    print("✓ 崩溃丢失的助手副本由长期记忆补回")


def test_reconcile_crashed_turn_keeps_fresh_staged_question():
    """年龄门槛内的暂存提问（另一实例在途回合）不能被当作孤儿删除。"""
    from datetime import datetime

    runtime, memory = _make_runtime()
    memory.remove_turn = lambda *args: pytest.fail("在途回合不能清理")
    recent = [
        {
            "role": "user",
            "content": "在途问题",
            "timestamp": datetime.now().isoformat(),
            "metadata": {"client_turn_id": "t-new"},
        }
    ]
    assert runtime._reconcile_crashed_turn(recent) == recent
    print("✓ 年轻暂存提问受年龄门槛保护")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    mp = pytest.MonkeyPatch()
    try:
        test_ask_runs_memory_io_off_event_loop()
        test_failed_orchestration_leaves_no_long_term_user_turn()
        test_malformed_recent_context_entries_are_skipped()
        test_summary_injection_neutralized_in_system_message()
        test_ask_survives_memory_snapshot_shape()
        test_ask_releases_half_open_probe_on_early_failure(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_elapsed_uses_monotonic_clock(mp)
    finally:
        mp.undo()
    test_parse_failure_is_user_facing_error()
    test_persist_guard_reaches_memory_write()
    mp = pytest.MonkeyPatch()
    try:
        test_checkpoint_clear_wait_is_bounded(mp)
    finally:
        mp.undo()
    import _caplog_shim

    _shim = _caplog_shim.CaplogShim()
    try:
        test_memory_commit_failure_log_is_redacted(_shim)
        test_backfill_failure_logs_redacted_warning(_shim)
    finally:
        _shim.close()
    test_deferred_memory_committed_after_successful_persist()
    test_deferred_memory_skipped_when_persist_vetoed()
    test_persist_veto_rolls_back_staged_question()
    test_ask_returns_committed_assistant_timestamp()
    test_persist_failure_rolls_back_staged_user_message()
    test_cancelled_persist_failure_is_logged()
    test_summary_inputs_off_event_loop()
    test_intention_context_filters_blank_preference_items()
    test_recent_summary_short_term_read_off_event_loop()
    test_model_output_with_lone_surrogate_is_sanitized()
    test_non_dict_model_outputs_are_user_facing_errors()
    test_non_list_schedule_does_not_crash()
    test_progress_callback_failure_does_not_break_ask()
    test_close_swallows_backend_close_failure()
    test_summary_failure_degrades_to_empty()
    test_orchestration_results_object_yields_agents_list()
    test_empty_short_term_backfills_current_session_history()
    test_backfill_window_follows_short_term_capacity_and_drops_orphan()
    test_non_empty_short_term_skips_long_term_backfill()
    test_rollback_failure_does_not_mask_original_error()
    test_rollback_carries_turn_id()
    test_late_persist_callback_cannot_poison_current_turn()
    test_turn_persisted_false_when_probe_fails_before_turn()
    test_deferred_commit_forwards_epoch()
    test_cancel_cleanup_shares_drain_budget()
    test_drain_budget_is_shared_across_waits()
    test_rollback_thread_waits_for_staged_write_visibility()
    test_drain_budget_covers_rollback_wait()
    test_late_callback_without_checkpoint_key_keeps_next_checkpoint()
    test_runtime_reports_pending_writes()
    test_checkpoint_clear_runs_off_event_loop()
    test_memory_without_rollback_hook_is_tolerated()
    test_cancel_during_deferred_commit_does_not_double_usage()
    test_rollback_slot_cleared_after_completion()
    test_drain_waits_for_rollback_after_stale_slot()
    test_failed_turn_usage_settled_in_next_turn()
    test_memory_persistence_error_not_counted_as_model_failure()
    test_open_circuit_short_circuits_ask()
    mp = pytest.MonkeyPatch()
    try:
        test_model_call_failure_counts_towards_breaker(mp)
    finally:
        mp.undo()
    test_normalized_schedule_filters_invalid_entries()
    test_deferred_memory_failure_is_surfaced_in_reply()
    test_trip_conflicts_are_surfaced_in_reply()
    test_epoch_snapshot_read_before_context_and_intent()
    test_drain_runs_before_context_build()
    test_intent_success_does_not_reset_breaker_failures()
    test_summary_output_with_surrogate_is_sanitized()
    test_summary_window_ignores_future_timestamps()
    test_summary_window_refills_when_future_messages_mixed()
    test_summary_trip_window_uses_newest_with_normalized_dates()
    test_deferred_commit_checks_tombstone_before_commit()
    test_deferred_commit_tombstone_check_skips_failure_cooldown()
    test_cancel_before_persist_settles_usage()
    test_cancel_during_stage_thread_rolls_back_after_visible()
    test_cancelled_persist_failure_settles_usage()
    test_deferred_memory_commits_after_cancel_during_persist()
    test_checkpoint_key_binds_message_content_and_clears_after_persist()
    _mp = pytest.MonkeyPatch()
    try:
        test_redis_backfill_skipped_while_degraded(_mp)
    finally:
        _mp.undo()
    _mp2 = pytest.MonkeyPatch()
    try:
        test_online_backfill_orders_history_before_concurrent_turn(_mp2)
    finally:
        _mp2.undo()
    test_runtime_wires_epoch_guard_into_persist()
    test_assistant_meta_not_sent_to_intention_prompt()
    test_zero_usage_delta_is_not_settled()
    test_legacy_zero_pending_usage_discarded()
    test_unsettled_usage_mutations_are_locked()
    test_orchestrator_receives_explicit_user_query()
    test_reconcile_crashed_turn_removes_orphan_question()
    test_reconcile_crashed_turn_backfills_missing_assistant()
    test_reconcile_crashed_turn_keeps_fresh_staged_question()
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
    print("\n全部通过")
