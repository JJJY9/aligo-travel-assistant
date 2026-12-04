"""
存储工厂与回退测试（无需外部服务）

- 未配置 REDIS_URL / DATABASE_URL 时使用进程内 / JSON 实现；
- 配置了但连接失败时自动回退，并进入失败冷却（不阻塞后续会话）。

真实 Redis / PostgreSQL 的集成测试见 tests/test_storage_integration.py。

运行：python tests/test_storage_factory.py
"""
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from context import storage
from context.long_term_memory import LongTermMemory
from utils.errors import MemoryPersistenceError
from context.short_term_memory import RedisShortTermMemory, ShortTermMemory


def _set(url_key: str, value: str) -> None:
    if url_key == "redis_url":
        storage.STORAGE_CONFIG["redis_url"] = value
    elif url_key == "postgres_dsn":
        storage.STORAGE_CONFIG["postgres_dsn"] = value
    else:
        raise ValueError(f"unknown storage key: {url_key}")
    storage.reset_failure_cache()


def test_defaults_use_local_backends():
    _set("redis_url", "")
    _set("postgres_dsn", "")
    assert isinstance(storage.create_short_term_memory("s-default"), ShortTermMemory)
    memory = storage.create_long_term_memory("u-default", tempfile.mkdtemp())
    assert isinstance(memory, LongTermMemory)
    print("✓ 未配置时使用本地实现")


def test_bad_redis_falls_back():
    from context import short_term_memory as short_term_module
    from context.short_term_memory import discard_pending_ops

    _set("redis_url", "redis://127.0.0.1:1/0")
    try:
        short_term_module._redis_degraded_until = 0.0
        # 配置了 Redis 但连接失败：仍返回 Redis 实现（调用走影子缓存 + 操作
        # 日志，恢复后由后续实例重放），不能回退纯内存——否则故障期的删除 /
        # 清空会彻底丢失
        memory = storage.create_short_term_memory("s-bad")
        assert isinstance(memory, RedisShortTermMemory)
        assert storage._failed_recently("redis:redis://127.0.0.1:1/0")
        memory.add_message("user", "故障期消息")
        assert [item["content"] for item in memory.get_recent_context()] == ["故障期消息"]
        assert [kind for kind, _ in memory._pending_ops] == ["add"]
        discard_pending_ops(memory.key)
        assert isinstance(storage.create_short_term_memory("s-bad2"), RedisShortTermMemory)
    finally:
        # 断言失败也要复原全局配置与失败冷却，否则后续用例按坏 Redis
        # 配置运行、出现跨文件顺序依赖
        short_term_module._redis_degraded_until = 0.0
        _restore_local()
    print("✓ Redis 不可用时仍使用 Redis 实现并走故障路径")


def test_short_term_ttl_non_positive_clamped(monkeypatch):
    """REDIS_TTL_SEC=0（「永不过期」的误配置）：EXPIRE 非正数会删键，必须钳制。"""
    from context import storage as storage_module

    monkeypatch.setitem(
        storage_module.STORAGE_CONFIG, "redis_url", "redis://localhost:6379/0"
    )
    monkeypatch.setitem(storage_module.STORAGE_CONFIG, "redis_ttl_sec", 0)
    monkeypatch.setitem(
        storage_module._ACTUAL_BACKEND,
        "short_term",
        storage_module._ACTUAL_BACKEND.get("short_term"),
    )
    monkeypatch.setattr(storage_module, "_get_redis_client", lambda url: object())
    memory = storage_module.create_short_term_memory("s-ttl-zero")
    assert memory.ttl_sec == 1
    print("✓ 非正 REDIS_TTL_SEC 被钳制")


def test_redis_client_factory_single_flight(monkeypatch):
    """并发重建只创建一个客户端：不产生连接风暴 / 多连接池泄漏。"""
    import threading
    import time as time_module

    import redis as redis_module

    from context import storage as storage_module

    storage_module.reset_failure_cache()
    created: list[str] = []

    class _Client:
        def ping(self):
            return True

    def fake_from_url(url, **kwargs):
        created.append(url)
        time_module.sleep(0.05)
        return _Client()

    monkeypatch.setattr(redis_module.Redis, "from_url", fake_from_url)
    results: list[object] = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                storage_module._get_redis_client("redis://race/0")
            )
        )
        for _ in range(8)
    ]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert created == ["redis://race/0"], created
        assert len({id(item) for item in results}) == 1
        assert results[0] is not None
    finally:
        storage_module.reset_failure_cache()
    print("✓ Redis 客户端并发重建单飞")


def test_redis_client_cache_is_url_scoped(monkeypatch):
    """客户端按 URL 缓存；reset 与在途创建互斥，旧客户端不会写回缓存。"""
    import threading
    import time as time_module

    import redis as redis_module

    from context import storage as storage_module

    class _Client:
        def __init__(self, url):
            self.url = url

        def ping(self):
            return True

    storage_module.reset_failure_cache()

    def fake_from_url(url, **kwargs):
        return _Client(url)

    monkeypatch.setattr(redis_module.Redis, "from_url", fake_from_url)
    try:
        a = storage_module._get_redis_client("redis://a/0")
        b = storage_module._get_redis_client("redis://b/0")
        assert a is not b and a.url == "redis://a/0"
        assert storage_module._get_redis_client("redis://a/0") is a
        # reset 后同 URL 得到新实例（旧客户端已被丢弃）
        storage_module.reset_failure_cache()
        assert storage_module._get_redis_client("redis://a/0") is not a

        # 在途创建期间 reset：锁内互斥保证旧结果不会在 reset 之后写回缓存
        started = threading.Event()

        def slow_from_url(url, **kwargs):
            started.set()
            time_module.sleep(0.3)
            return _Client(url)

        monkeypatch.setattr(redis_module.Redis, "from_url", slow_from_url)
        storage_module.reset_failure_cache()
        thread = threading.Thread(
            target=storage_module._get_redis_client, args=("redis://slow/0",)
        )
        thread.start()
        assert started.wait(2)
        storage_module.reset_failure_cache()  # 等创建完成后再清空
        thread.join(5)
        assert storage_module._redis_clients == {}
    finally:
        storage_module.reset_failure_cache()
    print("✓ Redis 客户端缓存按 URL 隔离且 reset 竞态安全")


def test_redis_factory_does_not_hold_lock_during_ping(monkeypatch):
    """创建 / ping 不占全局锁：慢 URL 建立期间命中缓存 / 其它 URL 不被阻塞。"""
    import threading
    import time as time_module

    import redis as redis_module

    from context import storage as storage_module

    class _Client:
        def __init__(self, slow):
            self.slow = slow

        def ping(self):
            if self.slow:
                time_module.sleep(0.4)
            return True

    slow_started = threading.Event()

    def fake_from_url(url, **kwargs):
        slow = "slow" in url
        if slow:
            slow_started.set()
        return _Client(slow)

    storage_module.reset_failure_cache()
    monkeypatch.setattr(redis_module.Redis, "from_url", fake_from_url)
    try:
        fast = storage_module._get_redis_client("redis://fast/0")
        results: list[object] = []
        leader = threading.Thread(
            target=lambda: results.append(
                storage_module._get_redis_client("redis://slow/0")
            )
        )
        waiter = threading.Thread(
            target=lambda: results.append(
                storage_module._get_redis_client("redis://slow/0")
            )
        )
        leader.start()
        assert slow_started.wait(2)
        waiter.start()
        begin = time_module.monotonic()
        cached = storage_module._get_redis_client("redis://fast/0")
        elapsed = time_module.monotonic() - begin
        leader.join(5)
        waiter.join(5)
        assert elapsed < 0.2, "慢 URL 的 ping 不能阻塞缓存命中的其它 URL"
        assert cached is fast
        assert len(results) == 2 and all(item is not None for item in results)
        assert results[0] is results[1], "同一 URL 的并发创建应共享同一客户端"
    finally:
        storage_module.reset_failure_cache()
    print("✓ Redis 工厂创建期间不占全局锁（单飞共享客户端）")
def test_describe_backends_degraded_until_first_redis_success(monkeypatch):
    """冷却到期但自故障以来从未成功：健康页仍必须报短期记忆降级。"""
    from context import storage as storage_module

    monkeypatch.setitem(
        storage_module.STORAGE_CONFIG, "redis_url", "redis://health/0"
    )
    monkeypatch.setitem(
        storage_module.STORAGE_CONFIG, "postgres_dsn", ""
    )
    monkeypatch.setattr(
        storage_module, "_get_redis_client", lambda url, force=False: object()
    )
    monkeypatch.setattr(
        storage_module, "redis_short_term_degraded", lambda: False
    )
    monkeypatch.setattr(
        storage_module, "redis_short_term_available", lambda: False
    )
    info = storage_module.describe_backends()
    assert info["short_term"] == "redis"
    assert info["short_term_degraded"] is True, (
        "冷却结束不等于恢复：从未成功过时不能报告健康"
    )
    print("✓ 健康页按真实成功判断短期记忆降级")


def test_describe_backends_can_skip_waiting_for_redis_creation(monkeypatch):
    """健康 / 指标视图不等其它线程的 Redis 客户端创建波次。

    创建在途时跟随者最多等 ``_CREATE_WAIT_SEC``：未限流的健康接口洪泛会把
    共享线程池占满。``wait_for_create=False`` 直接按当前缓存状态返回。
    """
    import threading
    import time as time_module

    from context import storage as storage_module

    url = "redis://health-wait/0"
    monkeypatch.setitem(storage_module.STORAGE_CONFIG, "redis_url", url)
    monkeypatch.setitem(storage_module.STORAGE_CONFIG, "postgres_dsn", "")
    storage_module.reset_failure_cache()
    event = threading.Event()
    with storage_module._redis_lock:
        storage_module._redis_clients.pop(url, None)
        storage_module._redis_creating[url] = event
    try:
        begin = time_module.monotonic()
        info = storage_module.describe_backends(wait_for_create=False)
        elapsed = time_module.monotonic() - begin
        assert elapsed < 0.3, "健康视图不能等待创建事件"
        assert info["short_term"] == "memory"
    finally:
        with storage_module._redis_lock:
            storage_module._redis_creating.pop(url, None)
        event.set()
        storage_module.reset_failure_cache()
    print("✓ 健康视图不等待 Redis 客户端创建")


def test_factory_warns_on_non_positive_ttl(monkeypatch, caplog):
    """存储工厂对非法 REDIS_TTL_SEC 记录 WARNING（构造函数钳制之外）。"""
    import logging

    from context import storage as storage_module

    monkeypatch.setitem(
        storage_module.STORAGE_CONFIG, "redis_url", "redis://ttl/0"
    )
    monkeypatch.setitem(storage_module.STORAGE_CONFIG, "redis_ttl_sec", 0)
    monkeypatch.setitem(
        storage_module._ACTUAL_BACKEND,
        "short_term",
        storage_module._ACTUAL_BACKEND.get("short_term"),
    )
    monkeypatch.setattr(
        storage_module, "_get_redis_client", lambda url, force=False: object()
    )
    with caplog.at_level(logging.WARNING):
        memory = storage_module.create_short_term_memory("s-ttl-warn")
    assert "REDIS_TTL_SEC" in caplog.text
    assert memory.ttl_sec == 1
    print("✓ 工厂对非法 TTL 记录告警")


def test_describe_backends_reports_long_term_degraded(monkeypatch):
    """配置了 PostgreSQL 但已回退 JSON 时，后端描述带 long_term_degraded 标记。"""
    _set("redis_url", "")
    _set("postgres_dsn", "postgresql://user:pass@db.example/aligo")
    monkeypatch.setattr(
        storage,
        "_failed_recently",
        lambda key: key.startswith("postgres:"),
    )
    backends = storage.describe_backends()
    assert backends["long_term"] == "json"
    assert backends["long_term_configured"] is True
    assert backends["long_term_degraded"] is True

    monkeypatch.setattr(storage, "_failed_recently", lambda key: False)
    monkeypatch.setattr(storage, "_probe_postgres_backend", lambda dsn: True)
    info = storage.describe_backends()
    assert info["long_term"] == "postgres"
    assert info["long_term_degraded"] is False
    _set("postgres_dsn", "")
    print("✓ describe_backends 标记长期记忆回退")


def test_describe_backends_probes_dead_pg_before_first_create(monkeypatch):
    """新进程尚未创建过长期记忆：死 DSN 不能上报 postgres 且不降级。

    /api/health 与 doctor 对同一故障必须同口径；探测失败进入冷却后，
    后续描述请求不再重复连接。
    """
    _set("redis_url", "")
    dsn = "postgresql://user:pass@127.0.0.1:1/db"
    _set("postgres_dsn", dsn)
    storage.reset_failure_cache()
    try:
        backends = storage.describe_backends(wait_for_create=False)
        assert backends["long_term"] == "json", backends
        assert backends["long_term_configured"] is True
        assert backends["long_term_degraded"] is True, backends
        assert storage._failed_recently(f"postgres-probe:{dsn}")
        assert not storage._failed_recently(f"postgres:{dsn}"), (
            "健康探测不得把真实记忆写入推入冷却"
        )
        # 冷却期内不再发起连接：再次描述直接按回退上报
        import psycopg

        def no_connect(*args, **kwargs):
            raise AssertionError("探测冷却期内不应重新连接")

        monkeypatch.setattr(psycopg, "connect", no_connect)
        assert storage.describe_backends(wait_for_create=False)["long_term"] == "json"
    finally:
        _set("postgres_dsn", "")
    print("✓ 首次创建前按真实连通性上报长期后端")


def test_bad_postgres_falls_back(monkeypatch):
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(
        storage.STORAGE_CONFIG,
        "postgres_dsn",
        "postgresql://user:pass@127.0.0.1:1/db",
    )
    memory = storage.create_long_term_memory("u-bad", tempfile.mkdtemp())
    assert isinstance(memory, LongTermMemory)
    assert storage._failed_recently("postgres:postgresql://user:pass@127.0.0.1:1/db")
    print("✓ PostgreSQL 不可用时回退 JSON 并进入冷却")


def test_pg_create_single_flight_after_cooldown(monkeypatch):
    """冷却到期后的并发创建只让一个线程真正连接；其余直接降级。"""
    dsn = "postgresql://u:p@127.0.0.1:1/single"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", dsn)
    storage.reset_failure_cache()
    calls = []
    started = threading.Event()
    release = threading.Event()

    class _SlowFail:
        def __init__(self, *args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(5)
            raise ConnectionError("db down")

    monkeypatch.setattr(storage, "PostgresLongTermMemory", _SlowFail)
    results = []

    def worker():
        try:
            store = storage.create_long_term_memory(
                "u-pg-single", tempfile.mkdtemp()
            )
            results.append(type(store).__name__)
        except Exception as exc:  # noqa: BLE001 - 断言错误类型
            results.append(type(exc).__name__)

    try:
        leader = threading.Thread(target=worker)
        leader.start()
        assert started.wait(3)
        followers = [threading.Thread(target=worker) for _ in range(6)]
        for thread in followers:
            thread.start()
        time.sleep(0.2)  # 让等待者进入 gate.wait
        release.set()
        leader.join(5)
        for thread in followers:
            thread.join(5)
        assert len(calls) == 1, f"只有 leader 应真正连接：{len(calls)}"
        assert results == ["LongTermMemory"] * 7, results
        assert storage._failed_recently(f"postgres:{dsn}")
    finally:
        release.set()
        storage.reset_failure_cache()
    print("✓ PG 冷却到期后的并发创建单飞（失败只连接一次）")


def test_strict_pg_failure_reports_json_backend(monkeypatch):
    """strict 打开失败时健康检查不能继续显示 postgres。"""
    dsn = "postgresql://u:p@127.0.0.1:1/strict"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", dsn)
    storage.reset_failure_cache()
    try:
        storage._mark_failed(f"postgres:{dsn}")
        try:
            storage.create_long_term_memory(
                "u-pg-strict", tempfile.mkdtemp(), strict=True
            )
        except MemoryPersistenceError:
            pass
        else:
            raise AssertionError("冷却期内 strict 打开必须失败")
        assert storage._ACTUAL_BACKEND.get("long_term") == "json"
        fallback = storage.create_long_term_memory(
            "u-pg-strict", tempfile.mkdtemp()
        )
        assert isinstance(fallback, LongTermMemory)
    finally:
        storage.reset_failure_cache()
    print("✓ strict PG 失败按实际后端（json）上报")


def test_memory_manager_uses_factory():
    _set("redis_url", "")
    _set("postgres_dsn", "")
    from context.memory_manager import MemoryManager

    manager = MemoryManager("u-mm", "s-mm", storage_path=tempfile.mkdtemp())
    assert isinstance(manager.short_term, ShortTermMemory)
    assert isinstance(manager.long_term, LongTermMemory)
    manager.add_message("user", "你好")
    assert manager.short_term.get_statistics()["total_messages"] == 1
    assert len(manager.long_term.get_chat_history()) == 1
    print("✓ MemoryManager 走存储工厂")


def test_long_term_delete_session():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-del", tempfile.mkdtemp())
    memory.add_chat_message("user", "你好", "s1")
    memory.add_chat_message("assistant", "您好", "s1")
    memory.add_chat_message("user", "其他", "s2")
    assert memory.delete_chat_session("s1") == 2
    assert [item["content"] for item in memory.get_chat_history()] == ["其他"]
    assert memory.get_statistics()["total_messages"] == 1
    assert memory.delete_chat_session("s1") == 0
    print("✓ 长期记忆按会话删除")


def test_long_term_delete_preference():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pref", tempfile.mkdtemp())
    memory.save_preference("home_location", "北京")
    memory.save_preference("hotel_brands", ["汉庭"])
    assert memory.delete_preference("home_location") is True
    assert memory.get_preference() == {"hotel_brands": ["汉庭"]}
    assert memory.delete_preference("home_location") is False
    print("✓ 长期记忆删除偏好")


def test_trip_history_delete_and_ids():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-trip", tempfile.mkdtemp())
    for day, destination in ((9, "上海"), (10, "上海"), (11, "杭州")):
        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": destination,
                "start_date": f"2026-11-{day:02d}",
                "end_date": f"2026-11-{day:02d}",
                "purpose": "出差",
            }
        )
    trips = memory.get_trip_history(limit=None)
    assert [trip["trip_id"] for trip in trips] == ["trip_1", "trip_2", "trip_3"]

    assert memory.delete_trip("trip_2") is True
    assert memory.delete_trip("trip_2") is False
    stats = memory.get_statistics()
    assert stats["total_trips"] == 2
    assert stats["frequent_destinations"] == {"上海": 1, "杭州": 1}

    # 删除中间片段后新增：id 必须大于现有最大 id（trip_3），不能与已有记录冲突
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "广州",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
    )
    ids = [trip["trip_id"] for trip in memory.get_trip_history(limit=None)]
    assert ids == ["trip_1", "trip_3", "trip_4"], "删除后新增按现有最大 id 递增"

    assert memory.delete_trip("trip_3") is True
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1, "广州": 1}
    print("✓ 行程删除同步统计，新增 id 不与已有记录冲突")


def test_session_titles():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-title", tempfile.mkdtemp())
    memory.add_chat_message("user", "hi", "s1")
    memory.set_session_title("s1", " 杭州出差 ")
    assert memory.get_session_titles() == {"s1": "杭州出差"}

    memory.set_session_title("s1", "")
    assert memory.get_session_titles() == {}

    memory.set_session_title("s1", "标题")
    memory.delete_chat_session("s1")
    assert memory.get_session_titles() == {}
    print("✓ 会话标题设置 / 清除 / 随会话删除")


def test_session_pinned():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pin", tempfile.mkdtemp())
    memory.add_chat_message("user", "hi", "s1")
    memory.add_chat_message("user", "hi", "s2")
    memory.set_session_pinned("s1", True)
    memory.set_session_pinned("s2", True)
    assert memory.get_pinned_sessions() == ["s1", "s2"]

    memory.set_session_pinned("s1", False)
    assert memory.get_pinned_sessions() == ["s2"]

    memory.set_session_pinned("s2", True)  # 幂等
    assert memory.get_pinned_sessions() == ["s2"]

    memory.delete_chat_session("s2")
    assert memory.get_pinned_sessions() == []
    print("✓ 会话置顶 / 取消 / 随会话删除")


def test_add_message_preserves_metadata():
    from context.long_term_memory import LongTermMemory
    from context.memory_manager import MemoryManager

    storage_path = tempfile.mkdtemp()
    manager = MemoryManager("u-race", "s1", storage_path=storage_path)
    manager.long_term.add_chat_message("user", "hi", "s1")

    # 模拟对话进行期间，记忆面板另开存储写入标题 / 偏好
    other = LongTermMemory("u-race", storage_path)
    other.set_session_title("s1", "新标题")
    other.save_preference("home_location", "北京")

    manager.add_message("assistant", "yo")

    again = LongTermMemory("u-race", storage_path)
    assert again.get_session_titles()["s1"] == "新标题"
    assert again.get_preference("home_location") == "北京"
    assert [item["content"] for item in again.get_chat_history()] == ["hi", "yo"]
    print("✓ 对话写入前重新加载，保留中途元数据")


def test_clear_history_clears_metadata():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-clear", tempfile.mkdtemp())
    memory.add_chat_message("user", "hi", "s1")
    memory.set_session_title("s1", "标题")
    memory.set_session_pinned("s1", True)
    memory.set_session_archived("s1", True)

    memory.clear_history()
    assert memory.get_chat_history() == []
    assert memory.get_session_titles() == {}
    assert memory.get_pinned_sessions() == []
    assert memory.get_archived_sessions() == []
    print("✓ clear_history 同时清理会话元数据（标题 / 置顶 / 归档）")


def test_corrupt_memory_file_is_backed_up():
    from pathlib import Path

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-corrupt.json"
    path.write_text("{bad json", encoding="utf-8")
    memory = LongTermMemory("u-corrupt", storage_dir)
    assert memory.get_chat_history() == []
    backups = list(Path(storage_dir).glob("u-corrupt.json.corrupt-*"))
    assert backups, "损坏文件应保留备份"
    assert backups[0].read_text(encoding="utf-8") == "{bad json"
    assert str(os.getpid()) in backups[0].name, "备份名带进程号，避免并发损坏互相覆盖"
    # 隔离路径必须可被只读命令（CLI stats）报告，否则空快照被当成空账号
    assert memory.get_recovered_corrupt_backup() == str(backups[0])
    print("✓ 损坏的记忆文件备份后重建（隔离路径可报告）")


def test_quarantined_missing_main_blocks_recreate_until_allowed(monkeypatch):
    """主文件缺失 + 存在隔离备份：普通实例标记隔离并拒绝重建主文件；
    恢复入口（allow_quarantined）可以写回。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    backup = Path(storage_dir) / "u-gone.json.corrupt-20260101000000000000-1"
    backup.write_text("{broken", encoding="utf-8")

    memory = LongTermMemory("u-gone", storage_dir)
    assert memory.get_recovered_corrupt_backup() == str(backup)
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference("home_location", "北京")
    assert not (Path(storage_dir) / "u-gone.json").exists(), (
        "隔离状态下普通写入不能重建主文件"
    )

    recovery = LongTermMemory("u-gone", storage_dir, allow_quarantined=True)
    recovery.save_preference("home_location", "北京")
    assert (Path(storage_dir) / "u-gone.json").exists()
    assert recovery.get_preference("home_location") == "北京"
    print("✓ 隔离备份阻止普通写回重建，恢复入口放行")


def test_cached_instance_write_cannot_hide_quarantine(monkeypatch):
    """已加载实例（缓存会话）在文件被外部隔离后的下一次写入必须失败，
    不能再按内存快照写回重建主文件、让隔离备份从此不可见。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-cached", storage_dir)
    memory.save_preference("home_location", "北京")
    # 模拟其它进程 / 请求触发隔离：主文件被改名
    os.replace(
        Path(storage_dir) / "u-cached.json",
        Path(storage_dir) / "u-cached.json.corrupt-20260101000000000000-2",
    )
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference("hotel_brands", ["汉庭"])
    assert not (Path(storage_dir) / "u-cached.json").exists(), (
        "缓存实例的写入不能重建主文件"
    )

    # delete_all 连同隔离备份一并清理，删除后的写入不被误拦
    memory.delete_all()
    assert not list(Path(storage_dir).glob("u-cached.json.corrupt-*"))
    memory.save_preference("home_location", "上海")
    print("✓ 缓存实例写入不掩盖隔离状态；delete_all 一并清理备份")


def test_may_recreate_does_not_leak_into_later_writes(monkeypatch):
    """写前补备份的「允许重建」只覆盖本次写入：同一实例稍后遇到外部
    隔离（主文件被移走 + 备份存在）时必须重新被守卫拦截。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-leak", storage_dir)
    path = Path(storage_dir) / "u-leak.json"
    path.write_text("[]", encoding="utf-8")
    memory._corrupt_pending = True  # noqa: SLF001 - 模拟写前待复核状态
    memory.save_preference("home_location", "北京")  # 补备份 + 写回成功
    assert path.exists()
    os.replace(
        path, Path(storage_dir) / "u-leak.json.corrupt-20260101000000000000-3"
    )
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists(), "后续写入不能借旧的放行标记重建主文件"
    print("✓ 写前补备份的放行不泄漏到后续写入")


def test_load_time_quarantine_blocks_writes_from_same_instance(monkeypatch):
    """构造期检测到损坏并隔离的实例同样不允许写回重建：此后任何新实例 /
    请求必须仍能看到隔离状态（#792 的 503 恢复提示不能被空快照掩盖）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-self.json"
    seed = LongTermMemory("u-self", storage_dir)
    seed.save_preference("home_location", "北京")
    path.write_text("{bad json", encoding="utf-8")

    detecting = LongTermMemory("u-self", storage_dir)
    assert detecting.get_recovered_corrupt_backup()
    with pytest.raises(MemoryPersistenceError):
        detecting.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists(), "构造期隔离后的写入不能重建主文件"
    fresh = LongTermMemory("u-self", storage_dir)
    assert fresh.get_recovered_corrupt_backup(), "新实例仍应看到隔离状态"
    print("✓ 构造期隔离的实例不允许写回重建，隔离状态对新实例可见")


def test_fresh_quarantine_blocks_writes_even_under_dsn(monkeypatch):
    """配置了 PostgreSQL 时，构造期已隔离（fresh）的实例仍然拒绝写回：
    主文件就在本实例手里被移动，JSON 回退载体不应把销毁的数据写回。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(
        STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@127.0.0.1:1/db"
    )
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-freshdsn.json"
    seed = LongTermMemory("u-freshdsn", storage_dir)
    seed.save_preference("home_location", "北京")
    path.write_text("{bad json", encoding="utf-8")

    detecting = LongTermMemory("u-freshdsn", storage_dir)
    assert detecting.get_recovered_corrupt_backup()
    with pytest.raises(MemoryPersistenceError):
        detecting.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists(), "fresh 隔离后 DSN 配置不能成为写回豁免"
    # 隔离标记落盘：DSN 下 MemoryManager 每次写前重建 / 其它 worker 新建
    # 的实例看不到 _fresh_quarantine，必须靠标记仍按隔离处理
    rebuilt = LongTermMemory("u-freshdsn", storage_dir)
    assert rebuilt.get_fresh_quarantine_backup(), "新实例必须看到隔离标记"
    with pytest.raises(MemoryPersistenceError):
        rebuilt.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists(), "重建实例不能把主文件写回"
    print("✓ fresh 隔离在 DSN 配置下仍拒绝写回（含新构造实例）")


def test_quarantine_marker_write_failure_restores_corrupt_file(monkeypatch):
    """隔离标记重试后仍写不进去：损坏文件还原原位、构造按持久化失败
    上报——不能留下「主文件缺失 + 无标记孤儿备份」，否则 DSN 回退的
    重建实例会把它当成用户没有数据、以空快照覆盖主文件。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-markfail.json"
    path.write_text("{bad json", encoding="utf-8")

    monkeypatch.setattr(
        LongTermMemory,
        "_record_quarantine_marker",
        lambda self_, backup: False,
    )
    with pytest.raises(MemoryPersistenceError):
        LongTermMemory("u-markfail", storage_dir)
    assert path.exists(), "标记失败后损坏文件必须还原原位"
    assert path.read_text(encoding="utf-8") == "{bad json"
    assert not list(Path(storage_dir).glob("u-markfail.json.corrupt-*")), (
        "不能留下无标记的孤儿备份"
    )
    print("✓ 隔离标记失败时损坏文件还原、按持久化失败上报")


def test_pending_quarantine_marker_failure_refuses_write(monkeypatch):
    """写前补备份时隔离标记写失败：拒绝本次写入并还原损坏文件；
    标记恢复可写后下一次写入重新隔离并自愈。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-pending-marker", storage_dir)
    memory.save_preference("home_location", "北京")
    path = Path(storage_dir) / "u-pending-marker.json"
    path.write_text("[]", encoding="utf-8")  # 合法 JSON 但不是对象
    memory._corrupt_pending = True  # noqa: SLF001 - 模拟写前待复核状态

    original = LongTermMemory._record_quarantine_marker
    monkeypatch.setattr(
        LongTermMemory,
        "_record_quarantine_marker",
        lambda self_, backup: False,
    )
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference("hotel_brands", ["汉庭"])
    assert path.exists() and path.read_text(encoding="utf-8") == "[]", (
        "标记失败时损坏文件必须还原、不能留下孤儿备份"
    )
    assert not list(Path(storage_dir).glob("u-pending-marker.json.corrupt-*"))

    # 标记恢复可写：_corrupt_pending 保持，下一次写入重新隔离并自愈
    monkeypatch.setattr(
        LongTermMemory, "_record_quarantine_marker", original
    )
    memory.save_preference("hotel_brands", ["汉庭"])
    assert path.exists()
    assert memory.get_preference("hotel_brands") == ["汉庭"]
    assert memory.get_preference("home_location") == "北京"
    # 自愈后的实例不再报告隔离态：Web 缓存会话的隔离探测不能拿旧备份
    # 路径把健康账号反复驱逐 / close（标记已随写入清除）
    assert memory.get_fresh_quarantine_backup() is None
    assert memory.get_recovered_corrupt_backup() is None
    assert not memory.has_pending_corrupt_quarantine()
    # 损坏内容仍保留在隔离备份里（自愈只重建主文件，不删备份）
    assert list(Path(storage_dir).glob("u-pending-marker.json.corrupt-*"))
    print("✓ 写前补备份的标记失败拒绝写入，恢复后可自愈")


def test_quarantine_marker_replace_retries_transient_errors(monkeypatch):
    """隔离标记的 os.replace 与 _save 同一 1.5s 重试预算：Windows 共享
    冲突等瞬时失败重试后成功，标记照常落盘。"""
    import json as json_module

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-marker-retry", storage_dir)
    marker = Path(storage_dir) / "u-marker-retry.json.quarantine"
    backup = str(Path(storage_dir) / "u-marker-retry.json.corrupt-1")
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):
        # 只让标记文件的 replace 失败：主文件保存路径不受影响
        if str(dst).endswith(".quarantine"):
            calls["count"] += 1
            if calls["count"] <= 2:
                raise PermissionError("reader holds the marker")
        return real_replace(src, dst)

    monkeypatch.setattr(
        "context.long_term_memory.os.replace", flaky_replace
    )
    assert memory._record_quarantine_marker(backup) is True
    assert calls["count"] == 3, calls
    assert marker.exists()
    payload = json_module.loads(marker.read_text(encoding="utf-8"))
    assert payload["backup"] == backup, payload
    print("✓ 隔离标记替换瞬时失败重试后成功落盘")


def test_pg_advisory_lock_replays_wait_budget_after_reconnect(monkeypatch):
    """advisory 锁等待期间连接被终止：重连后的重试必须先重放 30s 等锁
    预算再做阻塞加锁（SET 与加锁是同一可重试操作），获锁后立即恢复
    3000——否则重试只剩新连接的默认 3s 预算，长持锁方下立即 55P03。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    first_state: dict = {"statements": [], "fail_next": True}
    second_state: dict = {"statements": [], "fail_next": False}

    class _Cursor:
        def __init__(self, state):
            self._state = state

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            self._state["statements"].append(text)
            if (
                text.startswith("SELECT pg_advisory_lock")
                and self._state["fail_next"]
            ):
                self._state["fail_next"] = False
                raise psycopg.OperationalError("terminated while waiting")

    class _Conn:
        def __init__(self, state):
            self._state = state

        def cursor(self):
            return _Cursor(self._state)

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store._conn = _Conn(first_state)
    store._conn_lock = threading.RLock()
    store._retry_errors = (psycopg.OperationalError, psycopg.InterfaceError)
    store._non_retry_db_errors = (psycopg.errors.LockNotAvailable,)
    store._held_locks = {}
    monkeypatch.setattr(
        store, "_reconnect", lambda: setattr(store, "_conn", _Conn(second_state))
    )
    with store._advisory_lock("aligo-test-lock"):
        assert first_state["statements"] == [
            "SET lock_timeout = '30s'",
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
        ], first_state["statements"]
        # 重连重试：新连接上先 SET 30s 再阻塞加锁，获锁后恢复 3000
        assert second_state["statements"] == [
            "SET lock_timeout = '30s'",
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
            "SET lock_timeout = 3000",
        ], second_state["statements"]
    # 退出：解锁后再兜底恢复一次
    assert second_state["statements"][-2:] == [
        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
        "SET lock_timeout = 3000",
    ], second_state["statements"]
    print("✓ advisory 锁重连重试重放 30s 等锁预算，获锁后恢复 3000")


def test_quarantine_marker_cleared_by_recovery_and_delete(monkeypatch):
    """隔离标记是跨实例的恢复引导：恢复入口写回 / delete_all 后必须失效。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-marker.json"
    seed = LongTermMemory("u-marker", storage_dir)
    seed.save_preference("home_location", "北京")
    path.write_text("{bad json", encoding="utf-8")

    detecting = LongTermMemory("u-marker", storage_dir)
    assert detecting.get_fresh_quarantine_backup()
    marker = Path(storage_dir) / "u-marker.json.quarantine"
    assert marker.exists(), "当场隔离必须落盘标记"

    recovering = LongTermMemory("u-marker", storage_dir, allow_quarantined=True)
    recovering.save_preference("home_location", "上海")
    assert not marker.exists(), "恢复写回后标记必须清除"
    fresh = LongTermMemory("u-marker", storage_dir)
    assert fresh.get_fresh_quarantine_backup() is None
    assert fresh.get_preference("home_location") == "上海"

    path.write_text("{bad json", encoding="utf-8")
    again = LongTermMemory("u-marker", storage_dir)
    assert again.get_fresh_quarantine_backup()
    again.delete_all()
    assert not marker.exists(), "删除必须带走隔离标记"
    after = LongTermMemory("u-marker", storage_dir)
    assert after.get_fresh_quarantine_backup() is None
    print("✓ 隔离标记随恢复 / 删除失效")


def test_transient_reload_failure_is_not_reported_as_damage(monkeypatch):
    """读文件时的瞬时 OSError（占用 / I-O）不能报成「数据损坏」。"""
    from context import long_term_memory as module

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-transient", storage_dir)
    memory.save_preference("home_location", "北京")
    # 写路径现在按磁盘指纹跳过「磁盘未变」时的重载：要让保存真正去读文件，
    # 先制造一次外部写入（另一实例原子替换文件），指纹变化后必须完整重载
    other = LongTermMemory("u-transient", storage_dir)
    other.save_preference("airline", "东航")

    def flaky_loads(raw):
        raise PermissionError("[Errno 13] Permission denied")

    monkeypatch.setattr(module.json, "loads", flaky_loads)
    with pytest.raises(MemoryPersistenceError) as info:
        memory.save_preference("hotel_brands", ["汉庭"])
    message = str(info.value)
    assert message.startswith("长期记忆暂时不可读"), message
    assert "重载失败" not in message, message
    monkeypatch.undo()
    assert memory.get_preference("home_location") == "北京", "瞬时失败不能改动数据"
    print("✓ 瞬时读失败与数据损坏分流")


def _main_block(tree):
    """定位模块顶层的 ``if __name__ == "__main__":`` 节点。"""
    import ast as ast_module

    for node in tree.body:
        if not isinstance(node, ast_module.If):
            continue
        test = node.test
        if not isinstance(test, ast_module.Compare):
            continue
        left = test.left
        if not (isinstance(left, ast_module.Name) and left.id == "__name__"):
            continue
        comparators = test.comparators
        if (
            comparators
            and isinstance(comparators[0], ast_module.Constant)
            and comparators[0].value == "__main__"
        ):
            return node
    return None


def test_direct_run_harnesses_handle_async_tests():
    """含 async 用例的测试文件其 __main__ 必须真正执行（asyncio.run）：
    直跑清单直接调用 async 用例只创建 coroutine，断言从不执行却报通过。"""
    import ast as ast_module

    root = Path(__file__).resolve().parent
    problems = []
    for path in sorted(root.glob("test_*.py")):
        text = path.read_text(encoding="utf-8")
        marker = 'if __name__ == "__main__":'
        if marker not in text:
            continue
        try:
            tree = ast_module.parse(text)
        except SyntaxError:  # 语法问题交给 ruff / pytest
            continue
        async_tests = [
            node.name
            for node in ast_module.walk(tree)
            if isinstance(node, ast_module.AsyncFunctionDef)
            and node.name.startswith("test_")
        ]
        if not async_tests:
            continue
        # 按 AST 检查真实的 asyncio.run 调用：注释 / 字符串里的字面量不算
        main_block = _main_block(tree)
        if main_block is None:
            problems.append(f"{path.name}: 缺少 __main__ 块")
            continue
        calls = [
            node
            for node in ast_module.walk(main_block)
            if isinstance(node, ast_module.Call)
        ]
        runs = [
            call
            for call in calls
            if isinstance(call.func, ast_module.Attribute)
            and call.func.attr == "run"
            and isinstance(call.func.value, ast_module.Name)
            and call.func.value.id == "asyncio"
        ]
        # 通用 globals() 自动发现清单：循环内以 asyncio.run(func(...))
        # 分发到每个用例，覆盖全部 async 测试
        generic = any(
            isinstance(argument, ast_module.Call)
            and isinstance(argument.func, ast_module.Name)
            and argument.func.id == "func"
            for call in runs
            for argument in call.args
        )
        if generic:
            continue
        ran_names = {
            argument.func.id
            for call in runs
            for argument in call.args
            if isinstance(argument, ast_module.Call)
            and isinstance(argument.func, ast_module.Name)
        }
        missing = [name for name in async_tests if name not in ran_names]
        if missing:
            problems.append(
                f"{path.name}: {', '.join(sorted(missing)[:3])} 未被 asyncio.run 执行"
            )
    assert not problems, "\n".join(problems)
    print("✓ 含 async 用例的直跑文件都会真正执行")


def test_corrupted_quarantine_marker_falls_back_to_real_backup(monkeypatch):
    """损坏 / 截断 / 不可读的隔离标记不能顶替真实 .corrupt-* 备份上报
    （用户会照提示把标记文件当备份导入，得到「没有可恢复的数据」）。"""
    import json as json_module

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    backup = Path(storage_dir) / "u-badmarker.json.corrupt-20260101000000000000-1"
    backup.write_text('{"preferences": []}', encoding="utf-8")
    marker = Path(storage_dir) / "u-badmarker.json.quarantine"
    marker.write_text("{trunc", encoding="utf-8")

    store = LongTermMemory("u-badmarker", storage_dir)
    reported = store.get_recovered_corrupt_backup()
    assert reported == str(backup), reported
    assert store.get_fresh_quarantine_backup() == str(backup)
    # 标记被重写为可用路径，后续实例直接命中
    payload = json_module.loads(marker.read_text(encoding="utf-8"))
    assert payload["backup"] == str(backup)

    # 标记为目录（read_text 抛 OSError）同样回退真实备份
    storage_dir2 = tempfile.mkdtemp()
    backup2 = (
        Path(storage_dir2) / "u-dirmarker.json.corrupt-20260101000000000000-2"
    )
    backup2.write_text("{}", encoding="utf-8")
    (Path(storage_dir2) / "u-dirmarker.json.quarantine").mkdir()
    store2 = LongTermMemory("u-dirmarker", storage_dir2)
    assert store2.get_recovered_corrupt_backup() == str(backup2)
    print("✓ 损坏的隔离标记回退真实备份")


def test_load_transient_read_error_does_not_quarantine(monkeypatch):
    """启动读取的瞬时 OSError（占用 / ACL / I-O）不能把完好文件隔离改名。"""
    import builtins

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-locked.json"
    seed = LongTermMemory("u-locked", storage_dir)
    seed.save_preference("home_location", "北京")

    real_open = builtins.open
    state = {"fail": True}

    def flaky_open(file, mode="r", *args, **kwargs):
        if state["fail"] and str(file) == str(path) and "r" in mode:
            raise PermissionError("[Errno 13] Permission denied")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    with pytest.raises(MemoryPersistenceError) as info:
        LongTermMemory("u-locked", storage_dir)
    assert "长期记忆暂时不可读" in str(info.value), str(info.value)
    state["fail"] = False
    assert path.exists(), "读失败不能把主文件改名隔离"
    assert not list(Path(storage_dir).glob("*corrupt*"))
    assert not (Path(storage_dir) / "u-locked.json.quarantine").exists()
    fresh = LongTermMemory("u-locked", storage_dir)
    assert fresh.get_preference("home_location") == "北京"
    print("✓ 启动读失败不隔离完好文件")


def test_pending_recheck_read_error_keeps_file(monkeypatch):
    """pending 状态的写前复核遇到 OSError：拒绝写入、保留 pending，
    不得把有效文件当损坏隔离。"""
    import builtins

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-pend.json"
    seed = LongTermMemory("u-pend", storage_dir)
    seed.save_preference("home_location", "北京")

    store = LongTermMemory("u-pend", storage_dir)
    store._corrupt_pending = True  # noqa: SLF001 - 直接构造 pending 复核场景
    real_open = builtins.open
    state = {"fail": True}

    def flaky_open(file, mode="r", *args, **kwargs):
        if state["fail"] and str(file) == str(path) and "r" in mode:
            raise PermissionError("[Errno 13] Permission denied")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    with pytest.raises(MemoryPersistenceError) as info:
        store.save_preference("hotel_brands", ["汉庭"])
    assert "长期记忆暂时不可读" in str(info.value), str(info.value)
    state["fail"] = False
    assert path.exists()
    assert not list(Path(storage_dir).glob("*corrupt*"))
    assert store.has_pending_corrupt_quarantine(), "pending 语义必须保留"
    print("✓ 写前复核读失败不隔离有效文件")


def test_pg_success_clears_json_quarantine_marker(monkeypatch):
    """PostgreSQL 接管后 JSON 回退载体的隔离标记失效（备份保留）。"""
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    storage_dir = tempfile.mkdtemp()
    marker = Path(storage_dir) / "u-pgswitch.json.quarantine"
    marker.write_text("{}", encoding="utf-8")
    backup = (
        Path(storage_dir) / "u-pgswitch.json.corrupt-20260101000000000000-1"
    )
    backup.write_text("{}", encoding="utf-8")

    class _FakePG:
        def __init__(self, user_id, dsn):
            self.user_id = user_id

    monkeypatch.setattr(storage_module, "PostgresLongTermMemory", _FakePG)
    monkeypatch.setattr(storage_module, "_failed_recently", lambda key: False)
    monkeypatch.setitem(
        STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@127.0.0.1:1/db"
    )
    monkeypatch.setitem(
        storage_module._ACTUAL_BACKEND,
        "long_term",
        storage_module._ACTUAL_BACKEND.get("long_term"),
    )
    memory = storage_module.create_long_term_memory("u-pgswitch", storage_dir)
    assert isinstance(memory, _FakePG)
    assert not marker.exists(), "PG 接管后标记必须清除"
    assert backup.exists(), "隔离备份保留供人工恢复"
    print("✓ PG 接管清理 JSON 隔离标记")


def test_stale_quarantine_marker_cleared_when_main_restored(monkeypatch):
    """主文件已恢复（恢复写回 / 手工拷回备份）时残留的隔离标记必须
    失效并清除：否则账号在所有 Web / CLI 入口被永久 503、导入重试也
    无法解除。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-restored.json"
    seed = LongTermMemory("u-restored", storage_dir)
    seed.save_preference("home_location", "北京")
    valid = path.read_text(encoding="utf-8")
    path.write_text("{bad json", encoding="utf-8")
    quarantined = LongTermMemory("u-restored", storage_dir)
    assert quarantined.get_fresh_quarantine_backup()
    marker = Path(storage_dir) / "u-restored.json.quarantine"
    assert marker.exists()

    # 用户把有效备份拷回主文件（标记残留）
    path.write_text(valid, encoding="utf-8")
    restored = LongTermMemory("u-restored", storage_dir)
    assert restored.get_preference("home_location") == "北京"
    assert restored.get_fresh_quarantine_backup() is None
    assert restored.get_active_quarantine_backup() is None
    assert not marker.exists(), "主文件已恢复时陈旧标记必须清除并放行"
    print("✓ 主文件恢复后陈旧隔离标记清除")


def test_save_clears_stale_marker_on_healthy_instance(monkeypatch):
    """健康主文件 + 残留标记：普通写入也要自愈（条件式清除会漏掉
    fresh/corrupt 标志早已不在的实例）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-heal.json"
    seed = LongTermMemory("u-heal", storage_dir)
    seed.save_preference("home_location", "北京")
    backup = Path(f"{path}.corrupt-20260101000000000000-1")
    backup.write_text("{}", encoding="utf-8")
    marker = Path(f"{path}.quarantine")
    marker.write_text(
        json.dumps({"backup": str(backup)}), encoding="utf-8"
    )

    store = LongTermMemory("u-heal", storage_dir)
    assert marker.exists()
    store.save_preference("hotel_brands", ["汉庭"])
    assert not marker.exists(), "写入成功后残留标记必须清除"
    print("✓ 普通写入自愈残留隔离标记")


def test_recheck_load_checks_owner_case(monkeypatch):
    """首读瞬时失败改道持锁复核后，复核成功同样要拦截大小写冲突：
    否则一次瞬时读失败就能读到另一账号的数据。"""
    import builtins

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "alice.json"
    payload = {
        "user_id": "Alice",
        "preferences": [{"type": "home_location", "value": "SECRET"}],
        "chat_history": [],
        "trip_history": [],
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")

    real_open = builtins.open
    state = {"fail_once": True}

    def flaky_open(file, mode="r", *args, **kwargs):
        if (
            str(file) == str(path)
            and "r" in mode
            and state["fail_once"]
        ):
            state["fail_once"] = False
            raise PermissionError("[Errno 13] Permission denied")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    with pytest.raises(MemoryPersistenceError) as info:
        LongTermMemory("alice", storage_dir)
    assert "大小写" in str(info.value), str(info.value)
    assert not list(Path(storage_dir).glob("*corrupt*"))
    assert not (Path(storage_dir) / "alice.json.quarantine").exists()
    print("✓ 复核分支同样拦截大小写冲突")


def test_tombstone_does_not_mask_quarantine(monkeypatch):
    """墓碑 + 新隔离（备份晚于墓碑）共存时写入必须被拒：墓碑分支不能
    先于隔离守卫返回空快照、把隔离备份掩埋成孤儿。"""
    from config import STORAGE_CONFIG
    from context import long_term_memory as module

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-tombq.json"
    stale = LongTermMemory("u-tombq", storage_dir)
    stale.save_preference("home_location", "北京")

    real_remove = module.os.remove

    def failing_remove(target):
        if str(target) == str(path):
            raise PermissionError("[WinError 32] 文件被占用")
        return real_remove(target)

    monkeypatch.setattr(module.os, "remove", failing_remove)
    with pytest.raises(MemoryPersistenceError):
        stale.delete_all()
    monkeypatch.setattr(module.os, "remove", real_remove)
    assert path.exists(), "删除失败必须保留主文件"
    assert Path(f"{path}.deleted").exists()

    # 主文件随后损坏并被另一实例隔离（备份晚于墓碑）
    path.write_text("{bad json", encoding="utf-8")
    detecting = LongTermMemory("u-tombq", storage_dir)
    backup = detecting.get_fresh_quarantine_backup()
    assert backup
    marker = Path(f"{path}.quarantine")
    assert marker.exists()
    # mtime 固化：备份严格晚于墓碑（文件时间戳粒度内可能相等，
    # 自然时序会让用例抖动；相等语义由下一个用例覆盖）
    tomb_mtime = Path(f"{path}.deleted").stat().st_mtime
    os.utime(backup, (tomb_mtime + 2.0, tomb_mtime + 2.0))

    with pytest.raises(MemoryPersistenceError):
        stale.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists(), "墓碑不能成为空快照重建的放行条"
    assert marker.exists() and Path(f"{path}.deleted").exists()
    print("✓ 墓碑不遮蔽晚于它的新隔离")


def test_tombstone_equal_mtime_is_quarantine(monkeypatch):
    """备份 mtime 与墓碑相等（同一时钟片）无法判定，按隔离 fail-closed：
    写入必须被拒，不能把新隔离当孤儿清掉。"""
    from config import STORAGE_CONFIG
    from context import long_term_memory as module

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-eq.json"
    stale = LongTermMemory("u-eq", storage_dir)
    stale.save_preference("home_location", "北京")

    real_remove = module.os.remove

    def failing_remove(target):
        if str(target) == str(path):
            raise PermissionError("[WinError 32] 文件被占用")
        return real_remove(target)

    monkeypatch.setattr(module.os, "remove", failing_remove)
    with pytest.raises(MemoryPersistenceError):
        stale.delete_all()
    monkeypatch.setattr(module.os, "remove", real_remove)

    path.write_text("{bad json", encoding="utf-8")
    detecting = LongTermMemory("u-eq", storage_dir)
    backup = detecting.get_fresh_quarantine_backup()
    assert backup
    tomb_mtime = Path(f"{path}.deleted").stat().st_mtime
    os.utime(backup, (tomb_mtime, tomb_mtime))

    with pytest.raises(MemoryPersistenceError):
        stale.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists()
    assert Path(f"{path}.quarantine").exists()
    print("✓ 墓碑与备份 mtime 相等按隔离 fail-closed")


def test_markerless_backup_after_tombstone_blocks_write(monkeypatch):
    """墓碑 + 无标记但晚于墓碑的隔离备份（标记写失败 / 崩溃窗口）：
    仍按隔离拒绝写入，不落入「账号已删除」空快照。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-mless.json"
    stale = LongTermMemory("u-mless", storage_dir)
    tombstone = Path(f"{path}.deleted")
    tombstone.write_text("", encoding="utf-8")
    backup = Path(f"{path}.corrupt-20260101000000000000-1")
    backup.write_text("{}", encoding="utf-8")
    tomb_mtime = tombstone.stat().st_mtime
    os.utime(backup, (tomb_mtime + 2.0, tomb_mtime + 2.0))

    with pytest.raises(MemoryPersistenceError):
        stale.save_preference("hotel_brands", ["汉庭"])
    assert not path.exists()

    fresh = LongTermMemory("u-mless", storage_dir)
    assert fresh.get_recovered_corrupt_backup() == str(backup)
    print("✓ 无标记的新隔离晚于墓碑仍拦截")


def test_non_utf8_quarantine_marker_fails_closed(monkeypatch):
    """非 UTF-8 的隔离标记按隔离中 fail-closed：构造不抛错、写入被拒、
    无可用备份时上报独立哨兵。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    marker = Path(storage_dir) / "u-bytes.json.quarantine"
    marker.write_bytes(b"\xff\xfe\x00corrupt-marker")

    store = LongTermMemory("u-bytes", storage_dir)
    assert store.get_active_quarantine_backup() == "__quarantine_no_backup__"
    with pytest.raises(MemoryPersistenceError):
        store.save_preference("hotel_brands", ["汉庭"])
    recovering = LongTermMemory(
        "u-bytes", storage_dir, allow_quarantined=True
    )
    assert recovering is not None
    print("✓ 非 UTF-8 隔离标记 fail-closed")


def test_delete_all_refuses_case_variant_backups(monkeypatch):
    """主文件缺失时，大小写变体实例的 delete_all 不能删掉另一账号的
    隔离备份与标记（备份文件名是唯一归属证据）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    stale = LongTermMemory("alice", storage_dir)
    backup = Path(storage_dir) / "Alice.json.corrupt-20260101000000000000-3"
    backup.write_text("{}", encoding="utf-8")
    if not list(Path(storage_dir).glob("alice.json.corrupt-*")):
        # 大小写敏感文件系统（Linux CI）：变体不指向同一备份。用 skip 而
        # 不是 print+return——零断言"通过"会让 CI 误以为该守卫已覆盖
        pytest.skip("大小写敏感文件系统：变体别名不指向同一隔离备份")
    with pytest.raises(MemoryPersistenceError) as info:
        stale.delete_all()
    assert "大小写" in str(info.value), str(info.value)
    assert backup.exists(), "归属冲突时备份必须原样保留"
    assert not Path(f"{storage_dir}/alice.json.deleted").exists()
    print("✓ delete_all 拒绝大小写变体备份")


def test_quarantine_marker_owner_case_conflict(monkeypatch):
    """备份文件名属于仅大小写不同的另一账号时，恢复入口同样拒绝接管，
    标记与备份原样保留（归属只认文件名，不看标记 payload）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    backup = Path(storage_dir) / "Alice.json.corrupt-20260101000000000000-1"
    backup.write_text('{"preferences": []}', encoding="utf-8")
    marker = Path(storage_dir) / "alice.json.quarantine"
    marker.write_text(json.dumps({"backup": str(backup)}), encoding="utf-8")

    for allow in (False, True):
        with pytest.raises(MemoryPersistenceError) as info:
            LongTermMemory("alice", storage_dir, allow_quarantined=allow)
        assert "大小写" in str(info.value), str(info.value)
    assert marker.exists(), "归属冲突时标记必须保留"
    assert backup.exists()

    # 同大小写的拥有者不受影响（大小写敏感平台上 Alice 实例看不到
    # alice 名下的标记，但遗留备份分支同样应携带隔离证据）
    owner_store = LongTermMemory("Alice", storage_dir)
    assert owner_store.get_recovered_corrupt_backup() == str(backup)

    # 无标记的遗留备份同样按文件名归属拒绝（仅大小写不敏感的系统上
    # alice 的 glob 才会命中 Alice 的备份；Linux CI 上跳过该变体）
    storage_dir2 = tempfile.mkdtemp()
    legacy = (
        Path(storage_dir2) / "Alice.json.corrupt-20260101000000000000-2"
    )
    legacy.write_text("{}", encoding="utf-8")
    if not list(Path(storage_dir2).glob("alice.json.corrupt-*")):
        # 平台条件用 skip 而不是零断言通过：平台无关的覆盖由
        # test_variant_backup_guard_platform_independent 承担
        pytest.skip("大小写敏感文件系统：变体别名不命中另一账号的备份")
    with pytest.raises(MemoryPersistenceError) as info:
        LongTermMemory("alice", storage_dir2)
    assert "大小写" in str(info.value), str(info.value)
    assert legacy.exists()
    print("✓ 隔离备份归属冲突拒绝接管")


def test_delete_all_refuses_case_conflict_owner(monkeypatch):
    """陈旧实例（大小写变体）的 delete_all 不能删掉另一账号的记忆文件。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "alice.json"
    stale = LongTermMemory("alice", storage_dir)
    payload = {
        "user_id": "Alice",
        "preferences": [{"type": "home_location", "value": "SECRET"}],
        "chat_history": [],
        "trip_history": [],
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(MemoryPersistenceError) as info:
        stale.delete_all()
    assert "大小写" in str(info.value), str(info.value)
    assert path.exists(), "删除必须被拒绝且文件原样保留"
    assert not Path(f"{path}.deleted").exists()
    print("✓ delete_all 拒绝大小写冲突的删除")


def test_actual_filename_prefers_exact_case(monkeypatch):
    """大小写敏感平台上 alice / Alice 是独立账号：隔离改名的备份名必须
    沿用本账号的精确文件名，不能采用 scandir 先命中的大小写变体（否则
    本账号被错误归属永久拒绝，变体账号还能把该备份当自己的删掉）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    alice_upper = Path(storage_dir) / "Alice.json"
    alice_upper.write_text('{"user_id": "Alice"}', encoding="utf-8")
    if (Path(storage_dir) / "alice.json").exists():
        # 大小写不敏感文件系统（Windows/macOS）：两个变体是同一个文件，
        # 由 samefile 校验路径覆盖；用 skip 而不是零断言「通过」
        pytest.skip("大小写不敏感文件系统：两个变体指向同一文件")
    small = Path(storage_dir) / "alice.json"
    small.write_text("{bad json", encoding="utf-8")

    store = LongTermMemory("alice", storage_dir)
    backup = store.get_fresh_quarantine_backup()
    assert backup is not None
    assert Path(backup).name.startswith("alice.json.corrupt-"), backup
    assert (
        alice_upper.read_text(encoding="utf-8") == '{"user_id": "Alice"}'
    ), "另一账号的文件不能被改名或覆盖"
    recovering = LongTermMemory(
        "alice", storage_dir, allow_quarantined=True
    )
    assert recovering.get_recovered_corrupt_backup() == backup
    print("✓ 隔离改名沿用精确文件名（大小写敏感平台）")


def test_pg_preference_snapshot_writes_abort_on_reconnect():
    """快照派生写按连接代次校验：重连（含加锁期间 / 复核期间）即中止，
    不发 INSERT；直接 replace 不依赖快照，重连后照常写入。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-gen"
    memory._conn = object()
    memory._conn_generation = 0
    recorded: list[str] = []
    memory._execute = (
        lambda sql, params=None, replay_safe=True: recorded.append(sql)
    )
    memory._json = lambda value: value

    def cap_reconnect(pref_type):
        memory._conn = object()
        memory._conn_generation += 1
        return False

    memory._enforce_preference_cap = cap_reconnect

    @contextlib.contextmanager
    def reconnecting_lock(pref_type):
        # 模拟 advisory lock 获取期间连接重建（第 32 轮的位置翻转正是
        # 让这类重连逃过校验的缺口）
        memory._conn = object()
        memory._conn_generation += 1
        yield

    memory._preference_lock = reconnecting_lock
    memory._preference_cap_lock = lambda: contextlib.nullcontext()

    with pytest.raises(MemoryPersistenceError) as info:
        memory.save_preference(
            "home_location", "北京", expected_generation=0
        )
    assert "重试" in str(info.value), str(info.value)
    assert not any(
        "INSERT INTO aligo_preferences" in sql for sql in recorded
    )

    # 复核 SELECT 期间的重连（锁已取得）：同样按代次中止
    recorded.clear()
    memory._preference_lock = lambda pref_type: contextlib.nullcontext()
    entered = {"cap": False}

    def cap_only_reconnect(pref_type):
        entered["cap"] = True
        memory._conn = object()
        memory._conn_generation += 1
        return False

    memory._enforce_preference_cap = cap_only_reconnect
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference(
            "home_location", "杭州", expected_generation=0
        )
    assert entered["cap"] is True
    assert not any(
        "INSERT INTO aligo_preferences" in sql for sql in recorded
    )

    # 直接 replace（无 expected_generation）：同一重连下写入照常执行
    recorded.clear()
    memory._enforce_preference_cap = lambda pref_type: False
    memory.save_preference("home_location", "上海")
    assert any(
        "INSERT INTO aligo_preferences" in sql for sql in recorded
    )
    print("✓ PG 偏好只对快照派生写按代次中止（锁期 / 复核期）")


def test_storage_rejects_reserved_preference_type():
    """存储层写路径拒绝保留偏好类型 preferences（智能体等直连调用方的
    最后一道守卫）——JSON 加载时该类型会被展开成大量独立偏好类型。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-reserved-pref", storage_dir)
    with pytest.raises(ValueError, match="保留的偏好类型"):
        memory.save_preference("preferences", [{"type": "x", "value": "v"}])
    with pytest.raises(ValueError, match="保留的偏好类型"):
        memory.append_preference("preferences", "v")
    assert memory.get_preference() == {}

    # PG 同口径：写入前即拒绝，不触达锁 / SQL
    store = object.__new__(PostgresLongTermMemory)
    with pytest.raises(ValueError, match="保留的偏好类型"):
        store.save_preference("preferences", "v")
    print("✓ 存储层拒绝保留偏好类型 preferences")


def test_pg_timestamp_localizes_naive_with_fixed_tz():
    """_pg_timestamp 把 naive 本地时间按本机时区本地化：固定
    TZ=Asia/Shanghai 断言字面量偏移（CI 的 UTC runner 删掉本地化即失败）。"""
    import time as time_module

    from context.postgres_long_term_memory import _pg_timestamp

    if not hasattr(time_module, "tzset"):
        pytest.skip("当前平台不支持动态时区（time.tzset）")
    previous_tz = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Shanghai"
    time_module.tzset()
    try:
        assert (
            _pg_timestamp("2026-11-02T08:30:00")
            == "2026-11-02T08:30:00+08:00"
        )
        # aware 输入原样透传（不重复本地化）
        assert (
            _pg_timestamp("2026-11-02T08:30:00+00:00")
            == "2026-11-02T08:30:00+00:00"
        )
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time_module.tzset()
    print("✓ _pg_timestamp 按固定时区本地化 naive 时间")


def test_pg_clear_and_delete_all_use_single_transaction():
    """clear_history / delete_all 在单事务内按 session_meta→chat_messages 锁序清空。

    逐表 autocommit 删除在中途失败 / 并发写入时会留下半清空账号。
    """
    from context.postgres_long_term_memory import PostgresLongTermMemory

    state: dict = {"statements": [], "locks": [], "commits": 0, "fail_at": None}

    class _Cursor:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            state["statements"].append(text)
            if "pg_advisory_xact_lock" in text and params:
                state["locks"].append(params[0])
            if state["fail_at"] is not None and text.startswith(
                "DELETE FROM " + state["fail_at"] + " "
            ):
                raise RuntimeError("db down mid-clear")

    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            if exc[0] is None:
                state["commits"] += 1
            return False

    class _Conn:
        def cursor(self):
            return _Cursor()

        def transaction(self):
            return _Txn()

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-clear"
    store._conn = _Conn()
    store._run_with_retry = lambda fn, replay_safe=True: fn()
    store._bump_shared_preference_version = lambda: None

    store.clear_history()
    assert state["commits"] == 1, "清空历史必须在单事务内提交"
    assert state["locks"][:2] == [
        "aligo:session_meta:u-pg-clear",
        "aligo:chat_messages:u-pg-clear",
    ], "advisory 锁序必须与删除路径一致（session_meta → chat_messages）"
    assert "aligo-trip-u-pg-clear" in state["locks"], (
        "清空必须与行程写者持有同一把 aligo-trip 锁（否则并发保存可在清空后落回）"
    )
    deletes = [s for s in state["statements"] if s.startswith("DELETE FROM ")]
    assert any("aligo_chat_messages" in s for s in deletes)
    assert any("aligo_session_titles" in s for s in deletes)

    state.update(statements=[], locks=[], commits=0, fail_at="aligo_trips")
    try:
        store.clear_history()
    except RuntimeError:
        pass
    else:
        raise AssertionError("中途失败必须向上抛出")
    assert state["commits"] == 0, "中途失败不能提交半清空结果"

    state.update(statements=[], locks=[], commits=0, fail_at=None)
    store.delete_all()
    assert state["commits"] == 1
    all_deletes = "\n".join(state["statements"])
    for table in (
        "aligo_preferences",
        "aligo_user_stats",
        "aligo_trip_counters",
        "aligo_session_titles",
    ):
        assert table in all_deletes, table
    print("✓ PG 清空历史 / 删除全部在单事务内按锁序执行")


def test_pg_add_chat_messages_reports_committed_count_after_lost_ack():
    """提交后连接中断的重放：重放的判重 SELECT 看到已提交行时按首次
    尝试的保留条数报告，不能把实际已写入的消息全报成跳过。"""
    import psycopg

    from context.postgres_long_term_memory import PostgresLongTermMemory

    state = {"attempt": 1}

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn
            self._rows: list[tuple] = []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            if text.startswith("SELECT session_id, role, content"):
                # 已提交行为 (user_id, role, content, session_id, created_at)
                self._rows = [
                    (row[3], row[1], row[2]) for row in self._conn.committed
                ]
            elif text.startswith("SELECT COUNT(*)"):
                self._rows = [(len(self._conn.committed),)]
            else:
                self._rows = []

        def fetchall(self):
            return list(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def executemany(self, sql, rows):
            self._conn.pending.extend(rows)

    class _Transaction:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            # 提交在服务端成功，但 COMMIT ack 丢失
            self._conn.committed.extend(self._conn.pending)
            self._conn.pending.clear()
            if state["attempt"] == 1:
                state["attempt"] = 2
                raise psycopg.OperationalError("lost commit ack")
            return False

    class _Conn:
        def __init__(self, committed=()):
            self.committed = list(committed)
            self.pending: list[tuple] = []

        def transaction(self):
            return _Transaction(self)

        def cursor(self):
            return _Cursor(self)

        def close(self):
            pass

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-lost-ack"
    store._retry_errors = (psycopg.OperationalError, psycopg.InterfaceError)
    store._non_retry_db_errors = (psycopg.errors.LockNotAvailable,)
    store._held_locks = {}
    store._conn_lock = threading.RLock()
    first = _Conn()
    store._conn = first
    store._reconnect = lambda: setattr(
        store, "_conn", _Conn(first.committed)
    )

    messages = [
        {"role": "user", "content": f"m{i}", "session_id": "s1"}
        for i in range(3)
    ]
    added = store.add_chat_messages(messages, dedupe=True)
    assert added == 3, added
    assert len(first.committed) == 3, first.committed
    print("✓ 提交 ack 丢失的重放按已提交条数报告")


def test_pg_save_preference_holds_user_cap_lock_before_count():
    """用户级偏好上限锁必须包住「类型是否存在 + COUNT」复核：删掉该锁
    或退回按类型锁时本用例立即变红（不依赖真实 PG / TEST_POSTGRES_DSN）。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-lock-order"
    store._json = lambda value: value
    order: list[str] = []

    @contextlib.contextmanager
    def fake_pref_lock(pref_type):
        order.append(f"pref:{pref_type}")
        yield

    @contextlib.contextmanager
    def fake_cap_lock():
        order.append("cap")
        yield

    store._preference_lock = fake_pref_lock
    store._preference_cap_lock = fake_cap_lock

    def fake_fetchone(sql, params=None):
        order.append("exists")
        return None

    def fake_fetchall(sql, params=None):
        order.append("count")
        return []

    store._fetchone = fake_fetchone
    store._fetchall = fake_fetchall
    store._execute = (
        lambda sql, params=None, replay_safe=True: order.append("insert")
    )
    store.save_preference("home_location", "北京")
    assert order == ["pref:home_location", "cap", "exists", "count", "insert"], (
        order
    )
    print("✓ PG 偏好上限复核在用户级锁内（删除锁即变红）")


def test_pg_save_preference_never_replays():
    """偏好 UPSERT 一律禁止重放（并发删除 + 补位会让重放变成未经上限
    复核的新增行）：方法不再暴露会被静默忽略的 replay_safe 形参，两条
    写入路径都以 replay_safe=False 执行。"""
    import contextlib
    import inspect

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    params = inspect.signature(
        PostgresLongTermMemory.save_preference
    ).parameters
    assert "replay_safe" not in params, params

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pref-replay"
    memory._json = lambda value: value
    recorded: list[bool] = []
    memory._execute = (
        lambda sql, params=None, replay_safe=True: recorded.append(replay_safe)
    )
    memory._preference_lock = lambda pref_type: contextlib.nullcontext()
    memory._preference_cap_lock = lambda: contextlib.nullcontext()

    memory._enforce_preference_cap = lambda pref_type: True
    memory.save_preference("home_location", "北京")
    memory._enforce_preference_cap = lambda pref_type: False
    memory.save_preference("home_location", "上海")
    assert recorded == [False, False], recorded

    # 非幂等写入遇到连接错误不重连重放
    memory._retry_errors = (OSError,)
    calls: list[int] = []

    def op() -> None:
        calls.append(1)
        raise OSError("lost after commit")

    with pytest.raises(MemoryPersistenceError):
        memory._run_with_retry(op, replay_safe=False)
    assert calls == [1]
    print("✓ PG 偏好写入一律禁重放，形参不再被静默忽略")


def test_pg_append_preference_aborts_when_save_lock_reconnects():
    """append 的读-合并-写：save 内层再次加锁期间的重连同样中止
    （读取时的代次贯穿整个写入）。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-append"
    memory._conn = object()
    memory._conn_generation = 0
    recorded: list[str] = []
    memory._execute = (
        lambda sql, params=None, replay_safe=True: recorded.append(sql)
    )
    memory._json = lambda value: value
    memory.get_preference = lambda pref_type: ["汉庭"]
    memory._enforce_preference_cap = lambda pref_type: False
    memory._preference_cap_lock = lambda: contextlib.nullcontext()
    calls = {"n": 0}

    @contextlib.contextmanager
    def counting_lock(pref_type):
        calls["n"] += 1
        if calls["n"] == 2:
            # append 已持有一层（可重入），save 再入时连接重建
            memory._conn = object()
            memory._conn_generation += 1
        yield

    memory._preference_lock = counting_lock
    with pytest.raises(MemoryPersistenceError):
        memory.append_preference("hotel_brands", "如家")
    assert not any(
        "INSERT INTO aligo_preferences" in sql for sql in recorded
    )

    # add_hotel_brand 走同一读-合并-写保护
    calls["n"] = 0
    memory._conn = object()
    memory._conn_generation += 10
    with pytest.raises(MemoryPersistenceError):
        memory.add_hotel_brand("希尔顿")
    assert not any(
        "INSERT INTO aligo_preferences" in sql for sql in recorded
    )
    print("✓ append/add_hotel_brand 的重连中止贯穿写入")


def test_actual_filename_samefile_fallback(monkeypatch):
    """大小写回退必须经 samefile 确认（平台无关的单元覆盖）。"""
    import os as os_module

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    # 无 user_id 字段：构造期不触发大小写冲突校验
    (Path(storage_dir) / "Alice.json").write_text("{}", encoding="utf-8")
    store = LongTermMemory("alice", storage_dir)

    monkeypatch.setattr(
        "context.long_term_memory.os.path.samefile",
        lambda left, right: True,
    )
    assert store._actual_memory_filename("alice.json") == "Alice.json"

    def deny(left, right):
        raise OSError("not same file")

    monkeypatch.setattr(
        "context.long_term_memory.os.path.samefile", deny
    )
    assert store._actual_memory_filename("alice.json") == "alice.json"
    assert callable(os_module.path.samefile)
    print("✓ 大小写回退经 samefile 确认")


def test_marker_backup_missing_self_heals(monkeypatch):
    """标记指向的备份已被清理：清标记并按无数据启动（自愈分支）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-heal2.json"
    marker = Path(f"{path}.quarantine")
    marker.write_text(
        json.dumps({"backup": str(path) + ".corrupt-gone"}),
        encoding="utf-8",
    )

    store = LongTermMemory("u-heal2", storage_dir)
    assert not marker.exists(), "失效标记必须清除"
    assert store.get_active_quarantine_backup() is None
    store.save_preference("home_location", "北京")
    assert path.exists()
    print("✓ 备份缺失的失效标记自愈")


def test_marker_backup_older_than_tombstone_self_heals(monkeypatch):
    """墓碑后无新损坏：指向旧备份的标记按孤儿清除并放行空快照。"""
    import os as os_module

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-heal3.json"
    backup = Path(f"{path}.corrupt-20260101000000000000-1")
    backup.write_text("{}", encoding="utf-8")
    tombstone = Path(f"{path}.deleted")
    tombstone.write_text("", encoding="utf-8")
    tomb_mtime = tombstone.stat().st_mtime
    os_module.utime(backup, (tomb_mtime - 10.0, tomb_mtime - 10.0))
    marker = Path(f"{path}.quarantine")
    marker.write_text(json.dumps({"backup": str(backup)}), encoding="utf-8")

    store = LongTermMemory("u-heal3", storage_dir)
    assert not marker.exists()
    assert store.get_active_quarantine_backup() is None
    assert store.get_fresh_quarantine_backup() is None
    print("✓ 孤儿备份的标记自愈")


def test_reload_write_path_rejects_case_variant_evidence(monkeypatch):
    """写路径（_reload_latest）的归属守卫：缓存实例不能接管大小写变体
    的隔离证据。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    stale = LongTermMemory("alice", storage_dir)
    backup = Path(storage_dir) / "Alice.json.corrupt-20260101000000000000-5"
    backup.write_text("{}", encoding="utf-8")
    marker = Path(storage_dir) / "alice.json.quarantine"
    marker.write_text(json.dumps({"backup": str(backup)}), encoding="utf-8")

    with pytest.raises(MemoryPersistenceError) as info:
        stale.save_preference("hotel_brands", ["汉庭"])
    assert "大小写" in str(info.value), str(info.value)
    assert marker.exists() and backup.exists()
    print("✓ 写路径拒绝大小写变体的隔离证据")


def test_delete_all_migrate_backup_ownership(monkeypatch):
    """delete_all 的迁移副本归属：大小写敏感平台只删自己的，变体平台
    拒绝删除另一账号的迁移副本。"""
    import os as os_module

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    stale = LongTermMemory("alice", storage_dir)
    other = Path(storage_dir) / "Alice.json.migrate-backup"
    other.write_text("{}", encoding="utf-8")
    alias = Path(storage_dir) / "alice.json.migrate-backup"
    if alias.exists():
        # 大小写不敏感：磁盘上只有 Alice 名下的一份（alice 视图中）
        with pytest.raises(MemoryPersistenceError) as info:
            stale.delete_all()
        assert "大小写" in str(info.value), str(info.value)
        assert other.exists(), "变体的迁移副本必须保留"
    else:
        own = alias
        own.write_text("{}", encoding="utf-8")
        assert not os_module.path.samefile(own, other)
        stale.delete_all()
        assert not own.exists(), "本账号的迁移副本应被删除"
        assert other.exists(), "另一账号的迁移副本不能删除"
    print("✓ delete_all 迁移副本归属")


def test_delete_all_marker_ownership(monkeypatch):
    """delete_all 的标记归属：变体平台拒绝删除另一账号的隔离标记。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    stale = LongTermMemory("alice", storage_dir)
    other_marker = Path(storage_dir) / "Alice.json.quarantine"
    other_marker.write_text(json.dumps({"backup": "x"}), encoding="utf-8")
    alias = Path(storage_dir) / "alice.json.quarantine"
    if alias.exists():
        with pytest.raises(MemoryPersistenceError) as info:
            stale.delete_all()
        assert "大小写" in str(info.value), str(info.value)
        assert other_marker.exists(), "变体的隔离标记必须保留"
    else:
        # 大小写敏感平台：两个标记是不同文件，本账号删除不受影响
        stale.delete_all()
        assert other_marker.exists()
    print("✓ delete_all 隔离标记归属")


def test_pg_export_size_lower_bound():
    """导出体积下界只统计 sanitize 恒等的正文，空行按未知（None）。

    下界用于 /api/export 在物化快照前拒绝已超限账号：SQL 必须只累计
    user 角色或非 { / [ 开头的助手正文（其余行 sanitize 可能重写）。
    """
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-size"
    captured: dict = {}

    def fake(sql, params=None):
        captured["sql"] = " ".join(str(sql).split())
        captured["params"] = params
        return (123456,)

    memory._fetchone = fake
    assert memory.export_size_lower_bound() == 123456
    sql = captured["sql"]
    assert "octet_length(content)" in sql
    assert "role = 'user'" in sql
    assert "left(ltrim(content), 1) NOT IN" in sql

    memory._fetchone = lambda sql, params=None: None
    assert memory.export_size_lower_bound() is None
    print("✓ PG 导出体积下界查询")


def test_pg_trip_number_watermark_reads_counter():
    """水位读取：无计数器行 = 0（已知起点）、有行取 last_number、
    查询异常按未知（None）。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-wm"

    memory._fetchone = lambda sql, params=None: None
    assert memory.get_trip_number_watermark() == 0, (
        "从未保存过行程的账号计数从 0 起号，是已知水位"
    )

    memory._fetchone = lambda sql, params=None: (7,)
    assert memory.get_trip_number_watermark() == 7

    def boom(sql, params=None):
        raise MemoryPersistenceError("db down")

    memory._fetchone = boom
    assert memory.get_trip_number_watermark() is None
    print("✓ PG 行程编号水位读取语义")


def test_json_write_layer_total_caps(monkeypatch):
    """JSON 写层的总量硬上限：绕过导入预检的并发 / 直连写入同样被拦。"""
    import utils.trip_import as trip_module
    import utils.user_import as ui_module
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    monkeypatch.setattr(trip_module, "MAX_TOTAL_TRIPS", 2)
    monkeypatch.setattr(ui_module, "_MAX_MESSAGES", 2)
    storage_dir = tempfile.mkdtemp()
    store = LongTermMemory("u-caps", storage_dir)
    store.save_trip_history(
        {"destination": "上海", "start_date": "2026-01-01"}
    )
    store.save_trip_history(
        {"destination": "杭州", "start_date": "2026-01-02"}
    )
    with pytest.raises(ValueError) as info:
        store.save_trip_histories(
            [{"destination": "成都", "start_date": "2026-02-01"}]
        )
    assert "行程总数将超过上限" in str(info.value)
    store.add_chat_messages(
        [{"role": "user", "content": "a", "session_id": "s1"}]
    )
    store.add_chat_messages(
        [{"role": "user", "content": "b", "session_id": "s1"}]
    )
    with pytest.raises(ValueError) as info:
        store.add_chat_messages(
            [{"role": "user", "content": "c", "session_id": "s1"}]
        )
    assert "消息总数将超过上限" in str(info.value)
    # 单条 / 单轮路径同样拦截（对话热路径绕过批量预检也能越限）
    with pytest.raises(MemoryPersistenceError) as info:
        store.add_chat_message("user", "c", "s1")
    assert "聊天消息总数已达上限" in str(info.value)
    with pytest.raises(MemoryPersistenceError) as info:
        store.add_chat_turn("q", "a", "s1")
    assert "聊天消息总数已达上限" in str(info.value)
    assert len(store.get_chat_history()) == 2, "越限时不得落盘任何一条"
    # 存量已越限（上限上线前的账号）：写入层只拦「跨越上限」的批次，
    # 不再永久拒绝恢复 / 追加（与导入预检的按轴基线豁免同口径）
    monkeypatch.setattr(ui_module, "_MAX_MESSAGES", 1)
    store.add_chat_message("user", "d", "s1")
    store.add_chat_messages(
        [{"role": "user", "content": "e", "session_id": "s1"}]
    )
    store.add_chat_turn("q2", "a2", "s1")
    assert len(store.get_chat_history()) == 6
    monkeypatch.setattr(trip_module, "MAX_TOTAL_TRIPS", 1)
    store.save_trip_histories(
        [{"destination": "成都", "start_date": "2026-03-01"}]
    )
    assert len(store.get_trip_history(limit=None)) == 3
    # 单条新增路径同口径：越限存量放行、只拦恰好跨越上限
    store.save_trip_history(
        {"destination": "重庆", "start_date": "2026-04-01"}
    )
    assert len(store.get_trip_history(limit=None)) == 4
    store.save_preference("home_location", "北京")
    store.save_preference("hotel_brands", ["汉庭"])
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 1)
    store.save_preference("airlines", ["国航"])
    assert len(store.get_preference()) == 3
    # 「恰好在上限」仍拒绝新增类型（只豁免已越限存量）
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 3)
    with pytest.raises(ValueError) as info:
        store.save_preference("seat", "靠窗")
    assert "偏好条目已达上限" in str(info.value)
    # 越限存量：append / 酒店品牌 / 航司的新建分支同样放行（与保存路径
    # 同一基线语义）
    helper_store = LongTermMemory("u-caps-helper", tempfile.mkdtemp())
    helper_store.save_preference("p1", "1")
    helper_store.save_preference("p2", "2")
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 1)
    store.append_preference("new_list", "v")
    assert "new_list" in store.get_preference()
    helper_store.add_hotel_brand("汉庭")
    helper_store.add_airline("东航")
    assert {"p1", "p2", "hotel_brands", "airlines"} <= set(
        helper_store.get_preference()
    )
    print("✓ JSON 写入层的总量硬上限")


def test_pg_write_layer_total_caps(monkeypatch):
    """PG 写层的总量硬上限（同一事务锁内计数 + 拦截）。"""
    import contextlib

    import utils.trip_import as trip_module
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    monkeypatch.setattr(trip_module, "MAX_TOTAL_TRIPS", 1)
    monkeypatch.setattr(ui_module, "_MAX_MESSAGES", 2)

    trips_store = object.__new__(PostgresLongTermMemory)
    trips_store.user_id = "u-pgcap"
    trips_store._conn = object()
    trips_store._advisory_lock = lambda name: contextlib.nullcontext()
    trips_store._fetchall = lambda sql, params=None: []
    trips_store._fetchone = lambda sql, params=None: None
    trips_store._execute = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("越限时不得写库")
    )
    with pytest.raises(ValueError) as info:
        trips_store.save_trip_histories(
            [
                {"destination": "上海", "start_date": "2026-01-01"},
                {"destination": "杭州", "start_date": "2026-01-02"},
            ]
        )
    assert "行程总数将超过上限" in str(info.value)

    state = {"sql": [], "count": (2,)}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def execute(self, sql, params=None):
            state["sql"].append(sql)

        def executemany(self, sql, rows):
            state["sql"].append(sql)

        def fetchone(self):
            return state["count"]

        def fetchall(self):
            return []

    class _Conn:
        def transaction(self):
            return contextlib.nullcontext()

        def cursor(self):
            return _Cursor()

    msgs_store = object.__new__(PostgresLongTermMemory)
    msgs_store.user_id = "u-pgcap"
    msgs_store._conn = _Conn()
    msgs_store._run_with_retry = lambda op, replay_safe=True: op()
    with pytest.raises(ValueError) as info:
        msgs_store.add_chat_messages(
            [{"role": "user", "content": "x", "session_id": "s1"}]
        )
    assert "消息总数将超过上限" in str(info.value)
    assert not any(
        "INSERT INTO aligo_chat_messages" in sql for sql in state["sql"]
    )
    # 批量导入与单条 / 单轮同一等锁预算（长导入互相排队不能 3s 失败）
    assert any("SET LOCAL lock_timeout" in sql for sql in state["sql"])
    # 锁序：用户级消息锁必须先于 COUNT（并发写入方在同一把锁上串行化，
    # 否则 READ COMMITTED 下各自通过计数后合计越限）
    lock_ix = [
        i
        for i, sql in enumerate(state["sql"])
        if "pg_advisory_xact_lock" in sql
    ]
    count_ix = [
        i for i, sql in enumerate(state["sql"]) if "COUNT(*)" in sql
    ]
    assert lock_ix and count_ix and max(lock_ix) < min(count_ix), state["sql"]
    # 单条 / 单轮路径同样拦截（同一事务锁内计数）
    state["sql"] = []
    with pytest.raises(MemoryPersistenceError) as info:
        msgs_store.add_chat_message("user", "x", "s1")
    assert "聊天消息总数已达上限" in str(info.value)
    state["sql"] = []
    with pytest.raises(MemoryPersistenceError) as info:
        msgs_store.add_chat_turn("q", "a", "s1")
    assert "聊天消息总数已达上限" in str(info.value)
    assert not any(
        "INSERT INTO aligo_chat_messages" in sql for sql in state["sql"]
    )
    # 存量已越限：只拦「跨越上限」的写入，不再永久拒绝（与导入预检
    # 的按轴基线豁免同口径）
    monkeypatch.setattr(ui_module, "_MAX_MESSAGES", 1)
    state["sql"] = []
    msgs_store.add_chat_message("user", "y", "s1")
    insert_ix = [
        i
        for i, sql in enumerate(state["sql"])
        if "INSERT INTO aligo_chat_messages" in sql
    ]
    assert insert_ix, state["sql"]
    lock_ix = [
        i
        for i, sql in enumerate(state["sql"])
        if "pg_advisory_xact_lock" in sql
    ]
    count_ix = [
        i for i, sql in enumerate(state["sql"]) if "COUNT(*)" in sql
    ]
    assert lock_ix and count_ix and max(lock_ix) < min(count_ix) < min(insert_ix)
    # 等锁预算在本事务内放宽（长导入持锁期间单条写入不会 3s 即失败）
    assert any("SET LOCAL lock_timeout" in sql for sql in state["sql"])
    state["sql"] = []
    msgs_store.add_chat_turn("q2", "a2", "s1")
    assert any(
        "INSERT INTO aligo_chat_messages" in sql for sql in state["sql"]
    )
    print("✓ PG 写入层的总量硬上限")


def test_delete_all_writes_tombstone_even_when_backup_removal_fails(monkeypatch):
    """备份删除失败（删除未完成）也必须写墓碑：主文件已删，旧实例写入
    不能复活数据。"""
    import context.long_term_memory as module

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-tombfail", storage_dir)
    memory.save_preference("home_location", "北京")
    stale = LongTermMemory("u-tombfail", storage_dir)
    migrate_backup = Path(storage_dir) / "u-tombfail.json.migrate-backup"
    migrate_backup.write_text("{}", encoding="utf-8")

    real_remove = module.os.remove

    def failing_remove(target):
        if str(target).endswith(migrate_backup.name):
            raise OSError("locked")
        return real_remove(target)

    monkeypatch.setattr(module.os, "remove", failing_remove)
    with pytest.raises(MemoryPersistenceError):
        memory.delete_all()
    monkeypatch.setattr(module.os, "remove", real_remove)

    assert (Path(storage_dir) / "u-tombfail.json.deleted").exists(), (
        "备份删除失败时也必须写删除标记"
    )
    stale.save_preference("hotel_brands", ["汉庭"])
    fresh = LongTermMemory("u-tombfail", storage_dir)
    assert fresh.get_preference("home_location") is None
    print("✓ 删除未完成时墓碑仍阻止旧实例复活数据")


def test_ensure_persisted_respects_tombstone():
    """恢复入口的 ensure_persisted 不复活已删除账号的陈旧快照。"""
    storage_dir = tempfile.mkdtemp()
    writer = LongTermMemory("u-ensure-tomb", storage_dir)
    writer.save_preference("home_location", "北京")
    recovery = LongTermMemory(
        "u-ensure-tomb", storage_dir, allow_quarantined=True
    )
    assert recovery.get_preference("home_location") == "北京"
    writer.delete_all()

    recovery.ensure_persisted()
    fresh = LongTermMemory("u-ensure-tomb", storage_dir)
    assert fresh.get_preference("home_location") is None, "陈旧快照不能复活"
    print("✓ ensure_persisted 尊重删除墓碑")


def test_delete_all_tombstone_written_before_removal(monkeypatch):
    """墓碑创建失败时删除中止且主文件保持完整（删除未发生，数据安全）。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-tombpre", storage_dir)
    memory.save_preference("home_location", "北京")
    path = Path(storage_dir) / "u-tombpre.json"
    assert path.exists()

    real_touch = Path.touch

    def failing_touch(self, *args, **kwargs):
        if str(self).endswith(".deleted"):
            raise OSError("disk full")
        return real_touch(self, *args, **kwargs)

    monkeypatch.setattr(Path, "touch", failing_touch)
    with pytest.raises(MemoryPersistenceError):
        memory.delete_all()
    monkeypatch.setattr(Path, "touch", real_touch)

    assert path.exists(), "墓碑创建失败时不能先删主文件"
    fresh = LongTermMemory("u-tombpre", storage_dir)
    assert fresh.get_preference("home_location") == "北京"
    print("✓ 墓碑创建失败时删除中止、数据保留")


def test_ensure_persisted_heals_corrupt_pending(monkeypatch):
    """真实的 _corrupt_pending 状态（构造期隔离改名失败）下：
    ensure_persisted 补隔离备份并重建主文件，而不是抛重载失败。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-pending-recover.json"
    path.write_text("{bad json", encoding="utf-8")

    import context.long_term_memory as module

    real_replace = module.os.replace
    calls = {"count": 0}

    def failing_replace(src, dst):
        if str(src) == str(path) and calls["count"] == 0:
            calls["count"] += 1
            raise OSError("locked")
        return real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", failing_replace)
    memory = LongTermMemory(
        "u-pending-recover", storage_dir, allow_quarantined=True
    )
    monkeypatch.setattr(module.os, "replace", real_replace)
    assert memory._corrupt_pending, "构造期隔离改名失败应留下 pending 标记"  # noqa: SLF001
    assert path.exists(), "改名失败时损坏文件仍在盘上"

    memory.ensure_persisted()
    assert path.exists(), "恢复入口应重建主文件"
    assert list(Path(storage_dir).glob("u-pending-recover.json.corrupt-*")), (
        "损坏文件应补备份"
    )
    print("✓ ensure_persisted 自愈真实 _corrupt_pending 状态")


def test_json_fallback_write_allowed_under_postgres_dsn(monkeypatch):
    """PG 故障回退 JSON 时遗留隔离备份不阻断写回（PG 恢复后切回 PG）。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "postgresql://x/y")
    storage_dir = tempfile.mkdtemp()
    (Path(storage_dir) / "u-fb.json.corrupt-20260101000000000000-1").write_text(
        "{}", encoding="utf-8"
    )
    memory = LongTermMemory("u-fb", storage_dir)
    memory.save_preference("home_location", "北京")
    assert (Path(storage_dir) / "u-fb.json").exists()
    print("✓ DSN 回退 JSON 时遗留备份不阻断写回")


def test_delete_all_clears_pending_quarantine(monkeypatch):
    """delete_all 复位 pending / fresh 隔离标记：删除后实例不再报待复核。"""
    import context.long_term_memory as module

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-del-pending.json"
    path.write_text("{bad json", encoding="utf-8")
    real_replace = module.os.replace
    calls = {"count": 0}

    def failing_replace(src, dst):
        if str(src) == str(path) and calls["count"] == 0:
            calls["count"] += 1
            raise OSError("locked")
        return real_replace(src, dst)

    monkeypatch.setattr(module.os, "replace", failing_replace)
    memory = LongTermMemory("u-del-pending", storage_dir)
    monkeypatch.setattr(module.os, "replace", real_replace)
    assert memory.has_pending_corrupt_quarantine()

    memory.delete_all()
    assert not memory.has_pending_corrupt_quarantine(), (
        "删除后不能残留 pending 隔离状态"
    )
    print("✓ delete_all 复位 pending 隔离标记")


def test_delete_all_prevents_stale_instance_resurrection():
    """删除后其它存活实例（缓存会话）的下一次写入从空快照开始：
    已删除的数据不会被旧实例整份写回。"""
    storage_dir = tempfile.mkdtemp()
    writer = LongTermMemory("u-tomb", storage_dir)
    writer.save_preference("home_location", "北京")
    stale = LongTermMemory("u-tomb", storage_dir)  # 会话打开时已持有快照
    assert stale.get_preference("home_location") == "北京"

    writer.delete_all()

    stale.save_preference("hotel_brands", ["汉庭"])
    fresh = LongTermMemory("u-tomb", storage_dir)
    assert fresh.get_preference("home_location") is None, "已删除的数据不能复活"
    assert fresh.get_preference("hotel_brands") == ["汉庭"]
    print("✓ delete_all 后旧实例写入不复活已删除数据")


def test_delete_all_removes_migrate_backup():
    """delete_all 连同 .migrate-backup（迁移前完整副本）一并清理。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-mig", storage_dir)
    memory.save_preference("home_location", "北京")
    migrate_backup = Path(storage_dir) / "u-mig.json.migrate-backup"
    migrate_backup.write_text("{}", encoding="utf-8")
    memory.delete_all()
    assert not migrate_backup.exists(), "迁移副本不能残留在磁盘上"
    print("✓ delete_all 清理迁移前副本")


def test_delete_all_removes_atomic_write_temp_files():
    """delete_all 宣称删除所有数据：崩溃遗留（fsync 与 replace 之间被
    强杀）的 .<user_id>.*.tmp 完整记忆快照必须一并清理，且不能误删
    其它账号的临时文件。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-tmpclean", storage_dir)
    memory.save_preference("home_location", "北京")
    own_tmp = Path(storage_dir) / ".u-tmpclean.deadbeef.tmp"
    own_tmp.write_text('{"user_id": "u-tmpclean"}', encoding="utf-8")
    other_tmp = Path(storage_dir) / ".other-user.deadbeef.tmp"
    other_tmp.write_text('{"user_id": "other-user"}', encoding="utf-8")
    memory.delete_all()
    assert not own_tmp.exists(), "崩溃遗留的完整快照必须随删除清理"
    assert other_tmp.exists(), "其它账号的临时文件不能被误删"
    print("✓ delete_all 清理原子写临时快照")


def test_variant_backup_guard_platform_independent(monkeypatch):
    """大小写变体隔离备份的归属守卫不依赖文件系统别名：加载与 delete_all
    在大小写敏感平台（Linux CI）同样拒绝并保留文件。"""
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    first_dir = tempfile.mkdtemp()
    second_dir = tempfile.mkdtemp()
    store = LongTermMemory("alice", first_dir)
    store.save_preference("home_location", "北京")
    own_backup = (
        Path(first_dir) / "Alice.json.corrupt-20260101000000000000-3"
    )
    own_backup.write_text("{bad json", encoding="utf-8")
    legacy = Path(second_dir) / "Alice.json.corrupt-20260101000000000000-4"
    legacy.write_text("{bad json", encoding="utf-8")

    real = LongTermMemory._corrupt_siblings

    def variant_siblings(self):
        parent = str(Path(self.db_path).parent)
        if parent == first_dir:
            return [own_backup]
        if parent == second_dir:
            return [legacy]
        return real(self)

    monkeypatch.setattr(LongTermMemory, "_corrupt_siblings", variant_siblings)
    # 加载：无标记的变体遗留备份按归属拒绝（不依赖平台别名）
    with pytest.raises(MemoryPersistenceError) as info:
        LongTermMemory("alice", second_dir)
    assert "大小写" in str(info.value), str(info.value)
    assert legacy.exists()
    # delete_all：变体备份归属冲突时拒绝删除并保留主文件与备份
    with pytest.raises(MemoryPersistenceError) as info:
        store.delete_all()
    assert "大小写" in str(info.value), str(info.value)
    assert own_backup.exists() and (Path(first_dir) / "alice.json").exists()
    print("✓ 大小写变体备份守卫（平台无关）")


def test_delete_all_reports_unremovable_backup(monkeypatch):
    """隔离备份删不掉时 delete_all 必须报错（删除未完成），不能静默
    成功后又让后续写入持续被隔离守卫拒绝。"""
    import context.long_term_memory as module

    storage_dir = tempfile.mkdtemp()
    backup = Path(storage_dir) / "u-del.json.corrupt-20260101000000000000-1"
    backup.write_text("{}", encoding="utf-8")
    memory = LongTermMemory("u-del", storage_dir)
    assert memory.get_recovered_corrupt_backup()

    real_remove = module.os.remove

    def failing_remove(target):
        if str(target).endswith(backup.name):
            raise OSError("locked")
        return real_remove(target)

    monkeypatch.setattr(module.os, "remove", failing_remove)
    with pytest.raises(MemoryPersistenceError):
        memory.delete_all()
    monkeypatch.setattr(module.os, "remove", real_remove)
    assert backup.exists(), "删除失败的备份应保留"
    print("✓ delete_all 对无法删除的隔离备份报错")


def test_corrupt_backup_does_not_move_concurrently_written_file(monkeypatch):
    """解析失败后、备份前若其它线程写入了新文件，不能把有效数据当损坏文件移走。"""
    import json as json_module
    from pathlib import Path

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-race.json"
    path.write_text("{bad json", encoding="utf-8")
    real_load = json_module.loads
    calls = {"count": 0}

    def flaky_load(text, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            # 模拟另一线程在首次解析失败后完成了新的原子写入（带可区分的偏好）
            path.write_text(
                json_module.dumps(
                    {
                        "chat_history": [],
                        "preferences": [
                            {"type": "home_location", "value": "杭州"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            raise ValueError("Expecting property name enclosed in double quotes")
        return real_load(text, *args, **kwargs)

    monkeypatch.setattr(json_module, "loads", flaky_load)
    memory = LongTermMemory("u-race", storage_dir)
    # 必须真正采用并发写入的内容，而不是丢弃后返回空数据
    assert memory.get_preference("home_location") == "杭州"
    assert path.exists(), "并发写入的有效文件不能被移走"
    assert not list(Path(storage_dir).glob("u-race.json.corrupt-*"))
    print("✓ 损坏备份不会误移并发写入的新文件")


def test_valid_json_non_object_memory_file_is_backed_up():
    """合法 JSON 但不是对象时按损坏处理；对象内字段异常读取时修复。"""
    from pathlib import Path

    for content in ("[]", "null"):
        storage_dir = tempfile.mkdtemp()
        path = Path(storage_dir) / "u-shape.json"
        path.write_text(content, encoding="utf-8")
        memory = LongTermMemory("u-shape", storage_dir)
        assert memory.get_chat_history() == [], content
        backups = list(Path(storage_dir).glob("u-shape.json.corrupt-*"))
        assert backups, f"结构异常的文件应备份：{content}"
        assert backups[0].read_text(encoding="utf-8") == content

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-shape.json"
    path.write_text('{"statistics": null}', encoding="utf-8")
    memory = LongTermMemory("u-shape", storage_dir)
    assert memory.get_chat_history() == []
    assert not list(Path(storage_dir).glob("u-shape.json.corrupt-*")), (
        "对象内的 null 字段可修复，不应备份成损坏文件"
    )
    print("✓ 非对象记忆文件备份重建；字段异常读取时修复")


def test_corrupt_pending_non_object_file_backed_up_before_write():
    """写前复核同样按损坏处理 [] / null（不能因「能解析」放行后永久写失败）。"""
    from pathlib import Path

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-pending", storage_dir)
    path = Path(storage_dir) / "u-pending.json"
    path.write_text("[]", encoding="utf-8")
    # 模拟 _load 因锁超时 / 备份失败以空快照启动：标记在、磁盘仍是坏文件
    memory._corrupt_pending = True  # noqa: SLF001 - 复现故障注入前置状态
    memory.save_preference("home_location", "北京")
    assert memory.get_preference("home_location") == "北京"
    backups = list(Path(storage_dir).glob("u-pending.json.corrupt-*"))
    assert backups, "非对象损坏文件必须补备份"
    assert backups[0].read_text(encoding="utf-8") == "[]"
    print("✓ 写前复核把非对象文件按损坏备份（写入不再永久失败）")


def test_memory_persistence_error_is_not_retriable():
    """写盘失败不能被当作可重试的网络错误（否则会重跑整轮对话、误开熔断器）。"""
    from utils.llm_resilience import is_retriable_error

    assert is_retriable_error(MemoryPersistenceError("磁盘已满")) is False
    assert is_retriable_error(OSError("network unreachable")) is True
    print("✓ 写盘失败不触发对话重试")


def test_redact_url_masks_password_containing_at():
    """密码里含未转义的 @ 时不能只隐藏第一个 @ 之前的部分。"""
    redacted = storage._redact_url("redis://default:p@ssw0rd@redis.internal:6379/0")
    assert "p@ssw0rd" not in redacted
    assert redacted == "redis://***@redis.internal:6379/0"
    assert (
        storage._redact_url("redis://redis.internal:6379/0")
        == "redis://redis.internal:6379/0"
    )
    print("✓ Redis URL 日志隐藏完整密码（含 @）")


def test_session_metadata_save_failure_raises():
    """JSON 写入失败时会话元数据操作必须抛错，不能静默返回成功。"""
    memory = LongTermMemory("u-save-fail", tempfile.mkdtemp())
    memory.add_chat_message("user", "hi", "s1")
    memory._save = lambda: False
    for setter in (
        lambda: memory.set_session_archived("s1", True),
        lambda: memory.set_session_pinned("s1", True),
        lambda: memory.set_session_title("s1", "标题"),
    ):
        with pytest.raises(MemoryPersistenceError):
            setter()
    print("✓ 会话元数据写入失败时抛错（不再静默成功）")


def test_describe_backends_configured_flags(monkeypatch):
    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    info = storage.describe_backends()
    assert info["short_term"] == "memory" and info["long_term"] == "json"
    assert info["short_term_configured"] is False
    assert info["long_term_configured"] is False

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "redis://127.0.0.1:1/0")
    storage.reset_failure_cache()
    try:
        info = storage.describe_backends()
    finally:
        storage.reset_failure_cache()
    assert info["short_term_configured"] is True
    assert info["short_term"] == "memory", "连接失败时回退进程内"
    assert info["short_term_degraded"] is True, "配置 Redis 但取不到客户端也要报降级"

    monkeypatch.setattr(storage, "_get_redis_client", lambda url: object())
    monkeypatch.setattr(storage, "redis_short_term_degraded", lambda: True)
    info = storage.describe_backends()
    assert info["short_term"] == "redis"
    assert info["short_term_degraded"] is True, "运行中故障回退要在健康信息里可见"
    print("✓ describe_backends 报告配置 / 回退状态")


def test_describe_backends_empty_url_does_not_probe_redis(monkeypatch, caplog):
    """未配置 REDIS_URL 时描述后端不得尝试创建客户端或误报「Redis 不可用」。"""
    import logging

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    storage.reset_failure_cache()
    try:
        with caplog.at_level(logging.WARNING, logger="context.storage"):
            storage.describe_backends()
            storage.describe_backends(wait_for_create=False)
        assert "Redis 不可用" not in caplog.text
        assert "redis:" not in storage._FAILED_UNTIL
    finally:
        storage.reset_failure_cache()
    print("✓ 未配置 Redis 时描述后端不触发连接探针")


def test_json_chat_history_limit_excludes_future_messages():
    """JSON 的 limit 读取排除未来时间戳（与 PG 同口径），无 limit 导出保真。"""
    from datetime import datetime, timedelta

    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-future-window", tempfile.mkdtemp())
    memory.add_chat_message("user", "真实提问", "s1")
    memory.add_chat_message("assistant", "真实回答", "s1")
    future = (datetime.now() + timedelta(days=365)).isoformat()
    for index in range(12):
        memory.add_chat_message("user", f"未来{index}", "s1", timestamp=future)

    window = memory.get_chat_history(limit=10, session_id="s1")
    assert [item["content"] for item in window] == ["真实提问", "真实回答"], window
    assert len(memory.get_chat_history(session_id="s1")) == 14, "无 limit 时保真"
    assert len(memory.get_chat_history(limit=10)) == 2, "跨会话窗口同样排除未来"
    print("✓ JSON 最近 N 条排除未来时间戳，导出路径保真")


def test_migrate_bad_session_metadata_backs_up_before_reset():
    """会话标题 / 置顶 / 归档 / 统计容器坏形状属破坏性修正：重置前留备份。"""
    from context.long_term_memory import LongTermMemory

    cases = [
        ("session_titles", ["s1"], dict),
        ("pinned_sessions", {"s1": True}, list),
        ("archived_sessions", "s1", list),
        ("statistics", ["x"], dict),
    ]
    for key, bad_value, expected_type in cases:
        storage_dir = tempfile.mkdtemp()
        payload = {
            "chat_history": [],
            "trip_history": [],
            "preferences": [],
            "session_titles": {},
            "pinned_sessions": [],
            "archived_sessions": [],
            "statistics": {},
        }
        payload[key] = bad_value
        db_path = Path(storage_dir) / "u-meta.json"
        db_path.write_text(json.dumps(payload), encoding="utf-8")

        memory = LongTermMemory("u-meta", storage_dir)
        backup = Path(storage_dir) / "u-meta.json.migrate-backup"
        assert backup.exists(), f"{key} 重置前必须留迁移备份"
        assert json.loads(backup.read_text(encoding="utf-8")) == payload
        assert isinstance(memory.data[key], expected_type), key

        memory.add_chat_message("user", "hi", "s1")
        flushed = json.loads(db_path.read_text(encoding="utf-8"))
        assert isinstance(flushed[key], expected_type), key
    print("✓ 元数据容器坏形状先备份再重置")


def test_migrate_backup_parse_cache_avoids_reparsing(monkeypatch):
    """迁移结果未落盘期间，重复加载不再整份解析已确认有效的备份。"""
    import context.long_term_memory as ltm
    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp()
    payload = {
        "preferences": [
            {"type": "home_location", "value": "A"},
            {"type": "home_location", "value": "B"},
        ]
    }
    db_path = Path(storage_dir) / "u-cache.json"
    db_path.write_text(json.dumps(payload), encoding="utf-8")
    backup = Path(storage_dir) / "u-cache.json.migrate-backup"
    backup.write_text(json.dumps(payload), encoding="utf-8")

    loads: list[str] = []
    real_load = ltm.json.load

    def counting(stream, *args, **kwargs):
        name = str(getattr(stream, "name", ""))
        if name.endswith(".migrate-backup"):
            loads.append(name)
        return real_load(stream, *args, **kwargs)

    monkeypatch.setattr(ltm.json, "load", counting)
    for _ in range(3):
        memory = LongTermMemory("u-cache", storage_dir)
        assert memory.get_preference().get("home_location") == "B"
    assert len(loads) <= 1, f"有效备份被重复解析：{loads}"
    print("✓ 有效迁移备份按 stat 指纹缓存，不再每次全量解析")


def test_write_batch_rollback_without_main_file_discards_failed_writes():
    """无主文件（新账号）时批内回滚也必须丢弃失败修改，不能被下次写入提交。"""
    import pytest

    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-new", storage_dir)
    assert not (Path(storage_dir) / "u-batch-new.json").exists()

    with pytest.raises(RuntimeError):
        with memory.write_batch():
            memory.save_preference("home_location", "上海")
            memory.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-02",
                }
            )
            raise RuntimeError("boom")

    assert "home_location" not in memory.get_preference()
    assert memory.get_trip_history(limit=None) == []

    memory.increment_query_count()
    saved = json.loads(
        (Path(storage_dir) / "u-batch-new.json").read_text(encoding="utf-8")
    )
    assert saved["preferences"] == []
    assert saved["trip_history"] == []
    print("✓ 无主文件时批内回滚丢弃失败修改，后续写入不再携带")


def test_delete_last_turn_turn_id_checked_inside_lock():
    """turn_id 在删除临界区内复核：旧快照实例不会删掉并发进程的新回合。"""
    from context.long_term_memory import LongTermMemory
    from utils.turn_meta import attach_turn_meta

    def _assistant(turn_id: str) -> str:
        return json.dumps(
            attach_turn_meta({"results": []}, {"client_turn_id": turn_id}),
            ensure_ascii=False,
        )

    storage_dir = tempfile.mkdtemp()
    first = LongTermMemory("u-turn-lock", storage_dir)
    first.add_chat_turn("同一问题", _assistant("turn-a"), "s1")

    # 另一个进程（新实例）追加同文提问：first 的内存快照仍是旧的一轮
    other = LongTermMemory("u-turn-lock", storage_dir)
    other.add_chat_turn("同一问题", _assistant("turn-b"), "s1")

    assert (
        first.delete_last_turn("s1", expect="同一问题", turn_id="turn-a") == -1
    ), "锁内重载后看到的是 turn-b，不能按旧快照删掉并发回合"
    assert len(first.get_chat_history(session_id="s1")) == 4
    assert first.delete_last_turn("s1", expect="同一问题", turn_id="turn-b") == 2
    assert len(first.get_chat_history(session_id="s1")) == 2
    print("✓ 删除最后一轮在锁内按 turn_id 复核")


def test_pg_schema_skip_backoff_avoids_repeated_lock_waits():
    """schema 锁等待超时后进入退避窗口：下一次构造不再重复等锁。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-skip-backoff/test"
    pg_module._SCHEMA_READY.discard(dsn)
    pg_module._SCHEMA_SKIP_UNTIL.pop(dsn, None)
    statements: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            statements.append(text)
            if "pg_advisory_lock" in text and "unlock" not in text:
                raise psycopg.errors.LockNotAvailable("lock timeout")

    class _Conn:
        def cursor(self):
            return _Cursor()

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store.dsn = dsn
    store._conn = _Conn()
    try:
        store._ensure_schema()
        assert statements, "首次构造应真实尝试 DDL"
        assert any("lock_timeout = '5s'" in text for text in statements)
        attempted = len(statements)
        store._ensure_schema()
        assert len(statements) == attempted, "退避窗口内不得再次尝试 DDL"
        assert dsn in pg_module._SCHEMA_SKIP_UNTIL
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(dsn, None)
    print("✓ schema 锁超时后退避，不再逐个构造等满锁超时")


def test_json_write_failures_raise():
    """所有 JSON 写操作在 _save 失败时都必须抛错（不能静默成功）。"""
    memory = LongTermMemory("u-persist-fail", tempfile.mkdtemp())
    # 先落一份健康文件：失败写入会被下一次写前重载回滚到它（无主文件时
    # 回滚为初始快照，删除 / 清空这类「有内容才写盘」的操作就没有可写项）
    memory.save_preference("home_location", "北京")
    memory.add_chat_message("user", "hi", "s1")
    memory.save_trip_history(
        {"origin": "北京", "destination": "上海", "start_date": "2026-12-05"}
    )
    memory._save = lambda: False
    actions = [
        ("偏好", lambda: memory.save_preference("home_location", "北京")),
        ("消息", lambda: memory.add_chat_message("user", "hi", "s1")),
        (
            "行程",
            lambda: memory.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-05",
                }
            ),
        ),
        ("删除偏好", lambda: memory.delete_preference("home_location")),
        ("清空历史", memory.clear_history),
    ]
    for label, action in actions:
        with pytest.raises(MemoryPersistenceError):
            action()
    print("✓ JSON 偏好 / 消息 / 行程 / 清空写盘失败均抛错")


def test_export_data_includes_session_metadata():
    from context.memory_manager import MemoryManager

    manager = MemoryManager("u-export", "s1", storage_path=tempfile.mkdtemp())
    manager.long_term.add_chat_message("user", "hi", "s1")
    manager.long_term.set_session_title("s1", "T")
    manager.long_term.set_session_pinned("s1", True)
    manager.long_term.set_session_archived("s1", True)

    data = manager.export_data()
    assert data["session_titles"]["s1"] == "T"
    assert "s1" in data["pinned_sessions"]
    assert "s1" in data["archived_sessions"]
    print("✓ 导出数据包含标题 / 置顶 / 归档")


class _CountingModel:
    """记录调用次数的假模型（用于验证总结缓存）。"""

    def __init__(self):
        self.calls = 0
        self.prompts = []

    async def __call__(self, messages, **kwargs):
        self.calls += 1
        self.prompts.append(messages)
        return {
            "content": [{"type": "text", "text": "用户偏好汉庭，常驻北京"}],
            "usage": {"input_tokens": 8, "output_tokens": 4, "time": 0.05},
        }


def test_pg_delete_duplicate_trip_keeps_last_copy():
    """PG delete_duplicate_trip：同 id 行只剩一条时拒绝删除（并发去重安全）。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._advisory_lock = lambda name: contextlib.nullcontext()
    executed: list[tuple[str, object]] = []

    def rowcount(sql, params=None, **kwargs):
        executed.append((sql, params))
        return 1

    store._execute_rowcount = rowcount
    assert store.delete_duplicate_trip("trip_9") is True
    delete_sql, delete_params = executed[-1]
    assert "DELETE FROM aligo_trips" in delete_sql
    assert "COUNT(*)" in delete_sql and ">= 2" in delete_sql
    assert delete_params == ("u1", "u1", "trip_9", "u1", "trip_9")

    executed.clear()
    store._execute_rowcount = lambda sql, params=None, **kwargs: (
        executed.append((sql, params)) or 0
    )
    assert store.delete_duplicate_trip("trip_9") is False
    assert len(executed) == 1, "只剩一条同 id 行时语句匹配 0 行（不删除）"
    print("✓ PostgreSQL delete_duplicate_trip 只剩一条时拒绝删除")


def test_pg_trip_lookup_normalizes_identity_fields():
    """PG 单条保存的去重查询按身份口径归一路线（CRLF / 控制符 / U+2028）。"""
    import contextlib

    from context.postgres_long_term_memory import (
        _TRIP_ROUTE_CONTROL_CHARS,
        PostgresLongTermMemory,
    )

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    calls: list[tuple[str, object]] = []
    store._fetchall = lambda sql, params: (calls.append((sql, params)) or [])
    store._next_trip_number = lambda: 1
    store._execute = lambda sql, params=None, **kwargs: calls.append((sql, params))

    trip_id = store._save_trip_history_locked(
        {
            "origin": "北京\r\n西城",
            "destination": "a\rb\r\nc",
            "start_date": "2026-1-5",
            "end_date": "2026-1-6",
            "purpose": "会议",
        },
        "会议",
        "a\rb\r\nc",
    )
    sql, params = calls[0]
    # 与 Python 侧 normalize_identity_text 同一投影：CRLF/CR → LF、
    # U+2028/29 → 空格、剥离控制字符（JSON 后端在 Python 侧比对）
    assert "translate(" in sql and "chr(8232)" in sql and "chr(8233)" in sql
    # 首尾空白与 Python str.strip() 同口径折叠（含空格 / 制表 / 全角空格）
    assert "btrim(" in sql and "chr(9)" in sql and "chr(32)" in sql
    assert "chr(12288)" in sql
    # BOM 剥离与行政后缀折叠也必须在 SQL 侧完成：Python 身份层两侧同口径
    assert "chr(65279)" in sql and "regexp_replace(" in sql
    assert "特别行政区|自治区|省|市" in sql
    # 省级前缀 / 繁简 / 自治区民族名别名同样镜像 Python normalize_city
    assert "新疆维吾尔自治区|广西壮族自治区|宁夏回族自治区" in sql
    assert "'^新疆维吾尔$', '新疆'" in sql
    assert "translate(destination, " in sql
    assert "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(translate(destination" in sql
    assert "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE(translate(COALESCE(origin" in sql
    # 候选键与 SQL 投影完全同口径：5 个占位符传同一身份键即可
    assert "IN (%s, %s, %s, %s, %s)" in sql
    # 空键（未提供出发地）也必须凑满 5 个参数，与 SQL 占位符个数一致
    from context.postgres_long_term_memory import _trip_route_key_candidates

    assert _trip_route_key_candidates("") == ("",) * 5
    assert _trip_route_key_candidates("杭州") == ("杭州",) * 5
    assert params == (
        "u1",
        _TRIP_ROUTE_CONTROL_CHARS,
        "a\nb\nc",
        "a\nb\nc",
        "a\nb\nc",
        "a\nb\nc",
        "a\nb\nc",
        _TRIP_ROUTE_CONTROL_CHARS,
        "北京\n西城",
        "北京\n西城",
        "北京\n西城",
        "北京\n西城",
        "北京\n西城",
    )
    assert sql.count("%s") == len(params)
    # 未提供出发地（空键）时 IN 仍须凑满 5 个参数，否则 PG 报参数个数不符
    calls.clear()
    store._save_trip_history_locked(
        {"origin": "", "destination": "杭州", "start_date": "2026-12-01"},
        "出差",
        "杭州",
    )
    sql, params = calls[0]
    assert sql.count("%s") == len(params) == 13
    # 控制符字符集必须与 strip_terminal_controls 严格一致（双后端不分叉）
    from utils.console import _TERMINAL_CONTROLS

    expected = "".join(
        chr(code)
        for code in (*range(0x01, 0x09), *range(0x0B, 0x20), *range(0x7F, 0xA0))
    )
    assert _TRIP_ROUTE_CONTROL_CHARS == expected
    assert all(_TERMINAL_CONTROLS.fullmatch(ch) for ch in expected)
    assert not _TERMINAL_CONTROLS.fullmatch("\n")
    assert not _TERMINAL_CONTROLS.fullmatch("\t")
    assert trip_id == "trip_1"
    print("✓ PostgreSQL 行程去重按身份口径归一路线")


def test_pg_trip_route_sql_projection_parity_with_python():
    """SQL 路线投影与 normalize_identity_text 对同一语料逐项等价。

    这是不依赖真实 PG 的钉死回归：SQL 模板新增 BOM 剥离 / 行政后缀折叠
    后，任何一侧口径漂移都会让同一趟行程在候选查询里漏命（重复插入）。
    """
    import re

    from context.postgres_long_term_memory import (
        _CITY_ALIASES,
        _CJK_CLASS,
        _CJK_SPACE_CLASS,
        _TRAD_FROM,
        _TRAD_TO,
        _TRIP_ROUTE_CONTROL_CHARS,
        _TRIP_ROUTE_EDGE_SPACES_SQL,
    )
    from utils.entity_normalize import _PROVINCE_PREFIXES
    from utils.trip_export import normalize_identity_text

    edge_chars = "".join(
        chr(int(code))
        for code in re.findall(r"chr\((\d+)\)", _TRIP_ROUTE_EDGE_SPACES_SQL)
    )
    controls = set(_TRIP_ROUTE_CONTROL_CHARS)
    trad = str.maketrans(_TRAD_FROM, _TRAD_TO)
    gap_re = re.compile(
        "([" + _CJK_CLASS + "])[" + _CJK_SPACE_CLASS + "]+([" + _CJK_CLASS + "])"
    )
    province_re = re.compile(
        r"(?:" + "|".join(map(re.escape, _PROVINCE_PREFIXES)) + r")(.{2,})",
        re.S,
    )

    def sql_projection(value):
        text = str(value or "").translate(trad)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        text = text.replace(" ", " ").replace(" ", " ")
        text = "".join(ch for ch in text if ch not in controls)
        text = text.replace("﻿", "")
        text = text.strip(edge_chars)
        # SQL 投影没有后行断言：同一规则执行 3 遍（与模板一致）
        for _ in range(3):
            text = gap_re.sub(r"\1\2", text)
        text = text.strip(edge_chars)
        match = province_re.fullmatch(text)
        if match:
            text = match.group(1)
        text = text.strip(edge_chars)
        match = re.fullmatch(
            r"(.{2,})(特别行政区|自治区|省|市)", text, re.S
        )
        if match:
            text = match.group(1)
        text = text.strip(edge_chars)
        text = _CITY_ALIASES.get(text, text)
        return text.strip(edge_chars)

    corpus = [
        "杭州",
        "杭州市",
        "杭州 市",
        "杭州\t市",
        "杭州　市",
        "杭州 市",
        "﻿杭州",
        "﻿杭州市",
        "杭﻿州市",
        "浙江 省",
        "广西壮族自治区",
        "香港特别行政区",
        "芒市",
        "津市",
        "沙市",
        "市",
        "自治区",
        "特别行政区",
        " 上海 ",
        "杭州\r\n市",
        "杭州 市",
        "杭州\x01市",
        "杭州市市",
        "  杭州　",
        "",
        "   ",
        "北京\r\n西城",
        # 省 + 市复合写法、自治区别名、繁简与 CJK 内部空白（本轮新增口径）
        "浙江省杭州市",
        "江苏省南京市",
        "广西壮族自治区桂林市",
        "浙江省杭州",
        "浙江省\r\n杭州",
        "云南省芒市",
        "新疆维吾尔自治区",
        "宁夏回族自治区",
        "香港特別行政區",
        "臺北",
        "烏魯木齊",
        "廈門",
        "上 海",
        "上　海",
        "上\t海",
        "New York",
        "北京 上海",
        "上海\x01",
    ]
    for value in corpus:
        assert sql_projection(value) == normalize_identity_text(value), value
    print("✓ PG 路线 SQL 投影与 Python 身份归一逐项等价")


def test_json_trip_uid_token_lifecycle():
    """JSON：新建行程发放 uid_token；编辑日期 / 路线后 UID 稳定不变。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_export import normalized_uid_token, render_trip_ics

    def uid_of(trip):
        text = render_trip_ics(trip, "u-uid")
        return next(
            line for line in text.replace("\r\n ", "").split("\r\n")
            if line.startswith("UID:")
        )

    store = LongTermMemory("u-uid", tempfile.mkdtemp())
    trip_id = store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-07",
            "purpose": "会议",
        }
    )
    record = store.get_trip_history(limit=None)[0]
    token = record.get("uid_token")
    assert token and normalized_uid_token(token) == token
    base_uid = uid_of(record)
    assert store.update_trip(
        trip_id, {"start_date": "2026-12-08", "end_date": "2026-12-10"}
    )
    updated = store.get_trip_history(limit=None)[0]
    assert updated["uid_token"] == token, "编辑日期不得更换 uid_token"
    assert uid_of(updated) == base_uid, "编辑日期后日历 UID 必须保持稳定"
    # 同身份去重保存（只刷新目的 / 时间戳）也不得更换 token
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-08",
            "end_date": "2026-12-10",
            "purpose": "客户会议",
        }
    )
    assert store.get_trip_history(limit=None)[0]["uid_token"] == token
    print("✓ JSON 行程 uid_token 生命周期（发放在编辑后稳定）")


def test_json_legacy_trip_token_backfill_rules():
    """JSON：历史行只在旧 UID 公式输入真正变化时补发 token（原文投影）。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_export import normalized_uid_token

    def make_legacy(user: str, **overrides):
        store = LongTermMemory(user, tempfile.mkdtemp())
        trip = {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-07",
            "purpose": "会议",
            **overrides,
        }
        trip_id = store.save_trip_history(trip)
        store.data["trip_history"][0].pop("uid_token", None)
        store._persist()
        return store, trip_id

    store, trip_id = make_legacy("u-uid-legacy")
    assert store.update_trip(trip_id, {"purpose": "休假"})
    assert "uid_token" not in store.get_trip_history(limit=None)[0], (
        "只改目的不得触发一次性 UID 迁移"
    )
    # 空出发地 → 字面量「出发地」：旧公式回退同一占位，UID 不变，不补发
    empty_store, empty_id = make_legacy("u-uid-legacy-empty", origin="")
    assert empty_store.update_trip(empty_id, {"origin": "出发地"})
    assert "uid_token" not in empty_store.get_trip_history(limit=None)[0], (
        "旧公式 UID 未变时不得无谓补发"
    )
    # 未补零日期被面板重存为补零 ISO：旧公式输入改变，必须补发
    unpadded_store, unpadded_id = make_legacy(
        "u-uid-legacy-unpadded", start_date="2026-1-5"
    )
    assert unpadded_store.update_trip(
        unpadded_id, {"start_date": "2026-01-05"}
    )
    token = unpadded_store.get_trip_history(limit=None)[0].get("uid_token")
    assert token and normalized_uid_token(token) == token, (
        "日期原文改写必须触发一次性迁移（否则 UID 仍会变化）"
    )
    # 真正的日期改动同样补发（保持不早于返程，写锁内会复核日期顺序）
    assert store.update_trip(trip_id, {"start_date": "2026-12-06"})
    token = store.get_trip_history(limit=None)[0].get("uid_token")
    assert token and normalized_uid_token(token) == token, (
        "改动日期时必须补发 token（一次性迁移）"
    )
    print("✓ JSON 历史行程按旧公式原文变化补发 token")


def test_json_batch_update_inherits_backup_uid_token():
    """JSON 批量恢复：既有历史行缺失 token 时继承备份里的合法 token。"""
    import tempfile

    from context.long_term_memory import LongTermMemory

    store = LongTermMemory("u-uid-inherit", tempfile.mkdtemp())
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-07",
            "purpose": "会议",
        }
    )
    store.data["trip_history"][0].pop("uid_token", None)
    store._persist()
    token = "0123456789abcdef"
    created, updated = store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-07",
                "uid_token": token,
            }
        ]
    )
    assert (created, updated) == (0, 1)
    record = store.get_trip_history(limit=None)[0]
    assert record["uid_token"] == token, "既有行缺失 token 时应继承备份值"
    # 既有合法 token 不被备份覆盖
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-07",
                "uid_token": "fedcba9876543210",
            }
        ]
    )
    assert store.get_trip_history(limit=None)[0]["uid_token"] == token
    print("✓ JSON 批量更新继承备份 token（既有合法值不覆盖）")


def test_json_save_trip_histories_preserves_or_issues_token():
    """JSON 批量保存：备份里的合法 token 沿用，非法 / 缺失补发。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_export import normalized_uid_token

    store = LongTermMemory("u-uid-batch", tempfile.mkdtemp())
    good = "0123456789abcdef"
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "uid_token": good,
            },
            {
                "origin": "北京",
                "destination": "杭州",
                "start_date": "2026-12-06",
                "uid_token": "BAD-TOKEN",
            },
            {
                "origin": "北京",
                "destination": "广州",
                "start_date": "2026-12-07",
            },
        ]
    )
    by_destination = {
        trip["destination"]: trip for trip in store.get_trip_history(limit=None)
    }
    assert by_destination["上海"]["uid_token"] == good, "合法备份 token 必须沿用"
    issued = by_destination["杭州"].get("uid_token")
    assert issued and normalized_uid_token(issued) == issued
    issued2 = by_destination["广州"].get("uid_token")
    assert issued2 and normalized_uid_token(issued2) == issued2
    print("✓ JSON 批量保存沿用 / 补发 uid_token")


def test_pg_trip_uid_token_insert_and_history_mapping():
    """PG：单条新增写入 uid_token；get_trip_history 按 JSON 同形返回。"""
    import contextlib
    from datetime import datetime as _datetime

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.trip_export import normalized_uid_token

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://uid-insert-test"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._ensure_trip_uid_column = lambda: None
    calls: list[tuple[str, object]] = []
    store._fetchall = lambda sql, params: []
    store._next_trip_number = lambda: 1
    store._abort_if_reconnected = lambda conn: None
    store._execute = lambda sql, params=None, **kwargs: calls.append((sql, params))
    store._save_trip_history_locked(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-06",
        },
        None,
        "上海",
    )
    sql, params = calls[-1]
    assert "uid_token" in sql
    token = params[-1]
    assert normalized_uid_token(token) == token, params
    # get_trip_history：token 只在该行有值时返回（与 JSON 同形）
    store._fetchall = lambda sql, params: [
        (
            "trip_1",
            "北京",
            "上海",
            "2026-12-05",
            "2026-12-06",
            None,
            None,
            token,
            _datetime(2026, 1, 1, 9, 0, 0),
        ),
        (
            "trip_2",
            "北京",
            "杭州",
            "2026-12-07",
            "2026-12-08",
            None,
            None,
            None,
            _datetime(2026, 1, 2, 9, 0, 0),
        ),
    ]
    rows = store.get_trip_history(limit=None)
    assert rows[0]["uid_token"] == token
    assert "uid_token" not in rows[1], "历史行无 token 时保持旧形状"
    print("✓ PG 单条新增与列表的 uid_token 口径")


def test_pg_update_trip_backfills_uid_token_only_on_uid_input_change():
    """PG：历史行只在改动路线 / 日期时补发 token，只改目的不补发。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.trip_export import normalized_uid_token

    legacy_row = (1, "北京", "上海", "2026-12-05", "2026-12-06", None)
    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://uid-update-test"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._ensure_trip_uid_column = lambda: None
    store._fetchone = lambda sql, params=None: legacy_row
    store._fetchall = lambda sql, params: []
    store._abort_if_reconnected = lambda conn: None
    executed: list[tuple[str, object]] = []
    store._execute = (
        lambda sql, params=None, **kwargs: executed.append((sql, params))
    )
    assert store.update_trip("trip_1", {"purpose": "休假"}) is True
    sql, _ = executed[-1]
    assert "uid_token" not in sql, "只改目的不得触发一次性 UID 迁移"
    executed.clear()
    assert store.update_trip("trip_1", {"start_date": "2026-12-06"}) is True
    sql, params = executed[-1]
    assert "uid_token = %s" in sql
    token = params[-2]
    assert normalized_uid_token(token) == token, params
    # 已有 token 的行不再补发
    store._fetchone = (
        lambda sql, params=None: (
            1,
            "北京",
            "上海",
            "2026-12-05",
            "2026-12-06",
            "0123456789abcdef",
        )
    )
    executed.clear()
    assert store.update_trip("trip_1", {"start_date": "2026-12-04"}) is True
    assert "uid_token" not in executed[-1][0]
    # 未补零日期被面板重存为补零 ISO：旧公式原文已变，必须补发
    unpadded_row = (1, "北京", "上海", "2026-1-5", "2026-1-6", None)
    store._fetchone = lambda sql, params=None: unpadded_row
    executed.clear()
    assert store.update_trip("trip_1", {"start_date": "2026-01-05"}) is True
    sql, params = executed[-1]
    assert "uid_token = %s" in sql, "日期原文改写必须触发一次性迁移"
    assert normalized_uid_token(params[-2]) == params[-2]
    print("✓ PG update_trip 按旧公式原文变化补发 token")


def test_pg_batch_update_inherits_backup_uid_token():
    """PG 批量恢复：既有行缺失 token 时 UPDATE 继承备份合法 token。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://test"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._ensure_trip_uid_column = lambda: None
    existing = (
        1,
        "trip_1",
        "北京",
        "上海",
        "2026-12-05",
        "2026-12-07",
        None,
    )
    store._fetchall = lambda sql, params: [existing]
    store._fetchone = lambda sql, params=None: (1,)
    store._abort_if_reconnected = lambda conn: None
    executed: list[tuple[str, object]] = []
    store._execute = (
        lambda sql, params=None, **kwargs: executed.append((sql, params))
    )
    token = "0123456789abcdef"
    created, updated = store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-07",
                "uid_token": token,
            }
        ]
    )
    assert (created, updated) == (0, 1)
    sql, params = executed[-1]
    assert "uid_token = %s" in sql, sql
    assert token in params, params
    # 既有合法 token 不覆盖：下一批同身份行不再带 uid_token 赋值
    existing_with_token = (
        1,
        "trip_1",
        "北京",
        "上海",
        "2026-12-05",
        "2026-12-07",
        token,
    )
    store._fetchall = lambda sql, params: [existing_with_token]
    executed.clear()
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-07",
                "uid_token": "fedcba9876543210",
            }
        ]
    )
    assert "uid_token" not in executed[-1][0]
    print("✓ PG 批量更新继承备份 token（既有合法值不覆盖）")


def test_pg_lazy_uid_column_migration():
    """DDL 整批被跳过时，首次行程调用补建 uid_token 列（每 DSN 一次）。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://lazy-uid-column"
    executed: list[str] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append(sql)
    pg_module._SCHEMA_READY.discard(store.dsn)
    pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    try:
        store._ensure_trip_uid_column()
        assert len(executed) == 1 and "ADD COLUMN IF NOT EXISTS uid_token" in executed[0]
        assert "ADD COLUMN IF NOT EXISTS session_id" in executed[0], (
            "缺 session_id 的旧表同样会被行程读写命中，懒迁移要一起补"
        )
        store._ensure_trip_uid_column()
        assert len(executed) == 1, "同一 DSN 只需补建一次"
        # 整批 schema 成功后无需再触碰 DDL
        pg_module._SCHEMA_READY.add(store.dsn)
        pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
        store._ensure_trip_uid_column()
        assert len(executed) == 1
    finally:
        pg_module._SCHEMA_READY.discard(store.dsn)
        pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    # 行程方法入口确实会触发懒迁移
    store2 = object.__new__(PostgresLongTermMemory)
    store2.user_id = "u1"
    store2.dsn = "postgresql://lazy-uid-column-2"
    store2._ensure_trip_uid_column = lambda: pg_module._TRIP_UID_COLUMN_READY.add(
        store2.dsn
    )
    store2._fetchall = lambda sql, params: []
    store2.get_trip_history(limit=None)
    assert store2.dsn in pg_module._TRIP_UID_COLUMN_READY
    pg_module._TRIP_UID_COLUMN_READY.discard(store2.dsn)
    print("✓ PG uid_token 列懒迁移（跳过 DDL 后自愈）")


def test_pg_chat_summary_does_not_fetch_message_bodies():
    """PG 会话概览只查计数与 DISTINCT 会话，不整表取回消息正文。

    计数与会话集合来自同一条语句（同一快照），避免 autocommit 下两条
    查询之间发生删除时 CLI 报出任何单一时刻都不存在的组合。
    """
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    calls: list[tuple[str, object]] = []
    store._fetchone = lambda sql, params=None: (
        calls.append((sql, params)) or (7, ["s1", "s2", None])
    )
    summary = store.get_chat_summary()
    assert summary["messages"] == 7
    assert summary["sessions"] == {"s1", "s2"}
    assert len(calls) == 1, calls
    assert "COUNT(*)" in calls[0][0]
    assert "array_agg(DISTINCT session_id)" in calls[0][0]
    assert all("content" not in sql for sql, _ in calls), "不应查询消息正文"
    print("✓ PostgreSQL 会话概览只查计数（单快照，不读正文）")


def test_pg_delete_trips_verified_checks_identity_in_lock():
    """PG 批量去重：锁内按身份复核后按主键删除，身份不符不删。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    rows = [
        (1, "trip_1", "北京", "上海", "2026-12-01", "2026-12-02"),
        (2, "trip_1", "北京", "上海", "2026-12-01", "2026-12-02"),
        (3, "trip_2", "北京", "杭州", "2026-12-05", None),
    ]
    store._fetchall = lambda sql, params=None: list(rows)
    deleted: list[object] = []
    store._execute = lambda sql, params=None, **kwargs: deleted.append(params[1])

    target = {
        "trip_id": "trip_1",
        "kept_id": "trip_1",
        "prefer_last": True,
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
    }
    removed, failure = store.delete_trips_verified([target])
    assert (removed, failure) == (1, None)
    assert deleted == [2], "同 id 副本删最后一条"

    deleted.clear()
    removed, failure = store.delete_trips_verified(
        [{**target, "destination": "广州"}]
    )
    assert removed == 0 and failure is None and deleted == []
    print("✓ PostgreSQL 批量去重在锁内按身份复核")


def test_pg_delete_trip_deletes_single_row():
    """PostgreSQL 删除行程按主键：历史库重复 trip_id 时不能整批删除。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    # advisory lock 需要真实连接；单元测试只关注按主键删除的 SQL
    store._advisory_lock = lambda name: contextlib.nullcontext()
    calls: dict[str, list[tuple[str, object]]] = {"fetch": [], "exec": []}

    def fake_fetch(sql, params):
        calls["fetch"].append((sql, params))
        return (42,)

    def fake_execute(sql, params):
        calls["exec"].append((sql, params))

    setattr(store, "_fetchone", fake_fetch)
    setattr(store, "_execute", fake_execute)
    assert store.delete_trip("trip_1") is True
    select_sql, _ = calls["fetch"][0]
    assert "ORDER BY id LIMIT 1" in select_sql
    delete_sql, delete_params = calls["exec"][0]
    assert "WHERE user_id = %s AND id = %s" in delete_sql
    assert delete_params == ("u1", 42)

    setattr(store, "_fetchone", lambda sql, params: None)
    assert store.delete_trip("missing") is False
    assert len(calls["exec"]) == 1, "不存在时不应执行删除"
    print("✓ PostgreSQL 删除行程按主键（重复 trip_id 只删一行）")


def test_null_list_fields_are_repaired():
    """preferences / chat_history / trip_history 为 null 时按空集合修复。"""
    import json as json_module
    from pathlib import Path

    for field in ("preferences", "chat_history", "trip_history"):
        storage_dir = tempfile.mkdtemp()
        path = Path(storage_dir) / "u-null.json"
        path.write_text(json_module.dumps({field: None}), encoding="utf-8")
        memory = LongTermMemory("u-null", storage_dir)
        assert memory.get_preference() == {}
        assert memory.get_chat_history() == []
        assert memory.get_trip_history(limit=None) == []
        memory.save_preference("home_location", "北京")
        assert memory.get_preference("home_location") == "北京"
        assert not list(Path(storage_dir).glob("u-null.json.corrupt-*")), field
    print("✓ null 字段读取时修复为空集合")


def test_migrate_fills_statistics_defaults():
    """statistics 缺子字段时补默认值，保存行程不再 KeyError。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-stats.json"
    path.write_text(json.dumps({"statistics": {}}), encoding="utf-8")
    memory = LongTermMemory("u-stats", storage_dir)
    trip_id = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "出差",
        }
    )
    assert trip_id == "trip_1"
    stats = memory.get_statistics()
    assert stats["total_trips"] == 1
    assert stats["frequent_destinations"] == {"上海": 1}
    print("✓ 缺失 statistics 子字段时补默认值")


def test_migrate_clamps_inflated_counters_to_list_length():
    """合法但偏大的计数器要向下对齐到真实条数（与 PG 的 COUNT(*) 同口径）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-inflated.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "hi", "session_id": "s1"}
                ],
                "trip_history": [],
                "statistics": {
                    "total_messages": 42,
                    "total_trips": 7,
                    "total_queries": 3,
                    "last_trip_number": 0,
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-inflated", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1, stats
    assert stats["total_trips"] == 0, stats
    print("✓ 迁移把偏大的计数器对齐到列表长度")


def test_migrate_rebuilds_understated_counters_from_lists():
    """合法但偏小的计数器同样按列表重建（与 PG 的 COUNT(*) 同口径）。

    手写 / 外部工具写出的统计若偏小，Markdown 导出与 CLI REPL 状态会读
    计数器，与面板 / CLI stats（按列表长度）给出不同数字。
    """
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-understated.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "hi", "session_id": "s1"},
                    {"role": "assistant", "content": "hello", "session_id": "s1"},
                ],
                "trip_history": [
                    {"trip_id": "trip_1", "destination": "上海", "start_date": "2026-12-01"}
                ],
                "statistics": {
                    "total_messages": 0,
                    "total_trips": 0,
                    "total_queries": 0,
                    "last_trip_number": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-understated", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 2, stats
    assert stats["total_trips"] == 1, stats
    print("✓ 迁移把偏小的计数器对齐到列表长度")


def test_migrate_repairs_bad_statistics_values():
    """计数器为 null / 字符串时必须修复，否则每次写入都抛 TypeError。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-bad-stats.json"
    path.write_text(
        json.dumps(
            {
                "statistics": {
                    "total_messages": None,
                    "total_trips": "12",
                    "last_trip_number": None,
                }
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-bad-stats", storage_dir)
    memory.add_chat_message("user", "hi", "s1")
    assert memory.get_statistics()["total_messages"] == 1
    memory.increment_query_count()
    assert memory.get_statistics()["total_queries"] == 1
    trip_id = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-02",
            "purpose": "出差",
        }
    )
    assert trip_id == "trip_1", "last_trip_number 为 null 时也应从 1 开始编号"
    print("✓ statistics 计数器为 null / 字符串时自动修复")


def test_migrate_clamps_out_of_range_statistics_counters():
    """负数 / 超 2^53-1 的计数器在迁移时归零并触发破坏性备份。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-stats-range.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [],
                "trip_history": [],
                "statistics": {
                    "total_messages": 0,
                    "total_queries": -5,
                    "total_trips": 0,
                    "last_trip_number": 0,
                    "frequent_destinations": {"上海": -3, "北京": 10**400},
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-stats-range", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_queries"] == 0, "负计数归零"
    assert stats["frequent_destinations"] == {"上海": 0, "北京": 0}, stats
    assert (Path(storage_dir) / "u-stats-range.json.migrate-backup").exists(), (
        "非法计数属于破坏性修正，必须保留迁移前副本"
    )
    print("✓ 统计计数器负数 / 超大值归零并备份")


def test_migrate_drops_non_object_entries():
    """chat_history / trip_history 里的非对象元素在迁移时丢弃。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-bad-entry.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    None,
                    "oops",
                    {"role": "user", "content": "hi", "session_id": "s1"},
                ],
                "trip_history": [42, ["x"]],
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-bad-entry", storage_dir)
    assert len(memory.get_chat_history()) == 1
    assert memory.get_trip_history(limit=None) == []
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1, "丢弃坏条目后计数与列表同步"
    assert stats["total_trips"] == 0
    memory.add_chat_message("user", "again", "s1")
    assert len(memory.get_chat_history()) == 2
    print("✓ 非对象历史记录在迁移时被丢弃")


def test_migrate_recomputes_counters_after_dropping_entries():
    """坏条目被丢弃后旧总数不能保留（统计会永久偏大）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-bad-count.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    None,
                    {"role": "user", "content": "hi", "session_id": "s1"},
                ],
                "trip_history": [7],
                "statistics": {
                    "total_messages": 5,
                    "total_trips": 3,
                    "total_queries": 9,
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-bad-count", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1, stats
    assert stats["total_trips"] == 0, stats
    assert stats["total_queries"] == 9, "与列表无关的计数保持原值"
    print("✓ 丢弃坏条目后重算 total_messages / total_trips")


def test_migrate_missing_last_trip_number_is_not_destructive():
    """缺少 last_trip_number 是正常初始状态：不产生 .migrate-backup 与告警。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-fresh.json"
    # 新建用户第一轮落盘后的典型形状（没有 last_trip_number）
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "hi", "session_id": "s1"}
                ],
                "trip_history": [],
                "preferences": [],
                "statistics": {
                    "total_messages": 1,
                    "total_queries": 0,
                    "total_trips": 0,
                    "frequent_destinations": {},
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-fresh", storage_dir)
    memory.add_chat_message("user", "again", "s1")
    assert not (Path(storage_dir) / "u-fresh.json.migrate-backup").exists(), (
        "正常文件不应触发破坏性迁移备份"
    )
    print("✓ 缺失 last_trip_number 不再误报破坏性迁移")


def test_migrate_nested_empty_preference_does_not_shadow_valid_value():
    """旧版嵌套容器里的空值项不能影子覆盖同类型有效偏好并在写盘后丢失。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-nested-null.json"
    path.write_text(
        json.dumps(
            {
                "preferences": [
                    {"type": "hotel_brands", "value": ["汉庭"]},
                    {
                        "type": "preferences",
                        "value": [
                            {"type": "home_location", "value": "上海"},
                            {"type": "hotel_brands", "value": None},
                        ],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-nested-null", storage_dir)
    preferences = memory.get_preference()
    assert preferences["hotel_brands"] == ["汉庭"], preferences
    assert preferences["home_location"] == "上海", preferences
    # 写盘一次后再加载：空值项不能被固化后按顶层空值清洗掉有效偏好
    memory.save_preference("meal_preference", "素")
    reloaded = LongTermMemory("u-nested-null", storage_dir)
    assert reloaded.get_preference()["hotel_brands"] == ["汉庭"]
    print("✓ 嵌套空值偏好不再影子覆盖有效值")


def test_migrate_backfills_missing_trip_ids():
    """缺 trip_id 的历史行程在加载时补发编号：编辑 / 删除不再恒 404。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-no-trip-id.json"
    path.write_text(
        json.dumps(
            {
                "trip_history": [
                    {
                        "destination": "上海",
                        "start_date": "2026-12-01",
                        "end_date": "2026-12-02",
                    },
                    {
                        "trip_id": "trip_2",
                        "destination": "杭州",
                        "start_date": "2026-12-03",
                        "end_date": "2026-12-04",
                    },
                    {
                        "destination": "成都",
                        "start_date": "2026-12-05",
                        "end_date": "2026-12-06",
                    },
                ],
                "statistics": {"last_trip_number": 2},
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-no-trip-id", storage_dir)
    trips = memory.get_trip_history(limit=None)
    ids = [trip.get("trip_id") for trip in trips]
    assert all(ids), ids
    assert ids[1] == "trip_2", "已有编号不能被改写"
    assert len(set(ids)) == 3, ids
    # 按补发的 id 删除能命中（面板「删除后复活」的根因）
    assert memory.delete_trip(ids[0]) is True
    remaining = [trip.get("trip_id") for trip in memory.get_trip_history(limit=None)]
    assert remaining == [ids[1], ids[2]], remaining
    # 写盘后重新加载：编号保持稳定（每次加载确定性补发）
    reloaded = LongTermMemory("u-no-trip-id", storage_dir)
    assert [trip.get("trip_id") for trip in reloaded.get_trip_history(limit=None)] == [
        ids[1],
        ids[2],
    ]
    print("✓ 缺编号历史行程加载时补发 trip_id")


def test_migrate_sanitizes_invalid_preferences():
    """type 非字符串 / 缺 value 的偏好记录在迁移时丢弃（否则整文件被隔离）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-bad-pref.json"
    path.write_text(
        json.dumps(
            {
                "preferences": [
                    {"type": ["hotel_brands"], "value": "汉庭"},
                    {"type": "home_location"},
                    {"type": "airlines", "value": "东航"},
                    {
                        "type": "preferences",
                        "value": [{"type": "hotel_brands"}, "x"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-bad-pref", storage_dir)
    assert memory.get_preference() == {"airlines": "东航"}
    # 破坏性清洗必须留备份
    assert (Path(storage_dir) / "u-bad-pref.json.migrate-backup").exists()
    print("✓ 非法偏好记录在迁移时清洗并备份")


def test_migrate_normalizes_non_finite_preference_values():
    """存量 Infinity / NaN 偏好值在迁移时归一为 null，全空记录丢弃。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-inf-pref.json"
    path.write_text(
        json.dumps(
            {
                "preferences": [
                    {"type": "budget_level", "value": float("inf")},
                    {"type": "airlines", "value": ["东航", float("nan")]},
                ]
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-inf-pref", storage_dir)
    prefs = memory.get_preference()
    assert "budget_level" not in prefs, "整条非有限值按空值丢弃"
    assert prefs["airlines"] == ["东航", None], prefs
    assert (Path(storage_dir) / "u-inf-pref.json.migrate-backup").exists()
    print("✓ 存量非有限偏好值归一为 null")


def test_migrate_backup_truncated_is_rebuilt():
    """半截 / 不可解析的迁移备份必须重建，不能「存在即跳过」。"""
    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp()
    original = {"preferences": [{"type": ["bad"], "value": "x"}]}
    db_path = Path(storage_dir) / "u-half.json"
    db_path.write_text(json.dumps(original), encoding="utf-8")
    backup = Path(storage_dir) / "u-half.json.migrate-backup"
    backup.write_text('{"preferences": [{"type": ["bad"', encoding="utf-8")

    memory = LongTermMemory("u-half", storage_dir)
    memory.get_preference()  # 触发迁移 → 备份

    rebuilt = json.loads(backup.read_text(encoding="utf-8"))
    assert isinstance(rebuilt, dict), rebuilt
    assert rebuilt == original, "备份必须是完整快照"
    print("✓ 半截迁移备份被重建为完整快照")


def test_migrate_backup_deeply_nested_is_rebuilt():
    """深嵌套（RecursionError）的迁移备份同样按不可解析重建，不能隔离主文件。"""
    storage_dir = tempfile.mkdtemp()
    original = {"preferences": [{"type": ["bad"], "value": "x"}]}
    db_path = Path(storage_dir) / "u-deep.json"
    db_path.write_text(json.dumps(original), encoding="utf-8")
    backup = Path(storage_dir) / "u-deep.json.migrate-backup"
    # 语法合法但嵌套深度超限：json.load 抛 RecursionError（非 ValueError）
    backup.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")

    memory = LongTermMemory("u-deep", storage_dir)
    memory.get_preference()

    assert db_path.exists(), "健康主文件不能被改名隔离"
    assert not list(Path(storage_dir).glob("u-deep.json.corrupt-*"))
    assert not (Path(storage_dir) / "u-deep.json.quarantine").exists()
    rebuilt = json.loads(backup.read_text(encoding="utf-8"))
    assert rebuilt == original, "备份必须被重建为迁移前的完整快照"
    print("✓ 深嵌套迁移备份被重建，主文件不被隔离")


def test_memory_file_with_utf8_bom_loads():
    """外部工具重存产生的 UTF-8 BOM 合法存档：正常加载、不隔离，写入自愈。"""
    storage_dir = tempfile.mkdtemp()
    db_path = Path(storage_dir) / "u-bom8.json"
    payload = {
        "trip_history": [
            {
                "trip_id": "trip_1",
                "destination": "北京",
                "start_date": "2026-01-02",
            }
        ]
    }
    db_path.write_bytes(
        b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8")
    )

    memory = LongTermMemory("u-bom8", storage_dir)
    assert memory.get_trip_history(limit=None)[0]["destination"] == "北京"
    assert not list(Path(storage_dir).glob("u-bom8.json.corrupt-*"))
    assert not (Path(storage_dir) / "u-bom8.json.quarantine").exists()
    # 下一次写入落盘为无 BOM 的规范 UTF-8
    memory.save_preference("home_location", "上海")
    assert not db_path.read_bytes().startswith(b"\xef\xbb\xbf")
    print("✓ UTF-8 BOM 存档正常加载并自愈为无 BOM")


def test_memory_file_with_utf16_bom_loads():
    """Windows 记事本「另存为 Unicode」的 UTF-16 合法存档：正常加载。"""
    storage_dir = tempfile.mkdtemp()
    db_path = Path(storage_dir) / "u-bom16.json"
    payload = {
        "trip_history": [
            {
                "trip_id": "trip_1",
                "destination": "上海",
                "start_date": "2026-03-01",
            }
        ]
    }
    db_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-16")

    memory = LongTermMemory("u-bom16", storage_dir)
    assert memory.get_trip_history(limit=None)[0]["destination"] == "上海"
    assert not list(Path(storage_dir).glob("u-bom16.json.corrupt-*"))
    assert not (Path(storage_dir) / "u-bom16.json.quarantine").exists()
    print("✓ UTF-16 BOM 存档正常加载")


def test_oversized_trip_id_does_not_quarantine_memory():
    """超长 trip_id 不参与编号水位，缺编号补发不再把整份合法存档隔离。"""
    storage_dir = tempfile.mkdtemp()
    huge_id = "trip_" + "9" * 5000
    db_path = Path(storage_dir) / "u-huge-trip.json"
    db_path.write_text(
        json.dumps(
            {
                "trip_history": [
                    {
                        "trip_id": huge_id,
                        "destination": "北京",
                        "start_date": "2026-01-02",
                    },
                    {"destination": "上海", "start_date": "2026-01-03"},
                ],
                "statistics": {"last_trip_number": 0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    memory = LongTermMemory("u-huge-trip", storage_dir)
    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 2, trips
    assert trips[0]["trip_id"] == huge_id, "超长原编号原样保留"
    assert trips[1]["trip_id"] == "trip_1", "缺编号按合法水位补发"
    assert db_path.exists()
    assert not list(Path(storage_dir).glob("u-huge-trip.json.corrupt-*"))
    assert not (Path(storage_dir) / "u-huge-trip.json.quarantine").exists()
    assert memory._next_trip_id() == "trip_2"
    print("✓ 超长 trip_id 不再触发整份存档隔离")


def test_oversized_trip_id_does_not_break_trip_writes():
    """全部行都有（超长）编号时，新增 / 删除行程仍可用。"""
    storage_dir = tempfile.mkdtemp()
    huge_id = "trip_" + "9" * 5000
    (Path(storage_dir) / "u-huge-trip-w.json").write_text(
        json.dumps(
            {
                "trip_history": [
                    {
                        "trip_id": huge_id,
                        "destination": "北京",
                        "start_date": "2026-01-02",
                    }
                ],
                "statistics": {"last_trip_number": 0},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    memory = LongTermMemory("u-huge-trip-w", storage_dir)
    new_id = memory.save_trip_history(
        {"destination": "广州", "origin": "北京", "start_date": "2026-02-01"}
    )
    assert new_id == "trip_1", new_id
    assert memory.delete_trip(huge_id) is True
    print("✓ 超长 trip_id 不影响后续行程写入 / 删除")



def test_migrate_backup_valid_is_not_overwritten():
    """已有可解析备份仍保留首份（迁移备份不反复覆盖）。"""
    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp()
    db_path = Path(storage_dir) / "u-keep.json"
    db_path.write_text(
        json.dumps({"preferences": [{"type": ["bad"], "value": "x"}]}),
        encoding="utf-8",
    )
    backup = Path(storage_dir) / "u-keep.json.migrate-backup"
    backup.write_text(json.dumps({"sentinel": True}), encoding="utf-8")

    memory = LongTermMemory("u-keep", storage_dir)
    memory.get_preference()

    assert json.loads(backup.read_text(encoding="utf-8")) == {"sentinel": True}
    print("✓ 有效迁移备份保留首份不被覆盖")


def test_migrate_backup_file_is_owner_only():
    """迁移备份含完整用户数据：创建后必须收紧为 0600（不随 umask 共享）。"""
    import context.long_term_memory as ltm

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-perm.json"
    path.write_text(
        json.dumps({"preferences": [{"type": ["bad"], "value": "x"}]}),
        encoding="utf-8",
    )
    calls: list[tuple[str, int]] = []
    original_chmod = os.chmod

    def record_chmod(target: object, mode: int) -> None:
        calls.append((str(target), mode))
        original_chmod(target, mode)

    setattr(ltm.os, "chmod", record_chmod)
    try:
        memory = LongTermMemory("u-perm", storage_dir)
        assert memory.get_preference() == {}
    finally:
        setattr(ltm.os, "chmod", original_chmod)
    backup = str(Path(storage_dir) / "u-perm.json.migrate-backup")
    assert Path(backup).exists(), "破坏性迁移必须留备份"
    assert (backup, 0o600) in calls, calls
    print("✓ 迁移备份按 0600 创建")


def test_migrate_backup_early_return_tightens_permissions(tmp_path):
    """已有可解析备份的两个早退分支也要收紧 0600（旧版 / 手工复制为 0644）。"""
    import stat as stat_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")

    storage_dir = tmp_path / "memory"
    storage_dir.mkdir()
    db_path = storage_dir / "u-keep-perm.json"
    db_path.write_text(
        json.dumps({"preferences": [{"type": ["bad"], "value": "x"}]}),
        encoding="utf-8",
    )
    backup = storage_dir / "u-keep-perm.json.migrate-backup"
    backup.write_text(json.dumps({"sentinel": True}), encoding="utf-8")
    os.chmod(backup, 0o644)

    memory = LongTermMemory("u-keep-perm", str(storage_dir))
    memory.get_preference()
    assert stat_module.S_IMODE(backup.stat().st_mode) == 0o600

    # 补做备份（_retry_pending_migration_backup）的早退分支同口径
    os.chmod(backup, 0o644)
    memory._migration_backup_pending = True
    memory._retry_pending_migration_backup()
    assert stat_module.S_IMODE(backup.stat().st_mode) == 0o600
    print("✓ 迁移备份早退分支也收紧为 0600")


def test_corrupt_backup_is_tightened_to_owner_only(tmp_path):
    """损坏隔离备份是完整用户快照：rename 后必须收紧为 0600。"""
    import stat as stat_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")

    storage_dir = tmp_path / "memory"
    storage_dir.mkdir()
    db_path = storage_dir / "u-corrupt-perm.json"
    db_path.write_text('{"broken": ', encoding="utf-8")
    os.chmod(db_path, 0o644)

    LongTermMemory("u-corrupt-perm", str(storage_dir))

    backups = list(storage_dir.glob("u-corrupt-perm.json.corrupt-*"))
    assert len(backups) == 1, backups
    assert stat_module.S_IMODE(backups[0].stat().st_mode) == 0o600
    print("✓ 损坏隔离备份收紧为 0600")


def test_load_tightens_legacy_main_file_permissions(tmp_path):
    """只读加载路径也要收紧存量 0644 主文件（只读账号等不到 _save）。"""
    import stat as stat_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")

    storage_dir = tmp_path / "memory"
    storage_dir.mkdir()
    db_path = storage_dir / "u-legacy-perm.json"
    db_path.write_text(json.dumps({}), encoding="utf-8")
    os.chmod(db_path, 0o644)

    LongTermMemory("u-legacy-perm", str(storage_dir))

    assert stat_module.S_IMODE(db_path.stat().st_mode) == 0o600
    print("✓ 加载路径收紧存量主文件为 0600")


def test_new_memory_dir_is_private_and_existing_dir_untouched(tmp_path):
    """新建记忆目录 0700；已存在目录保持原状（可能是有意共享的部署）。"""
    import stat as stat_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")

    fresh = tmp_path / "new-parent" / "memory"
    LongTermMemory("u-new-dir", str(fresh))
    assert stat_module.S_IMODE(fresh.stat().st_mode) == 0o700

    existing = tmp_path / "existing-memory"
    existing.mkdir()
    os.chmod(existing, 0o755)
    LongTermMemory("u-existing-dir", str(existing))
    assert stat_module.S_IMODE(existing.stat().st_mode) == 0o755
    print("✓ 新建记忆目录 0700，已存在目录保持原状")


def test_pg_data_error_wrapped_as_persistence_failure():
    """psycopg DataError（NUL 文本等）包装为 MemoryPersistenceError（503 而非 500）。"""
    import psycopg

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    memory = PostgresLongTermMemory.__new__(PostgresLongTermMemory)
    memory._retry_errors = (psycopg.OperationalError, psycopg.InterfaceError)

    def _fail():
        raise psycopg.DataError(
            "PostgreSQL text fields cannot contain NUL (0x00) bytes"
        )

    with pytest.raises(MemoryPersistenceError):
        memory._run_with_retry(_fail)
    print("✓ psycopg DataError 包装为持久化失败")


def test_pg_reconnects_after_connection_error():
    """连接被服务端终止后自动重连并重试一次。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Boom(Exception):
        pass

    class _BrokenConn:
        def cursor(self):
            raise _Boom("server closed the connection")

    class _GoodCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            self.sql = sql

        def fetchall(self):
            return [(1,)]

    class _GoodConn:
        def cursor(self):
            return _GoodCursor()

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://example/db"
    store._conn = _BrokenConn()
    store._retry_errors = (_Boom,)
    reconnects = []

    def fake_reconnect():
        reconnects.append(True)
        store._conn = _GoodConn()

    store._reconnect = fake_reconnect
    assert store._fetchall("SELECT 1") == [(1,)]
    assert reconnects == [True], "连接级错误后应重连一次并重试"
    print("✓ PostgreSQL 连接失效后重连重试")


def test_pg_close_blocks_late_writes_and_reconnect():
    """close 后迟到的写入按持久化失败拒绝，不得自动重连造出会话外的连接。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Conn:
        def __init__(self):
            self.closed = False

        def close(self):
            self.closed = True

    store = object.__new__(PostgresLongTermMemory)
    store._conn = _Conn()
    store._closed = False
    store._conn_lock = threading.RLock()
    store._retry_errors = ()
    store._schema_drift_errors = ()
    store._non_retry_db_errors = ()
    connects: list[bool] = []

    def fake_connect():
        connects.append(True)
        return _Conn()

    store._connect = fake_connect
    store.close()
    assert store._conn.closed is True
    assert store._closed is True
    with pytest.raises(MemoryPersistenceError):
        store._execute("SELECT 1")
    with pytest.raises(MemoryPersistenceError):
        with store._advisory_lock("lock-name"):
            pass
    assert connects == [], "已关闭实例不得自动重连"
    store.close()
    assert store._closed is True, "close 必须幂等"
    print("✓ close 后迟到写入拒绝且不重连")


def _restore_local() -> None:
    """恢复默认本地后端配置（本文件的配置改动不能泄漏到后续测试）。"""
    _set("redis_url", "")
    _set("postgres_dsn", "")


def test_describe_reports_actual_backend_after_cooldown(monkeypatch):
    """冷却过期后、下一次创建之前：描述仍反映实际在用的回退后端。"""
    _set("redis_url", "")
    _set("postgres_dsn", "postgresql://user:pass@127.0.0.1:1/db")
    try:

        def broken_pg(user_id, dsn):
            raise ConnectionError("refused")

        monkeypatch.setattr(storage, "PostgresLongTermMemory", broken_pg)
        memory = storage.create_long_term_memory("u-actual", tempfile.mkdtemp())
        assert isinstance(memory, LongTermMemory)
        # 模拟冷却过期：仅凭时间戳会误报 postgres，但实际仍是 JSON
        monkeypatch.setattr(storage, "_failed_recently", lambda key: False)
        info = storage.describe_backends()
        assert info["long_term"] == "json"
        assert info["long_term_degraded"] is True
    finally:
        _restore_local()
    print("✓ 后端描述使用实际创建结果而不是时间戳推断")


def test_strict_long_term_raises_when_unreachable():
    """strict 创建在 PG 不可用时抛 MemoryPersistenceError（不回退 JSON）。"""
    _set("redis_url", "")
    _set("postgres_dsn", "postgresql://user:pass@127.0.0.1:1/db")
    try:
        storage.create_long_term_memory("u-strict", tempfile.mkdtemp(), strict=True)
    except MemoryPersistenceError as exc:
        assert "PostgreSQL" in str(exc)
    else:
        raise AssertionError("strict 创建应抛 MemoryPersistenceError")
    finally:
        _restore_local()
    print("✓ strict 创建在 PG 不可用时直接失败")


def test_strict_error_message_redacts_dsn(monkeypatch):
    """strict 失败的错误文本与日志不带 DSN 凭据（userinfo / 查询串被清除）。"""
    dsn = "postgresql://user:SECRET@127.0.0.1:1/db?password=SECRET"
    _set("redis_url", "")
    _set("postgres_dsn", dsn)
    try:

        def boom(user_id, dsn_arg):
            raise RuntimeError(f"could not connect to {dsn_arg}")

        monkeypatch.setattr(storage, "PostgresLongTermMemory", boom)
        with pytest.raises(MemoryPersistenceError) as info:
            storage.create_long_term_memory(
                "u-redact", tempfile.mkdtemp(), strict=True
            )
        message = str(info.value)
        assert "SECRET" not in message, message
        assert "***@" in message
    finally:
        _restore_local()
    print("✓ strict 错误文本脱敏 DSN 凭据")


def test_strict_long_term_raises_during_cooldown():
    """冷却期内 strict 创建直接失败；非 strict 仍回退 JSON 保持可用。"""
    dsn = "postgresql://user:pass@db.example/aligo"
    _set("redis_url", "")
    _set("postgres_dsn", dsn)
    try:
        storage._mark_failed(f"postgres:{dsn}")
        try:
            storage.create_long_term_memory(
                "u-strict2", tempfile.mkdtemp(), strict=True
            )
        except MemoryPersistenceError as exc:
            assert "冷却" in str(exc)
        else:
            raise AssertionError("冷却期 strict 创建应失败")
        memory = storage.create_long_term_memory("u-strict2", tempfile.mkdtemp())
        assert isinstance(memory, LongTermMemory)
    finally:
        _restore_local()
    print("✓ 冷却期 strict 创建失败、非 strict 回退 JSON")


def test_pg_success_marks_actual_backend(monkeypatch):
    """PG 创建成功：记录实际后端为 postgres（describe_backends 同口径）。"""
    _set("redis_url", "")
    _set("postgres_dsn", "postgresql://user:pass@db.example/aligo")
    try:

        class _FakePg:
            def __init__(self, user_id, dsn):
                self.user_id = user_id
                self.dsn = dsn

        monkeypatch.setattr(storage, "PostgresLongTermMemory", _FakePg)
        memory = storage.create_long_term_memory("u-pg-ok", tempfile.mkdtemp())
        assert isinstance(memory, _FakePg)
        assert storage.describe_backends()["long_term"] == "postgres"
    finally:
        _restore_local()
    print("✓ PG 创建成功时记录实际后端")


def test_redis_import_failure_falls_back(monkeypatch):
    """redis 包未安装：短期记忆回退进程内实现（返回 None，不抛出）。"""
    storage.reset_failure_cache()
    monkeypatch.setitem(sys.modules, "redis", None)
    assert storage._get_redis_client("redis://localhost:1/0") is None
    print("✓ redis 未安装时回退 None")


def test_redact_url_masks_query_password():
    """redis-py 接受查询串里的 password 参数，日志脱敏必须覆盖。"""
    redacted = storage._redact_url(
        "redis://redis.internal:6379/0?password=s3cret&ssl=true"
    )
    assert "s3cret" not in redacted
    assert "password=***" in redacted and "ssl=true" in redacted
    assert storage._redact_url("redis://h:6379/0?Password=abc").endswith(
        "Password=***"
    )
    print("✓ Redis URL 查询串密码脱敏")


def test_reset_failure_cache_resets_short_term_degraded():
    """reset_failure_cache 同时清除短期记忆的降级冷却（测试 / 热更新用）。"""
    from context import short_term_memory as module

    module._redis_degraded_until = module.time.monotonic() + 60
    assert module.redis_short_term_degraded() is True
    storage.reset_failure_cache()
    assert module.redis_short_term_degraded() is False
    print("✓ reset_failure_cache 清除短期记忆降级")


def test_pg_failed_retry_wrapped_as_memory_error():
    """重连后仍失败：包装为 MemoryPersistenceError（按存储不可用降级）。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    class _Boom(Exception):
        pass

    class _BrokenConn:
        def cursor(self):
            raise _Boom("server closed the connection")

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://example/db"
    store._conn = _BrokenConn()
    store._retry_errors = (_Boom,)

    def broken_reconnect():
        raise _Boom("connection refused")

    store._reconnect = broken_reconnect
    try:
        store._fetchall("SELECT 1")
    except MemoryPersistenceError as exc:
        assert "PostgreSQL" in str(exc)
    else:
        raise AssertionError("重试后仍失败应包装为 MemoryPersistenceError")
    print("✓ PostgreSQL 重试失败包装为存储不可用")


def test_falsey_preferences_included_in_context():
    """0 / False 是合法偏好，必须进入 Agent 上下文；空串视为未设置。"""
    from context.memory_manager import MemoryManager

    manager = MemoryManager("u-falsey", "s1", storage_path=tempfile.mkdtemp())
    manager.long_term.save_preference("budget_level", 0)
    manager.long_term.save_preference("window_seat", False)
    # 空串视为未设置：存储写入口已拒绝空值，直接写历史脏数据模拟
    # 旧版本落库（加载期会丢弃该行）
    memory_file = Path(manager.long_term.db_path)
    raw = json.loads(memory_file.read_text(encoding="utf-8"))
    raw.setdefault("preferences", []).append(
        {"type": "home_location", "value": ""}
    )
    memory_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    manager.reload_long_term()
    text = manager.get_context_for_agent()
    assert "budget_level: 0" in text
    assert "window_seat: False" in text
    assert "home_location" not in text
    print("✓ 0 / False 偏好进入上下文，空串不算")


def test_path_locks_do_not_grow_unbounded():
    """路径锁为弱引用：实例释放后自动移除，不随用户数无限增长。"""
    import gc

    from context import long_term_memory as lt

    storage_dir = tempfile.mkdtemp()
    for index in range(40):
        memory = LongTermMemory(f"u-weak-{index}", storage_dir)
        del memory
    gc.collect()
    assert len(lt._PATH_LOCKS) < 40, "锁表应随实例释放收缩"
    print("✓ 路径锁为弱引用，不随用户数无限增长")


def test_load_holds_path_lock():
    """读取全程持锁：Windows 上打开的文件句柄会让并发 os.replace 失败。"""
    import json as json_module

    from context import long_term_memory as lt

    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-lock.json"
    path.write_text(json_module.dumps({"chat_history": []}), encoding="utf-8")
    lock = lt._lock_for_path(str(path))
    real_load = json_module.loads
    checked = {"n": 0}

    def load_inside_lock(text, *args, **kwargs):
        checked["n"] += 1
        assert getattr(lock, "_is_owned")(), "读取应在按路径锁内进行"
        return real_load(text, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(json_module, "loads", load_inside_lock)
        LongTermMemory("u-lock", storage_dir)
    assert checked["n"] >= 1
    print("✓ 记忆文件读取全程持锁")


def test_summary_not_starved_by_long_current_session():
    """当前会话超过总结窗口时，跨会话总结仍含其它会话与 NULL 会话历史。"""
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-starve", "s-current", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term.add_chat_message("user", "较早的其它会话内容", "s-other")
    manager.long_term.add_chat_message("user", "无会话归属的旧消息", None)
    for index in range(60):
        manager.long_term.add_chat_message("user", f"当前会话第 {index} 条", "s-current")
    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    assert summary, "长会话不应让跨会话总结为空"
    assert model.calls == 1
    prompt_text = str(model.prompts[0])
    assert "较早的其它会话内容" in prompt_text, "总结提示词必须包含其它会话的历史"
    assert "无会话归属的旧消息" in prompt_text, "session_id 为空的旧消息仍应进入总结"
    assert "当前会话第" not in prompt_text, "当前会话的消息不应出现在跨会话总结里"
    print("✓ 长当前会话不会饿死跨会话总结（提示词含其它会话）")


def test_long_term_summary_output_is_capped():
    """总结模型不守「200 字」时输出在写缓存前截断，不逐轮稀释意图 prompt。"""
    import asyncio

    from context.memory_manager import (
        _LONG_TERM_SUMMARY_MAX_CHARS,
        MemoryManager,
    )

    class _VerboseModel:
        async def __call__(self, messages, **kwargs):
            return {
                "content": [{"type": "text", "text": "很长的总结" * 500}],
                "usage": {"input_tokens": 8, "output_tokens": 4, "time": 0.05},
            }

    manager = MemoryManager(
        "u-cap", "s-cap", storage_path=tempfile.mkdtemp(), llm_model=_VerboseModel()
    )
    manager.long_term.add_chat_message("user", "北京出差记录", "s-old")
    summary = asyncio.run(manager.get_long_term_summary_async(max_messages=10))
    assert summary, "总结不应为空"
    assert len(summary) <= _LONG_TERM_SUMMARY_MAX_CHARS, len(summary)
    print("✓ 跨会话总结输出有长度上限")


def test_append_preference_merges_atomically():
    """append_preference 在锁内重新加载后合并，避免覆盖并发写入。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-append", storage_dir)
    assert memory.append_preference("hotel_brands", "汉庭") == ["汉庭"]
    assert memory.append_preference("hotel_brands", "如家") == ["汉庭", "如家"]
    assert memory.append_preference("hotel_brands", "如家") == ["汉庭", "如家"]
    memory.save_preference("seat_preference", "靠窗")
    assert memory.append_preference("seat_preference", "过道") == ["靠窗", "过道"]

    # 并发场景：先由记忆面板写入新值，再追加；追加基于磁盘最新值合并
    memory.save_preference("hotel_brands", ["万豪"])
    assert memory.append_preference("hotel_brands", "希尔顿") == ["万豪", "希尔顿"]

    # 模型给出列表形式的 append 值：逐项合并，不能存成嵌套列表
    memory.save_preference("airlines", ["东航"])
    assert memory.append_preference("airlines", ["国航", "东航"]) == ["东航", "国航"]
    assert memory.get_preference("airlines") == ["东航", "国航"]

    # 0 / False 是合法偏好：追加时不能被真值判断丢掉
    memory.save_preference("budget_min", 0)
    assert memory.append_preference("budget_min", 500) == [0, 500]
    memory.save_preference("window_seat", False)
    assert memory.append_preference("window_seat", True) == [False, True]

    # append 与 expect 同时给出：过期快照必须冲突，新鲜快照照常合并
    memory.save_preference("hotel_brands", ["汉庭"])
    try:
        memory.append_preference(
            "hotel_brands", "全季", expected_value=["万豪"]
        )
    except ValueError as exc:
        assert "偏好已在其它会话被修改" in str(exc)
    else:
        raise AssertionError("过期的 expect 快照必须拒绝条件追加")
    assert memory.get_preference("hotel_brands") == ["汉庭"]
    assert memory.append_preference(
        "hotel_brands", "全季", expected_value=["汉庭"]
    ) == ["汉庭", "全季"]
    # 规范键不存在时基线快照同样视为冲突（不能复活已删除偏好）
    try:
        memory.append_preference(
            "deleted_type", "x", expected_value=["x"]
        )
    except ValueError as exc:
        assert "偏好已在其它会话被修改" in str(exc)
    else:
        raise AssertionError("已删除偏好的过期基线必须冲突")
    assert memory.get_preference("deleted_type") is None

    reopened = LongTermMemory("u-append", storage_dir)
    assert reopened.get_preference("hotel_brands") == ["汉庭", "全季"]
    assert reopened.get_preference("airlines") == ["东航", "国航"]
    assert reopened.get_preference("budget_min") == [0, 500]
    print("✓ append_preference 原子合并（字符串→列表 / 列表逐项 / 去重 / 并发值 / 假值偏好保留）")


def test_save_trip_history_identity_and_timestamp_merge():
    """单条保存与 PG / 批量同口径：新增忽略调用方 trip_id/timestamp，
    去重命中沿用合法时间戳，显式空串 purpose 不被默认值覆盖。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-trip-merge", storage_dir)
    first = memory.save_trip_history(
        {
            "trip_id": "trip_9",
            "timestamp": "2020-01-01T00:00:00",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
        }
    )
    second = memory.save_trip_history(
        {
            "trip_id": "trip_9",
            "timestamp": "2020-01-01T00:00:00",
            "origin": "广州",
            "destination": "深圳",
            "start_date": "2026-12-02",
        }
    )
    trips = memory.get_trip_history(limit=None)
    ids = [str(trip.get("trip_id")) for trip in trips]
    assert len(ids) == len(set(ids)), f"调用方 trip_id 不能造成重复编号：{ids}"
    assert first != second
    assert trips[0]["timestamp"] != "2020-01-01T00:00:00", (
        "新增行不能沿用备份时间戳"
    )
    # 同路线 + 同起止日期命中既有行：沿用调用方提供的合法时间戳
    again = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "timestamp": "2021-05-05T00:00:00",
        }
    )
    assert again == first
    assert trips[0]["timestamp"] == "2021-05-05T00:00:00"
    # 显式空串 purpose 原样保留（与批量 / PG 同口径），不补默认「出差」
    blank = memory.save_trip_history(
        {
            "origin": "成都",
            "destination": "重庆",
            "start_date": "2026-12-03",
            "purpose": "",
        },
        default_new_purpose="出差",
    )
    blank_row = next(
        trip for trip in memory.get_trip_history(limit=None)
        if str(trip.get("trip_id")) == blank
    )
    assert blank_row["purpose"] == ""
    print("✓ 单条行程保存的身份 / 时间戳 / 空目的合并口径")


def test_summary_invalidated_by_trip_edit():
    """编辑行程（不更新时间戳）也要让跨会话总结缓存失效。"""
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-trip-cache", "s-trip", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    trip_id = manager.long_term.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "出差",
        }
    )
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 1
    assert manager.long_term.update_trip(
        trip_id, {"start_date": "2026-12-10", "purpose": "会议"}
    )
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 2, "编辑行程后总结应重新生成"
    print("✓ 行程编辑使跨会话总结缓存失效")


def test_embedding_model_shared(monkeypatch):
    """同一嵌入模型路径在进程内只加载一次。"""
    import sys
    import types

    from utils import embedding_model as embedding_module

    embedding_module.reset_embedding_models()
    created: list[str] = []

    class FakeSentenceTransformer:
        def __init__(self, path):
            created.append(path)
            self.path = path

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = FakeSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        first = embedding_module.get_embedding_model("model-x")
        second = embedding_module.get_embedding_model("model-x")
        assert first is second
        assert created == ["model-x"], "同一路径只加载一次"
        other = embedding_module.get_embedding_model("model-y")
        assert other is not first
        assert created == ["model-x", "model-y"]
    finally:
        embedding_module.reset_embedding_models()
    print("✓ 嵌入模型进程内共享（按路径缓存）")


def test_peek_embedding_dim_does_not_block_loading(monkeypatch):
    """首次加载（可达数十秒）期间状态探测立即返回 None，不能跟着挂起。"""
    import sys
    import threading
    import time
    import types

    from utils import embedding_model as embedding_module

    embedding_module.reset_embedding_models()
    started = threading.Event()
    release = threading.Event()

    class SlowSentenceTransformer:
        def __init__(self, path):
            started.set()
            release.wait(timeout=10)

        def get_sentence_embedding_dimension(self):
            return 512

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = SlowSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        loader = threading.Thread(
            target=lambda: embedding_module.get_embedding_model("slow-model"),
            daemon=True,
        )
        loader.start()
        assert started.wait(timeout=5), "加载线程未开始"
        begin = time.monotonic()
        assert embedding_module.peek_embedding_dim() is None
        assert time.monotonic() - begin < 1.0, "探测不能等锁（会让状态接口挂起）"
        release.set()
        loader.join(timeout=5)
        assert embedding_module.peek_embedding_dim() == 512
    finally:
        release.set()
        embedding_module.reset_embedding_models()
    print("✓ 首次加载期间 peek_embedding_dim 不阻塞")


def test_next_trip_id_not_reused_after_deleting_latest():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-trip-id", tempfile.mkdtemp())
    base = {
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "purpose": "出差",
    }
    assert memory.save_trip_history(dict(base)) == "trip_1"
    assert memory.save_trip_history({**base, "destination": "杭州"}) == "trip_2"
    assert memory.delete_trip("trip_2") is True
    third = memory.save_trip_history({**base, "destination": "广州"})
    assert third == "trip_3", "删除最新行程后新 id 不能复用"
    print("✓ 删除最新行程后 trip_id 不复用")


def test_delete_last_turn_cleans_session_metadata():
    """删除最后一轮删空会话时，标题 / 置顶 / 归档标记一并清理。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-last-turn-meta", tempfile.mkdtemp())
    memory.add_chat_message("user", "Q", "s-meta")
    memory.add_chat_message("assistant", "A", "s-meta")
    assert memory.set_session_title("s-meta", "标题")
    assert memory.set_session_pinned("s-meta", True)
    assert memory.set_session_archived("s-meta", True)
    assert memory.delete_last_turn("s-meta", expect="Q") == 2
    assert "s-meta" not in memory.get_session_titles()
    assert "s-meta" not in memory.get_pinned_sessions()
    assert "s-meta" not in memory.get_archived_sessions()
    print("✓ 删空会话清理标题 / 置顶 / 归档")


def test_delete_chat_session_clears_trip_links():
    """删除会话清空行程上的会话链接（行程保留），结果落盘。"""
    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    memory = LongTermMemory("u-session-trip-link", root)
    memory.add_chat_message("user", "Q", "s-link")
    trip_id = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "出差",
            "session_id": "s-link",
        }
    )
    other_id = memory.save_trip_history(
        {
            "origin": "杭州",
            "destination": "成都",
            "start_date": "2026-12-10",
            "purpose": "培训",
            "session_id": "s-other",
        }
    )
    assert memory.delete_chat_session("s-link") == 1
    trips = {trip["trip_id"]: trip for trip in memory.get_trip_history(limit=None)}
    assert trips[trip_id].get("session_id") is None, trips[trip_id]
    # 其它会话的链接不受影响
    assert trips[other_id].get("session_id") == "s-other", trips[other_id]
    # 重新加载确认已落盘
    reloaded = LongTermMemory("u-session-trip-link", root)
    reloaded_trips = {
        trip["trip_id"]: trip for trip in reloaded.get_trip_history(limit=None)
    }
    assert reloaded_trips[trip_id].get("session_id") is None
    print("✓ 删除会话清空行程会话链接")


def test_migration_backs_up_and_resets_bad_destination_counts():
    """frequent_destinations 计数为字符串时归零并保留城市键，且先备份原始文件。"""
    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    path = Path(root) / "u-dest-counts.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [],
                "trip_history": [],
                "preferences": [],
                "statistics": {
                    "total_trips": "many",
                    "frequent_destinations": {"杭州": "3", "上海": 2},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-dest-counts", root)
    destinations = memory.get_frequent_destinations()
    counts = dict(destinations)
    assert counts.get("杭州") == 0 and counts.get("上海") == 2, counts
    backup = Path(f"{path}.migrate-backup")
    assert backup.exists(), "破坏性迁移前必须备份原始文件"
    assert "many" in backup.read_text(encoding="utf-8")
    print("✓ 目的地计数修复且迁移前备份")


def test_reload_failure_raises_instead_of_stale_snapshot():
    """磁盘文件在运行中损坏：写入前的重载失败要报错，不能静默沿用旧快照。"""
    from utils.errors import MemoryPersistenceError

    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    memory = LongTermMemory("u-reload-bad", root)
    path = Path(root) / "u-reload-bad.json"
    path.write_text("not-json", encoding="utf-8")
    try:
        memory.add_chat_message("user", "Q", "s1")
    except MemoryPersistenceError:
        pass
    else:
        raise AssertionError("重载失败必须抛 MemoryPersistenceError")
    print("✓ 重载失败不再静默沿用旧快照")


def test_trip_save_matches_linebreak_variants():
    """仅 CRLF 换行写法不同的同路线行程视为同一趟（导入 / 去重同一口径）。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-dup-crlf", tempfile.mkdtemp())
    first = memory.save_trip_history(
        {
            "origin": "北京\r\n西城",
            "destination": "a\rb\r\nc",
            "start_date": "2026-1-5",
            "end_date": "2026-1-6",
            "purpose": "会议",
        }
    )
    second = memory.save_trip_history(
        {
            "origin": "北京\n西城",
            "destination": "a\nb\nc",
            "start_date": "2026-01-05",
            "end_date": "2026-01-06",
        }
    )
    assert first == second
    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 1
    assert trips[0]["purpose"] == "会议", "未提供目的时保留原值"
    print("✓ 换行 / 未补零日期不同的同一趟行程命中存储去重")


def test_trip_save_matches_city_suffix_and_placeholder_end():
    """「杭州市 / 杭州」与「9999 返程 / 空返程」按同一身份去重（不重复建档）。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-dup-identity", tempfile.mkdtemp())
    first = memory.save_trip_history(
        {
            "origin": "北京市",
            "destination": "杭州市",
            "start_date": "2026-03-12",
            "end_date": "2026-03-14",
        }
    )
    second = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-03-12",
            "end_date": "2026-03-14",
        }
    )
    assert first == second
    assert len(memory.get_trip_history(limit=None)) == 1
    # 9999-12-31「返程未定」占位与缺省返程是同一身份；存储字面值仍保真
    third = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "9999-12-31",
        }
    )
    fourth = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
        }
    )
    assert third == fourth
    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 2
    stored = next(trip for trip in trips if trip["trip_id"] == third)
    assert stored["end_date"] == "9999-12-31", "存储字面值保真"
    print("✓ 城市行政后缀 / 9999 返程占位按同一身份去重")


def test_delete_trips_verified_in_batch_rolls_back(monkeypatch):
    """批内 delete_trips_verified 走 _persist：批失败后行程删除整体回滚。"""
    import pytest

    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-trip", storage_dir)
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
    )
    saves: list[int] = []
    real_save = LongTermMemory._save

    def counting_save(self):
        if self is memory:
            saves.append(1)
        return real_save(self)

    monkeypatch.setattr(LongTermMemory, "_save", counting_save)
    target = {
        "trip_id": "trip_1",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
    }
    with pytest.raises(RuntimeError):
        with memory.write_batch():
            memory.append_preference("hotel_brand", "汉庭")
            memory.delete_trips_verified([target])
            raise RuntimeError("boom")
    assert saves == [], "批内不能直接落盘（否则回滚会固化半批快照）"
    reloaded = LongTermMemory("u-batch-trip", storage_dir)
    assert len(reloaded.get_trip_history(limit=None)) == 1, "行程删除必须回滚"
    assert "hotel_brand" not in reloaded.get_preference()
    print("✓ 批内 delete_trips_verified 随批整体回滚")


def test_delete_trips_verified_batches_single_write():
    """批量复核删除：同一把锁内按身份复核，只落盘一次（去重写放大修复）。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch", storage_dir)
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
    )
    # 手工注入同 id 同身份的重复副本（正常写入口径会去重，模拟历史脏数据）
    path = Path(storage_dir) / "u-batch.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    duplicate = dict(data["trip_history"][0])
    duplicate["purpose"] = "培训"
    data["trip_history"].append(duplicate)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    fresh = LongTermMemory("u-batch", storage_dir)
    saves = []
    real_save = fresh._save

    def counting_save():
        saves.append(1)
        return real_save()

    fresh._save = counting_save
    target = {
        "trip_id": "trip_1",
        "kept_id": "trip_1",
        "prefer_last": True,
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
    }
    removed, failure = fresh.delete_trips_verified([target])
    assert (removed, failure) == (1, None)
    assert len(saves) == 1, "批量删除必须只落盘一次"
    remaining = fresh.get_trip_history(limit=None)
    assert len(remaining) == 1 and remaining[0]["purpose"] == "出差"

    # 身份不一致：跳过不删
    removed, failure = fresh.delete_trips_verified(
        [{**target, "destination": "广州"}]
    )
    assert removed == 0 and failure is None
    assert len(fresh.get_trip_history(limit=None)) == 1
    print("✓ 批量复核删除一次落盘 / 身份不符跳过")


def test_delete_trips_verified_ignores_missing_trip_id_rows():
    """target 的 trip_id 为 "None" / 空串不能命中缺 id / null 的历史行。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-none-id", storage_dir)
    # 先走一次正常写入生成完整文件形状，再替换为缺 id / null 的历史脏行
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
    )
    path = Path(storage_dir) / "u-none-id.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["trip_history"] = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
        },
        {
            "trip_id": None,
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
        },
    ]
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    fresh = LongTermMemory("u-none-id", storage_dir)

    target = {
        "trip_id": "None",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
    }
    removed, failure = fresh.delete_trips_verified([target])
    assert (removed, failure) == (0, None)
    assert len(fresh.get_trip_history(limit=None)) == 2
    # 单条删除同样不能把无 id 行当成字面 "None"
    assert fresh.delete_trip("None") is False
    assert fresh.delete_duplicate_trip("None") is False
    assert len(fresh.get_trip_history(limit=None)) == 2
    print("✓ 批量 / 单条删除不命中缺失或 null 的 trip_id")


def test_delete_dirty_date_trip_keeps_frequent_destinations():
    """删除日期不可解析的行程不能把合法城市的常去计数误清零。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-freq", storage_dir)
    created, updated = memory.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-03-11",
                "end_date": "2026-03-12",
            },
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026/03/12",
                "end_date": "2026/03/13",
            },
        ]
    )
    assert (created, updated) == (2, 0)
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1}, (
        "脏日期行程不计数（与保存口径一致）"
    )
    assert memory.delete_trip("trip_2") is True
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1}, (
        "删除脏日期行程不能让合法城市的计数减免"
    )
    assert memory.delete_trip("trip_1") is True
    assert memory.get_statistics()["frequent_destinations"] == {}
    print("✓ 删除脏日期行程不误清零常去目的地")


def test_pg_frequent_destinations_skip_dirty_dates():
    """PG 常去目的地与 JSON 同口径：出发日期不可解析的行程不计入。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    calls: list[tuple[str, object]] = []

    def fake_fetchall(sql, params=None):
        calls.append((sql, params))
        # 模拟旧备份恢复出的脏日期行（2026/03/12）与无日期行
        return [("上海", "2026-03-11"), ("上海", "2026/03/12"), ("杭州", None)]

    store._fetchall = fake_fetchall
    assert store.get_frequent_destinations(10) == [("上海", 1)]
    print("✓ PostgreSQL 常去目的地按日期可解析口径统计")


def test_one_day_trip_dedupes_end_date_variants():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-day-trip", tempfile.mkdtemp())
    first = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "天津",
            "start_date": "2026-12-01",
            "purpose": "出差",
        }
    )
    second = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "天津",
            "start_date": "2026-12-01",
            "end_date": "2026-12-01",
            "purpose": "出差",
        }
    )
    assert first == second, "无返程日期与返程=出发日应视为同一行程"
    assert len(memory.get_trip_history(limit=None)) == 1
    print("✓ 单日行程的两种返程写法视为同一条")


class _FakeLongTerm:
    """总结相关的最小长期记忆桩（可替换 chat / trip 历史）。"""

    snapshot_based = False

    def __init__(self, history=None, trips=None):
        self.history = list(history or [])
        self.trips = list(trips or [])

    def get_chat_history(self, session_id=None, limit=None, exclude_session_id=None):
        if session_id is not None:
            messages = [m for m in self.history if m.get("session_id") == session_id]
        elif exclude_session_id is not None:
            messages = [
                m for m in self.history if m.get("session_id") != exclude_session_id
            ]
        else:
            messages = list(self.history)
        if limit:
            return messages[-limit:]
        return messages

    def get_trip_history(self, limit=None):
        return self.trips[:limit] if limit else list(self.trips)

    def get_preference(self):
        return {}


def test_summary_fingerprint_detects_history_replacement():
    """条数与最后时间戳不变、窗口内消息被替换时，总结缓存必须失效。"""
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-fp", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term = _FakeLongTerm(
        [
            {"role": "user", "content": "A", "timestamp": "t1", "session_id": "s1"},
            {"role": "assistant", "content": "B", "timestamp": "t2", "session_id": "s1"},
        ]
    )
    assert asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 1
    manager.long_term.history = [
        {"role": "user", "content": "C", "timestamp": "t1", "session_id": "s2"},
        {"role": "assistant", "content": "D", "timestamp": "t2", "session_id": "s2"},
    ]
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 2, "窗口内容变化必须使总结缓存失效"
    print("✓ 总结指纹感知窗口内容替换")


def test_summary_inputs_use_single_bounded_query():
    """跨会话总结在存储层一次取「排除当前会话的固定窗口」，不再全量数会话消息。"""
    import asyncio

    from context.memory_manager import MemoryManager, _SUMMARY_WINDOW_MESSAGES

    class _RecordingLongTerm(_FakeLongTerm):
        def __init__(self, history):
            super().__init__(history)
            self.calls: list[tuple[str | None, str | None, int | None]] = []

        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            self.calls.append((session_id, exclude_session_id, limit))
            return super().get_chat_history(
                session_id=session_id,
                limit=limit,
                exclude_session_id=exclude_session_id,
            )

    history = [
        {
            "role": "user",
            "content": f"自己的消息 {index}",
            "timestamp": f"t{index}",
            "session_id": "s-cur",
        }
        for index in range(200)
    ] + [
        {
            "role": "user",
            "content": "其它会话",
            "timestamp": "tx",
            "session_id": "s-other",
        }
    ]
    store = _RecordingLongTerm(history)
    manager = MemoryManager(
        "u-window", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=_CountingModel()
    )
    manager.long_term = store
    asyncio.run(manager.get_long_term_summary_async())
    assert store.calls == [(None, "s-cur", _SUMMARY_WINDOW_MESSAGES)], (
        "应只发一次有界查询（limit=窗口），不能先拉全部历史再在 Python 过滤"
    )
    print("✓ 跨会话总结只发一次有界排除查询")


def test_summary_prompt_is_budgeted_and_formats_nulls():
    """超长历史按预算截断；行程字段为 null 时不能输出字面量 None。"""
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-budget", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term = _FakeLongTerm(
        [
            {
                "role": "assistant",
                "content": "x" * 5000,
                "timestamp": f"t{i}",
                "session_id": "s1",
            }
            for i in range(5)
        ],
        trips=[
            {
                "trip_id": "trip_1",
                "origin": None,
                "destination": "上海",
                "start_date": None,
                "end_date": None,
                "purpose": None,
            }
        ],
    )
    asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    prompt = str(model.prompts[0])
    assert "None" not in prompt
    assert len(prompt) < 30000
    assert "…" in prompt
    print("✓ 总结 prompt 有长度预算且不输出 None")


def test_summary_failure_cooldown():
    """总结失败后 60 秒内不重复调用模型，冷却结束再重试。"""
    import asyncio

    from context.memory_manager import MemoryManager

    class _BoomModel:
        def __init__(self):
            self.calls = 0

        async def __call__(self, messages):
            self.calls += 1
            raise RuntimeError("model down")

    model = _BoomModel()
    manager = MemoryManager(
        "u-fail", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term = _FakeLongTerm(
        [{"role": "user", "content": "A", "timestamp": "t1", "session_id": "s1"}]
    )
    assert asyncio.run(manager.get_long_term_summary_async()) == ""
    assert asyncio.run(manager.get_long_term_summary_async()) == ""
    assert model.calls == 1, "失败后冷却期内不应重复调用"
    manager._summary_failure_until = 0.0
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 2
    print("✓ 总结失败进入冷却，冷却后重试")


def test_empty_summary_enters_cooldown():
    """模型返回 200 但内容为空：与失败同样冷却，不能每轮重复调用。"""
    import asyncio

    from context.memory_manager import MemoryManager

    class _EmptyModel:
        def __init__(self):
            self.calls = 0

        async def __call__(self, messages):
            self.calls += 1

            async def _empty_chunks():
                if False:  # pragma: no cover - 仅声明为异步生成器
                    yield ""

            return _empty_chunks()

    model = _EmptyModel()
    manager = MemoryManager(
        "u-empty", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term = _FakeLongTerm(
        [{"role": "user", "content": "A", "timestamp": "t1", "session_id": "s1"}]
    )
    assert asyncio.run(manager.get_long_term_summary_async()) == ""
    assert asyncio.run(manager.get_long_term_summary_async()) == ""
    assert model.calls == 1, "空响应后冷却期内不应重复调用"
    manager._summary_failure_until = 0.0
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 2
    print("✓ 空总结响应进入冷却")


def test_add_message_writes_long_term_first():
    """长期记忆写入失败时，短期记忆不能留下孤立提问。"""
    from context.memory_manager import MemoryManager

    class _BoomLongTerm:
        snapshot_based = False

        def add_chat_message(self, *args, **kwargs):
            raise RuntimeError("disk full")

    class _ShortTerm:
        def __init__(self):
            self.messages = []

        def add_message(self, role, content, metadata=None, timestamp=None):
            self.messages.append(content)

    manager = MemoryManager("u-order", "s1", storage_path=tempfile.mkdtemp())
    manager.long_term = _BoomLongTerm()
    manager.short_term = _ShortTerm()
    try:
        manager.add_message("user", "hi")
    except RuntimeError:
        pass
    else:
        raise AssertionError("长期记忆写入失败应向上抛出")
    assert manager.short_term.messages == [], "长期记忆失败时短期记忆不能留下孤立提问"
    print("✓ add_message 先写长期记忆")


def test_summary_cache_avoids_repeated_calls():
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-cache", "s-cache", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term.add_chat_message("user", "我之前去了上海", "s-other")

    first = asyncio.run(manager.get_long_term_summary_async())
    second = asyncio.run(manager.get_long_term_summary_async())
    assert first and first == second
    assert model.calls == 1, "历史未变化时应复用总结"

    manager.long_term.add_chat_message("user", "我又去了杭州", "s-other")
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 2, "其它会话新增消息后应重新总结"

    manager.long_term.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "出差",
        }
    )
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 3, "新增行程后应重新总结"

    manager.long_term.update_trip("trip_1", {"destination": "杭州"})
    asyncio.run(manager.get_long_term_summary_async())
    assert model.calls == 4, "修改行程目的地后应重新总结"
    print("✓ 长期记忆总结按指纹缓存")


def test_summary_cache_shared_across_max_messages():
    """CLI(50) 与对话 / 技能(30) 的总结调用必须共用缓存，不能重复调用 LLM。"""
    import asyncio

    from context.memory_manager import MemoryManager

    model = _CountingModel()
    manager = MemoryManager(
        "u-cache-window", "s-window", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    manager.long_term.add_chat_message("user", "我之前去了上海", "s-other")
    first = asyncio.run(manager.get_long_term_summary_async(max_messages=30))
    second = asyncio.run(manager.get_long_term_summary_async(max_messages=50))
    assert first and first == second
    assert model.calls == 1, "不同 max_messages 不应让总结缓存互相失效"
    print("✓ 不同 max_messages 共用总结缓存")


def test_recovered_postgres_logs_fallback_warning(monkeypatch):
    """PG 从故障恢复、会话从 JSON 切回 PG 时记录「故障期数据未合并」警告。"""
    from config import STORAGE_CONFIG
    from context import memory_manager as mm_module

    manager = mm_module.MemoryManager(
        "u-switch", "s-switch", storage_path=tempfile.mkdtemp()
    )
    assert isinstance(manager.long_term, LongTermMemory)

    class _PostgresLike:
        snapshot_based = False

        def close(self):
            pass

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "postgresql://localhost/x")
    monkeypatch.setattr(
        mm_module, "create_long_term_memory", lambda user_id, path: _PostgresLike()
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        mm_module.logger,
        "warning",
        lambda msg, *args: warnings.append(msg % args if args else msg),
    )
    manager._rebuild_long_term()
    assert isinstance(manager.long_term, _PostgresLike)
    assert any("不会自动合并" in text for text in warnings)
    print("✓ PG 恢复切换后端时记录回退数据警告")


def test_reload_long_term_respects_backend(monkeypatch):
    from context.memory_manager import MemoryManager
    from config import STORAGE_CONFIG
    from context.long_term_memory import LongTermMemory
    from utils.errors import MemoryPersistenceError

    path = tempfile.mkdtemp()
    manager = MemoryManager("u-reload", "s-reload", storage_path=path)
    # 全新账号还没有主文件（指纹未知）：首次 reload 仍重建；写盘后才有
    # 可比较的磁盘身份
    manager.long_term.save_preference("hotel_brand", ["汉庭"])
    kept = manager.long_term

    # 磁盘未变：保留实例（交互 REPL 逐命令调用不再整份重解析）
    manager.reload_long_term()
    assert manager.long_term is kept, "磁盘未变时不应重建 JSON 实例"

    # 另一实例经原子替换写入：指纹变化 → 重建并看到新数据
    writer = LongTermMemory("u-reload", path)
    writer.save_preference("airline", ["东航"])
    manager.reload_long_term()
    assert manager.long_term is not kept, "外部写入后必须重建"
    assert manager.long_term.get_preference()["airline"] == ["东航"]
    assert manager.long_term.get_preference()["hotel_brand"] == ["汉庭"]

    # 本实例成功写盘后指纹已刷新：保持同一实例
    written = manager.long_term
    written.save_preference("seat", ["靠窗"])
    manager.reload_long_term()
    assert manager.long_term is written

    # 写失败：未落盘的修改必须在下一次重载时被重建丢弃
    monkeypatch.setattr(manager.long_term, "_save", lambda: False)
    with pytest.raises(MemoryPersistenceError):
        manager.long_term.save_preference("company", ["Acme"])
    stale = manager.long_term
    manager.reload_long_term()
    assert manager.long_term is not stale, "写失败后必须重建，丢弃未落盘修改"
    assert "company" not in manager.long_term.get_preference()

    class _LiveStore:
        snapshot_based = False

    live = _LiveStore()
    manager.long_term = live  # type: ignore[assignment]
    manager.reload_long_term()
    assert manager.long_term is live, "无快照后端不应重建（避免每轮新建连接）"

    # 配置了 PostgreSQL（可能正处于故障回退 JSON）：仍每次重建，交给工厂
    # 探测恢复并切回 PG；此处只验证重建被触发
    manager.long_term = LongTermMemory("u-reload", path)  # type: ignore[assignment]
    rebuilds: list[int] = []
    monkeypatch.setattr(
        manager, "_rebuild_long_term", lambda: rebuilds.append(1)
    )
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "postgresql://fake")
    manager.reload_long_term()
    assert rebuilds == [1], "DSN 配置下必须每次重建以探测 PG 恢复"
    print("✓ 长期记忆重载按后端类型与磁盘指纹决定")


def test_reload_if_changed_tracks_dirty_and_disk():
    """reload_if_changed：磁盘未变且无未落盘修改时为 True。"""
    from context.long_term_memory import LongTermMemory
    from utils.errors import MemoryPersistenceError

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-ric", path)
    assert memory.reload_if_changed() is False, (
        "尚无主文件（指纹未知）时必须重建"
    )
    memory.save_preference("hotel_brand", ["汉庭"])
    assert memory.reload_if_changed() is True, "成功写盘后指纹已刷新"

    other = LongTermMemory("u-ric", path)
    other.save_preference("airline", ["东航"])
    assert memory.reload_if_changed() is False, "外部写入后必须重建"

    # 写失败：内存修改未落盘，重建才会丢弃
    memory2 = LongTermMemory("u-ric2", path)
    memory2._save = lambda: False  # type: ignore[method-assign]
    with pytest.raises(MemoryPersistenceError):
        memory2.save_preference("seat", ["靠窗"])
    assert memory2.reload_if_changed() is False, "未落盘修改必须走重建"

    # delete_all 后磁盘已无对应文件：同样必须重建
    memory3 = LongTermMemory("u-ric3", path)
    memory3.delete_all()
    assert memory3.reload_if_changed() is False
    print("✓ reload_if_changed 跟踪脏标记与磁盘指纹")


def test_write_batch_merges_writes_into_single_save(monkeypatch):
    """批内多次写只重载一次、只写盘一次（含同线程嵌套）。"""
    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch", path)
    saves: list[int] = []
    real_save = LongTermMemory._save

    def _counting(self):
        if self is memory:
            saves.append(1)
        return real_save(self)

    monkeypatch.setattr(LongTermMemory, "_save", _counting)
    with memory.write_batch():
        memory.save_preference("hotel_brand", ["汉庭"])
        with memory.write_batch():  # 同线程重入：并入外层批
            memory.save_preference("airline", ["东航"])
        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
            }
        )
        assert saves == [], "批内不落盘"
    assert saves == [1], "整批只写一次"
    reloaded = LongTermMemory("u-batch", path)
    preferences = reloaded.get_preference()
    assert preferences["hotel_brand"] == ["汉庭"]
    assert preferences["airline"] == ["东航"]
    assert len(reloaded.get_trip_history(limit=None)) == 1
    print("✓ write_batch 合并多次写为一次写盘")


def test_save_writes_compact_utf8_bytes():
    """_save 二进制序列化输出与紧凑 JSON 文本逐字节一致（无 BOM / 换行）。"""
    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-compact", path)
    memory.save_preference("home_location", "北京")
    raw = Path(memory.db_path).read_bytes()
    text = raw.decode("utf-8")
    assert not raw.startswith(b"\xef\xbb\xbf"), "不得写入 UTF-8 BOM"
    assert "\n" not in text and "\r" not in text, "紧凑序列化不应产生换行"
    assert text == json.dumps(
        json.loads(text), ensure_ascii=False, separators=(",", ":")
    )
    preferences = json.loads(text)["preferences"]
    assert {"type": "home_location", "value": "北京"} in preferences
    print("✓ _save 输出紧凑 UTF-8 字节")


def test_write_batch_rolls_back_on_error(monkeypatch):
    """批内异常整体回滚：未落盘的修改被丢弃，磁盘状态保留。"""
    import pytest

    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-rb", path)
    memory.save_preference("airline", ["东航"])
    saves: list[int] = []
    real_save = LongTermMemory._save

    def _counting(self):
        if self is memory:
            saves.append(1)
        return real_save(self)

    monkeypatch.setattr(LongTermMemory, "_save", _counting)
    with pytest.raises(RuntimeError):
        with memory.write_batch():
            memory.save_preference("hotel_brand", ["汉庭"])
            raise RuntimeError("boom")
    assert saves == [], "批内异常不应落盘"
    assert "hotel_brand" not in memory.get_preference(), "内存回滚到磁盘状态"
    assert memory.get_preference()["airline"] == ["东航"]
    # 回滚后普通写入仍然可用
    memory.save_preference("seat", ["靠窗"])
    assert LongTermMemory("u-batch-rb", path).get_preference()["seat"] == ["靠窗"]
    print("✓ write_batch 批内异常回滚")


def test_write_batch_persist_failure_raises_and_marks_dirty(monkeypatch):
    """批结束写盘失败：抛出持久化错误并把快照标记为脏（下次重载丢弃）。"""
    import pytest

    from context.long_term_memory import LongTermMemory
    from utils.errors import MemoryPersistenceError

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-fail", path)
    memory.save_preference("airline", ["东航"])
    monkeypatch.setattr(memory, "_save", lambda: False)
    with pytest.raises(MemoryPersistenceError):
        with memory.write_batch():
            memory.save_preference("hotel_brand", ["汉庭"])
    assert memory._dirty is True
    assert memory.reload_if_changed() is False
    print("✓ write_batch 写盘失败抛错并保持脏标记")


def test_write_batch_serializes_other_threads():
    """其它线程的写必须等待本批结束，且批后两边的修改都在磁盘上。"""
    import threading

    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-thread", path)
    memory.save_preference("airline", ["东航"])
    worker = threading.Thread(
        target=memory.save_preference, args=("seat", ["靠窗"]), daemon=True
    )
    with memory.write_batch():
        memory.save_preference("hotel_brand", ["汉庭"])
        worker.start()
        worker.join(timeout=0.3)
        assert worker.is_alive(), "其它线程的写必须阻塞到本批结束"
    worker.join(timeout=5)
    assert not worker.is_alive()
    reloaded = LongTermMemory("u-batch-thread", path).get_preference()
    assert reloaded["hotel_brand"] == ["汉庭"]
    assert reloaded["seat"] == ["靠窗"]
    print("✓ write_batch 与其它线程的写互斥")


def test_delete_paths_clean_integer_metadata_entries():
    """整数形态的置顶 / 归档条目随删除一起清理（同 ID 复用不继承旧状态）。"""
    import json as json_module

    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    db = Path(path) / "u-int-meta.json"
    # 旧数据：整数 session_id 的消息 + 整数元数据条目
    db.write_text(
        json_module.dumps(
            {
                "chat_history": [
                    {
                        "role": "user",
                        "content": "Q1",
                        "session_id": 42,
                        "timestamp": "2000-01-01T00:00:00",
                    },
                    {
                        "role": "assistant",
                        "content": "A1",
                        "session_id": 42,
                        "timestamp": "2000-01-01T00:00:01",
                    },
                ],
                "session_titles": {"42": "旧标题"},
                "pinned_sessions": [42],
                "archived_sessions": [42],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-int-meta", path)
    assert memory.delete_last_turn("42", expect="Q1") == 2
    reloaded = LongTermMemory("u-int-meta", path)
    assert reloaded.get_session_titles() == {}, "删空后标题应清理"
    assert reloaded.get_pinned_sessions() == [], "整数置顶条目必须一并清理"
    assert reloaded.get_archived_sessions() == [], "整数归档条目必须一并清理"
    # 同 ID 重新对话：不继承旧置顶 / 归档
    reloaded.add_chat_turn("新问题", "新回答", session_id="42")
    assert reloaded.get_pinned_sessions() == []
    assert reloaded.get_archived_sessions() == []

    # 仅剩元数据的幽灵（无消息）：删除会话也应清空条目（对齐 PG 无条件清理）
    ghost_path = tempfile.mkdtemp()
    (Path(ghost_path) / "u-ghost.json").write_text(
        json_module.dumps(
            {"pinned_sessions": [42], "archived_sessions": ["42"]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    ghost = LongTermMemory("u-ghost", ghost_path)
    assert ghost.delete_chat_session("42") == 0
    cleared = LongTermMemory("u-ghost", ghost_path)
    assert cleared.get_pinned_sessions() == []
    assert cleared.get_archived_sessions() == []
    print("✓ 删除路径清理整数置顶 / 归档条目")


def test_batch_restore_dedupes_integer_metadata():
    """批量恢复按字符串口径判重与移除：不再产生 [42, "42"] 重复条目。"""
    import json as json_module

    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    (Path(path) / "u-int-batch.json").write_text(
        json_module.dumps(
            {
                "chat_history": [
                    {
                        "role": "user",
                        "content": "Q",
                        "session_id": 42,
                        "timestamp": "2000-01-01T00:00:00",
                    }
                ],
                "pinned_sessions": [42],
                "archived_sessions": [42],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-int-batch", path)
    assert memory.set_sessions_pinned(["42"], pinned=True) == 1
    assert memory.set_sessions_archived(["42"], archived=True) == 1
    assert memory.get_pinned_sessions() == [42], "等价条目不应重复追加"
    assert memory.get_archived_sessions() == [42]
    # 取消置顶 / 恢复一次即清空全部等价条目
    assert memory.set_sessions_pinned(["42"], pinned=False) == 1
    assert memory.get_pinned_sessions() == []
    assert memory.set_session_archived("42", archived=False) is True
    assert memory.get_archived_sessions() == []
    print("✓ 批量恢复按字符串口径去重（整数 + 字符串等价）")


def test_batch_session_meta_linear_and_idempotent(monkeypatch):
    """批量置顶/归档一次成集判定：不再逐条扫描列表（大备份 O(k²) 会把
    全局导入 worker 拖上小时级），且去重 / 幂等语义保持不变。"""
    import json as json_module

    import context.long_term_memory as ltm_module
    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    count = 2000
    ids = [f"s{index}" for index in range(count)]
    (Path(path) / "u-linear-batch.json").write_text(
        json_module.dumps(
            {
                "chat_history": [
                    {
                        "role": "user",
                        "content": "Q",
                        "session_id": session_id,
                        "timestamp": "2000-01-01T00:00:00",
                    }
                    for session_id in ids
                ]
                + [
                    {
                        "role": "user",
                        "content": "Q",
                        "session_id": 42,
                        "timestamp": "2000-01-01T00:00:00",
                    }
                ],
                "pinned_sessions": [42],
                "archived_sessions": [42],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-linear-batch", path)
    calls = {"n": 0}
    original = ltm_module._session_ref_matches

    def counting(value, session_id):
        calls["n"] += 1
        return original(value, session_id)

    monkeypatch.setattr(ltm_module, "_session_ref_matches", counting)
    assert memory.set_sessions_pinned(ids, pinned=True) == count
    assert memory.set_sessions_archived(ids, archived=True) == count
    assert calls["n"] == 0, "批量恢复不应逐条扫描列表"
    assert memory.get_pinned_sessions()[1:] == ids
    assert memory.get_archived_sessions()[1:] == ids
    # 幂等：重复恢复计数仍为输入条数，列表不重复追加
    assert memory.set_sessions_pinned(ids, pinned=True) == count
    assert memory.get_pinned_sessions()[1:] == ids
    # 整数 + 字符串等价条目：一次取消清空全部等价引用
    assert memory.set_sessions_pinned(["42"], pinned=False) == 1
    remaining = memory.get_pinned_sessions()
    assert 42 not in remaining and "42" not in remaining
    assert remaining == ids
    print("✓ 批量置顶/归档线性且幂等")


def test_pg_batch_session_meta_single_roundtrip():
    """批量恢复元数据：整批一次存在性查询 + 一条 unnest 写入（不再逐行往返）。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-bulk-meta"
    fetches: list[tuple[str, tuple | None]] = []
    executes: list[tuple[str, tuple | None]] = []
    memory._fetchall = lambda sql, params=None: (
        fetches.append((sql, params)) or [("s1",), ("s2",)]
    )
    memory._execute = lambda sql, params=None, replay_safe=True: executes.append(
        (sql, params)
    )
    memory._advisory_lock = lambda name: contextlib.nullcontext()

    applied: set[str] = set()
    count = memory.set_session_titles(
        {"s1": " 标题 ", "s2": "", "ghost": "不存在"}, applied_out=applied
    )
    assert count == 1 and applied == {"s1"}
    assert len(fetches) == 1, "整批只做一次存在性查询"
    assert len(executes) == 1, "整批只写一条 upsert"
    assert "unnest" in executes[0][0]
    assert "EXISTS" in executes[0][0], "重放时按写入时刻的存在性过滤"
    assert executes[0][1][1:] == (["s1"], ["标题"], "u-bulk-meta")

    applied.clear()
    fetches.clear()
    executes.clear()
    count = memory.set_sessions_pinned(
        ["s1", "s2", "s2", "ghost"], applied_out=applied
    )
    # 与逐条版本同口径：重复 ID 按出现次数计数、不存在的会话不计
    assert count == 3 and applied == {"s1", "s2"}
    assert len(fetches) == 1 and len(executes) == 1
    assert "WITH ORDINALITY" in executes[0][0]
    assert "EXISTS" in executes[0][0]
    assert executes[0][1] == ("u-bulk-meta", ["s1", "s2"], "u-bulk-meta")

    applied.clear()
    executes.clear()
    count = memory.set_sessions_archived(["s1", "ghost"], archived=False)
    assert count == 1
    assert "DELETE FROM aligo_archived_sessions" in executes[0][0]
    assert executes[0][1] == ("u-bulk-meta", ["s1"])
    print("✓ PG 批量会话元数据整批往返（计数 / 排序 / 删除口径一致）")


def test_write_batch_covers_session_metadata_and_delete_last_turn(monkeypatch):
    """write_batch 覆盖单条元数据 setter 与 delete_last_turn（批内失败整批回滚）。"""
    import pytest

    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    memory = LongTermMemory("u-batch-meta", path)
    memory.add_chat_turn("Q1", "A1", session_id="s1")
    saves: list[int] = []
    real_save = LongTermMemory._save

    def _counting(self):
        if self is memory:
            saves.append(1)
        return real_save(self)

    monkeypatch.setattr(LongTermMemory, "_save", _counting)
    with pytest.raises(RuntimeError):
        with memory.write_batch():
            memory.save_preference("hotel_brand", ["汉庭"])
            memory.set_session_title("s1", "新标题")
            memory.set_session_pinned("s1", True)
            memory.delete_last_turn("s1")
            raise RuntimeError("boom")
    assert saves == [], "批内（含元数据 setter 与删轮）不得提前落盘"
    reloaded = LongTermMemory("u-batch-meta", path)
    assert "hotel_brand" not in reloaded.get_preference(), "整批回滚"
    assert reloaded.get_session_titles() == {}
    assert reloaded.get_pinned_sessions() == []
    assert len(reloaded.get_chat_history()) == 2, "删轮也应随批回滚"

    # 成功混合批：恰好一次写盘
    with memory.write_batch():
        memory.save_preference("airline", ["东航"])
        memory.set_session_title("s1", "保留标题")
    assert saves == [1]
    final = LongTermMemory("u-batch-meta", path)
    assert final.get_preference()["airline"] == ["东航"]
    assert final.get_session_titles()["s1"] == "保留标题"
    print("✓ write_batch 覆盖元数据 setter 与删轮")


def test_stale_snapshot_does_not_resurrect_trip():
    """回合开始时的旧快照写回时，不能把别处刚删除的行程/统计恢复。"""
    from context.long_term_memory import LongTermMemory

    path = tempfile.mkdtemp()
    stale = LongTermMemory("u-stale", path)
    for destination in ("上海", "杭州"):
        stale.save_trip_history(
            {
                "origin": "北京",
                "destination": destination,
                "start_date": "2026-11-09",
                "end_date": "2026-11-11",
                "purpose": "出差",
            }
        )
    other = LongTermMemory("u-stale", path)
    assert other.delete_trip("trip_1") is True

    # stale 仍持有删除前的快照；模拟对话回合结束时保存新行程
    stale.save_trip_history(
        {
            "origin": "北京",
            "destination": "广州",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
    )

    fresh = LongTermMemory("u-stale", path)
    trips = fresh.get_trip_history(limit=None)
    assert [trip["trip_id"] for trip in trips] == ["trip_2", "trip_3"]
    assert all(trip["destination"] != "上海" for trip in trips), "已删除的行程不应复活"
    assert fresh.get_statistics()["total_trips"] == 2
    print("✓ 旧快照写回不会复活已删除的行程")


def test_trip_save_deduplicates_same_trip():
    """同路线 + 同起止日期的行程重复保存时更新既有记录，不重复计数。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-dup", tempfile.mkdtemp())
    base = {
        "origin": "北京",
        "destination": "杭州",
        "start_date": "2026-11-09",
        "end_date": "2026-11-11",
        "purpose": "出差",
    }
    memory.save_trip_history(base)
    memory.save_trip_history({**base, "session_id": "sess-dedup"})

    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 1, "同一行程不应重复保存"
    assert trips[0]["session_id"] == "sess-dedup", "重复保存应更新会话关联"
    stats = memory.get_statistics()
    assert stats["total_trips"] == 1
    assert stats["frequent_destinations"] == {"杭州": 1}

    # 日期不同视为新行程
    memory.save_trip_history(
        {**base, "start_date": "2026-12-01", "end_date": "2026-12-02"}
    )
    assert len(memory.get_trip_history(limit=None)) == 2

    # 缺少出发日期时不参与去重
    undated = {"origin": "北京", "destination": "杭州", "purpose": "出差"}
    memory.save_trip_history(undated)
    memory.save_trip_history(undated)
    assert len(memory.get_trip_history(limit=None)) == 4
    print("✓ 行程重复保存去重（同日期更新、不同日期新增）")


def test_trip_save_scans_history_once(monkeypatch):
    """保存行程只做一次同行程查找：上限预检结果传给写入分支复用。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-scan-once", tempfile.mkdtemp())
    base = {
        "origin": "北京",
        "destination": "杭州",
        "start_date": "2026-11-09",
        "end_date": "2026-11-11",
        "purpose": "出差",
    }
    memory.save_trip_history(base)
    calls: list[str] = []
    original = LongTermMemory._find_same_trip

    def counting(self, trip_info):
        calls.append(str(trip_info.get("destination") or ""))
        return original(self, trip_info)

    monkeypatch.setattr(LongTermMemory, "_find_same_trip", counting)
    # 更新既有行程：一次查找（此前上限预检 + 写入分支各扫一遍）
    memory.save_trip_history({**base, "purpose": "旅游"})
    assert len(calls) == 1, calls
    # 新建行程同样只查一次
    memory.save_trip_history(
        {**base, "start_date": "2026-12-01", "end_date": "2026-12-02"}
    )
    assert len(calls) == 2, calls
    print("✓ 保存行程只做一次同行程查找")


def test_trip_update_and_conflict():
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-update", tempfile.mkdtemp())
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-11-09",
            "end_date": "2026-11-11",
            "purpose": "出差",
        }
    )
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        }
    )

    assert memory.update_trip("trip_1", {"destination": "南京"}) is True
    trips = memory.get_trip_history(limit=None)
    assert trips[0]["destination"] == "南京"
    assert memory.get_statistics()["frequent_destinations"] == {"南京": 1, "杭州": 1}

    # 清空返程日期
    assert memory.update_trip("trip_1", {"end_date": None}) is True
    assert memory.get_trip_history(limit=None)[0]["end_date"] is None

    # 更新后与另一条行程重复 → 拒绝
    with pytest.raises(ValueError, match="已存在相同行程"):
        memory.update_trip(
            "trip_1",
            {"destination": "杭州", "start_date": "2026-12-01", "end_date": "2026-12-03"},
        )
    assert [trip["destination"] for trip in memory.get_trip_history(limit=None)] == [
        "南京",
        "杭州",
    ], "冲突时不应修改数据"

    assert memory.update_trip("trip_missing", {"purpose": "x"}) is False
    print("✓ 行程更新（字段 / 统计 / 清空日期 / 冲突拒绝）")


def test_json_update_trip_rejects_inverted_race():
    """分端并发更新：写锁内按合并结果复核，落库不能出现「返程早于出发」。"""
    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    store_a = LongTermMemory("u-inverted-race", root)
    trip_id = store_a.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-01-01",
            "end_date": "2026-01-10",
        }
    )
    store_b = LongTermMemory("u-inverted-race", root)
    assert store_a.update_trip(trip_id, {"end_date": "2026-01-15"}) is True
    with pytest.raises(ValueError, match="结束日期不能早于出发日期"):
        store_b.update_trip(trip_id, {"start_date": "2026-01-20"})
    trip = store_a.get_trip_history(limit=None)[0]
    assert trip["start_date"] == "2026-01-01", trip
    assert trip["end_date"] == "2026-01-15", trip
    print("✓ 并发更新不能落库倒置日期区间")


def test_json_save_trip_history_reports_created_flag():
    """created_out 在写锁内给出「新增 / 更新」（并发窗口不再污染判定）。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-created-flag", tempfile.mkdtemp())
    record = {
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-01-01",
        "end_date": "2026-01-02",
    }
    flags: list[bool] = []
    first = memory.save_trip_history(dict(record), created_out=flags)
    assert flags == [True], flags
    flags.clear()
    second = memory.save_trip_history(dict(record), created_out=flags)
    assert second == first
    assert flags == [False], flags
    assert len(memory.get_trip_history(limit=None)) == 1
    print("✓ 单条保存从写锁内带出新增 / 更新标记")


def test_json_trip_identity_folds_edge_whitespace():
    """备份保真保留的首尾空白与手输同一路线按同一条保存（不再重复新增）。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-trip-space", tempfile.mkdtemp())
    first = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": " 上海 ",
            "start_date": "2026-03-01",
            "end_date": "2026-03-02",
        }
    )
    second = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-03-01",
            "end_date": "2026-03-02",
        }
    )
    assert first == second
    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 1, trips
    print("✓ 身份口径折叠首尾空白（存储写入去重命中）")


def test_json_dedupe_cleans_case_and_whitespace_variants():
    """trips-dedupe 可清理只差大小写 / 首尾空白的旧重复（含批量复核路径）。"""
    from context.long_term_memory import LongTermMemory
    from utils.trip_dedupe import apply_trip_dedupe, plan_trip_dedupe

    memory = LongTermMemory("u-dedupe-fold", tempfile.mkdtemp())
    memory.data["trip_history"].extend(
        [
            {
                "trip_id": "trip_1",
                "origin": "北京",
                "destination": "Shanghai",
                "start_date": "2026-02-01",
                "end_date": "2026-02-02",
            },
            {
                "trip_id": "trip_2",
                "origin": "北京",
                "destination": "shanghai",
                "start_date": "2026-02-01",
                "end_date": "2026-02-02",
            },
            {
                "trip_id": "trip_3",
                "origin": "北京",
                "destination": " 上海 ",
                "start_date": "2026-02-03",
                "end_date": "2026-02-04",
            },
            {
                "trip_id": "trip_4",
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-02-03",
                "end_date": "2026-02-04",
            },
        ]
    )
    memory._persist()
    plan = plan_trip_dedupe(memory)
    assert plan["duplicate_entries"] == [
        ("trip_1", "trip_2"),
        ("trip_3", "trip_4"),
    ], plan
    removed, failure = apply_trip_dedupe(
        memory, plan["duplicate_entries"], plan["verify"]
    )
    assert (removed, failure) == (2, None), (removed, failure)
    assert [trip["trip_id"] for trip in memory.get_trip_history(limit=None)] == [
        "trip_1",
        "trip_3",
    ]
    print("✓ 去重命令清理大小写 / 首尾空白变体（批量复核与删除同口径）")


def test_trip_frequent_destinations_ignore_dirty_dates():
    """常去目的地与批量 / 删除 / PG 同口径：脏日期行程不计入、不能误删合法计数。"""
    memory = LongTermMemory("u-trip-dirty", tempfile.mkdtemp())
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-03-11",
            "end_date": "2026-03-12",
        }
    )
    # 备份保真保留的旧格式日期（非法）单条保存：不计入常去目的地
    dirty_id = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026/03/12",
            "end_date": "2026/03/13",
        }
    )
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1}

    # 只改脏日期行程的目的地：不能扣合法计数、也不能给脏行程虚增
    assert memory.update_trip(dirty_id, {"destination": "广州"}) is True
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1}

    # 修正日期（不改目的地）：变为可计数
    assert (
        memory.update_trip(
            dirty_id, {"destination": "上海", "start_date": "2026-03-12"}
        )
        is True
    )
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 2}

    # 反向：合法行程被改成脏日期 → 扣除计数
    assert memory.update_trip("trip_1", {"start_date": "2026/03/11"}) is True
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 1}
    print("✓ 行程更新按出发日期可解析性维护常去目的地")


def test_frequent_destinations_merge_whitespace_variants():
    """常去目的地读侧按 strip 合并：" 上海" 与 "上海" 不能出现两条 chip。"""
    memory = LongTermMemory("u-trip-space", tempfile.mkdtemp())
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-01-05",
        }
    )
    # 备份恢复按保真保留的前导空白形态（不同日期，不会被存储去重命中）
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": " 上海",
            "start_date": "2026-02-05",
        }
    )
    assert memory.get_statistics()["frequent_destinations"] == {"上海": 2}
    assert memory.get_frequent_destinations(10) == [("上海", 2)]
    from utils.travel_stats import summarize_travel

    assert summarize_travel(memory.get_trip_history(limit=None))["cities"] == 1


def test_pg_frequent_destinations_merge_whitespace_variants():
    """PostgreSQL 常去目的地与 JSON 同口径：空白变体折叠后计数。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._fetchall = lambda sql, params=None: [
        ("上海", "2026-01-05"),
        (" 上海", "2026-02-05"),
        ("   ", "2026-03-05"),
    ]
    assert store.get_frequent_destinations(10) == [("上海", 2)]
    print("✓ PostgreSQL 常去目的地折叠空白变体")


def test_bulk_message_dedupe_normalizes_legacy_int_session_id():
    """旧数据的整数 session_id 与解析后的字符串 id 视为同一会话（幂等恢复）。"""
    root = tempfile.mkdtemp()
    memory = LongTermMemory("u-int-dedupe", root)
    memory.add_chat_message("user", "Q", "s1")
    path = Path(root) / "u-int-dedupe.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["chat_history"] = [
        {
            "role": "user",
            "content": "Q",
            "timestamp": "2026-01-01T00:00:00",
            "session_id": 123,
        }
    ]
    data.setdefault("statistics", {})["total_messages"] = 1
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    added = memory.add_chat_messages(
        [{"role": "user", "content": "Q", "session_id": "123"}], dedupe=True
    )
    assert added == 0, "整数旧 id 与字符串 id 必须去重"
    assert len(memory.get_chat_history(limit=None)) == 1
    assert memory.get_statistics()["total_messages"] == 1
    print("✓ 批量恢复对整数 session_id 幂等")


def test_trip_batch_restore_preserves_ids_and_rejects_collisions():
    """批量恢复沿用备份 trip_id / timestamp；编号冲突时退回新编号且保持唯一。"""
    memory = LongTermMemory("u-trip-restore", tempfile.mkdtemp())
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-01-01",
            "end_date": "2026-01-02",
        }
    )
    created, updated = memory.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "广州",
                "start_date": "2026-02-01",
                "end_date": "2026-02-02",
                "trip_id": "trip_5",
                "timestamp": "2025-05-01T10:00:00+08:00",
            },
            {
                "origin": "北京",
                "destination": "成都",
                "start_date": "2026-03-01",
                "end_date": "2026-03-02",
                "trip_id": "trip_5",
            },
            {
                "origin": "北京",
                "destination": "西安",
                "start_date": "2026-04-01",
                "end_date": "2026-04-02",
                "trip_id": "trip_1",
            },
        ]
    )
    assert (created, updated) == (3, 0)
    trips = {
        trip["destination"]: trip for trip in memory.get_trip_history(limit=None)
    }
    assert trips["广州"]["trip_id"] == "trip_5", "未占用的备份编号要沿用"
    assert trips["广州"]["timestamp"].startswith("2025-05-01"), (
        "备份时间戳要保留"
    )
    assert trips["成都"]["trip_id"] not in {"trip_5", "trip_1"}, (
        "同批重复声明的编号不能复用"
    )
    assert trips["西安"]["trip_id"] not in {"trip_5", "trip_1"}, (
        "与既有行程冲突的编号不能覆盖"
    )
    ids = [trip["trip_id"] for trip in memory.get_trip_history(limit=None)]
    assert len(ids) == len(set(ids)), ids
    new_id = memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "银川",
            "start_date": "2026-05-01",
            "end_date": "2026-05-02",
        }
    )
    assert int(new_id.split("_")[1]) > 5, "编号水位要按沿用的备份编号抬高"
    print("✓ 批量恢复保留 trip_id / 时间戳并拒绝编号冲突")


def test_json_export_snapshot_is_consistent():
    """导出快照的统计与列表来自同一版本（写锁内重载外部写入）。"""
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-exp-snap", storage)
    memory.add_chat_message("user", "Q", "s")
    memory.add_chat_message("assistant", "A", "s")
    memory.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-05-01",
            "end_date": "2026-05-02",
        }
    )
    snapshot = memory.export_snapshot()
    assert len(snapshot["chat_history"]) == 2
    assert snapshot["statistics"]["total_messages"] == 2
    assert len(snapshot["trip_history"]) == 1
    assert snapshot["statistics"]["total_trips"] == 1

    # 第二个实例（模拟另一个进程 / 面板写入）在快照之后写入：
    # export_snapshot 必须在写锁内 _reload_latest，快照与统计都要包含外部写入
    other = LongTermMemory("u-exp-snap", storage)
    other.add_chat_message("user", "Q2", "s")
    other.save_trip_history(
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-06-01",
            "end_date": "2026-06-02",
        }
    )
    refreshed = memory.export_snapshot()
    assert len(refreshed["chat_history"]) == 3, refreshed["chat_history"]
    assert refreshed["statistics"]["total_messages"] == 3
    assert len(refreshed["trip_history"]) == 2, refreshed["trip_history"]
    assert refreshed["statistics"]["total_trips"] == 2
    print("✓ JSON 导出快照包含第二个实例的外部写入")


def test_export_snapshot_skips_reload_when_disk_unchanged(monkeypatch):
    """构造时刚全量解析过同一文件：磁盘未变时导出快照不得再整份重载。

    读接口（/api/status、/api/sessions、/api/export）每请求新建实例，
    构造 _load 已解析一次；此前 export_snapshot 无条件 _reload_latest，
    同一份字节每次请求解析两遍。外部写入（os.replace 换文件身份）仍必须
    被检出并重载。
    """
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-exp-skip", storage)
    memory.add_chat_message("user", "Q", "s")

    calls: list[int] = []
    original = LongTermMemory._reload_latest

    def _spy(self):
        if self is memory:
            calls.append(1)
        return original(self)

    monkeypatch.setattr(LongTermMemory, "_reload_latest", _spy)
    snapshot = memory.export_snapshot()
    assert calls == [], "磁盘未变时导出快照不得整份重载"
    assert len(snapshot["chat_history"]) == 1
    assert memory._disk_unchanged() is True

    other = LongTermMemory("u-exp-skip", storage)
    other.add_chat_message("user", "Q2", "s")
    refreshed = memory.export_snapshot()
    assert calls == [1], "第二个实例写入后必须重载"
    assert len(refreshed["chat_history"]) == 2

    # 本实例写盘后指纹已刷新、磁盘未变：写操作自身也不再整份重载
    memory.add_chat_message("user", "Q3", "s")
    assert len(calls) == 1, "磁盘未变时写操作跳过重载"
    memory.export_snapshot()
    assert len(calls) == 1, "本实例写盘后不必再重载"

    # 外部写入（另一实例）后，写路径必须先完整重载再修改：不能覆盖他人
    # 刚写入的偏好（旧快照直接写回会把如家 / 东航的更新抹掉）
    other.save_preference("hotel_brand", ["如家"])
    memory.save_preference("airline", "东航")
    assert len(calls) == 2, "外部写入后写路径必须重载"
    assert memory.get_preference()["hotel_brand"] == ["如家"], "外部写入不能被覆盖"
    print("✓ 导出快照与写路径按磁盘指纹跳过重复解析（外部写入仍可见）")


def test_memory_file_is_compact_and_reloadable():
    """写入用紧凑 JSON：文件更小（所有进程每次读取都受益），旧读路径照常。"""
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-compact", storage)
    memory.save_preference("hotel_brand", ["汉庭"])
    raw = (Path(storage) / "u-compact.json").read_text(encoding="utf-8")
    assert "\n  " not in raw, "存储文件不应再带 indent=2 的缩进空白"
    reloaded = LongTermMemory("u-compact", storage)
    assert reloaded.get_preference()["hotel_brand"] == ["汉庭"]
    print("✓ 存储文件紧凑编码且可正常回读")


def test_get_chat_history_exclude_limit_matches_full_filter():
    """排除会话 + limit 的反向窗口与「先全量过滤再取末尾」逐项一致。"""
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-tail", storage)
    for index in range(5):
        memory.add_chat_message("user", f"a{index}", "s-a")
        memory.add_chat_message("assistant", f"b{index}", "s-b")
    full = [
        message
        for message in memory.get_chat_history()
        if message.get("session_id") != "s-a"
    ]
    assert len(full) == 5
    for limit in (1, 2, 5, 50):
        assert (
            memory.get_chat_history(exclude_session_id="s-a", limit=limit)
            == full[-limit:]
        ), limit
    assert memory.get_chat_history(exclude_session_id="s-a", limit=None) == full
    assert memory.get_chat_history(exclude_session_id="s-a", limit=0) == full
    # 负 limit 保持旧切片语义（messages[-limit:]）
    assert memory.get_chat_history(exclude_session_id="s-a", limit=-2) == full[2:]
    # session_id 优先于 exclude_session_id（既有契约）
    only = memory.get_chat_history(
        session_id="s-a", exclude_session_id="s-b", limit=3
    )
    assert len(only) == 3 and all(
        message["session_id"] == "s-a" for message in only
    )
    print("✓ 排除会话的尾部窗口与全量过滤结果一致")


def test_get_chat_history_exclude_limit_skips_future_messages():
    """排除会话 + limit 的快速路径与普通 limit 同口径跳过未来时间戳消息。"""
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-future-window", storage)
    for index in range(5):
        memory.add_chat_message("user", f"real{index}", "s-other")
    memory.add_chat_message("user", "当前会话", "s-cur")
    for index in range(250):
        memory.add_chat_message(
            "user",
            f"future{index}",
            "s-other",
            timestamp="2030-01-01T00:00:00",
        )

    window = memory.get_chat_history(limit=5, exclude_session_id="s-cur")
    assert [m["content"] for m in window] == [
        f"real{index}" for index in range(5)
    ], window
    expanded = memory.get_chat_history(limit=200, exclude_session_id="s-cur")
    assert [m["content"] for m in expanded] == [
        f"real{index}" for index in range(5)
    ], expanded
    # 普通 limit（不带 exclude）既有口径不受影响
    plain = memory.get_chat_history(limit=5)
    assert all("future" not in m["content"] for m in plain), plain
    print("✓ 排除会话窗口同口径跳过未来时间戳消息")


def test_summary_cooldown_falls_back_to_cached_summary():
    """读输入瞬时失败进入冷却后仍返回已缓存的总结，冷却期不重复查询。"""
    import asyncio

    from context.memory_manager import MemoryManager

    class _FlakyReadLongTerm(_FakeLongTerm):
        def __init__(self, history):
            super().__init__(history)
            self.boom = False
            self.reads = 0

        def get_chat_history(
            self, session_id=None, limit=None, exclude_session_id=None
        ):
            self.reads += 1
            if self.boom:
                raise RuntimeError("storage glitch")
            return super().get_chat_history(
                session_id=session_id,
                limit=limit,
                exclude_session_id=exclude_session_id,
            )

    model = _CountingModel()
    manager = MemoryManager(
        "u-summary-cd", "s-cur", storage_path=tempfile.mkdtemp(), llm_model=model
    )
    store = _FlakyReadLongTerm(
        [
            {
                "role": "user",
                "content": "历史消息",
                "timestamp": "t1",
                "session_id": "s1",
            }
        ]
    )
    manager.long_term = store
    first = asyncio.run(manager.get_long_term_summary_async())
    assert first and model.calls == 1

    store.boom = True
    assert asyncio.run(manager.get_long_term_summary_async()) == first
    reads_after_failure = store.reads
    # 冷却期内：不发起阻塞查询、不调用模型，直接返回缓存
    assert asyncio.run(manager.get_long_term_summary_async()) == first
    assert store.reads == reads_after_failure
    assert model.calls == 1
    print("✓ 总结冷却期回退缓存，不再整段丢失")


def test_memory_manager_export_uses_snapshot():
    """MemoryManager.export_data 优先走 export_snapshot（不再逐项读取）。"""
    from context.memory_manager import MemoryManager

    manager = MemoryManager("u-exp-mgr", "s-exp", storage_path=tempfile.mkdtemp())
    calls = []

    class _Stub:
        def export_snapshot(self):
            calls.append(True)
            return {
                "preferences": {"k": "v"},
                "trip_history": [],
                "chat_history": [],
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {"total_messages": 0},
            }

        def __getattr__(self, name):
            raise AssertionError(f"不应逐项调用 {name}")

    manager.long_term = _Stub()
    data = manager.export_data()
    assert calls == [True]
    assert data["preferences"] == {"k": "v"}
    assert data["user_id"] == "u-exp-mgr"
    assert data["exported_at"]
    print("✓ MemoryManager 导出走一致快照")


def test_reload_rejects_non_object_json():
    """磁盘文件是合法 JSON 但非对象（[] / null）：重载报错而不是沿用旧快照。"""
    from utils.errors import MemoryPersistenceError

    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    memory = LongTermMemory("u-reload-list", root)
    path = Path(root) / "u-reload-list.json"
    for payload in ("[]", "null", chr(34) + "text" + chr(34)):
        path.write_text(payload, encoding="utf-8")
        try:
            memory.add_chat_message("user", "Q", "s1")
        except MemoryPersistenceError:
            pass
        else:
            raise AssertionError(f"非对象 JSON 必须报错：{payload}")
    print("✓ 非对象 JSON 重载报错")


def test_add_chat_messages_dedupe_sees_external_writes():
    """批量去重前在锁内重载：其它进程刚写入的相同消息会被跳过。"""
    from context.long_term_memory import LongTermMemory

    root = tempfile.mkdtemp()
    writer = LongTermMemory("u-batch-race", root)
    reader = LongTermMemory("u-batch-race", root)
    writer.add_chat_message("user", "X", "s1")
    added = reader.add_chat_messages(
        [{"role": "user", "content": "X", "session_id": "s1"}], dedupe=True
    )
    assert added == 0, "外部写入的相同消息必须被去重"
    assert len(writer.get_chat_history(session_id="s1")) == 1
    print("✓ 批量去重感知外部写入")


def test_pg_retry_does_not_replay_non_idempotent_write():
    """连接级错误后，非幂等写入（不去重的批量插入）不得自动重放。"""
    import psycopg

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    memory = object.__new__(PostgresLongTermMemory)
    memory._retry_errors = (psycopg.OperationalError, psycopg.InterfaceError)
    calls = []

    def op():
        calls.append(1)
        raise psycopg.OperationalError("lost after commit")

    try:
        memory._run_with_retry(op, replay_safe=False)
    except MemoryPersistenceError:
        pass
    else:
        raise AssertionError("非幂等写入应直接报持久化失败")
    assert calls == [1], "非幂等写入不能被重放"

    reconnects = []
    memory._reconnect = lambda: reconnects.append(1)
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise psycopg.OperationalError("temporary")
        return "ok"

    assert memory._run_with_retry(flaky) == "ok"
    assert reconnects == [1] and len(attempts) == 2, "幂等操作仍应重连重试一次"
    print("✓ PG 非幂等写入不重放、幂等操作重试")


def test_pg_non_idempotent_call_sites_disable_replay():
    """消息 / 计数 / 行程 INSERT 与 delete_last_turn 的 DELETE 都禁止自动重放。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-replay"
    recorded: list[tuple[str, bool]] = []
    memory._execute = lambda sql, params=None, replay_safe=True: recorded.append(
        (sql, replay_safe)
    )
    # 单条消息走「事务 + 计数 + 插入」：同样禁止自动重放
    chat_runs: list[bool] = []
    memory._run_with_retry = (
        lambda op, replay_safe=True: chat_runs.append(replay_safe) or 0
    )
    memory.add_chat_message("user", "hi", "s1")
    memory.add_chat_message(
        "user", "hi", "s1", timestamp="2026-01-01T00:00:00"
    )
    memory.increment_query_count()
    for sql, flag in recorded:
        assert flag is False, sql
    assert chat_runs == [False, False], chat_runs
    assert len(recorded) == 1

    memory._advisory_lock = lambda name: contextlib.nullcontext()
    memory._next_trip_number = lambda: 7
    memory._fetchall = lambda sql, params=None: []
    memory._fetchone = lambda sql, params=None: (0,)
    memory.save_trip_history({"destination": "上海", "start_date": "2026-01-01"})
    insert_calls = [
        (sql, flag) for sql, flag in recorded if "INSERT INTO aligo_trips" in sql
    ]
    assert insert_calls and insert_calls[-1][1] is False, insert_calls

    delete_calls: list[bool] = []
    memory._fetchall = lambda sql, params=None: [
        (2, "assistant", "a"),
        (1, "user", "q"),
    ]
    memory._run_with_retry = (
        lambda op, replay_safe=True: delete_calls.append(replay_safe) or 1
    )
    assert memory.delete_last_turn("s1", expect="q") == 1
    assert delete_calls == [False], "delete_last_turn 的 DELETE 不能自动重放"

    memory._preference_lock = lambda pref_type: contextlib.nullcontext()
    memory._preference_cap_lock = lambda: contextlib.nullcontext()
    memory._enforce_preference_cap = lambda pref_type: False
    memory._json = lambda value: '{"v": 1}'
    memory.save_preference("home_location", "北京")
    memory.save_preference("home_location", "上海")
    pref_inserts = [
        (sql, flag)
        for sql, flag in recorded
        if "INSERT INTO aligo_preferences" in sql
    ]
    assert len(pref_inserts) == 2, pref_inserts
    assert all(flag is False for _, flag in pref_inserts), (
        "偏好 UPSERT 一律禁止重放（形参已移除，无法显式放行）"
    )
    print("✓ PG 非幂等写路径全部禁止自动重放")


def test_pg_batch_save_reports_partial_progress(monkeypatch=None):
    """PG 批量保存中途失败：PartialImportError 携带已提交的新增/更新数。"""
    import contextlib

    import pytest as pytest_module

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import PartialImportError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._fetchall = lambda sql, params=None: []
    inserts = {"count": 0}

    def fake_fetchone(sql, params=None, **kwargs):
        if "INSERT INTO aligo_trips" in sql:
            inserts["count"] += 1
            if inserts["count"] == 2:
                raise RuntimeError("connection lost")
            return (10,)
        return None

    store._fetchone = fake_fetchone
    store._execute = lambda sql, params=None, **kwargs: None
    trips = [
        {"destination": "上海", "start_date": "2026-01-01"},
        {"destination": "杭州", "start_date": "2026-01-02"},
    ]
    with pytest_module.raises(PartialImportError) as info:
        store.save_trip_histories(trips)
    assert info.value.created == 1, info.value.created
    assert info.value.updated == 0
    print("✓ PG 批量保存失败携带已提交条数")


def test_pg_batch_save_reserves_counter_before_writes():
    """编号水位在写入循环之前预留：中途失败也不会在清理残留行后复用旧号。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import PartialImportError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-reserve"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._fetchall = lambda sql, params=None: []
    inserts = {"count": 0}

    def fake_fetchone(sql, params=None, **kwargs):
        if "INSERT INTO aligo_trips" in sql:
            inserts["count"] += 1
            if inserts["count"] == 2:
                raise RuntimeError("connection lost")
            return (10,)
        return None

    executed: list[tuple[str, tuple | None]] = []
    store._fetchone = fake_fetchone
    store._execute = lambda sql, params=None, **kwargs: executed.append(
        (" ".join(sql.split()), params)
    )
    trips = [
        {"destination": "上海", "start_date": "2026-01-01"},
        {"destination": "杭州", "start_date": "2026-01-02"},
    ]
    with pytest.raises(PartialImportError) as info:
        store.save_trip_histories(trips)
    assert info.value.created == 1
    counters = [
        params
        for sql, params in executed
        if sql.startswith("INSERT INTO aligo_trip_counters")
    ]
    assert counters == [("u-pg-reserve", 2)], (
        "水位必须在本批任何行写入前按规划上界预留："
        f"失败批次后清掉残留行也不会复用 trip_1（实际 {counters}）"
    )
    earlier = [
        index
        for index, (sql, _params) in enumerate(executed)
        if sql.startswith("INSERT INTO aligo_trip_counters")
    ]
    assert earlier, executed
    print("✓ PG 批量保存先预留编号水位再写行")


def test_pg_delete_operations_are_not_replayed():
    """删除会话 / 偏好的计数不能重放：提交后断连重放会返回 0 造成假象。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u1"
    calls: list[bool] = []

    def fake_retry(op, replay_safe=True):
        calls.append(replay_safe)
        return 3

    memory._run_with_retry = fake_retry  # type: ignore[method-assign]
    assert memory.delete_chat_session("s1") == 3
    assert calls == [False], "delete_chat_session 不能自动重放"

    memory._preference_lock = lambda pref_type: contextlib.nullcontext()
    assert memory.delete_preference("hotel") is True
    assert calls == [False, False], "delete_preference 不能自动重放"
    print("✓ PG 删除操作禁止自动重放（计数可信）")


def test_pg_operations_serialized_across_threads():
    """同一实例的连接不能被两个线程同时使用（drain 超时后的旧落库线程）。"""
    import threading
    import time

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory._retry_errors = ()
    active: list[int] = []
    overlaps: list[int] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def execute(self, sql, params=None):
            active.append(1)
            if len(active) > 1:
                overlaps.append(1)
            time.sleep(0.01)
            active.pop()

    class _Conn:
        def cursor(self):
            return _Cursor()

    memory._conn = _Conn()

    def work():
        for _ in range(5):
            memory._execute("SELECT 1")

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert overlaps == [], "同一连接被并发使用（psycopg 非线程安全）"
    print("✓ PG 同实例操作跨线程串行化")


def test_pg_close_waits_for_inflight_operation():
    """close() 与数据库操作共用实例锁：不能关闭仍在执行的连接。"""
    import threading
    import time

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory._retry_errors = ()
    active: list[int] = []
    overlapped: list[int] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def execute(self, sql, params=None):
            active.append(1)
            time.sleep(0.05)
            active.pop()

    class _Conn:
        closed = False

        def cursor(self):
            return _Cursor()

        def close(self):
            if active:
                overlapped.append(1)
            self.closed = True

    conn = _Conn()
    memory._conn = conn
    worker = threading.Thread(target=lambda: memory._execute("SELECT 1"))
    worker.start()
    time.sleep(0.01)
    memory.close()
    worker.join()
    assert overlapped == [], "close 在操作执行中关闭了连接"
    assert conn.closed is True
    print("✓ PG close 等待在途操作结束")


def test_pg_add_chat_turn_locks_before_guard():
    """add_chat_turn 在同一事务内先锁会话元数据、再调守卫、最后插入。

    锁键必须与 delete_chat_session / _session_meta_guard 一致：
    「墓碑判定 + 插入」与并发删除串行化，守卫通过后删除不能抢先提交。
    """
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    events = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            events.append(("execute", str(sql), params))

        def fetchone(self):
            return (0,)

        def executemany(self, sql, rows):
            events.append(("executemany", str(sql), list(rows)))

    class _Conn:
        def transaction(self):
            return contextlib_module.nullcontext()

        def cursor(self):
            return _Cursor()

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-order"
    memory._conn = _Conn()
    memory._retry_errors = ()

    def guard():
        events.append(("guard",))
        return True

    assert memory.add_chat_turn("问", "答", "s-lock", should_commit=guard) is True
    # 等锁预算必须是事务内的第一条语句：会话元数据锁的长持有者（大删除
    # 事务）同样不能在默认 3s 处让整轮问答落库失败
    assert events[0][0] == "execute"
    assert "SET LOCAL lock_timeout" in events[0][1]
    assert events[1][0] == "execute"
    assert "pg_advisory_xact_lock(hashtextextended(%s, 0))" in events[1][1]
    assert events[1][2] == ("aligo:session_meta:u-order",)
    assert events[2] == ("guard",), "守卫必须在拿到会话锁之后调用"
    # 守卫通过后取与批量导入共用的消息上限锁（两把锁固定顺序
    # session_meta → chat_messages），最后锁内计数
    assert events[3][0] == "execute"
    assert "pg_advisory_xact_lock(hashtextextended(%s, 0))" in events[3][1]
    assert events[3][2] == ("aligo:chat_messages:u-order",)
    assert events[4][0] == "execute"
    assert "FROM aligo_message_counters" in events[4][1], (
        "总量上限校验必须先读消息计数器（O(1)），不能每回合全用户 COUNT"
    )
    assert events[5][0] == "executemany"
    rows = events[5][2]
    assert [row[1] for row in rows] == ["user", "assistant"]
    assert [row[2] for row in rows] == ["问", "答"]
    assert events[6][0] == "execute"
    assert "UPDATE aligo_message_counters" in events[6][1]

    # 守卫否决：拿到锁后直接结束，不插入任何消息
    events.clear()
    assert (
        memory.add_chat_turn(
            "问",
            "答",
            "s-lock",
            should_commit=lambda: (events.append(("guard",)), False)[1],
        )
        is False
    )
    assert [event[0] for event in events] == ["execute", "execute", "guard"]
    print("✓ PG add_chat_turn 先锁会话元数据、再守卫、再写入")


def test_pg_save_trip_histories_batches_with_one_index():
    """PG 批量保存：一次读历史建索引，锁内逐条更新/插入，编号水位一次写。"""
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-bulk"
    store._conn = object()
    state = {"locked": False, "events": []}

    @contextlib_module.contextmanager
    def fake_lock(name):
        assert state["locked"] is False, "同一用户锁不应嵌套获取"
        state["locked"] = True
        state["events"].append(("lock", name))
        try:
            yield
        finally:
            state["locked"] = False
            state["events"].append(("unlock", name))

    store._advisory_lock = fake_lock
    history = [
        (1, "trip_1", "北京", "上海", "2026-12-01", "2026-12-03", None),
        (2, "trip_2", "北京", "广州", "2026-12-10", "2026-12-11", None),
    ]
    executed = []
    inserted_params = []
    next_id = [10]

    def fetchall(sql, params=None):
        assert state["locked"] is True, "读历史必须在锁内"
        assert "FROM aligo_trips WHERE user_id" in sql
        return list(history)

    def fetchone(sql, params=None, replay_safe=True):
        assert state["locked"] is True
        if sql.startswith("SELECT last_number"):
            return (2,)
        if sql.startswith("INSERT INTO aligo_trips"):
            assert replay_safe is False, "批量 INSERT 不能自动重放"
            inserted_params.append(params)
            next_id[0] += 1
            return (next_id[0],)
        raise AssertionError(sql)

    def execute(sql, params=None, replay_safe=True):
        assert state["locked"] is True, "写入必须在锁内"
        executed.append((" ".join(sql.split()), params, replay_safe))

    store._fetchall = fetchall
    store._fetchone = fetchone
    store._execute = execute

    trips = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-21",
            "purpose": "会议",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-21",
        },
    ]
    assert store.save_trip_histories(trips) == (1, 2)
    updates = [
        (params, replay_safe)
        for sql, params, replay_safe in executed
        if sql.startswith("UPDATE aligo_trips")
    ]
    assert updates[0] == ((None, None, 1), False), "缺省目的 / 会话不更新，且禁止重放"
    assert updates[1] == ((None, None, 11), False), "批内重复命中刚插入的行"
    inserts = inserted_params
    assert len(inserts) == 1
    assert inserts[0][1] == "trip_3"
    assert inserts[0][2] == "北京" and inserts[0][4] == "2026-12-20"
    assert inserts[0][6] == "会议"
    from utils.trip_export import normalized_uid_token as _normalized_token

    assert _normalized_token(inserts[0][8]) == inserts[0][8], "新行必须发放 uid_token"
    counters = [
        params
        for sql, params, _replay_safe in executed
        if sql.startswith("INSERT INTO aligo_trip_counters")
    ]
    assert counters == [("u-pg-bulk", 3)], "编号水位一次写入"
    assert state["events"][0][0] == "lock" and state["events"][-1][0] == "unlock"
    print("✓ PG 批量保存一次索引 / 批内去重 / 编号水位")


def test_json_add_chat_turn_guard_runs_under_write_lock():
    """JSON add_chat_turn 的守卫在 @_locked_mutation 写锁内调用。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-turn-lock", storage_dir)
    owned = []

    def guard():
        owned.append(bool(getattr(memory._write_lock, "_is_owned")()))
        return True

    assert memory.add_chat_turn("问", "答", "s-lock", should_commit=guard) is True
    assert owned == [True], "守卫与写入必须在同一临界区（含重载）内"
    reopened = LongTermMemory("u-turn-lock", storage_dir)
    assert [m["content"] for m in reopened.get_chat_history(session_id="s-lock")] == [
        "问",
        "答",
    ]
    print("✓ JSON add_chat_turn 守卫在写锁内执行")


def test_json_add_chat_turn_guard_sees_concurrent_delete():
    """两实例并发：删除持锁期间落库阻塞，守卫在锁内看到删除后的历史。"""
    import threading

    storage_dir = tempfile.mkdtemp()
    memory_a = LongTermMemory("u-turn-race", storage_dir)
    assert memory_a.add_chat_turn("旧问", "旧答", "s-race") is True
    memory_b = LongTermMemory("u-turn-race", storage_dir)
    # A 的快照里仍有一轮：守卫若在锁外读取会误判为「会话仍存在」
    assert memory_a.get_chat_history(session_id="s-race"), "A 应持有删除前的快照"

    lock_held = threading.Event()
    allow_delete = threading.Event()
    delete_done = threading.Event()
    worker_started = threading.Event()
    order: list[str] = []
    guard_calls: list[bool] = []
    result: list[bool] = []

    def deleter():
        with memory_b._write_lock:
            lock_held.set()
            assert allow_delete.wait(10)
            memory_b.delete_chat_session("s-race")
            order.append("delete")
        delete_done.set()

    def guard():
        guard_calls.append(True)
        order.append("guard")
        # 会话仍存在（历史非空）才允许写入；读到旧快照会误判为 True
        return bool(memory_a.get_chat_history(session_id="s-race"))

    def writer():
        worker_started.set()
        result.append(
            memory_a.add_chat_turn("新问", "新答", "s-race", should_commit=guard)
        )

    delete_thread = threading.Thread(target=deleter)
    delete_thread.start()
    assert lock_held.wait(10), "删除线程未能持锁"
    write_thread = threading.Thread(target=writer)
    write_thread.start()
    assert worker_started.wait(10)
    # 删除线程仍持锁：落库必须阻塞在写锁上，守卫不能被提前调用
    assert not delete_done.wait(0.5)
    assert guard_calls == [], "删除持锁期间落库不能进入临界区"

    allow_delete.set()
    write_thread.join(10)
    delete_thread.join(10)
    assert not write_thread.is_alive() and not delete_thread.is_alive()
    assert guard_calls == [True]
    assert order == ["delete", "guard"], "守卫必须等删除提交后在锁内执行"
    assert result == [False], "会话已删除，在途落库必须被否决"

    reopened = LongTermMemory("u-turn-race", storage_dir)
    assert reopened.get_chat_history(session_id="s-race") == [], "被否决的一轮不能写回"
    assert reopened.get_statistics()["total_messages"] == 0
    print("✓ JSON add_chat_turn 与并发删除串行化，守卫看到删除后的历史")


def test_json_get_chat_history_excludes_session_before_limit():
    """JSON get_chat_history：先排除会话再取最近 limit 条（含 NULL 会话旧消息）。"""
    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-exclude", storage_dir)
    memory.add_chat_message("user", "无会话旧消息", None)
    for index in range(3):
        memory.add_chat_message("user", f"其它会话 {index}", "s-other")
    for index in range(60):
        memory.add_chat_message("user", f"当前会话 {index}", "s-cur")

    window = memory.get_chat_history(limit=10, exclude_session_id="s-cur")
    assert [m["content"] for m in window] == [
        "无会话旧消息",
        "其它会话 0",
        "其它会话 1",
        "其它会话 2",
    ], "limit 必须作用在排除后的集合上，不能先切片再过滤"
    assert all(m.get("session_id") != "s-cur" for m in window)

    tail = memory.get_chat_history(limit=2, exclude_session_id="s-cur")
    assert [m["content"] for m in tail] == ["其它会话 1", "其它会话 2"]

    # 同时给出 session_id 与 exclude_session_id：session_id 优先（文档语义）
    only_cur = memory.get_chat_history(
        limit=2, session_id="s-cur", exclude_session_id="s-cur"
    )
    assert [m["content"] for m in only_cur] == ["当前会话 58", "当前会话 59"]
    print("✓ JSON 会话历史排除查询与 limit 顺序")


def test_pg_get_chat_history_excludes_session_in_sql():
    """PG get_chat_history：排除用 IS DISTINCT FROM 保留 NULL 会话旧消息。"""
    from datetime import datetime as datetime_cls

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-excl"
    calls = []

    def fake_fetchall(sql, params=None):
        calls.append((" ".join(str(sql).split()), params))
        return [("assistant", "无会话旧消息", None, datetime_cls(2026, 1, 1, 10, 0, 0))]

    store._fetchall = fake_fetchall
    history = store.get_chat_history(limit=10, exclude_session_id="s-cur")
    sql, params = calls[0]
    assert "session_id IS DISTINCT FROM %s" in sql, "NULL 会话旧消息必须保留（!= 会漏掉）"
    # 按时间排序：备份恢复的旧消息 created_at 很旧但 id 最大，按 id 取
    # 「最近 N 条」会把它们当成最新消息
    assert "ORDER BY created_at DESC, id DESC LIMIT %s" in sql
    assert params[:2] == ("u-excl", "s-cur")
    assert params[-1] == 10
    assert isinstance(params[-2], datetime_cls), "未来上界以应用时钟参数传入"
    assert history == [
        {
            "role": "assistant",
            "content": "无会话旧消息",
            "session_id": None,
            "timestamp": "2026-01-01T10:00:00",
        }
    ]

    calls.clear()
    store.get_chat_history(limit=5, session_id="s-1", exclude_session_id="s-2")
    sql, params = calls[0]
    assert "session_id = %s" in sql and "DISTINCT" not in sql
    assert params[:2] == ("u-excl", "s-1"), "session_id 优先，排除参数被忽略"
    assert params[-1] == 5
    assert isinstance(params[-2], datetime_cls)
    print("✓ PG 会话历史排除 SQL 保留 NULL 会话消息")


def test_bulk_save_trips_scales_and_dedupes():
    """批量保存行程：一次建索引（O(N)）且去重 / 编号 / 统计语义与单条一致。"""
    import time

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-bulk-trips", storage_dir)
    rows = [
        {
            "origin": "北京",
            "destination": f"D{index}",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
        }
        for index in range(2000)
    ]
    started = time.perf_counter()
    created, updated = memory.save_trip_histories(rows)
    elapsed = time.perf_counter() - started
    assert (created, updated) == (2000, 0)
    assert elapsed < 2.0, f"批量保存 2000 条耗时 {elapsed:.2f}s，疑似仍是逐条重扫历史"
    trips = memory.get_trip_history(limit=None)
    assert len(trips) == 2000
    assert len({trip["trip_id"] for trip in trips}) == 2000
    assert memory.get_statistics()["total_trips"] == 2000

    # 同一批再存一次：全部命中既有记录（更新），不新增、不重复计数
    created, updated = memory.save_trip_histories(rows)
    assert (created, updated) == (0, 2000)
    assert len(memory.get_trip_history(limit=None)) == 2000

    # 未提供的目的 / 会话保留原值（与单条保存同一契约）
    created, updated = memory.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "D0",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
            }
        ]
    )
    assert (created, updated) == (0, 1)
    kept = next(trip for trip in trips if trip["destination"] == "D0")
    assert kept["purpose"] == "出差"

    # 还原备份自带 trip_id 时编号水位按实际 id 抬高
    restored = [
        {"origin": "上海", "destination": "R1", "start_date": "2026-12-05"}
    ]
    restored[0]["trip_id"] = "trip_9001"
    created, updated = memory.save_trip_histories(restored)
    assert (created, updated) == (1, 0)
    assert memory.get_statistics()["last_trip_number"] == 9001
    added = memory.save_trip_histories(
        [{"origin": "上海", "destination": "R2", "start_date": "2026-12-06"}]
    )
    assert added == (1, 0)
    newest = memory.get_trip_history(limit=1)[0]
    assert newest["trip_id"] == "trip_9002"

    reopened = LongTermMemory("u-bulk-trips", storage_dir)
    assert len(reopened.get_trip_history(limit=None)) == 2002
    print("✓ 批量行程保存一次建索引（去重 / 编号 / 统计语义一致）")


def test_pg_connect_sets_lock_timeout_and_keepalives(monkeypatch):
    """生产连接默认带 lock_timeout + TCP keepalive；statement_timeout 按需。"""
    import psycopg

    from context.postgres_long_term_memory import PostgresLongTermMemory

    captured = {}

    class _Conn:
        pass

    def fake_connect(dsn, **kwargs):
        captured["dsn"] = dsn
        captured["kwargs"] = kwargs
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", fake_connect)
    store = object.__new__(PostgresLongTermMemory)
    store.dsn = "postgresql://example/db"
    store._statement_timeout_ms = None
    store._connect()
    kwargs = captured["kwargs"]
    assert "-c lock_timeout=3000" in kwargs["options"], kwargs["options"]
    assert "statement_timeout" not in kwargs["options"], kwargs["options"]
    assert kwargs["keepalives"] == 1
    assert kwargs["keepalives_idle"] == 30
    assert kwargs["keepalives_interval"] == 10
    assert kwargs["keepalives_count"] == 3

    captured.clear()
    store._statement_timeout_ms = 3000
    store._connect()
    options = captured["kwargs"]["options"]
    assert "-c lock_timeout=3000" in options, options
    assert "-c statement_timeout=3000" in options, options
    print("✓ PG 连接默认 lock_timeout + keepalive，statement_timeout 按需")


def test_pg_schema_initialized_once_per_process():
    """每个 DSN 只在进程内建表一次；并发的构造不重复执行 DDL。"""
    import threading as threading_module

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-once/test"
    pg_module._SCHEMA_READY.discard(dsn)

    class _Cursor:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            self._conn.statements.append(" ".join(str(sql).split()))

    class _Conn:
        def __init__(self):
            self.statements = []

        def cursor(self):
            return _Cursor(self)

    def make_store():
        store = object.__new__(pg_module.PostgresLongTermMemory)
        store.dsn = dsn
        store._conn = _Conn()
        return store

    try:
        first = make_store()
        first._ensure_schema()
        assert any(
            statement.startswith("SELECT pg_advisory_lock")
            for statement in first._conn.statements
        ), first._conn.statements
        assert any(
            "CREATE UNIQUE INDEX" in statement
            for statement in first._conn.statements
        ), first._conn.statements
        created = sum(
            1 for statement in first._conn.statements if "CREATE TABLE" in statement
        )
        assert created >= 1

        second = make_store()
        second._ensure_schema()
        assert second._conn.statements == [], "同一 DSN 第二次构造不能再跑 DDL"

        # 并发构造：只有一个线程执行建表，其余直接跳过
        stores = [make_store() for _ in range(4)]
        threads = [
            threading_module.Thread(target=store._ensure_schema)
            for store in stores
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert sum(len(store._conn.statements) for store in stores) == 0
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
    print("✓ PG 表结构每个 DSN 只建一次")


def test_pg_schema_tolerates_concurrent_create_race():
    """滚动发布中其它实例先建表：DuplicateTable 后重跑 DDL，索引照建。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-race/test"
    pg_module._SCHEMA_READY.discard(dsn)
    calls = {"ddl": 0, "index": 0, "unlock": 0}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            if text.startswith("CREATE TABLE"):
                calls["ddl"] += 1
                if calls["ddl"] == 1:
                    raise psycopg.errors.DuplicateTable("duplicate table")
            elif "CREATE UNIQUE INDEX" in text:
                calls["index"] += 1
            elif "pg_advisory_unlock" in text:
                calls["unlock"] += 1

    class _Conn:
        def cursor(self):
            return _Cursor()

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store.dsn = dsn
    store._conn = _Conn()
    try:
        store._ensure_schema()
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
    assert calls["ddl"] == 2, "目录竞争后应重跑一次 DDL"
    assert calls["index"] == 1
    assert calls["unlock"] == 1
    print("✓ 并发建表竞争被容忍并补齐")


def test_pg_constructor_closes_connection_when_schema_fails(monkeypatch):
    """构造失败（DDL 权限不足等）必须显式关闭已建连接，不依赖 GC。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://ctor-fail/test"
    pg_module._SCHEMA_READY.discard(dsn)
    pg_module._SCHEMA_SKIP_UNTIL.pop(dsn, None)
    closed: list[bool] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            if "CREATE TABLE" in str(sql):
                raise psycopg.errors.InsufficientPrivilege("no ddl")
            if "pg_advisory_lock" in str(sql) and "unlock" not in str(sql):
                return None

        def fetchone(self):
            return None

    class _Conn:
        autocommit = True

        def cursor(self):
            return _Cursor()

        def close(self):
            closed.append(True)

    monkeypatch.setattr(psycopg, "connect", lambda *a, **k: _Conn())
    try:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            pg_module.PostgresLongTermMemory("u-ctor-fail", dsn)
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(dsn, None)
    assert closed == [True], "构造失败必须关闭已建连接"
    print("✓ PG 构造失败显式关闭连接")


def test_pg_schema_lock_timeout_does_not_fail_backend():
    """等待 schema 锁超时：跳过 DDL 但构造继续，下次构造重试。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-lock-timeout/test"
    pg_module._SCHEMA_READY.discard(dsn)
    statements: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            statements.append(text)
            if "pg_advisory_lock" in text and "unlock" not in text:
                raise psycopg.errors.LockNotAvailable("lock timeout")

    class _Conn:
        def cursor(self):
            return _Cursor()

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store.dsn = dsn
    store._conn = _Conn()
    try:
        store._ensure_schema()
        assert not any("CREATE TABLE" in text for text in statements)
        assert dsn not in pg_module._SCHEMA_READY, "等锁超时不标记完成，下次构造重试"
        assert any(text.startswith("SET lock_timeout") for text in statements)
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
    print("✓ schema 锁等待超时不影响后端启用")


def test_pg_schema_drops_invalid_message_index_before_recreate():
    """上次 CONCURRENTLY 建索引中断留下的无效索引先删除再重建。"""
    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-invalid-index/test"
    pg_module._SCHEMA_READY.discard(dsn)
    statements: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            statements.append(" ".join(str(sql).split()))

        def fetchone(self):
            return (False,)

    class _Conn:
        def cursor(self):
            return _Cursor()

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store.dsn = dsn
    store._conn = _Conn()
    try:
        store._ensure_schema()
        assert any(
            text.startswith("DROP INDEX CONCURRENTLY IF EXISTS")
            and "idx_aligo_chat_user_created" in text
            for text in statements
        ), statements
        assert any(
            text.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS")
            and "idx_aligo_chat_user_created" in text
            for text in statements
        ), statements
        # 会话级操作（详情 / 删除 / 改名 / 置顶 / 归档）按 user_id+session_id
        # 过滤：同口径创建 / 清理会话索引，缺它时每次操作都扫用户全部消息
        assert any(
            text.startswith("DROP INDEX CONCURRENTLY IF EXISTS")
            and "idx_aligo_chat_user_session" in text
            for text in statements
        ), statements
        assert any(
            text.startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS")
            and "idx_aligo_chat_user_session" in text
            and "(user_id, session_id, created_at, id)" in text
            for text in statements
        ), statements
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
    print("✓ 无效的消息时间 / 会话索引被清理后重建")


def test_pg_update_trip_aborts_when_connection_reconnects():
    """update_trip 的「冲突检查 + 写入」跨连接重建时中止，不按过期快照更新。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._advisory_lock = lambda name: contextlib.nullcontext()
    store._conn = object()
    writes = []

    def fetchone(sql, params=None):
        # 模拟读取后连接被重建（_reconnect 只重放本次查询）
        store._conn = object()
        return (42, "北京", "杭州", "2026-12-01", "2026-12-02")

    store._fetchone = fetchone
    store._fetchall = lambda sql, params=None: []
    store._execute = lambda *args, **kwargs: writes.append(args)

    with pytest.raises(MemoryPersistenceError):
        store.update_trip("trip_1", {"purpose": "出差"})
    assert writes == [], "连接重建后不能再基于旧快照写入"
    print("✓ update_trip 跨重连中止写入")


def test_pg_append_preference_aborts_when_connection_reconnects():
    """append_preference 的「读 + 合并 + 写」跨连接重建时中止，不覆盖别人更新。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._preference_lock = lambda pref_type: contextlib.nullcontext()
    store._conn = object()
    store._conn_generation = 0
    saved = []

    def fake_get(pref_type=None):
        store._conn = object()
        # 与真实 _reconnect 一致：连接身份变化同时递增代次
        store._conn_generation += 1
        return "汉庭"

    store.get_preference = fake_get
    store.save_preference = lambda pref_type, value, **kwargs: saved.append(
        (pref_type, value)
    )

    with pytest.raises(MemoryPersistenceError):
        store.append_preference("hotel_brands", "如家")
    assert saved == [], "连接重建后不能按旧偏好合并写回"
    print("✓ append_preference 跨重连中止写入")


def test_pg_save_trip_aborts_when_connection_reconnects():
    """单条行程保存的候选快照跨连接重建时中止，不造出重复行程。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()

    def fetchall(sql, params=None):
        store._conn = object()
        return []

    store._fetchall = fetchall
    store._execute = lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("不应写入")
    )

    with pytest.raises(MemoryPersistenceError):
        store._save_trip_history_locked(
            {"origin": "北京", "destination": "杭州", "start_date": "2026-12-01"},
            "出差",
            "杭州",
        )
    print("✓ 单条行程保存跨重连中止写入")


def test_pg_save_trip_aborts_when_reconnect_during_number_allocation():
    """取号内部重连（_next_trip_number 期间）后不得按旧快照继续 INSERT。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()
    store._fetchall = lambda sql, params=None: []
    executed = []

    def next_number():
        # 模拟取号期间连接失效并重连：占位检查必须识别出连接已更换
        store._conn = object()
        return 6

    store._next_trip_number = next_number
    store._execute = lambda sql, params=None, replay_safe=True: executed.append(sql)
    store._abort_if_reconnected = (
        PostgresLongTermMemory._abort_if_reconnected.__get__(store)
    )

    with pytest.raises(MemoryPersistenceError):
        store._save_trip_history_locked(
            {"origin": "北京", "destination": "杭州", "start_date": "2026-12-01"},
            "出差",
            "杭州",
        )
    assert not any("INSERT INTO aligo_trips" in str(item) for item in executed), (
        "重连后不得按旧快照写入新行程"
    )
    print("✓ 取号期间重连中止单条行程保存")


def test_pg_delete_trips_verified_delete_not_replayed():
    """去重删除按主键 DELETE 必须禁止重放（身份快照在重连后不可复核）。"""
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store._conn = object()
    rows = [
        (3, "trip_2", "北京", "上海", "2026-12-01", "2026-12-02"),
        (5, "trip_7", "北京", "上海", "2026-12-01", "2026-12-02"),
    ]
    store._fetchall = lambda sql, params=None: list(rows)
    store._advisory_lock = lambda name: contextlib_module.nullcontext()
    executed = []
    store._execute = (
        lambda sql, params=None, replay_safe=True: executed.append(replay_safe)
    )
    store._abort_if_reconnected = lambda conn: None
    target = {
        "trip_id": "trip_7",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
        "count": 2,
        "kept_id": "trip_2",
        "prefer_last": False,
    }
    removed, error = store.delete_trips_verified([target])
    assert error is None, error
    assert removed == 1, removed
    assert executed == [False], "按身份快照选定的 DELETE 必须 replay_safe=False"
    print("✓ 去重删除禁止重放")


def test_pg_delete_duplicate_trip_is_single_atomic_statement():
    """去重删除必须是单条 SQL：重连重放时计数在服务端重新求值，不删光保留行。"""
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    executed = []

    class _Cursor:
        rowcount = 1

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(str(sql).split()), params))

    def make_store(rowcount):
        cursor = _Cursor()
        cursor.rowcount = rowcount
        store = object.__new__(PostgresLongTermMemory)
        store.user_id = "u-dedupe"
        store._conn = type("_Conn", (), {"cursor": lambda self: cursor})()
        store._retry_errors = (ConnectionError,)
        store._advisory_lock = lambda name: contextlib_module.nullcontext()
        return store

    assert make_store(1).delete_duplicate_trip("trip_1") is True
    sql, params = executed[0]
    assert sql.startswith("DELETE FROM aligo_trips"), sql
    assert "ORDER BY id DESC LIMIT 1" in sql and "COUNT(*)" in sql, sql
    assert len(executed) == 1, "计数 / 选行 / 删除必须是一条语句"
    assert params == (
        "u-dedupe",
        "u-dedupe",
        "trip_1",
        "u-dedupe",
        "trip_1",
    ), params

    executed.clear()
    assert make_store(0).delete_duplicate_trip("trip_1") is False
    assert len(executed) == 1
    print("✓ PG 去重删除为单条原子语句")


def test_pg_batch_aborts_when_connection_reconnects():
    """批量保存中途连接重建：索引 / 编号水位已过期，必须中止而不是继续生成 id。"""
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-reconnect"
    store._conn = object()
    store._advisory_lock = lambda name: contextlib_module.nullcontext()
    executed = []

    def fetchall(sql, params=None):
        return []

    def fetchone(sql, params=None, replay_safe=True):
        if sql.startswith("SELECT last_number"):
            return (0,)
        if sql.startswith("INSERT INTO aligo_trips"):
            # 模拟 INSERT 期间连接失效并被 _run_with_retry 重连
            store._conn = object()
            return (5,)
        raise AssertionError(sql)

    def execute(sql, params=None):
        executed.append(" ".join(sql.split()))

    store._fetchall = fetchall
    store._fetchone = fetchone
    store._execute = execute

    with pytest.raises(MemoryPersistenceError, match="连接在批量保存中被重建"):
        store.save_trip_histories(
            [
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-01",
                }
            ]
        )
    assert len(
        [sql for sql in executed if "aligo_trip_counters" in sql]
    ) == 1, (
        "编号水位在写入前预留（重连中止后不再二次写）："
        f"已预留的值只可能留下编号空洞，不会复用 trip_id（实际 {executed}）"
    )
    print("✓ PG 批量保存连接重建时中止")


def test_frequent_destinations_tie_order_is_deterministic():
    """同数量的常去目的地按城市名排序（与 PostgreSQL ORDER BY 同口径）。"""
    memory = LongTermMemory("u-freq-order", tempfile.mkdtemp())
    memory.save_trip_history(
        {"origin": "", "destination": "杭州", "start_date": "2026-12-01"}
    )
    memory.save_trip_history(
        {"origin": "", "destination": "广州", "start_date": "2026-12-02"}
    )
    memory.save_trip_history(
        {"origin": "", "destination": "上海", "start_date": "2026-12-03"}
    )
    assert memory.get_frequent_destinations(10) == [
        ("上海", 1),
        ("广州", 1),
        ("杭州", 1),
    ]
    print("✓ 常去目的地同数量按城市名排序")


def test_bulk_save_trips_matches_sequential_saves():
    """批量保存与逐条保存的最终结果一致（去重 / 未补零日期 / 缺省目的 / 会话）。"""
    storage_dir = tempfile.mkdtemp()
    batch = LongTermMemory("u-eq-batch", storage_dir)
    sequential = LongTermMemory("u-eq-single", storage_dir)
    rows = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-1",
            "end_date": "2026-12-3",
            "purpose": "客户会议",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-10",
            "purpose": "培训",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-10",
            "end_date": "2026-12-10",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
            "purpose": "会议",
            "session_id": "s-1",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        },
    ]
    batch_counts = batch.save_trip_histories([dict(row) for row in rows])
    sequential_counts = [0, 0]
    for row in rows:
        before = len(sequential.get_trip_history(limit=None))
        sequential.save_trip_history(dict(row))
        created = int(len(sequential.get_trip_history(limit=None)) > before)
        sequential_counts[created == 0] += 1

    def snapshot(store):
        keys = (
            "trip_id",
            "origin",
            "destination",
            "start_date",
            "end_date",
            "purpose",
            "session_id",
        )
        return [
            {key: trip.get(key) for key in keys}
            for trip in store.get_trip_history(limit=None)
        ]

    assert batch_counts == tuple(sequential_counts), (
        batch_counts,
        sequential_counts,
    )
    assert snapshot(batch) == snapshot(sequential)
    assert (
        batch.get_statistics()["total_trips"]
        == sequential.get_statistics()["total_trips"]
    )
    assert batch.get_frequent_destinations(10) == sequential.get_frequent_destinations(10)
    print("✓ 批量保存与逐条保存结果一致")


def test_migrate_resets_counters_when_lists_cleared():
    """列表整体损坏被清空时，计数与常去目的地同步归零。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-clear.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": {},
                "trip_history": [7],
                "statistics": {
                    "total_messages": 7,
                    "total_trips": 3,
                    "frequent_destinations": {"上海": 3},
                },
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-clear", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 0, stats
    assert stats["total_trips"] == 0, stats
    assert stats["frequent_destinations"] == {}, stats
    print("✓ 列表清空后计数与常去目的地归零")


def test_migrate_rebuilds_statistics_when_missing():
    """统计段整体缺失（极老格式）时按现有列表重建，而不是补 0。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-no-stats.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "hi", "session_id": "s"}
                ],
                "trip_history": [
                    {
                        "destination": "上海",
                        "start_date": "2026-01-01",
                        "end_date": "2026-01-02",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-no-stats", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1, stats
    assert stats["total_trips"] == 1, stats
    assert stats["frequent_destinations"] == {"上海": 1}, stats
    print("✓ 统计段缺失时按列表重建")


def test_migrate_rebuilds_missing_individual_counters():
    """统计段存在但缺单个计数器 / 常去目的地类型错误：按列表重建（与 PG 同口径）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-partial-stats.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "hi", "session_id": "s"}
                ],
                "trip_history": [
                    {
                        "destination": "上海",
                        "start_date": "2026-01-01",
                        "end_date": "2026-01-02",
                    },
                    {
                        "destination": "上海",
                        "start_date": "bad",
                        "end_date": "2026-01-03",
                    },
                ],
                "statistics": {
                    "last_trip_number": 2,
                    "frequent_destinations": "损坏的计数",
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-partial-stats", storage_dir)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1, stats
    assert stats["total_trips"] == 2, stats
    assert stats["frequent_destinations"] == {"上海": 1}, stats
    print("✓ 统计段缺单个计数器时按列表重建")


def test_migrate_dedupes_preference_types():
    """重复 type 的偏好保留最后一条（与 get_preference 字典取最后一致）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-dupe-pref.json"
    path.write_text(
        json.dumps(
            {
                "preferences": [
                    {"type": "home_location", "value": "A"},
                    {"type": "home_location", "value": "B"},
                    {"type": "airlines", "value": "东航"},
                ]
            }
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-dupe-pref", storage_dir)
    prefs = memory.get_preference()
    assert prefs["home_location"] == "B", prefs
    assert prefs["airlines"] == "东航", prefs
    backup = Path(f"{path}.migrate-backup")
    assert backup.exists(), "偏好去重是破坏性修正：写回前必须备份原始文件"
    assert backup.read_text(encoding="utf-8").count("home_location") == 2
    # 写路径也只保留一份：覆盖后字典里仍只有一条同类型
    memory.save_preference("home_location", "C")
    assert memory.get_preference()["home_location"] == "C"
    print("✓ 重复类型偏好迁移去重（保留最后一条）")


def test_pg_delete_paths_lock_message_table_like_import():
    """delete_chat_session / delete_last_turn 与批量导入互斥。

    导入（add_chat_messages）只取 chat_messages 锁；删除若只取
    session_meta 锁，两者交错会把已删除的消息判重跳过、只提交备份中
    新增的消息（部分复活）。删除必须在 session_meta 之后补取
    chat_messages 锁——与 add_chat_turn 同一锁顺序，不成环。
    """
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    events: list[tuple] = []

    class _Cursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            events.append((str(sql), params))

        def fetchall(self):
            return []

    class _Conn:
        autocommit = True

        def transaction(self):
            return contextlib_module.nullcontext()

        def cursor(self):
            return _Cursor()

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-lock-order"
    memory._conn = _Conn()
    memory._retry_errors = ()

    assert memory.delete_chat_session("s1") == 0
    lock_calls = [
        params for sql, params in events if "pg_advisory_xact_lock" in sql
    ]
    assert lock_calls == [
        ("aligo:session_meta:u-lock-order",),
        ("aligo:chat_messages:u-lock-order",),
    ], lock_calls


def test_pg_recent_reads_exclude_future_timestamps():
    """最近 N 条读取排除未来时间戳（导入允许 ≤2100）；最后一轮不排除。

    created_at 排序下 2030 行会永久占据 newest-N，把此后所有真实消息
    挤出汇总窗口 / 短期回填——读取侧必须过滤。但会话详情（无 limit）
    会展示 2030 行并把它当最后一轮，delete_last_turn 若也排除，用户
    「编辑 / 重新生成」会删到更早的真实轮次（expect 永远 mismatch），
    因此删除侧与详情同口径、不再过滤。
    """
    from context.postgres_long_term_memory import PostgresLongTermMemory

    import contextlib as contextlib_module

    captured: list[tuple[str, tuple]] = []

    class _Cursor:
        rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            captured.append((str(sql), tuple(params or ())))

        def fetchall(self):
            return []

        def fetchone(self):
            return None

    class _Conn:
        autocommit = True

        def transaction(self):
            return contextlib_module.nullcontext()

        def cursor(self):
            return _Cursor()

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-future"
    memory._conn = _Conn()
    memory._retry_errors = ()

    def fetchall(sql, params=None, **kwargs):
        captured.append((str(sql), tuple(params or ())))
        return []

    memory._fetchall = fetchall
    memory.get_chat_history(limit=5)
    sql, params = captured[-1]
    # 未来上界由应用进程时钟计算（与实时写入 created_at 同源）：数据库
    # now() 在 DB 时钟落后超过容差时会把真实新消息全判为未来
    assert "interval '1 hour'" not in sql, sql
    assert "created_at <= %s" in sql, sql
    from datetime import datetime

    cutoff = params[-2]
    assert isinstance(cutoff, datetime) and cutoff.tzinfo is not None
    skew = (cutoff - datetime.now().astimezone()).total_seconds()
    assert abs(skew - 3600) < 120, skew
    assert params[-1] == 5
    memory.delete_last_turn("s1")
    delete_sql = captured[-1][0]
    assert "interval '1 hour'" not in delete_sql, delete_sql
    assert "ORDER BY created_at DESC, id DESC" in delete_sql, delete_sql


def test_pg_advisory_unlock_never_replays_after_reconnect():
    """解锁不自动重放：连接重建会按剩余记账重获外层锁，重放 unlock 会把
    外层刚重获的唯一持有又释放掉（锁记账与实际持有脱节）。"""
    import threading

    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            return None

    class _Conn:
        autocommit = True

        def cursor(self):
            return _Cursor()

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-unlock"
    memory._conn = _Conn()
    memory._retry_errors = ()
    memory._held_locks = {}
    memory._conn_lock = threading.RLock()

    recorded: list[tuple[str, bool]] = []
    real_execute = memory._execute

    def recording_execute(sql, params=None, replay_safe=True):
        recorded.append((str(sql), replay_safe))
        return real_execute(sql, params, replay_safe=replay_safe)

    memory._execute = recording_execute
    with memory._advisory_lock("aligo-test-lock"):
        pass
    unlocks = [
        (sql, flag) for sql, flag in recorded if "pg_advisory_unlock" in sql
    ]
    assert unlocks and unlocks[0][1] is False, unlocks


def test_pg_schema_lock_contention_defers_instead_of_failing():
    """并发实例的 DDL 持锁超过 lock_timeout：跳过本次初始化（下次构造
    重试），不能冒到构造函数被工厂当成连接故障冷却 60 秒。"""
    import psycopg

    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            if "CREATE TABLE" in str(sql):
                raise psycopg.errors.LockNotAvailable(
                    "canceling statement due to lock timeout"
                )

        def fetchone(self):
            return None

    class _Conn:
        autocommit = True

        def cursor(self):
            return _Cursor()

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-schema"
    memory._conn = _Conn()
    memory._retry_errors = ()

    assert memory._create_schema() is False


def test_pg_trip_update_replay_is_not_safe():
    """既有行程的 UPDATE 基于重连前的候选快照：非重放，失败上报由调用方
    整体重试（重放可能匹配 0 行却按旧 trip_id 报告成功）。"""
    import contextlib as contextlib_module

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-trip-replay"
    store._conn = object()
    store._retry_errors = ()

    @contextlib_module.contextmanager
    def fake_lock(name):
        yield

    store._advisory_lock = fake_lock
    store._abort_if_reconnected = lambda conn: None
    store._fetchall = lambda sql, params=None: [
        (1, "trip_1", "2026-12-01", "2026-12-03")
    ]
    # 行程上限检查的 COUNT 查询：小于上限，放行
    store._fetchone = lambda sql, params=None, replay_safe=True: (0,)
    executed: list[tuple[str, bool]] = []

    def recording_execute(sql, params=None, replay_safe=True):
        executed.append((str(sql), replay_safe))

    store._execute = recording_execute
    trip_id = store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
        }
    )
    assert trip_id == "trip_1"
    updates = [
        (sql, flag) for sql, flag in executed if "UPDATE aligo_trips" in sql
    ]
    assert updates and all(flag is False for _sql, flag in updates), updates


def test_pg_transient_startup_error_retries_then_succeeds(monkeypatch):
    """initdb / 重启期间的 57P03 不应一次就进入 60 秒 JSON 回退。"""
    calls: list[str] = []

    class _Starting(Exception):
        sqlstate = "57P03"

    class FakeMemory:
        def __init__(self, user_id, dsn):
            calls.append(user_id)
            if len(calls) == 1:
                raise _Starting("the database system is starting up")

    monkeypatch.setattr(storage, "PostgresLongTermMemory", FakeMemory)
    monkeypatch.setattr(storage.time, "sleep", lambda *_args, **_kwargs: None)
    memory = storage._create_postgres_memory("u-retry", "postgresql://x/y")
    assert isinstance(memory, FakeMemory)
    assert calls == ["u-retry", "u-retry"], calls
    print("✓ PG 瞬时启动错误按有界退避重试")


def test_pg_transient_error_retry_is_bounded(monkeypatch):
    calls: list[int] = []

    class FakeMemory:
        def __init__(self, user_id, dsn):
            calls.append(1)
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(storage, "PostgresLongTermMemory", FakeMemory)
    monkeypatch.setattr(storage.time, "sleep", lambda *_args, **_kwargs: None)
    with pytest.raises(ConnectionRefusedError):
        storage._create_postgres_memory("u-bounded", "postgresql://x/y")
    assert len(calls) == storage._PG_CONNECT_ATTEMPTS, calls
    print("✓ PG 瞬时错误重试次数有上限")


def test_pg_non_transient_error_is_not_retried(monkeypatch):
    calls: list[int] = []

    class FakeMemory:
        def __init__(self, user_id, dsn):
            calls.append(1)
            raise ValueError("password authentication failed for user")

    monkeypatch.setattr(storage, "PostgresLongTermMemory", FakeMemory)
    monkeypatch.setattr(storage.time, "sleep", lambda *_args, **_kwargs: None)
    with pytest.raises(ValueError):
        storage._create_postgres_memory("u-no-retry", "postgresql://x/y")
    assert len(calls) == 1, calls
    print("✓ PG 认证失败等永久错误不重试")


def test_pg_schema_second_duplicate_race_skips_without_cooldown():
    """第一次目录竞争后重试又撞上重复：跳过 DDL，不能冒到构造函数触发冷却。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module

    dsn = "postgresql://schema-race-twice/test"
    pg_module._SCHEMA_READY.discard(dsn)
    calls = {"ddl": 0, "unlock": 0}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            text = " ".join(str(sql).split())
            if text.startswith("CREATE TABLE"):
                calls["ddl"] += 1
                if calls["ddl"] == 1:
                    raise psycopg.errors.DuplicateTable("duplicate table")
                raise psycopg.errors.UniqueViolation("duplicate key")
            if "pg_advisory_unlock" in text:
                calls["unlock"] += 1

    class _Conn:
        def cursor(self):
            return _Cursor()

    store = object.__new__(pg_module.PostgresLongTermMemory)
    store.dsn = dsn
    store._conn = _Conn()
    try:
        store._ensure_schema()  # 不得抛出（否则工厂会冷却健康库 60 秒）
        assert dsn not in pg_module._SCHEMA_READY
        assert pg_module._SCHEMA_SKIP_UNTIL.get(dsn, 0.0) > 0, (
            "跳过 DDL 应进入退避窗口，下次构造重试"
        )
    finally:
        pg_module._SCHEMA_READY.discard(dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(dsn, None)
    assert calls["ddl"] == 2, "应重试一次"
    assert calls["unlock"] == 1, "DDL 锁必须释放"
    print("✓ 第二次建表竞争跳过 DDL 而不是让健康库冷却")


def test_pg_single_flight_follower_degrades_when_leader_stalls(monkeypatch):
    """leader 超出等待窗口仍未结束：等待者直接降级，不再各自发起连接。"""
    dsn = "postgresql://u:p@127.0.0.1:1/slow-leader"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", dsn)
    storage.reset_failure_cache()
    monkeypatch.setattr(storage, "_PG_CREATE_WAIT_SEC", 0.15)
    calls = []
    started = threading.Event()
    release = threading.Event()

    class _SlowFail:
        def __init__(self, *args, **kwargs):
            calls.append(1)
            started.set()
            release.wait(5)
            raise ConnectionError("db down")

    monkeypatch.setattr(storage, "PostgresLongTermMemory", _SlowFail)
    results = []

    def worker():
        try:
            store = storage.create_long_term_memory(
                "u-pg-slow", tempfile.mkdtemp()
            )
            results.append(type(store).__name__)
        except Exception as exc:  # noqa: BLE001 - 断言错误类型
            results.append(type(exc).__name__)

    try:
        leader = threading.Thread(target=worker)
        leader.start()
        assert started.wait(3)
        followers = [threading.Thread(target=worker) for _ in range(4)]
        for thread in followers:
            thread.start()
        for thread in followers:
            thread.join(5)
        assert len(calls) == 1, f"leader 未结束时等待者不得再连接：{len(calls)}"
        assert results == ["LongTermMemory"] * 4, results
    finally:
        release.set()
        if "leader" in locals():
            leader.join(5)
        storage.reset_failure_cache()
    print("✓ PG 单飞等待窗口耗尽后等待者直接降级")


def test_describe_reprobes_enabled_postgres_after_interval(monkeypatch):
    """已启用的 PG 也要按节流复验：运行中停机不能被纯健康轮询一直报绿。"""
    import time as time_module

    _set("redis_url", "")
    dsn = "postgresql://user:pass@127.0.0.1:1/reprobe"
    _set("postgres_dsn", dsn)
    storage.reset_failure_cache()
    try:
        storage._ACTUAL_BACKEND["long_term"] = "postgres"
        storage._pg_last_verify[dsn] = time_module.monotonic()
        probed = []

        def _must_not_probe(candidate):
            probed.append(candidate)
            raise AssertionError("节流窗口内不应复验")

        monkeypatch.setattr(storage, "_probe_postgres_backend", _must_not_probe)
        info = storage.describe_backends(wait_for_create=False)
        assert info["long_term"] == "postgres" and not probed

        storage._pg_last_verify[dsn] = (
            time_module.monotonic() - storage._PG_VERIFY_INTERVAL_SEC - 1
        )
        monkeypatch.setattr(
            storage, "_probe_postgres_backend", lambda candidate: False
        )
        info = storage.describe_backends(wait_for_create=False)
        assert info["long_term"] == "json", "复验失败应改报回退后端"
        assert info["long_term_degraded"] is True
        assert storage._ACTUAL_BACKEND.get("long_term") == "json"
    finally:
        _restore_local()
        storage.reset_failure_cache()
    print("✓ describe_backends 对已启用 PG 节流复验")


def test_pg_delete_duplicate_trip_is_not_replayed():
    """去重删除的 COUNT 守卫不能重放：提交确认丢失时按失败上报。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-dedupe-replay"
    calls: list[bool] = []

    def fake_retry(op, replay_safe=True):
        calls.append(replay_safe)
        return 1

    memory._run_with_retry = fake_retry  # type: ignore[method-assign]
    memory._advisory_lock = lambda name: contextlib.nullcontext()
    assert memory.delete_duplicate_trip("trip_1") is True
    assert calls == [False], "delete_duplicate_trip 不能自动重放"
    print("✓ PG 去重删除禁止自动重放")


def test_pg_recent_trips_by_date_prefers_departure_date():
    """PG 按出发日期取最近行程：恢复的旧备份不能把近期行程挤出窗口。"""
    from datetime import datetime

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-trip-date"
    memory._ensure_trip_uid_column = lambda: None  # type: ignore[method-assign]
    queries: list[str] = []

    def _fetchall(sql, params=None):
        queries.append(" ".join(sql.split()))
        return [
            (
                1,
                "t-recent",
                "上海",
                "杭州",
                "2026-06-01",
                None,
                "出差",
                None,
                None,
                datetime(2026, 6, 1, 8, 0, 0),
            ),
            (
                2,
                "t-old",
                "上海",
                "北京",
                "2019-01-01",
                None,
                "旅游",
                None,
                None,
                datetime(2026, 6, 2, 8, 0, 0),
            ),
        ]

    memory._fetchall = _fetchall  # type: ignore[method-assign]
    trips = memory.get_recent_trips_by_date(2)
    assert [trip["start_date"] for trip in trips] == ["2019-01-01", "2026-06-01"]
    assert trips[-1]["destination"] == "杭州", "最近行程必须取日期最新的"
    # 一次全量读取后在 Python 侧按 trip_sort_key 复排：SQL 侧不能再用
    # start_date 前缀 / 字典序预取（带时间后缀等前缀有效但身份无效的行
    # 会占满候选槽）
    assert len(queries) == 1, queries
    assert "ORDER BY id" in queries[0]
    assert "start_date ~" not in queries[0]
    print("✓ PG 按出发日期取最近行程")


def test_pg_save_preference_rejects_unmanageable_type_and_blank():
    """PG 存储写入口同样拒绝不可寻址类型 / 空值：直连调用方不应留下
    面板改不掉也删不掉的脏行。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pref-guard"
    executed: list[bool] = []
    memory._execute = lambda *args, **kwargs: executed.append(True)
    for pref_type, value in (
        ("bad/key", "x"),
        (".", "x"),
        ("home_location", ""),
        ("home_location", None),
    ):
        with pytest.raises(ValueError):
            memory.save_preference(pref_type, value)
    assert not executed, "被拒绝的写入不能产生 SQL"
    print("✓ PG 偏好写入口拒绝不可寻址类型 / 空值")


def test_pg_preference_cap_ignores_hidden_rows(monkeypatch):
    """PG 偏好上限按面板可见口径计数：历史脏行不占名额且被清理。"""
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pref-cap"
    executed: list[str] = []
    rows = [("home_location", "北京"), ("bad/key", "x")]
    memory._fetchone = lambda sql, params=None: None
    memory._fetchall = lambda sql, params=None: list(rows)
    memory._execute = lambda sql, params=None, replay_safe=True: executed.append(
        " ".join(sql.split())
    )
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    memory._enforce_preference_cap("airlines")  # 1 个可见 + 1 个脏行：不越限
    assert any("DELETE FROM aligo_preferences" in sql for sql in executed), (
        "不可管理 / 空值的历史行应被清理"
    )

    rows = [("home_location", "北京"), ("airlines", ["国航"])]
    executed.clear()
    try:
        memory._enforce_preference_cap("seat")
    except ValueError as exc:
        assert "偏好条目已达上限" in str(exc)
    else:
        raise AssertionError("恰好在上限时应拒绝新类型")
    assert not executed, "全部可见时不产生清理写"
    print("✓ PG 偏好上限按可见口径计数并清理脏行")


def test_json_save_preference_expected_value_guards_lost_update():
    """面板行内编辑的 expect 快照：值已被并发修改时拒绝覆盖（乐观并发）。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pref-expect", tempfile.mkdtemp())
    memory.save_preference("hotel_brands", ["汉庭"])
    memory.append_preference("hotel_brands", "如家")
    with pytest.raises(ValueError) as info:
        memory.save_preference(
            "hotel_brands", ["汉庭", "锦江"], expected_value=["汉庭"]
        )
    assert "偏好已在其它会话被修改" in str(info.value)
    assert memory.get_preference("hotel_brands") == ["汉庭", "如家"]
    memory.save_preference(
        "hotel_brands", ["汉庭", "锦江"], expected_value=["汉庭", "如家"]
    )
    assert memory.get_preference("hotel_brands") == ["汉庭", "锦江"]
    # 编辑基线指向已被删除的类型：不能把基于旧值的编辑重新插回去
    with pytest.raises(ValueError):
        memory.save_preference("seat", "靠窗", expected_value="上海")
    assert "seat" not in memory.get_preference()
    print("✓ JSON 偏好写入的 expect 乐观并发")


def test_json_preference_cap_allows_editing_shadow_key(monkeypatch):
    """恰好满额时编辑影子键（首尾空白存量键）按替换放行，真新增仍受限。"""
    import utils.user_import as ui_module
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pref-shadow-cap", tempfile.mkdtemp())
    memory.save_preference(" home_location", "旧值")
    memory.save_preference("airlines", ["国航"])
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    # 写入规范键后调用方会清理影子键：本次等于替换而非新增，不能 409
    memory.save_preference("home_location", "上海")
    assert memory.get_preference("home_location") == "上海"
    # 名额回收与写入同一次落盘完成：调用方 best-effort 清理变为 no-op，
    # 即便删除失败也不会停在 cap+1
    assert " home_location" not in memory.get_preference()
    assert memory.delete_preference(" home_location") is False
    with pytest.raises(ValueError) as info:
        memory.save_preference("seat", "靠窗")
    assert "偏好条目已达上限" in str(info.value)
    print("✓ 影子偏好键满额时仍可编辑且名额同批回收")


def test_json_append_preference_reclaims_shadow_atomically(monkeypatch):
    """恰好满额时 append 新建规范键：影子行与追加在同一次落盘回收，
    不再依赖调用方 best-effort 删除（删除失败会留下 cap+1）。"""
    import utils.user_import as ui_module
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pref-shadow-append", tempfile.mkdtemp())
    memory.save_preference(" hotel_brands", "汉庭")
    memory.save_preference("airlines", ["国航"])
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    memory.append_preference("hotel_brands", "如家")
    prefs = memory.get_preference()
    assert prefs == {"airlines": ["国航"], "hotel_brands": ["如家"]}
    assert " hotel_brands" not in prefs
    assert memory.delete_preference(" hotel_brands") is False
    with pytest.raises(ValueError):
        memory.save_preference("seat", "靠窗")
    print("✓ append 影子偏好名额同批回收")


def test_pg_save_preference_reclaims_shadow_in_same_lock(monkeypatch):
    """恰好满额时保存规范键：影子行删除与 UPSERT 在同一锁块内、
    且在代次校验之后执行（重连中止不会先丢影子行）。"""
    import contextlib

    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-shadow-atomic"
    store._conn = object()
    store._conn_generation = 0
    executed: list[tuple[str, tuple | None]] = []
    store._execute = lambda sql, params=None, replay_safe=True: executed.append(
        (" ".join(sql.split()), params)
    )
    store._fetchone = lambda sql, params=None: None
    rows = [("airlines", ["国航"]), (" home_location", "旧值")]
    store._fetchall = lambda sql, params=None: list(rows)
    store._preference_lock = lambda pref_type: contextlib.nullcontext()
    store._preference_cap_lock = lambda: contextlib.nullcontext()
    store._bump_shared_preference_version = lambda: None
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    store.save_preference("home_location", "上海")
    deletes = [item for item in executed if item[0].startswith("DELETE")]
    inserts = [item for item in executed if item[0].startswith("INSERT")]
    assert deletes and deletes[0][1] == (
        "u-pg-shadow-atomic",
        [" home_location"],
    ), executed
    assert inserts, executed
    assert executed.index(deletes[0]) < executed.index(inserts[0])
    print("✓ PG 影子偏好名额与 UPSERT 同锁块回收")


def test_pg_save_preference_delete_and_upsert_share_transaction(monkeypatch):
    """影子行删除与 UPSERT 必须同一事务：UPSERT 失败时 DELETE 要能回滚。

    自动提交连接上拆成两条语句时，DELETE 先落库、UPSERT 因连接重置失败，
    该偏好的唯一副本（影子行）消失且接口只报「可重试」。
    """
    import contextlib

    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.errors import MemoryPersistenceError

    class _FakeTxnConnection:
        def __init__(self, fail_on=None):
            self.events = []
            self.fail_on = fail_on or ""

        def transaction(self):
            conn = self

            class _Txn:
                def __enter__(self):
                    conn.events.append(("begin", None))

                def __exit__(self, exc_type, exc, tb):
                    conn.events.append(
                        ("rollback" if exc_type else "commit", None)
                    )
                    return False

            return _Txn()

        def cursor(self):
            conn = self

            class _Cursor:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def execute(self, sql, params=None):
                    text = " ".join(sql.split())
                    conn.events.append(("exec", text, params))
                    if conn.fail_on and conn.fail_on in text:
                        raise OSError("connection reset")

            return _Cursor()

    def _make_store(connection):
        store = object.__new__(PostgresLongTermMemory)
        store.user_id = "u-pg-txn"
        store._conn = connection
        store._conn_generation = 0
        store._json = lambda value: value
        store._fetchone = lambda sql, params=None, **kwargs: None
        store._fetchall = lambda sql, params=None: [
            ("airlines", ["国航"]),
            (" home_location", "旧值"),
        ]
        store._preference_lock = lambda pref_type: contextlib.nullcontext()
        store._preference_cap_lock = lambda: contextlib.nullcontext()
        store._bump_shared_preference_version = lambda: None
        return store

    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    connection = _FakeTxnConnection()
    store = _make_store(connection)
    store.save_preference("home_location", "上海")
    kinds = [event[0] for event in connection.events]
    sqls = [
        event[1]
        for event in connection.events
        if event[0] == "exec"
    ]
    assert kinds[0] == "begin" and kinds[-1] == "commit", connection.events
    assert any(sql.startswith("DELETE FROM aligo_preferences") for sql in sqls)
    assert any(sql.startswith("INSERT INTO aligo_preferences") for sql in sqls)
    assert kinds.count("begin") == 1, "两条语句必须在同一事务里"

    failing = _FakeTxnConnection(fail_on="INSERT INTO aligo_preferences")
    failing_store = _make_store(failing)
    failing_store._retry_errors = (OSError,)
    with pytest.raises(MemoryPersistenceError):
        failing_store.save_preference("home_location", "上海")
    failing_kinds = [event[0] for event in failing.events]
    assert "rollback" in failing_kinds and "commit" not in failing_kinds, (
        "UPSERT 失败必须回滚整事务（影子行删除不能已提交）"
    )
    print("✓ PG 影子行删除与 UPSERT 同一事务（失败整体回滚）")


def test_pg_save_preference_expected_value_guards_lost_update():
    """PG 偏好写入的 expect 快照在类型锁内比对，过期基线拒绝覆盖。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pg-expect"
    store._json = lambda value: value
    store._preference_lock = lambda pref_type: contextlib.nullcontext()
    store._preference_cap_lock = lambda: contextlib.nullcontext()
    store._enforce_preference_cap = lambda pref_type: None
    store._bump_shared_preference_version = lambda: None
    written: list[tuple] = []
    store._execute = (
        lambda sql, params=None, replay_safe=True: written.append(params)
    )
    store._fetchone = lambda sql, params=None: (["汉庭", "如家"],)
    with pytest.raises(ValueError) as info:
        store.save_preference(
            "hotel_brands", ["汉庭", "锦江"], expected_value=["汉庭"]
        )
    assert "偏好已在其它会话被修改" in str(info.value)
    assert written == [], "冲突时不能产生写入"
    store._fetchone = lambda sql, params=None: (["汉庭"],)
    store.save_preference(
        "hotel_brands", ["汉庭", "锦江"], expected_value=["汉庭"]
    )
    assert written, "快照一致时正常写入"
    # 基线非空但当前行不存在（已被删除）：同样按冲突上报，不能复活
    store._fetchone = lambda sql, params=None: None
    with pytest.raises(ValueError):
        store.save_preference("seat", "靠窗", expected_value="上海")
    print("✓ PG 偏好写入的 expect 乐观并发")


def test_pg_expands_legacy_preferences_wrapper():
    """旧版 preferences 包裹行按 JSON 迁移口径展开，精确认读可见。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-wrapper"
    memory.dsn = ""  # 替身没有 DSN：只验证读路径展开，不触发懒迁移
    wrapper = [
        {"type": "hotel_brands", "value": ["汉庭"]},
        {"type": "airlines", "value": ["东航"]},
        {"type": "home_location", "value": "北京"},
        {"type": "preferences", "value": ["x"]},
        {"type": "bad/key", "value": "x"},
        {"type": "seat", "value": ""},
    ]
    rows = [("home_location", "上海"), ("preferences", wrapper)]

    def fake_fetchall(sql, params=None):
        return list(rows)

    def fake_fetchone(sql, params=None):
        if "pref_type = 'preferences'" in sql:
            return (wrapper,)
        return None

    memory._fetchall = fake_fetchall
    memory._fetchone = fake_fetchone
    assert memory.get_preference() == {
        "home_location": "上海",
        "hotel_brands": ["汉庭"],
        "airlines": ["东航"],
    }
    assert memory.get_preference("hotel_brands") == ["汉庭"]
    assert memory.get_preference("preferences") is None
    print("✓ PG 读路径展开旧版 preferences 包裹行")


def test_pg_preference_cap_counts_expanded_wrapper(monkeypatch):
    """上限复核按展开后的真实类型计数：包裹行不额外占名额。"""
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-wrapper-cap"
    memory._fetchone = lambda sql, params=None: None
    executed: list[str] = []
    memory._execute = lambda sql, params=None, replay_safe=True: executed.append(
        " ".join(sql.split())
    )
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 200)
    rows = [
        (
            "preferences",
            [{"type": f"p{index}", "value": "x"} for index in range(199)],
        )
    ]
    memory._fetchall = lambda sql, params=None: list(rows)
    memory._enforce_preference_cap("seat")  # 展开后 199 个类型：允许新增
    rows = [
        (
            "preferences",
            [{"type": f"p{index}", "value": "x"} for index in range(200)],
        )
    ]
    memory._fetchall = lambda sql, params=None: list(rows)
    with pytest.raises(ValueError) as info:
        memory._enforce_preference_cap("seat")
    assert "偏好条目已达上限" in str(info.value)
    assert not executed, "可见行不需要清理"
    print("✓ PG 偏好上限按展开后的类型计数")


def test_pg_preference_cap_hidden_shadow_is_not_replacement(monkeypatch):
    """hidden 行（空值 / 不可管理键）不占名额，不能当「将被替换的影子行」
    豁免新增：恰好满额时仍必须拒绝，否则可见类型会变成 201。"""
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-hidden-shadow"
    memory._fetchone = lambda sql, params=None: None
    executed: list[str] = []
    memory._execute = lambda sql, params=None, replay_safe=True: executed.append(
        " ".join(sql.split())
    )
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 200)
    rows = [(f"p{index}", "x") for index in range(200)]
    rows.append((" hotel_brands", ""))
    memory._fetchall = lambda sql, params=None: list(rows)
    with pytest.raises(ValueError) as info:
        memory._enforce_preference_cap("hotel_brands")
    assert "偏好条目已达上限" in str(info.value)
    assert not any("INSERT INTO aligo_preferences" in sql for sql in executed)
    print("✓ PG hidden 影子行不算替换名额")


def test_pg_preference_cap_empty_wrapper_not_double_counted(monkeypatch):
    """空 preferences 包裹行会被展开逻辑整个丢弃，不能在 current 里重复
    扣减（否则恰好 200 个可见类型时少算 1、多放行一个类型）。"""
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-empty-wrapper"
    memory._fetchone = lambda sql, params=None: None
    executed: list[str] = []
    memory._execute = lambda sql, params=None, replay_safe=True: executed.append(
        " ".join(sql.split())
    )
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 200)
    rows = [(f"p{index}", "x") for index in range(200)]
    rows.append(("preferences", []))
    memory._fetchall = lambda sql, params=None: list(rows)
    with pytest.raises(ValueError) as info:
        memory._enforce_preference_cap("seat")
    assert "偏好条目已达上限" in str(info.value)
    assert any("DELETE FROM aligo_preferences" in sql for sql in executed), (
        "空包裹行仍应被清理"
    )

    rows = [(f"p{index}", "x") for index in range(199)]
    rows.append(("preferences", []))
    memory._fetchall = lambda sql, params=None: list(rows)
    memory._enforce_preference_cap("seat")  # 199 个可见：允许新增
    print("✓ PG 空包裹行不重复扣减名额")


def test_pg_preference_cap_visible_shadow_still_replacement(monkeypatch):
    """有值的可见影子行仍按「替换」放行，并返回其原始键供同锁块回收。"""
    import utils.user_import as ui_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-visible-shadow"
    memory._fetchone = lambda sql, params=None: None
    memory._execute = lambda *args, **kwargs: None
    monkeypatch.setattr(ui_module, "_MAX_PREFERENCES", 2)
    rows = [("airlines", ["国航"]), (" home_location", "旧值")]
    memory._fetchall = lambda sql, params=None: list(rows)
    assert memory._enforce_preference_cap("home_location") == [
        " home_location"
    ]
    print("✓ PG 可见影子行仍按替换放行")


def test_json_preference_enumeration_sorted_like_pg():
    """JSON get_preference(None) 按类型升序，与 PG 的 COLLATE "C" 排序一致。"""
    from context.long_term_memory import LongTermMemory

    memory = LongTermMemory("u-pref-order", tempfile.mkdtemp())
    memory.save_preference("seat", "靠窗")
    memory.save_preference("airlines", ["国航"])
    memory.save_preference("home_location", "北京")
    assert list(memory.get_preference()) == [
        "airlines",
        "home_location",
        "seat",
    ]
    print("✓ JSON 偏好枚举按类型升序（与 PG 同口径）")


def test_json_delete_preferences_single_persist():
    """批量删除偏好只重载 + 落盘一次（逐键删除会 N 次整份重写记忆文件）。"""
    memory = LongTermMemory("u-pref-batch", tempfile.mkdtemp())
    for key in ("a", "b", "c"):
        memory.save_preference(key, "v")
    persist_calls: list[int] = []
    real_persist = memory._persist

    def counting_persist():
        persist_calls.append(1)
        return real_persist()

    memory._persist = counting_persist
    removed = memory.delete_preferences({"a", "c", "missing"})
    assert removed == {"a", "c"}
    assert set(memory.get_preference()) == {"b"}
    assert len(persist_calls) == 1, persist_calls
    # 空集合 / 全不存在都不触发落盘
    assert memory.delete_preferences(set()) == set()
    assert memory.delete_preferences({"zzz"}) == set()
    assert len(persist_calls) == 1, persist_calls
    print("✓ JSON 批量删除偏好只落盘一次")


def test_pg_delete_preferences_batches_delete():
    """PG 批量删除偏好：单条 DELETE ... ANY(...) RETURNING，删除后推进版本。"""
    import contextlib as _contextlib
    import types as _types

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-pg-pref-batch"
    executed: list[tuple[str, object]] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append((" ".join(str(sql).split()), params))

        def fetchall(self):
            return [("a",), ("c",)]

    memory._conn = _types.SimpleNamespace(cursor=lambda: _Cursor())
    bumps: list[int] = []
    memory._run_with_retry = lambda run, replay_safe=True: run()
    memory._preference_cap_lock = _contextlib.nullcontext
    memory._bump_shared_preference_version = lambda: bumps.append(1)

    removed = memory.delete_preferences(["c", "a", "a"])
    assert removed == {"a", "c"}
    assert bumps == [1]
    assert len(executed) == 1, executed
    sql, params = executed[0]
    assert sql.startswith("DELETE FROM aligo_preferences")
    assert "ANY(%s)" in sql and "RETURNING pref_type" in sql, sql
    assert params == ("u-pg-pref-batch", ["a", "c"]), params
    # 空输入早退：不发语句、不推进版本
    assert memory.delete_preferences([]) == set()
    assert len(executed) == 1, executed
    assert bumps == [1]
    print("✓ PG 批量删除偏好单条 DELETE 并推进版本")


def test_owner_conflict_expanding_casefold_index():
    """İ 等变长折叠字符不能让归属守卫切片错位（下标按原文窗口定位）。"""
    import unicodedata

    store = object.__new__(LongTermMemory)
    # 小写 i + 组合点：与 "İ" 的 casefold 等价（NFC 后同一身份）
    store.user_id = unicodedata.normalize("NFC", "i̇")
    owner = store._owner_conflict_for_name(
        "İ.json.corrupt-20260101", ".json.corrupt-"
    )
    assert owner == "İ", owner
    # 同一账号的精确拼写不报冲突
    assert (
        store._owner_conflict_for_name(
            f"{store.user_id}.json.corrupt-1", ".json.corrupt-"
        )
        is None
    )
    print("✓ 变长折叠字符下归属守卫切片正确")


def test_actual_filename_normalization_alias(monkeypatch):
    """规范等价（NFC/NFD）别名与大小写别名同口径，经 samefile 确认后采用。"""
    import unicodedata

    from config import STORAGE_CONFIG

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    nfc_name = unicodedata.normalize("NFC", "José.json")
    nfd_name = unicodedata.normalize("NFD", "José.json")
    assert nfc_name != nfd_name
    (Path(storage_dir) / nfd_name).write_text("{}", encoding="utf-8")
    store = object.__new__(LongTermMemory)
    store.user_id = nfc_name[: -len(".json")]
    store.db_path = os.path.join(storage_dir, nfc_name)
    monkeypatch.setattr(
        "context.long_term_memory.os.path.samefile",
        lambda left, right: True,
    )
    assert store._actual_memory_filename(nfc_name) == nfd_name

    monkeypatch.setattr(
        "context.long_term_memory.os.path.samefile",
        lambda left, right: False,
    )
    assert store._actual_memory_filename(nfc_name) == nfc_name
    print("✓ 规范等价别名的真实文件名回退")


def test_postgres_fallback_log_is_single_line(monkeypatch):
    """psycopg 的 ERROR+DETAIL 多行错误不能把单行 WARNING 拆成多条日志。"""
    import logging

    from config import STORAGE_CONFIG as _STORAGE_CONFIG

    monkeypatch.setitem(_STORAGE_CONFIG, "redis_url", "")
    dsn = "postgresql://u:p@127.0.0.1:1/logline"
    monkeypatch.setitem(_STORAGE_CONFIG, "postgres_dsn", dsn)
    storage.reset_failure_cache()
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("context.storage")
    handler = _Collect()
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(logging.WARNING)

    def _boom(*_args, **_kwargs):
        raise RuntimeError(
            'connection failed: FATAL:  password authentication failed\n'
            'DETAIL:  Role "aligo" does not exist.\x1b[2J'
        )

    monkeypatch.setattr(storage, "_create_postgres_memory", _boom)
    try:
        memory = storage.create_long_term_memory("u-logline", tempfile.mkdtemp())
        assert isinstance(memory, LongTermMemory)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        storage.reset_failure_cache()
    messages = [
        record.getMessage()
        for record in records
        if "PostgreSQL 不可用" in record.getMessage()
    ]
    assert messages, [record.getMessage() for record in records]
    assert "\n" not in messages[0] and "\x1b" not in messages[0], messages[0]
    assert "DETAIL" in messages[0], messages[0]
    print("✓ PG 回退告警单行化")


def test_add_chat_turn_inserts_chronologically():
    """暂存时间戳 + 并发写入：回合落库后列表序仍等于时间序（与 PG 一致）。"""
    from utils.timestamps import chronological_key

    storage_dir = tempfile.mkdtemp()
    memory = LongTermMemory("u-order-turn", storage_dir)
    memory.add_chat_turn(
        "B-q", "B-a", "sB",
        user_timestamp="2026-01-01T10:05:00",
        assistant_timestamp="2026-01-01T10:06:00",
    )
    memory.add_chat_turn(
        "C-q", "C-a", "sC",
        user_timestamp="2026-01-01T10:07:00",
        assistant_timestamp="2026-01-01T10:08:00",
    )
    # A 回合开始得早（user 10:00），编排结束后才与其他会话的消息一起落库
    memory.add_chat_turn(
        "A-q", "A-a", "sA",
        user_timestamp="2026-01-01T10:00:00",
        assistant_timestamp="2026-01-01T10:10:00",
    )
    keys = [
        chronological_key(message["timestamp"])
        for message in memory.data["chat_history"]
    ]
    assert keys == sorted(keys), keys
    # 「最近 2 条」按时间序是 C-a、A-a；追加序会错拿 A-q/A-a
    assert [m["content"] for m in memory.get_chat_history(limit=2)] == [
        "C-a",
        "A-a",
    ]
    print("✓ add_chat_turn 按时间序插入（limit 窗口与 PG 一致）")


def test_session_meta_refs_tolerate_whitespace_entries():
    """历史脏条目 " s1"：取消置顶 / 恢复归档必须真正清掉（与读路径 strip 同口径）。"""
    storage_dir = tempfile.mkdtemp()
    path = Path(storage_dir) / "u-ref-strip.json"
    path.write_text(
        json.dumps(
            {
                "chat_history": [
                    {
                        "role": "user",
                        "content": "Q",
                        "session_id": "s1",
                        "timestamp": "2026-01-01T10:00:00",
                    }
                ],
                "pinned_sessions": [" s1"],
                "archived_sessions": [" s1"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    memory = LongTermMemory("u-ref-strip", storage_dir)
    assert memory.get_pinned_sessions() == [" s1"]
    assert memory.set_session_pinned("s1", False) is True
    assert memory.get_pinned_sessions() == [], "带空白的置顶条目应被一次清掉"
    assert memory.set_session_archived("s1", False) is True
    assert memory.get_archived_sessions() == [], "带空白的归档条目应被一次清掉"
    print("✓ 置顶 / 归档按 strip 口径清理历史脏条目")


def test_pg_session_meta_setter_takes_chat_messages_lock():
    """标题 / 置顶 / 归档写元数据前同时取 chat_messages 锁（与导入互斥）。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-meta-lock"
    locks: list[str] = []

    @contextlib.contextmanager
    def fake_lock(name):
        locks.append(name)
        yield

    memory._advisory_lock = fake_lock
    memory._fetchone = lambda *args, **kwargs: (1,)
    memory._execute = lambda *args, **kwargs: None
    memory._session_exists = lambda session_id: True

    assert memory.set_session_title("s1", "标题") is True
    assert locks == [
        "aligo:session_meta:u-meta-lock",
        "aligo:chat_messages:u-meta-lock",
    ], locks
    print("✓ PG 元数据写入按 session_meta → chat_messages 顺序取锁")


def test_pg_add_chat_turn_fills_and_clamps_timestamps():
    """单轮写入的时间戳缺省 / 钳位与 JSON 后端同口径。

    user_timestamp 缺失时用户行回退为助手时间戳（而不是数据库 now()，
    否则用户行必晚于助手行、历史倒序、delete_last_turn 只删掉提问）；
    用户晚于助手时把助手钳到用户；两者都缺失才由 now() 兜底。
    """
    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Cursor:
        def __init__(self, sink):
            self.sink = sink

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            self.sink.append(("execute", sql, params))

        def executemany(self, sql, seq):
            self.sink.append(("executemany", sql, [tuple(row) for row in seq]))

        def fetchone(self):
            return (0,)

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Conn:
        def __init__(self):
            self.sink = []

        def transaction(self):
            return _Ctx()

        def cursor(self):
            return _Cursor(self.sink)

    def _store():
        store = object.__new__(PostgresLongTermMemory)
        store.user_id = "u-turn-ts"
        store._conn = _Conn()
        store._run_with_retry = lambda op, replay_safe=True: op()
        return store

    def _rows(store):
        return [
            record[2]
            for record in store._conn.sink
            if record[0] == "executemany"
        ][0]

    assistant_ts = "2026-01-01T10:00:00"
    store = _store()
    store.add_chat_turn(
        "Q", "A", "s", user_timestamp=None, assistant_timestamp=assistant_ts
    )
    rows = _rows(store)
    assert rows[0][4] is not None, "用户时间戳缺失时不能落到数据库 now()"
    assert rows[0][4] == rows[1][4], "用户时间戳应回退为助手时间戳"

    store = _store()
    store.add_chat_turn(
        "Q2",
        "A2",
        "s",
        user_timestamp="2026-01-01T11:00:00",
        assistant_timestamp=assistant_ts,
    )
    rows = _rows(store)
    assert rows[0][4] == rows[1][4], "用户晚于助手时助手钳到用户（时钟回拨）"

    store = _store()
    store.add_chat_turn("Q3", "A3", "s")
    rows = _rows(store)
    assert rows[0][4] is None and rows[1][4] is None, "两者都缺失时仍由 now() 兜底"
    print("✓ PG 单轮写入时间戳缺省 / 钳位")


def test_pg_recent_trips_by_date_includes_legacy_dates_when_iso_pool_full():
    """ISO 候选已满 limit 时仍要纳入斜杠 / 中文日期行程（与 JSON 同口径）。"""
    from datetime import datetime

    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-trip-legacy"
    memory._ensure_trip_uid_column = lambda: None  # type: ignore[method-assign]

    iso_rows = [
        (
            index + 1,
            f"iso-{index}",
            "上海",
            "北京",
            f"2025-{index % 12 + 1:02d}-{index % 28 + 1:02d}",
            None,
            None,
            None,
            None,
            datetime(2025, 1, 1, 8, 0, 0),
        )
        for index in range(20)
    ]
    legacy_row = (
        99,
        "legacy",
        "上海",
        "杭州",
        "2026/12/20",
        None,
        None,
        None,
        None,
        datetime(2026, 12, 1, 8, 0, 0),
    )

    def _fetchall(sql, params=None):
        # 一次全量读取（与 JSON 后端同集合）；旧格式日期由 Python 排序纳入
        return [*iso_rows, legacy_row]

    memory._fetchall = _fetchall  # type: ignore[method-assign]
    trips = memory.get_recent_trips_by_date(20)
    assert [trip["trip_id"] for trip in trips][-1] == "legacy", (
        "归一日期更新的旧格式行程必须进入最近窗口"
    )
    print("✓ PG 最近行程在 ISO 候选充足时仍纳入旧格式日期")


def test_pg_recent_trips_by_date_prefix_invalid_rows_do_not_crowd_window():
    """前缀成立但身份日期无效的行不能挤掉真实近期行程（与 JSON 同口径）。

    ``2026-12-01T08:00:00`` / ``2026-13-40`` 在 SQL 前缀正则与字典序里
    排在真实日期之后，旧实现按 ``LIMIT`` 预取时会被它们占满候选槽；
    全量取回后 ``trip_sort_key`` 把无日期键排最前，最近窗口才能落到
    真实行程上。
    """
    from datetime import datetime

    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils.trip_sort import trip_sort_key

    memory = object.__new__(PostgresLongTermMemory)
    memory.user_id = "u-trip-prefix-invalid"
    memory._ensure_trip_uid_column = lambda: None  # type: ignore[method-assign]

    rows = []
    for index in range(25):
        day = index % 28 + 1
        start = (
            f"2026-12-{day:02d}T08:00:00" if index % 2 else f"2026-13-{day:02d}"
        )
        rows.append(
            (
                index + 1,
                f"bad-{index}",
                "上海",
                "北京",
                start,
                None,
                None,
                None,
                None,
                datetime(2025, 1, 1, 8, 0, 0),
            )
        )
    rows.extend(
        [
            (
                100,
                "recent-new",
                "上海",
                "杭州",
                "2026-11-05",
                None,
                None,
                None,
                None,
                datetime(2026, 11, 5, 8, 0, 0),
            ),
            (
                101,
                "recent-old",
                "上海",
                "南京",
                "2026-11-04",
                None,
                None,
                None,
                None,
                datetime(2026, 11, 4, 8, 0, 0),
            ),
        ]
    )

    memory._fetchall = (  # type: ignore[method-assign]
        lambda sql, params=None: list(rows)
    )
    trips = memory.get_recent_trips_by_date(20)
    ids = [trip["trip_id"] for trip in trips]
    assert "recent-new" in ids and "recent-old" in ids, (
        f"真实近期行程被前缀无效行挤出窗口：{ids}"
    )
    assert ids[-1] == "recent-new", "窗口尾部应为出发日期最新的行程"
    # 与 JSON 后端同一排序键时的集合一致性（取尾部 limit 条）
    expected = sorted(
        (
            {
                "trip_id": row[1],
                "origin": row[2],
                "destination": row[3],
                "start_date": row[4],
                "end_date": row[5],
                "purpose": row[6],
                "timestamp": row[9].isoformat(),
            }
            for row in rows
        ),
        key=trip_sort_key,
    )[-20:]
    assert ids == [item["trip_id"] for item in expected]

    # 反向：有效行程少于 limit 时无日期行仍要入窗（不能按空键提前剔除）
    memory._fetchall = (  # type: ignore[method-assign]
        lambda sql, params=None: [
            rows[-2],
            rows[-1],
            (200, "nodate-1", "上海", "成都", "", None, None, None, None,
             datetime(2026, 1, 1, 8, 0, 0)),
            (201, "nodate-2", "上海", "成都", None, None, None, None, None,
             datetime(2026, 1, 2, 8, 0, 0)),
            (202, "nodate-3", "上海", "成都", "not-a-date", None, None, None,
             None, datetime(2026, 1, 3, 8, 0, 0)),
        ]
    )
    assert len(memory.get_recent_trips_by_date(20)) == 5
    print("✓ PG 最近行程不被前缀无效行挤占窗口")


def test_pg_export_snapshot_reconnects_under_conn_lock():
    """export_snapshot 的重连必须持实例锁（连接非线程安全），并在锁内采样连接。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    class _Ctx:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _Conn:
        def transaction(self):
            return _Ctx()

    store = object.__new__(PostgresLongTermMemory)
    store._conn = _Conn()
    store._conn_lock = threading.RLock()
    store._conn_generation = 0
    store._held_locks = {}
    store._retry_errors = ()
    store._execute = lambda *args, **kwargs: None
    owned: list[bool] = []

    def _reconnect():
        owned.append(store._conn_lock._is_owned())

    store._reconnect = _reconnect  # type: ignore[method-assign]

    def _queries(start_conn=None):
        if start_conn is not None:
            raise MemoryPersistenceError("连接已重建")
        return {"fallback": True}

    store._export_snapshot_queries = _queries  # type: ignore[method-assign]
    assert store.export_snapshot() == {"fallback": True}
    assert owned and all(owned), "重连必须在实例锁内执行"
    print("✓ PG 导出快照在实例锁内重连")


def test_pg_legacy_preference_migration_skips_explicit_transaction():
    """外层事务内不做包裹行迁移：READY 不能越过事务回滚。"""
    from types import SimpleNamespace

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.dsn = "postgresql://migrate-tx"
    store.user_id = "u-migrate-tx"
    store._conn = SimpleNamespace(
        info=SimpleNamespace(transaction_status="INTRANS")
    )
    executed: list[str] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append(sql)
    store._fetchone = lambda *args, **kwargs: None
    store._fetchall = lambda *args, **kwargs: []
    key = (store.dsn, store.user_id)
    pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
    pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    try:
        store._migrate_legacy_preference_wrapper()
        assert executed == [], "事务内不能执行迁移写"
        assert key not in pg_module._LEGACY_PREF_WRAPPER_READY
    finally:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    print("✓ PG 包裹行迁移跳过显式事务（回滚不置 READY）")


def test_pg_legacy_preference_migration_replaces_empty_explicit_row():
    """同键显式空值行（JSON 口径 = 未设置）迁移时被嵌套值替换。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.dsn = "postgresql://migrate-empty"
    store.user_id = "u-migrate-empty"
    executed: list[tuple[str, tuple]] = []
    store._execute = (
        lambda sql, params=None, **kwargs: executed.append((sql, params))
    )

    def _fetchone(sql, params=None):
        return (["汉庭"],)

    store._fetchone = _fetchone  # type: ignore[method-assign]
    store._fetchall = lambda *args, **kwargs: [
        ("preferences", [{"type": "hotel_brands", "value": ["汉庭"]}]),
        ("hotel_brands", ""),
    ]
    key = (store.dsn, store.user_id)
    pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
    pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    try:
        store._migrate_legacy_preference_wrapper()
        inserts = [
            (sql, params)
            for sql, params in executed
            if len(params or ()) >= 2 and params[1] == "hotel_brands"
        ]
        assert inserts, executed
        assert "DO UPDATE SET value = EXCLUDED.value" in inserts[0][0]
    finally:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    print("✓ PG 包裹行迁移用嵌套值替换显式空值行")


def test_pg_legacy_preference_migration_state_is_bounded():
    """懒迁移登记表以客户端可控 user_id 为键：READY / SKIP 都必须有界，
    且过期退避在下次读取时被清掉（进程内存不随轮换 user_id 无界增长）。"""
    import time

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    def make_store(user_id):
        store = object.__new__(PostgresLongTermMemory)
        store.dsn = "postgresql://bounded"
        store.user_id = user_id
        store._fetchone = lambda *args, **kwargs: None
        store._execute = lambda *args, **kwargs: None
        store._bump_shared_preference_version = lambda: None
        return store

    store = make_store("u-bounded-ready")
    key = (store.dsn, store.user_id)
    with pg_module._LEGACY_PREF_WRAPPER_LOCK:
        pg_module._LEGACY_PREF_WRAPPER_READY.clear()
        for index in range(pg_module._LEGACY_PREF_WRAPPER_READY_MAX):
            pg_module._LEGACY_PREF_WRAPPER_READY.add(
                (store.dsn, f"old-{index}")
            )
    try:
        store._migrate_legacy_preference_wrapper()
        assert key in pg_module._LEGACY_PREF_WRAPPER_READY
        assert (
            len(pg_module._LEGACY_PREF_WRAPPER_READY)
            <= pg_module._LEGACY_PREF_WRAPPER_READY_MAX
        )
    finally:
        with pg_module._LEGACY_PREF_WRAPPER_LOCK:
            pg_module._LEGACY_PREF_WRAPPER_READY.clear()

    # 过期 SKIP 在成功迁移时顺手清掉；未过期仍按退避跳过
    store = make_store("u-bounded-skip")
    key = (store.dsn, store.user_id)
    with pg_module._LEGACY_PREF_WRAPPER_LOCK:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL[key] = (
            time.monotonic() - 1
        )
    try:
        store._migrate_legacy_preference_wrapper()
        assert key not in pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL
        assert key in pg_module._LEGACY_PREF_WRAPPER_READY
    finally:
        with pg_module._LEGACY_PREF_WRAPPER_LOCK:
            pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
            pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)

    # 失败分支：SKIP 满额时先清过期项，仍满则整体清空，长度不超过上限
    store = make_store("u-bounded-fail")
    key = (store.dsn, store.user_id)

    def boom(*args, **kwargs):
        raise OSError("boom")

    store._fetchone = boom
    with pg_module._LEGACY_PREF_WRAPPER_LOCK:
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.clear()
        for index in range(pg_module._LEGACY_PREF_WRAPPER_SKIP_MAX):
            pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL[
                (store.dsn, f"stale-{index}")
            ] = time.monotonic() - 1
    try:
        store._migrate_legacy_preference_wrapper()
        assert key in pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL
        assert (
            len(pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL)
            <= pg_module._LEGACY_PREF_WRAPPER_SKIP_MAX
        )
    finally:
        with pg_module._LEGACY_PREF_WRAPPER_LOCK:
            pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.clear()
            pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
    print("✓ PG 懒迁移登记表有界且过期退避可清理")


def test_pg_delete_preference_fail_closed_when_wrapper_may_resurrect():
    """包裹行未确认展开且仍含待删类型：删除必须失败而不是谎报 deleted。"""
    import time as _time

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.dsn = "postgresql://delete-legacy"
    store.user_id = "u-delete-legacy"
    key = (store.dsn, store.user_id)
    pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
    pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL[key] = _time.monotonic() + 60
    migrated: list[bool] = []
    store._migrate_legacy_preference_wrapper = lambda: migrated.append(True)
    store._fetchone = lambda *args, **kwargs: (
        [{"type": "seat", "value": "靠窗"}],
    )
    try:
        with pytest.raises(MemoryPersistenceError):
            store._ensure_legacy_preferences_deletable({"seat"})
        assert migrated, "删除前必须再尝试一次迁移"
        # 删除 preferences 容器本身放行：它正是复活源
        store._ensure_legacy_preferences_deletable({"preferences"})
    finally:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    print("✓ 包裹行未展开时偏好删除 fail-closed")


def test_pg_delete_preference_bumps_version_on_unknown_outcome():
    """提交后断连（结果未知）：异常照常上抛，但共享偏好版本仍要推进。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-del-unknown"
    store._preference_lock = lambda pref_type: contextlib.nullcontext()
    store._ensure_legacy_preferences_deletable = lambda types: None
    bumped: list[bool] = []
    store._bump_shared_preference_version = lambda: bumped.append(True)

    def fail(run, replay_safe=False):
        raise MemoryPersistenceError("connection lost after commit")

    store._run_with_retry = fail
    with pytest.raises(MemoryPersistenceError):
        store.delete_preference("seat")
    assert bumped == [True], bumped

    store._run_with_retry = lambda run, replay_safe=False: 1
    bumped.clear()
    assert store.delete_preference("seat") is True
    assert bumped == [True], "成功路径只推进一次版本"
    print("✓ PG 偏好删除结果未知时仍推进共享版本")


def test_pg_legacy_preference_migration_lock_order_is_deadlock_free():
    """包裹行迁移统一「实例锁 → 全局锁」：与已持实例锁的写路径不构成 ABBA。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.dsn = "postgresql://migrate-lock-order"
    store.user_id = "u-migrate-lock-order"
    store._conn_lock = threading.RLock()

    def _retry(op, replay_safe=True):
        with store._conn_lock:
            return op()

    store._run_with_retry = _retry  # type: ignore[method-assign]
    store._fetchone = lambda *args, **kwargs: _retry(lambda: (None,))[0]
    store._fetchall = lambda *args, **kwargs: _retry(lambda: [])[0]
    store._execute = lambda *args, **kwargs: None
    key = (store.dsn, store.user_id)
    pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
    pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    finished: list[bool] = []
    try:
        done = threading.Event()

        def worker():
            store._migrate_legacy_preference_wrapper()
            finished.append(True)
            done.set()

        with store._conn_lock:
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            time.sleep(0.05)
            # 持实例锁再触发迁移（append / export 的真实路径）：旧锁序会
            # 与上面的 worker（先全局锁、再实例锁）ABBA 死锁
            store._migrate_legacy_preference_wrapper()
        assert done.wait(2), "迁移锁序不同一会 ABBA 死锁"
        assert finished == [True]
    finally:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard(key)
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
    print("✓ PG 包裹行迁移锁序无 ABBA 死锁")


def test_pg_save_preference_expected_value_aborts_after_reconnect():
    """expect 比对之后连接重建：按可重试失败上报，不能静默覆盖并发修改。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-pref-expect-gen"
    store._conn_generation = 0
    store._json = lambda value: value
    store._preference_lock = lambda pref_type: contextlib.nullcontext()
    store._preference_cap_lock = lambda: contextlib.nullcontext()
    store._fetchone = lambda sql, params=None: (["汉庭"],)
    executed: list[tuple] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append((sql, params))
    store._bump_shared_preference_version = lambda: None

    def _reconnect_between_compare_and_write(pref_type):
        store._conn_generation += 1

    store._enforce_preference_cap = _reconnect_between_compare_and_write
    with pytest.raises(MemoryPersistenceError):
        store.save_preference(
            "hotel_brands", ["如家"], expected_value=["汉庭"]
        )
    assert not executed, "连接重建后不能静默执行 UPSERT"

    # 对照：无重连时代次一致，正常写入
    store._conn_generation = 0
    store._enforce_preference_cap = lambda pref_type: None
    store.save_preference("hotel_brands", ["如家"], expected_value=["汉庭"])
    assert len(executed) == 1
    print("✓ PG expect 写入连接代次守卫")


def test_pg_schema_drift_invalidates_schema_ready_flags():
    """表结构丢失（UndefinedTable/Column）失效进程级建表标记，允许自愈。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-schema-drift"
    store.dsn = "postgresql://schema-drift"
    store._retry_errors = (psycopg.OperationalError,)
    store._non_retry_db_errors = ()
    store._schema_drift_errors = (psycopg.errors.UndefinedTable,)
    pg_module._SCHEMA_READY.add(store.dsn)
    pg_module._TRIP_UID_COLUMN_READY.add(store.dsn)
    pg_module._SCHEMA_SKIP_UNTIL[store.dsn] = time.monotonic() + 30
    try:
        def operation():
            raise psycopg.errors.UndefinedTable("relation does not exist")

        with pytest.raises(MemoryPersistenceError):
            store._run_with_retry(operation)
        assert store.dsn not in pg_module._SCHEMA_READY
        assert store.dsn not in pg_module._TRIP_UID_COLUMN_READY
        assert store.dsn not in pg_module._SCHEMA_SKIP_UNTIL
    finally:
        pg_module._SCHEMA_READY.discard(store.dsn)
        pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(store.dsn, None)
    print("✓ PG 表结构漂移失效建表标记")


def test_pg_schema_drift_rebuilds_and_replays_once():
    """漂移请求本身自愈：重建表结构后重放一次，活实例不再钉死在 503。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-schema-rebuild"
    store.dsn = "postgresql://schema-rebuild"
    store._retry_errors = (psycopg.OperationalError,)
    store._non_retry_db_errors = ()
    store._schema_drift_errors = (psycopg.errors.UndefinedTable,)
    ensure_calls = []

    def fake_ensure():
        ensure_calls.append(1)
        pg_module._SCHEMA_READY.add(store.dsn)

    store._ensure_schema = fake_ensure
    pg_module._SCHEMA_READY.add(store.dsn)
    try:
        attempts = {"n": 0}

        def operation():
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise psycopg.errors.UndefinedTable("relation does not exist")
            return "ok"

        assert store._run_with_retry(operation) == "ok"
        assert attempts["n"] == 2, "重建表结构后应重放一次"
        assert ensure_calls == [1], "每个漂移请求只重建一次"

        # 非幂等操作（replay_safe=False）：重建表结构但不重放
        attempts["n"] = 0
        with pytest.raises(MemoryPersistenceError):
            store._run_with_retry(operation, replay_safe=False)
        assert attempts["n"] == 1, "非幂等操作不能重放"
    finally:
        pg_module._SCHEMA_READY.discard(store.dsn)
    print("✓ PG 表结构漂移后重建并重放一次")


def test_describe_recovers_cached_json_after_probe_success(monkeypatch):
    """回退缓存（json）同样按冷却复验：PG 恢复后健康轮询切回 postgres。"""
    _set("redis_url", "")
    dsn = "postgresql://user:pass@127.0.0.1:1/recover"
    _set("postgres_dsn", dsn)
    try:
        storage._ACTUAL_BACKEND["long_term"] = "json"
        probed: list[str] = []

        def _probe(candidate):
            probed.append(candidate)
            storage._ACTUAL_BACKEND["long_term"] = "postgres"
            storage._pg_last_verify[candidate] = time.monotonic()
            return True

        monkeypatch.setattr(storage, "_probe_postgres_backend", _probe)
        info = storage.describe_backends(wait_for_create=False)
        assert info["long_term"] == "postgres"
        assert info["long_term_degraded"] is False
        assert probed == [dsn], "缓存为 json 时必须复验一次"
    finally:
        _restore_local()
        storage.reset_failure_cache()
    print("✓ describe_backends 从 json 缓存恢复为 postgres")


def test_describe_keeps_postgres_during_probe_cooldown(monkeypatch):
    """探测自身冷却期跳过的探测（None）不能当成复验失败改报 JSON 回退。

    写入路径用独立冷却键；一次瞬时探测失败后，写入仍成功使用 PG，健康 /
    doctor 不能因为探测冷却期未建连就把已证实可用的后端报成降级。
    """
    import psycopg

    _set("redis_url", "")
    dsn = "postgresql://user:pass@127.0.0.1:1/cooldown-keep"
    _set("postgres_dsn", dsn)
    try:
        storage._ACTUAL_BACKEND["long_term"] = "postgres"
        storage._pg_last_verify[dsn] = (
            time.monotonic() - storage._PG_VERIFY_INTERVAL_SEC - 1
        )
        storage._FAILED_UNTIL[f"postgres-probe:{dsn}"] = (
            time.monotonic() + 30
        )
        connects: list[str] = []

        def _must_not_probe(candidate, *args, **kwargs):
            connects.append(candidate)
            raise AssertionError("探测冷却期内不应再建连")

        monkeypatch.setattr(psycopg, "connect", _must_not_probe)
        info = storage.describe_backends(wait_for_create=False)
        assert info["long_term"] == "postgres", info
        assert info["long_term_degraded"] is False
        assert storage._ACTUAL_BACKEND.get("long_term") == "postgres"
        assert connects == [], "冷却期跳过探测不应实际连接"
    finally:
        _restore_local()
        storage.reset_failure_cache()
    print("✓ 探测冷却期跳过不把可用 PG 误报为回退")


def test_describe_first_probe_at_low_monotonic(monkeypatch):
    """开机 30 秒内的首次探测必须真实建连（0.0 不能当 monotonic 哨兵）。"""
    import types

    import psycopg

    _set("redis_url", "")
    dsn = "postgresql://user:pass@127.0.0.1:1/boot-low-clock"
    _set("postgres_dsn", dsn)
    clock = types.SimpleNamespace(monotonic=lambda: 5.0)
    monkeypatch.setattr(storage, "time", clock)
    connects: list[str] = []

    class _Conn:
        def close(self) -> None:
            pass

    def _connect(candidate, *args, **kwargs):
        connects.append(candidate)
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", _connect)
    try:
        assert storage._probe_postgres_backend(dsn) is True
        assert connects == [dsn], "首次探测必须建连"
        assert storage._ACTUAL_BACKEND["long_term"] == "postgres"
        # 同一假时钟内再次探测：成功后的 30 秒节流仍生效
        assert storage._probe_postgres_backend(dsn) is True
        assert connects == [dsn], "节流窗口内不应重复建连"

        storage._ACTUAL_BACKEND.clear()
        storage._pg_last_verify.clear()
        info = storage.describe_backends(wait_for_create=False)
        assert info["long_term"] == "postgres", info
        assert info["long_term_degraded"] is False
    finally:
        monkeypatch.setattr(storage, "time", time)
        _restore_local()
        storage.reset_failure_cache()
    print("✓ 低 monotonic 下首次探测照常建连")


def test_json_save_surrogate_escape_falls_back_to_ascii():
    """合法 JSON 里的孤立代理项不能让该账号所有写入永久 503。"""
    with tempfile.TemporaryDirectory() as tmp:
        raw = (
            '{"user_id":"u","chat_history":[],"trip_history":[],'
            '"preferences":[{"type":"hotel_brands","value":["bad\\ud800brand"]}],'
            '"session_titles":{},"pinned_sessions":[],"archived_sessions":[],'
            '"statistics":{}}'
        )
        Path(tmp, "u.json").write_text(raw, encoding="utf-8")
        store = LongTermMemory("u", storage_path=tmp)
        assert store.get_preference("hotel_brands") == ["bad\ud800brand"]
        # 写入不再抛 UnicodeEncodeError：回退 ensure_ascii=True 落盘
        store.save_preference("airlines", ["东航"])
        reloaded = LongTermMemory("u", storage_path=tmp)
        assert reloaded.get_preference("airlines") == ["东航"]
        assert reloaded.get_preference("hotel_brands") == ["bad\ud800brand"]
    print("✓ JSON 后端含孤立代理项时写入回退转义序列")


def test_deep_legacy_preference_value_does_not_quarantine_store():
    """深嵌套旧偏好值按 sanitize_json 口径截断，整份存档不被隔离。"""
    with tempfile.TemporaryDirectory() as tmp:
        # 深度取 200：高于 MAX_JSON_DEPTH（50）、低于各支持版本 json.loads
        # 的递归上限（3.10 的 C 解码器在 ~1000 层抛 RecursionError，那属于
        # 解析层限制、不在本修复范围）；构造期栈深随运行形态变化，1000 层
        # 的预检在 pytest 内不可靠，故取与栈深无关的安全值
        deep = "[" * 200 + "]" * 200
        raw = (
            '{"user_id":"u","chat_history":[{"role":"user","content":"hello",'
            '"session_id":"s1","timestamp":"2026-12-01T10:00:00"}],'
            '"trip_history":[],"preferences":[{"type":"route_shape",'
            f'"value":{deep}}}],'
            '"session_titles":{},"pinned_sessions":[],"archived_sessions":[],'
            '"statistics":{}}'
        )
        Path(tmp, "u.json").write_text(raw, encoding="utf-8")
        store = LongTermMemory("u", storage_path=tmp)
        # 未被隔离：会话仍可读，账号不是空快照
        assert len(store.get_chat_history()) == 1
        assert not list(Path(tmp).glob("u.json.corrupt-*"))
        assert not Path(tmp, "u.json.quarantine").exists()
        # 超深子树按 sanitize_json 口径截断（≤ MAX_JSON_DEPTH），保留外层
        value = store.get_preference("route_shape")
        depth = 0
        while isinstance(value, list) and value:
            depth += 1
            value = value[0]
        assert 0 < depth <= 50, depth
        assert Path(tmp, "u.json.migrate-backup").exists()
    print("✓ 深嵌套旧偏好值不再隔离整份存档")


def test_json_legacy_preference_wrapper_explicit_top_level_wins():
    """JSON 加载与 PG / 导入同口径：显式顶层优先，保留类型不泄漏。"""
    with tempfile.TemporaryDirectory() as tmp:
        raw = json.dumps(
            {
                "user_id": "u",
                "preferences": [
                    {"type": "home_location", "value": "上海"},
                    {
                        "type": "preferences",
                        "value": [{"type": "home_location", "value": "北京"}],
                    },
                ],
            }
        )
        Path(tmp, "u.json").write_text(raw, encoding="utf-8")
        store = LongTermMemory("u", storage_path=tmp)
        assert store.get_preference("home_location") == "上海"
        store.save_preference("airlines", ["东航"])
        reloaded = LongTermMemory("u", storage_path=tmp)
        assert reloaded.get_preference("home_location") == "上海"

    with tempfile.TemporaryDirectory() as tmp:
        raw = json.dumps(
            {
                "user_id": "u",
                "preferences": [
                    {
                        "type": "preferences",
                        "value": [
                            {"type": "preferences", "value": {"x": 1}},
                            {"type": "hotel_brands", "value": ["汉庭"]},
                        ],
                    },
                ],
            }
        )
        Path(tmp, "u.json").write_text(raw, encoding="utf-8")
        store = LongTermMemory("u", storage_path=tmp)
        # 嵌套的保留类型不能被提升为顶层（面板 / 导入端都无法管理它）
        assert "preferences" not in store.get_preference()
        assert store.get_preference("hotel_brands") == ["汉庭"]
    print("✓ JSON 旧嵌套偏好展开与 PG / 导入端口径一致")


def test_long_term_memory_default_storage_uses_data_root():
    """默认 storage_path 跟随运行形态的数据根（wheel 不再写安装前缀）。"""
    from utils.paths import default_data_root

    store = LongTermMemory("u-default-storage-probe")
    assert Path(store.storage_path) == (default_data_root() / "memory")
    print("✓ 长期记忆默认存储路径跟随数据根")


def test_pg_trip_number_ignores_oversized_legacy_ids():
    """PG 行程水位与 JSON / 导入端同口径：超 18 位编号不参与水位。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://trip-number-overflow"
    store._fetchall = lambda sql, params=None: [
        ("trip_" + "9" * 19,),
        ("trip_9223372036854775807",),
        ("trip_12",),
    ]
    store._fetchone = lambda sql, params=None, replay_safe=True: (10**19,)
    executed: list[tuple] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append((sql, params))
    pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    number = store._next_trip_number()
    assert number == 13, "只按 18 位以内的合法编号推进水位"
    assert executed and executed[-1][1] == ("u1", 13)
    assert executed[-1][1][1] < 2**63
    print("✓ PG 超长存量 trip_id 不再毒化 BIGINT 计数器")


def test_pg_trip_uid_column_probe_skips_ddl_when_columns_exist():
    """列已存在时先用只读探测确认，不再执行取 ACCESS EXCLUSIVE 的 ALTER。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://trip-uid-probe"
    store._fetchall = lambda sql, params=None: [
        ("session_id",),
        ("uid_token",),
    ]
    executed: list[str] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append(sql)
    pg_module._SCHEMA_READY.discard(store.dsn)
    pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    try:
        store._ensure_trip_uid_column()
        assert executed == []
        assert store.dsn in pg_module._TRIP_UID_COLUMN_READY
    finally:
        pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    print("✓ PG 行程表列探测命中时不发 DDL")


def test_pg_trip_uid_column_lock_timeout_defers():
    """懒迁移等锁超时不再把每个行程请求打成 503。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://trip-uid-lock-timeout"
    store._fetchall = lambda sql, params=None: []
    attempts = {"n": 0}

    def fake_execute(sql, params=None, **kwargs):
        attempts["n"] += 1
        try:
            raise psycopg.errors.LockNotAvailable("lock timeout")
        except psycopg.errors.LockNotAvailable as cause:
            raise MemoryPersistenceError("PostgreSQL 操作失败") from cause

    store._execute = fake_execute
    pg_module._SCHEMA_READY.discard(store.dsn)
    pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
    pg_module._SCHEMA_SKIP_UNTIL.pop(store.dsn, None)
    try:
        store._ensure_trip_uid_column()  # 不抛异常
        assert attempts["n"] == 1
        assert store.dsn not in pg_module._TRIP_UID_COLUMN_READY
    finally:
        pg_module._SCHEMA_READY.discard(store.dsn)
        pg_module._TRIP_UID_COLUMN_READY.discard(store.dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(store.dsn, None)
    print("✓ PG 行程列懒迁移等锁超时按未完成返回")


def test_pg_schema_lock_wait_is_bounded(monkeypatch):
    """重连 / 漂移路径等进程内 schema 锁有上限，不再无界阻塞。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://schema-lock-bounded"
    called: list[int] = []
    store._create_schema = lambda: called.append(1) or True
    monkeypatch.setattr(pg_module, "_SCHEMA_LOCK_WAIT_SEC", 0.05)
    pg_module._SCHEMA_READY.discard(store.dsn)
    pg_module._SCHEMA_SKIP_UNTIL.pop(store.dsn, None)
    assert pg_module._SCHEMA_LOCK.acquire(timeout=0.5)
    started = time.monotonic()
    try:
        store._ensure_schema()
    finally:
        pg_module._SCHEMA_LOCK.release()
        pg_module._SCHEMA_READY.discard(store.dsn)
        pg_module._SCHEMA_SKIP_UNTIL.pop(store.dsn, None)
    assert time.monotonic() - started < 2.0
    assert called == [], "等锁超时不能执行 DDL"
    print("✓ PG 进程内 schema 锁等待有界")


def test_pg_drift_skips_ddl_inside_explicit_transaction():
    """显式事务已中止时不在死事务里重跑 DDL，交给重连自愈。"""
    import psycopg

    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://drift-explicit-tx"
    store._retry_errors = (psycopg.OperationalError,)
    store._non_retry_db_errors = ()
    store._schema_drift_errors = (psycopg.errors.UndefinedTable,)
    store._connection_in_explicit_transaction = lambda: True
    ensure_calls: list[int] = []
    store._ensure_schema = lambda: ensure_calls.append(1)
    try:
        def operation():
            raise psycopg.errors.UndefinedTable("relation does not exist")

        with pytest.raises(MemoryPersistenceError):
            store._run_with_retry(operation)
        assert ensure_calls == [], "中止的事务里不能执行 DDL"
    finally:
        pg_module._SCHEMA_READY.discard(store.dsn)
    print("✓ PG 显式事务内漂移自愈不发 DDL")


def test_pg_invalidate_clears_legacy_pref_marks_for_dsn():
    """表结构 / 数据被外部替换后，旧版包裹行迁移标记按 DSN 清理。"""
    from context import postgres_long_term_memory as pg_module
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u1"
    store.dsn = "postgresql://legacy-pref-marks"
    pg_module._LEGACY_PREF_WRAPPER_READY.add((store.dsn, "u1"))
    pg_module._LEGACY_PREF_WRAPPER_READY.add((store.dsn, "u2"))
    other = "postgresql://other-dsn"
    pg_module._LEGACY_PREF_WRAPPER_READY.add((other, "u1"))
    pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL[(store.dsn, "u3")] = (
        time.monotonic() + 60
    )
    try:
        store._invalidate_schema_state()
        assert (store.dsn, "u1") not in pg_module._LEGACY_PREF_WRAPPER_READY
        assert (store.dsn, "u2") not in pg_module._LEGACY_PREF_WRAPPER_READY
        assert (other, "u1") in pg_module._LEGACY_PREF_WRAPPER_READY
        assert (store.dsn, "u3") not in pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL
    finally:
        pg_module._LEGACY_PREF_WRAPPER_READY.discard((store.dsn, "u1"))
        pg_module._LEGACY_PREF_WRAPPER_READY.discard((store.dsn, "u2"))
        pg_module._LEGACY_PREF_WRAPPER_READY.discard((other, "u1"))
        pg_module._LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop((store.dsn, "u3"), None)
    print("✓ PG 表结构失效按 DSN 清理包裹行迁移标记")


def test_pg_health_probe_uses_separate_failure_key(monkeypatch):
    """健康探测失败只进入探测自身的冷却，不把真实记忆写入一起推入冷却。"""
    import psycopg

    dsn = "postgresql://probe-only:secret@127.0.0.1:1/db"

    def boom(*args, **kwargs):
        raise psycopg.OperationalError("connection refused")

    storage.reset_failure_cache()
    monkeypatch.setattr(psycopg, "connect", boom)
    try:
        assert storage._probe_postgres_backend(dsn) is False
        assert storage._failed_recently(f"postgres-probe:{dsn}")
        assert not storage._failed_recently(f"postgres:{dsn}"), (
            "探测失败不得让写入路径进入 60 秒冷却"
        )
    finally:
        storage.reset_failure_cache()
    print("✓ PG 健康探测使用独立失败冷却键")


def test_redis_import_error_enters_failure_cooldown(monkeypatch):
    """缺 redis 包时写失败冷却：否则每个回合反复 import 并打 WARNING。"""
    url = "redis://127.0.0.1:6399/0"
    storage.reset_failure_cache()
    # sys.modules 中的 None 会让 `import redis` 抛 ImportError
    monkeypatch.setitem(sys.modules, "redis", None)
    try:
        assert storage._get_redis_client(url) is None
        assert storage._failed_recently(f"redis:{url}")
    finally:
        storage.reset_failure_cache()
    print("✓ 缺 redis 包进入失败冷却")


def test_trip_uid_migration_lock_order_no_abba(monkeypatch):
    """行程列懒迁移固定「实例 _conn_lock → 模块列锁」顺序。

    旧顺序（先模块锁、再经 _fetchall 取实例锁）与 export_snapshot 的
    「持实例锁 → 调 get_trip_history → 取模块锁」构成无超时 ABBA：两线程
    在到达任何 SQL 前永久互等。修复后两线程都应在有界时间内完成。
    """
    from context import postgres_long_term_memory as pg

    store = object.__new__(pg.PostgresLongTermMemory)
    store.dsn = f"abba-{tempfile.mkdtemp()}"
    store._conn_lock = threading.RLock()
    store._closed = False
    store._held_locks = {}
    pg._SCHEMA_READY.discard(store.dsn)
    pg._TRIP_UID_COLUMN_READY.discard(store.dsn)

    def fake_fetchall(*args, **kwargs):
        # 真实 _fetchall 经 _run_with_retry 取实例锁
        with store._conn_lock:
            return [("session_id",), ("uid_token",)]

    monkeypatch.setattr(store, "_fetchall", fake_fetchall)
    holder_locked = threading.Event()
    allow_holder = threading.Event()
    done = {"holder": False, "waiter": False}
    errors: list[BaseException] = []

    def holder():
        try:
            with store._conn_lock:
                holder_locked.set()
                assert allow_holder.wait(5)
                store._ensure_trip_uid_column()  # RLock 重入
            done["holder"] = True
        except BaseException as exc:  # noqa: BLE001 - 失败在断言里报告
            errors.append(exc)

    def waiter():
        try:
            assert holder_locked.wait(5)
            store._ensure_trip_uid_column()
            done["waiter"] = True
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t_holder = threading.Thread(target=holder, daemon=True)
    t_waiter = threading.Thread(target=waiter, daemon=True)
    t_holder.start()
    t_waiter.start()
    try:
        assert holder_locked.wait(2)
        time.sleep(0.2)  # 给等待方一个机会去拿模块锁（旧顺序会在此卡住）
        allow_holder.set()
        t_holder.join(3)
        t_waiter.join(3)
        assert not t_holder.is_alive() and not t_waiter.is_alive(), (
            "行程列迁移与实例锁之间存在 ABBA 死锁"
        )
        assert not errors, errors
        assert done == {"holder": True, "waiter": True}
    finally:
        allow_holder.set()
    assert store.dsn in pg._TRIP_UID_COLUMN_READY
    print("✓ 行程列迁移锁序与实例锁一致（无 ABBA）")


def test_reconnect_aborts_when_import_lock_held(monkeypatch):
    """导入互斥锁绑定在连接上：连接重建期间的锁空档可能让另一个导入
    完成，旧体积基线已过期，必须 fail-closed 中止本次导入。"""
    from context import postgres_long_term_memory as pg

    class _FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, *args, **kwargs):
            return None

    class _FakeConn:
        def close(self):
            return None

        def cursor(self):
            return _FakeCursor()

    store = object.__new__(pg.PostgresLongTermMemory)
    store.user_id = "u-import-reconnect"
    store.dsn = "dsn-import-reconnect"
    store._closed = False
    store._conn = _FakeConn()
    store._conn_generation = 0
    store._held_locks = {"aligo-import!u-import-reconnect": 1}
    monkeypatch.setattr(store, "_connect", _FakeConn)
    monkeypatch.setattr(store, "_ensure_schema", lambda: True)
    monkeypatch.setattr(pg, "_forget_legacy_pref_marks", lambda dsn: None)

    with pytest.raises(MemoryPersistenceError) as excinfo:
        store._reconnect()
    assert "导入" in str(excinfo.value)
    assert store._conn_generation == 1, "先重取锁再按失败中止"

    # 普通会话级锁（非导入互斥）重连语义不变
    store._held_locks = {"aligo-trip-u-import-reconnect": 1}
    store._reconnect()
    assert store._conn_generation == 2
    print("✓ 导入持锁期间重连 fail-closed")


def test_add_chat_turn_retries_lock_timeout(monkeypatch):
    """整轮落库遇到导入长事务的 55P03 时按总预算重试，而不是丢弃回答。"""
    from context import postgres_long_term_memory as pg

    store = object.__new__(pg.PostgresLongTermMemory)
    calls = {"n": 0}

    def fake_run(operation, replay_safe=True):
        calls["n"] += 1
        if calls["n"] < 3:
            cause = RuntimeError("lock timeout")
            cause.sqlstate = "55P03"  # type: ignore[attr-defined]
            raise MemoryPersistenceError("PostgreSQL 操作失败") from cause
        return True

    monkeypatch.setattr(store, "_run_with_retry", fake_run)
    monkeypatch.setattr(pg.time, "sleep", lambda _sec: None)
    assert store._run_with_import_wait_retry(lambda: None) is True
    assert calls["n"] == 3

    def always_other(operation, replay_safe=True):
        raise MemoryPersistenceError("确定性错误")

    monkeypatch.setattr(store, "_run_with_retry", always_other)
    with pytest.raises(MemoryPersistenceError):
        store._run_with_import_wait_retry(lambda: None)
    print("✓ 整轮落库在等锁超时后有界重试")


def test_import_wait_retry_stops_after_shutdown_signal(monkeypatch):
    """停机置位后不再为导入锁重试：退出不会被 300s 预算拖住。"""
    from context import postgres_long_term_memory as pg

    store = object.__new__(pg.PostgresLongTermMemory)
    calls = {"n": 0}

    def lock_timeout(operation, replay_safe=True):
        calls["n"] += 1
        cause = RuntimeError("lock timeout")
        cause.sqlstate = "55P03"  # type: ignore[attr-defined]
        raise MemoryPersistenceError("PostgreSQL 操作失败") from cause

    monkeypatch.setattr(store, "_run_with_retry", lock_timeout)
    sleeps: list[float] = []
    monkeypatch.setattr(pg.time, "sleep", sleeps.append)
    pg.begin_shutdown()
    try:
        with pytest.raises(MemoryPersistenceError) as excinfo:
            store._run_with_import_wait_retry(lambda: None)
    finally:
        pg._SHUTDOWN.clear()
    assert "停机" in str(excinfo.value)
    assert calls["n"] == 0 and not sleeps, (calls, sleeps)

    # 同进程重启（lifespan 再次进入）必须复位标志，否则后续落库全量 503
    pg.reset_shutdown()
    monkeypatch.setattr(store, "_run_with_retry", lambda operation, replay_safe=True: True)
    assert store._run_with_import_wait_retry(lambda: None) is True
    print("✓ 停机后停止等待导入锁")


def test_advisory_lock_keys_use_64bit_hash():
    """PG advisory 锁键必须用 64 位哈希：hashtext 返回 int4，符号扩展后
    锁空间只有 2^32，不同用户 / 锁名的键碰撞会把无关写入串行到 55P03。"""
    source = Path(
        project_root, "context/postgres_long_term_memory.py"
    ).read_text(encoding="utf-8")
    assert "hashtextextended(%s, 0)" in source
    assert "pg_advisory_lock(hashtext(" not in source
    assert "pg_advisory_xact_lock(hashtext(" not in source
    print("✓ advisory 锁键使用 64 位哈希")


def test_cached_redis_client_never_creates(monkeypatch):
    """锁内路径只读缓存客户端：不得 from_url+ping，也不得等创建波次。"""
    url = "redis://127.0.0.1:6398/0"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", url)
    storage._redis_clients.pop(url, None)
    calls = {"n": 0}

    def forbidden(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("锁内路径不允许创建 Redis 客户端")

    monkeypatch.setattr(storage, "_get_redis_client", forbidden)
    assert storage.get_cached_redis_client() is None
    assert calls["n"] == 0
    sentinel = object()
    storage._redis_clients[url] = sentinel
    try:
        assert storage.get_cached_redis_client() is sentinel
        assert calls["n"] == 0
    finally:
        storage._redis_clients.pop(url, None)
    print("✓ 锁内客户端读取只查缓存、不建连")


def test_pg_add_chat_turn_prewarms_redis_client_outside_transaction(monkeypatch):
    """守卫（墓碑 / 纪元）在事务与 advisory 锁内执行：共享客户端必须在
    锁外预解析，from_url+ping / 5 秒单飞等待不能计入用户级锁持有时间。"""
    from context import postgres_long_term_memory as pg

    store = object.__new__(pg.PostgresLongTermMemory)
    store.user_id = "u-prewarm"
    store._closed = False
    calls: list[dict] = []
    monkeypatch.setattr(
        "context.storage.get_shared_redis_client",
        lambda *args, **kwargs: calls.append(kwargs) or None,
    )
    monkeypatch.setattr(
        store, "_run_with_import_wait_retry", lambda run: True
    )
    assert (
        store.add_chat_turn("问", "答", "s", should_commit=lambda: True) is True
    )
    assert calls, "带守卫的落库必须在事务外预解析共享客户端"
    calls.clear()
    assert store.add_chat_turn("问", "答", "s") is True
    assert calls == [], "无守卫路径不应额外触碰 Redis"
    print("✓ 带守卫落库在锁外预解析共享客户端")


def test_pg_delete_imported_messages_uses_indexable_session_predicate():
    """导入回滚按会话删除：空安全等值必须拆成 = / IS NULL（可索引），
    不能再用 IS NOT DISTINCT FROM 让会话索引失效后退化为用户级扫描。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    statements: list[tuple[str, tuple | None]] = []

    class _Tx:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            statements.append((" ".join(str(sql).split()), params))

        rowcount = 1

    class _Conn:
        def transaction(self):
            return _Tx()

        def cursor(self):
            return _Cursor()

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-rollback"
    store._conn = _Conn()
    store._run_with_retry = lambda operation, replay_safe=True: operation()

    removed = store.delete_imported_messages(
        [
            {"session_id": "s1", "role": "user", "content": "hi"},
            {"session_id": None, "role": "assistant", "content": "old"},
        ]
    )
    assert removed == 2
    deletes = [item for item in statements if item[0].startswith("DELETE FROM")]
    assert len(deletes) == 2, statements
    joined = "\n".join(sql for sql, _ in deletes)
    assert "IS NOT DISTINCT FROM" not in joined, statements
    session_delete = next(sql for sql, _ in deletes if "session_id = %s" in sql)
    null_delete = next(sql for sql, _ in deletes if "session_id IS NULL" in sql)
    assert "ORDER BY id LIMIT %s" in session_delete
    assert "ORDER BY id LIMIT %s" in null_delete
    params = next(params for sql, params in deletes if "session_id = %s" in sql)
    assert params == ("u-rollback", "s1", "user", "hi", 1)
    print("✓ 导入回滚的会话删除使用可索引的空安全谓词")


def test_pg_create_indexes_covers_session_meta_and_rollback_paths():
    """索引批次覆盖导入回滚 / 跨会话总结 / 置顶 / 归档；trip_id 有重复时
    退化为非唯一覆盖索引，避免每次重试都撞 UniqueViolation。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    statements: list[str] = []

    class _Cursor:
        def __init__(self):
            self._answers: list[object] = [None, (True,)]

        def execute(self, sql, params=None):
            statements.append(" ".join(str(sql).split()))

        def fetchone(self):
            return self._answers.pop(0) if self._answers else None

    store = object.__new__(PostgresLongTermMemory)
    assert store._create_indexes(_Cursor()) is True
    joined = "\n".join(statements)
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_aligo_trips_user_trip_lookup "
        "ON aligo_trips (user_id, trip_id, id)" in joined
    ), statements
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_aligo_trips_user_trip" not in joined
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_aligo_chat_user_session_id "
        "ON aligo_chat_messages (user_id, session_id, id)" in joined
    ), statements
    assert (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS "
        "idx_aligo_chat_user_created_session "
        "ON aligo_chat_messages (user_id, created_at, id) INCLUDE (session_id)"
    ) in joined, statements
    assert "idx_aligo_pinned_user_time" in joined
    assert "idx_aligo_archived_user_time" in joined
    assert "idx_aligo_trips_user_route" not in joined, (
        "路线表达式索引因 PostgreSQL 目录行 8160 字节上限无法创建，不得再下发"
    )
    print("✓ 索引批次覆盖会话元数据与导入回滚，重复 trip_id 走非唯一索引")


def test_pg_get_chat_history_exclude_window_uses_covering_cte():
    """排除当前会话 + limit：先物化 (id, created_at) 窗口再回查正文，
    让 INCLUDE 覆盖索引承担过滤器，正文只读窗口内的行。"""
    from datetime import datetime as datetime_cls

    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-window"
    calls = []

    def fake_fetchall(sql, params=None):
        calls.append((" ".join(str(sql).split()), params))
        return [("assistant", "答", "s-other", datetime_cls(2026, 1, 1, 9, 0, 0))]

    store._fetchall = fake_fetchall
    history = store.get_chat_history(limit=5, exclude_session_id="s-cur")
    sql, params = calls[0]
    assert "WITH window_rows AS MATERIALIZED" in sql
    assert "JOIN window_rows w ON w.id = m.id" in sql
    assert "session_id IS DISTINCT FROM %s" in sql
    assert params[:2] == ("u-window", "s-cur") and params[-1] == 5
    assert [m["content"] for m in history] == ["答"]

    # 普通最近窗口（不排除会话）保持单条简单查询，不引入 CTE
    calls.clear()
    store.get_chat_history(limit=5, session_id="s-other")
    assert "WITH window_rows" not in calls[0][0]
    print("✓ 跨会话总结窗口先物化 id 窗口再回查正文")


def test_pg_session_meta_point_lookups():
    """会话详情 / 置顶 / 归档单会话读取走主键点查，不再全量读表。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-point"
    calls = []

    def fake_fetchone(sql, params=None):
        text = " ".join(str(sql).split())
        calls.append((text, params))
        target = params[1] if params else None
        if "aligo_session_titles" in text:
            return ("标题",) if target == "s1" else None
        if "aligo_pinned_sessions" in text:
            return (1,) if target == "s1" else None
        return None

    store._fetchone = fake_fetchone
    assert store.get_session_title("s1") == "标题"
    assert store.get_session_title("s2") == ""
    assert store.is_session_pinned("s1") is True
    assert store.is_session_archived("s1") is False
    for text, params in calls:
        assert "WHERE user_id = %s AND session_id = %s" in text, calls
        assert params[0] == "u-point"
    print("✓ 单会话标题 / 置顶 / 归档走主键点查")


def test_json_session_meta_point_lookups_match_full_reads():
    """JSON 后端的点查与全量读取同口径（含整数 / 空白历史脏条目）。"""
    storage = tempfile.mkdtemp()
    memory = LongTermMemory("u-point-json", storage)
    memory.add_chat_message("user", "hi", "s1")
    memory.set_session_title("s1", "标题")
    memory.data["pinned_sessions"] = [123, " s1"]
    memory.data["archived_sessions"] = ["s1"]

    assert memory.get_session_title("s1") == "标题"
    assert memory.get_session_title("s2") == ""
    assert memory.is_session_pinned("s1") is True
    assert memory.is_session_pinned("123") is True
    assert memory.is_session_pinned("s2") is False
    assert memory.is_session_archived("s1") is True
    assert memory.is_session_archived("s2") is False
    print("✓ JSON 点查与全量读取同口径")


def test_pg_index_failure_retries_without_table_ddl():
    """索引建失败不把 DSN 永久标记为就绪：退避到期后只重试索引，
    不重跑 CREATE TABLE / ALTER TABLE。"""
    from context import postgres_long_term_memory as pg

    dsn = "postgresql://index-retry/test"
    pg._SCHEMA_READY.discard(dsn)
    pg._INDEXES_READY.discard(dsn)
    pg._INDEX_RETRY_AFTER.pop(dsn, None)
    store = object.__new__(pg.PostgresLongTermMemory)
    store.dsn = dsn
    calls: list[str] = []

    def fake_schema():
        calls.append("schema")
        store._indexes_ok = False
        return True

    store._create_schema = fake_schema
    try:
        store._ensure_schema()
        assert calls == ["schema"]
        assert dsn in pg._SCHEMA_READY and dsn not in pg._INDEXES_READY
        assert pg._INDEX_RETRY_AFTER.get(dsn, 0.0) > 0

        # 退避窗口内不再发起任何 DDL
        store._ensure_schema()
        assert calls == ["schema"]

        # 退避到期：只走索引重试，不重跑建表
        pg._INDEX_RETRY_AFTER[dsn] = 0.0
        retried: list[int] = []

        def fake_retry():
            retried.append(1)
            return True

        store._retry_indexes = fake_retry
        store._ensure_schema()
        assert retried == [1]
        assert calls == ["schema"], "索引重试不得重跑建表 / 加列"
        assert dsn in pg._INDEXES_READY
    finally:
        pg._SCHEMA_READY.discard(dsn)
        pg._INDEXES_READY.discard(dsn)
        pg._INDEX_RETRY_AFTER.pop(dsn, None)
    print("✓ 索引失败按退避重试且不重跑表 DDL")


def test_pg_next_trip_number_prefers_counter_without_trip_scan():
    """取号优先用持久化计数器（两条写入路径都维护它）：命中时不读取
    用户全部 trip_id，计数器缺失才回退扫描。"""
    from context.postgres_long_term_memory import PostgresLongTermMemory

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-counter-trip"
    store._fetchone = lambda sql, params=None: (40,)
    store._fetchall = lambda sql, params=None: (_ for _ in ()).throw(
        AssertionError("计数器存在时不得全量读取 trip_id")
    )
    executed: list[tuple] = []
    store._execute = lambda sql, params=None, **kwargs: executed.append((sql, params))
    assert store._next_trip_number() == 41
    assert executed and executed[-1][1] == ("u-counter-trip", 41)

    # 计数器缺失：回退扫描现有编号
    store._fetchone = lambda sql, params=None: None
    store._fetchall = lambda sql, params=None: [("trip_7",), ("bad",)]
    executed.clear()
    assert store._next_trip_number() == 8
    print("✓ 行程取号计数器优先，缺失时回退编号扫描")


def test_pg_message_counter_keeps_hot_path_count_free():
    """消息计数器存在时写入 / 删除只做主键点查与增减，热路径不再 COUNT；
    计数器缺失时只做一次惰性精确回填。"""
    import contextlib

    from context.postgres_long_term_memory import PostgresLongTermMemory

    statements: list[str] = []

    class _Cursor:
        def __init__(self, answers):
            self._answers = list(answers)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            statements.append(" ".join(str(sql).split()))

        def executemany(self, sql, rows):
            statements.append(" ".join(str(sql).split()))

        def fetchone(self):
            return self._answers.pop(0) if self._answers else None

        rowcount = 3

    class _Conn:
        def __init__(self, answers):
            self._answers = answers

        def transaction(self):
            return contextlib.nullcontext()

        def cursor(self):
            return _Cursor(self._answers)

    store = object.__new__(PostgresLongTermMemory)
    store.user_id = "u-counter"
    store._conn = _Conn([(5,)])
    store._run_with_retry = lambda operation, replay_safe=True: operation()

    store.add_chat_message("user", "hi", "s1")
    assert not any("COUNT(*) FROM aligo_chat_messages" in s for s in statements), (
        "计数器存在时写入热路径不得全用户 COUNT"
    )
    assert any("FROM aligo_message_counters" in s for s in statements)
    assert any(
        "UPDATE aligo_message_counters SET total = GREATEST(total + %s, 0)"
        in s
        for s in statements
    ), statements

    # 删除路径按实际删除行数扣减（不走 COUNT 重算）
    statements.clear()
    store.delete_chat_session("s1")
    assert not any("COUNT(*) FROM aligo_chat_messages" in s for s in statements)
    assert any(
        "UPDATE aligo_message_counters SET total = GREATEST(total + %s, 0)"
        in s
        for s in statements
    ), statements

    # 计数器行缺失：先点查、再惰性 INSERT ... SELECT COUNT 回填、再点查
    statements.clear()
    lazy_cursor = _Cursor([None, (7,)])
    assert store._message_count_locked(lazy_cursor) == 7
    assert any(
        "INSERT INTO aligo_message_counters (user_id, total) "
        "SELECT %s, COUNT(*) FROM aligo_chat_messages" in s
        for s in statements
    ), statements
    print("✓ 消息计数器热路径 O(1)，删除同步扣减，缺失时惰性回填")


if __name__ == "__main__":
    # 用例常用 tempfile.mkdtemp() 自建记忆目录：直跑没有 pytest 的
    # conftest 回收，登记后在进程退出时统一清理
    import _tmp_registry

    _tmp_registry.install()
    # 直跑模式自动发现全部用例：monkeypatch / tmp_path 自动提供，
    # 可选 caplog（默认 None，用例自带无 caplog 分支）按 None 传入；
    # 其余需 pytest 专用夹具的用例计入跳过数并明确报告
    import asyncio
    import inspect
    import sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError
    # 把清单截断在第一个用例；先切 UTF-8（不支持时保持原状）
    try:
        for _stream in (sys.stdout, sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    import pathlib
    import shutil
    import tempfile

    ran = 0
    skipped = 0
    skipped_names: list[str] = []
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        params = inspect.signature(func).parameters
        fixture = None
        caplog_shim = None
        kwargs: dict = {}
        tmp_dir_paths: list[pathlib.Path] = []
        unsupported = False
        for param, spec in params.items():
            if param == "monkeypatch":
                fixture = pytest.MonkeyPatch()
                kwargs[param] = fixture
            elif param == "tmp_path":
                _tmp_dir = pathlib.Path(tempfile.mkdtemp())
                tmp_dir_paths.append(_tmp_dir)
                kwargs[param] = _tmp_dir
            elif param == "caplog":
                # pytest 夹具只在 pytest 内注入：直跑用最小替身真正执行
                # 日志断言，不能静默跳过（否则脱敏回归在直跑清单上假绿）
                import _caplog_shim

                caplog_shim = _caplog_shim.CaplogShim()
                kwargs[param] = caplog_shim
            else:
                unsupported = True
                break
        if unsupported:
            if caplog_shim is not None:
                caplog_shim.close()
            if fixture is not None:
                fixture.undo()
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
            skipped += 1
            skipped_names.append(f"{name}（需 pytest 专用夹具）")
            continue
        # helper 导入必须在兜底 try 之外：_direct_run_kb 缺失 / 隔离装配
        # 失败要显式中止，不能被「user_import 不可用」的兜底吞掉后
        # 静默跑真实知识库
        import _direct_run_kb

        kb_fixture: pytest.MonkeyPatch | None = None
        try:
            from utils import user_import as _ui_for_kb

            kb_fixture = pytest.MonkeyPatch()
            kb_fixture.setattr(
                _ui_for_kb, "_existing_knowledge_rows", lambda: []
            )
            # 预览的知识可用性探针会加载真实嵌入模型：直跑默认 no-op
            kb_fixture.setattr(
                _ui_for_kb, "_knowledge_ready_probe", lambda: None
            )
        except Exception:  # noqa: BLE001 - 模块不可用时不补丁
            if kb_fixture is not None:
                kb_fixture.undo()
            kb_fixture = None
        else:
            # 与 pytest conftest 同口径：规划 / 布局扫描也不能打开真实
            # Milvus（与 CI「无库」结论一致）
            _direct_run_kb.isolate(kb_fixture)
        storage_snapshot: dict | None = None
        try:
            from config import STORAGE_CONFIG

            storage_snapshot = dict(STORAGE_CONFIG)
        except Exception:  # noqa: BLE001 - 配置不可用时不快照
            storage_snapshot = None
        try:
            # async def 用例同样要真正执行：直接调用只创建 coroutine，
            # 断言从不运行，直跑清单会给出假绿
            if inspect.iscoroutinefunction(func):
                asyncio.run(func(**kwargs))
            else:
                func(**kwargs)
            ran += 1
        except pytest.skip.Exception as exc:
            skipped += 1
            skipped_names.append(f"{name}（条件跳过：{exc}）")
        finally:
            if caplog_shim is not None:
                caplog_shim.close()
            if storage_snapshot is not None:
                from typing import cast

                from config import STORAGE_CONFIG

                _cfg = cast(dict, STORAGE_CONFIG)
                _cfg.clear()
                _cfg.update(storage_snapshot)
            if fixture is not None:
                fixture.undo()
            if kb_fixture is not None:
                kb_fixture.undo()
            # 直跑模式自建的临时目录要自己清：否则每跑一次清单就在系统
            # 临时目录里留下一批带记忆文件的目录
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
    total = sum(
        1
        for name, func in globals().items()
        if name.startswith("test_") and callable(func)
    )
    if skipped_names:
        print("直跑跳过：" + "、".join(skipped_names))
    if skipped:
        print(
            f"\n执行完成（{ran} 个通过；{skipped} 个按条件跳过 / "
            "需 pytest 专用夹具）"
        )
    else:
        print(f"\n全部通过（{ran}/{total} 个用例）")
