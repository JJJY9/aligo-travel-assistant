"""
Milvus 客户端工具测试（无需 pymilvus / 网络）

覆盖 next_entity_id：加载集合后再查询、按最大 id 递增（而非行数）、
查询失败向上抛出（避免主键冲突导致静默覆盖）。

运行：python tests/test_milvus_client.py
"""
import os
import sys
import threading

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.milvus_client import next_entity_id


class _FakeClient:
    def __init__(self, rows, fail_query=False, fail_load=False):
        self.rows = rows
        self.fail_query = fail_query
        self.fail_load = fail_load
        self.load_calls = []
        self.query_calls = []

    def load_collection(self, name):
        self.load_calls.append(name)
        if self.fail_load:
            raise RuntimeError("load failed")

    def query(self, **kwargs):
        self.query_calls.append(kwargs)
        if self.fail_query:
            raise RuntimeError("collection is in state 'released'")
        return list(self.rows)


def test_uses_max_id_not_row_count():
    # 删除过片段后行数（3）小于最大 id（141）；按行数递增会与已有主键冲突
    client = _FakeClient([{"id": 3}, {"id": 141}, {"id": 7}])
    assert next_entity_id(client, "knowledge") == 142
    assert client.load_calls == ["knowledge"], "查询前必须先 load_collection"
    print("✓ 按最大 id 递增（不受删除造成的空洞影响）")


def test_empty_collection_starts_at_one():
    client = _FakeClient([])
    assert next_entity_id(client, "knowledge") == 1
    print("✓ 空集合从 1 开始")


def test_query_failure_propagates():
    client = _FakeClient([], fail_query=True)
    with pytest.raises(RuntimeError, match="released"):
        next_entity_id(client, "knowledge")
    print("✓ 查询失败向上抛出，不用行数兜底")


def test_load_failure_still_queries():
    # 旧版本没有 load_collection：失败后仍应继续查询
    client = _FakeClient([{"id": 9}], fail_load=True)
    assert next_entity_id(client, "knowledge") == 10
    print("✓ load_collection 不可用时仍继续查询")


def test_scans_from_known_watermark():
    """已有进程内水位时从水位起扫，避免每次插入都从 0 重扫整库。"""
    client = _FakeClient([{"id": 5}])
    assert next_entity_id(client, "knowledge") == 6
    assert next_entity_id(client, "knowledge") == 7
    assert client.query_calls[0]["filter"] == "id >= 1"
    assert client.query_calls[1]["filter"] == "id >= 7", client.query_calls
    print("✓ 从进程内水位起扫 id")


def test_client_creation_retries_transient_failure(monkeypatch):
    """另一进程刚释放文件锁时首次打开可能失败，应重试一次。"""
    from utils import milvus_client as mc

    calls = {"n": 0}

    class _Fake:
        def close(self):
            pass

    def fake_create(db_path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("another process holds the lock")
        return _Fake()

    monkeypatch.setattr(mc, "_create_client", fake_create)
    monkeypatch.setattr(mc.time, "sleep", lambda _seconds: None)

    path = "retry-once-test.db"
    try:
        client = mc.get_milvus_client(path)
        assert calls["n"] == 2
        assert mc.peek_milvus_client(path) is client
    finally:
        mc.reset_milvus_client(path)
    print("✓ 客户端首次打开失败时重试一次")


def test_client_creation_retry_failure_propagates(monkeypatch):
    from utils import milvus_client as mc

    def always_fail(db_path):
        raise RuntimeError("still locked")

    monkeypatch.setattr(mc, "_create_client", always_fail)
    monkeypatch.setattr(mc.time, "sleep", lambda _seconds: None)

    path = "retry-fail-test.db"
    try:
        with pytest.raises(RuntimeError, match="still locked"):
            mc.get_milvus_client(path)
        assert mc.peek_milvus_client(path) is None
    finally:
        mc.reset_milvus_client(path)
    print("✓ 重试仍失败时向上抛出，不缓存坏客户端")


def test_failure_cooldown_skips_repeated_creation(monkeypatch):
    """库打不开时冷却期内不再逐请求重试（此前每个请求至少 0.5s）。"""
    from utils import milvus_client as mc

    calls = {"n": 0}

    def always_fail(db_path):
        calls["n"] += 1
        raise RuntimeError("still locked")

    monkeypatch.setattr(mc, "_create_client", always_fail)
    monkeypatch.setattr(mc.time, "sleep", lambda _seconds: None)

    path = "cooldown-test.db"
    try:
        with pytest.raises(RuntimeError, match="still locked"):
            mc.get_milvus_client(path)
        assert calls["n"] == 2, "一次创建 + 一次重试"
        with pytest.raises(RuntimeError, match="still locked"):
            mc.get_milvus_client(path)
        assert calls["n"] == 2, "冷却期内必须直接失败，不得再次创建"
        # reset 清冷却：重连路径复位后应立即允许重新尝试
        mc.reset_milvus_client(path)

        class _Client:
            def close(self):
                pass

        monkeypatch.setattr(mc, "_create_client", lambda _path: _Client())
        assert isinstance(mc.get_milvus_client(path), _Client)
    finally:
        mc.reset_milvus_client(path)
        mc.shutdown_milvus_clients()
    print("✓ 创建失败进入冷却，reset 后立即恢复")


def test_client_creation_is_single_flight(monkeypatch):
    """并发首载只放行一个创建者，其余等待并复用同一客户端。"""
    from utils import milvus_client as mc

    started = threading.Event()
    release = threading.Event()
    calls = []

    class _Client:
        def close(self):
            pass

    def fake_create(db_path):
        calls.append(db_path)
        started.set()
        assert release.wait(5), "测试没有及时放行创建"
        return _Client()

    monkeypatch.setattr(mc, "_create_client", fake_create)

    path = "single-flight-test.db"
    results = []

    def worker():
        results.append(mc.get_milvus_client(path))

    threads = [threading.Thread(target=worker) for _ in range(5)]
    try:
        for thread in threads:
            thread.start()
        assert started.wait(5), "创建者没有启动"
        release.set()
        for thread in threads:
            thread.join(5)
        assert len(results) == 5
        assert all(result is results[0] for result in results)
        assert calls == [path], f"只允许一次真实创建，实际 {calls}"
    finally:
        release.set()
        mc.reset_milvus_client(path)
        mc.shutdown_milvus_clients()
    print("✓ 并发首载单飞，只创建一次")


def test_watermark_migrates_across_client_reset(monkeypatch):
    """自动重连换新客户端后，已删除的高位 id 不得重新发放。"""
    from utils import milvus_client as mc

    class _Client:
        def __init__(self, rows):
            self.rows = rows

        def load_collection(self, name):
            pass

        def query(self, **kwargs):
            return list(self.rows)

        def close(self):
            pass

    monkeypatch.setattr(mc, "_release_local_server", lambda _path: None)

    path = "watermark-reset-test.db"
    first = _Client([{"id": 7}])
    monkeypatch.setattr(mc, "_create_client", lambda _path: first)
    try:
        assert mc.get_milvus_client(path) is first
        assert mc.next_entity_id(first, "knowledge") == 8
        mc.record_used_entity_id(first, "knowledge", 10)
        mc.reset_milvus_client(path)

        second = _Client([])
        monkeypatch.setattr(mc, "_create_client", lambda _path: second)
        assert mc.get_milvus_client(path) is second
        assert mc.next_entity_id(second, "knowledge") == 11, (
            "reset 后水位必须迁移：10 已登记，下一批 id 从 11 起"
        )
    finally:
        mc.reset_milvus_client(path)
        mc.shutdown_milvus_clients()
    print("✓ 重连后 id 水位延续，不复用已删除的高位 id")


def test_large_collection_paginates_beyond_query_limit():
    """超过单次 query 上限（16384）时按 id 分页扫描，取到真正的最大 id。"""
    ids = list(range(1, 40001))

    class _BoundedClient:
        def __init__(self):
            self.calls = 0

        def load_collection(self, name):
            pass

        def query(self, collection_name, filter="", output_fields=None, limit=16384):
            self.calls += 1
            threshold = 0
            if ">=" in filter:
                threshold = int(filter.split(">=")[1])
            matched = [value for value in ids if value >= threshold]
            return [{"id": value} for value in matched[:limit]]

    client = _BoundedClient()
    assert next_entity_id(client, "knowledge") == 40001
    assert client.calls >= 3, "超过单次查询上限时应分页扫描"
    print("✓ 超过 16384 条时分页扫描最大 id")


def test_next_entity_id_stops_without_progress():
    """查询反复返回同一批 id（无进展）时停止，不死循环。"""

    class _StuckClient:
        def load_collection(self, name):
            pass

        def query(self, collection_name, filter="", output_fields=None, limit=16384):
            return [{"id": 5}, {"id": 5}]

    assert next_entity_id(_StuckClient(), "knowledge", max_scan=2) == 6


def test_reset_and_shutdown_clients():
    """客户端注册表的 peek / reset / shutdown（close 异常被吞掉）。"""
    from utils import milvus_client as module

    closed = []

    class _TrackedClient:
        def __init__(self, name, fail=False):
            self.name = name
            self.fail = fail

        def close(self):
            if self.fail:
                raise RuntimeError("close boom")
            closed.append(self.name)

    module._CLIENTS.clear()
    module._CLIENTS["a.db"] = _TrackedClient("a")
    module._CLIENTS["b.db"] = _TrackedClient("b", fail=True)

    assert module.peek_milvus_client("a.db") is not None
    assert module.peek_milvus_client("missing.db") is None

    module.reset_milvus_client("a.db")
    assert "a.db" not in module._CLIENTS and closed == ["a"]
    module.reset_milvus_client("missing.db")  # 不存在时是空操作

    module.shutdown_milvus_clients()
    assert module._CLIENTS == {}
    assert closed == ["a"], "close 抛异常不能阻止清空注册表"


def test_reset_and_shutdown_release_local_server(monkeypatch):
    """reset / shutdown 必须停止进程内 milvus-lite server（否则目录锁不释放）。"""
    import sys
    import types

    from utils import milvus_client as module

    released = []

    class _Manager:
        def release_server(self, path):
            released.append(path)

    fake_package = types.ModuleType("milvus_lite")
    fake_module = types.ModuleType("milvus_lite.server_manager")
    fake_module.server_manager_instance = _Manager()
    fake_package.server_manager = fake_module
    monkeypatch.setitem(sys.modules, "milvus_lite", fake_package)
    monkeypatch.setitem(sys.modules, "milvus_lite.server_manager", fake_module)

    class _Client:
        def close(self):
            pass

    module._CLIENTS.clear()
    module._CLIENTS["a.db"] = _Client()
    module._CLIENTS["b.db"] = _Client()

    module.reset_milvus_client("a.db")
    assert released == ["a.db"], "reset 后应停止该路径的本地 server"

    module.shutdown_milvus_clients()
    assert released == ["a.db", "b.db"], released
    print("✓ reset / shutdown 释放进程内 milvus-lite server")


def test_client_uses_dedicated_connection_on_pymilvus3(monkeypatch):
    """pymilvus 3 共享连接 close 后仍被复用：用 dedicated 让 reset 真正重连。"""
    import sys
    import types

    from utils import milvus_client as mc

    captured = {}

    class _FakeMilvusClient:
        def __init__(self, uri, **kwargs):
            captured["uri"] = uri
            captured["kwargs"] = kwargs

    # CI 不安装重型 RAG 依赖：注入假模块，版本分支无需真实 pymilvus
    fake_pymilvus = types.ModuleType("pymilvus")
    fake_pymilvus.MilvusClient = _FakeMilvusClient
    fake_pymilvus.__version__ = "3.0.2"
    monkeypatch.setitem(sys.modules, "pymilvus", fake_pymilvus)

    mc._create_client("dedicated.db")
    assert captured["uri"] == "dedicated.db"
    assert captured["kwargs"].get("dedicated") is True
    assert "grpc_options" in captured["kwargs"]

    # 2.x 不认识 dedicated 参数（会作为未知 kwarg 传给连接层），不能下发
    fake_pymilvus.__version__ = "2.6.9"
    mc._create_client("legacy.db")
    assert "dedicated" not in captured["kwargs"], captured["kwargs"]
    print("✓ pymilvus 3 使用 dedicated 连接，2.x 不下发未知参数")

def test_milvus_locked_error_has_actionable_message(monkeypatch):
    """Open local milvus failed + LOCK 被占：翻译为可操作的锁占用提示。"""
    from utils import milvus_client

    db_path = "D:/tmp/locked-kb/milvus_lite.db"

    def boom(path):
        raise RuntimeError("Open local milvus failed")

    monkeypatch.setattr(milvus_client, "_create_client", boom)
    monkeypatch.setattr(
        milvus_client, "_lock_held_by_other_process", lambda path: True
    )
    with pytest.raises(milvus_client.MilvusLockedError, match="另一个进程"):
        milvus_client.get_milvus_client(db_path)
    # 探测为 False（库损坏等其它原因）：保留原始错误
    monkeypatch.setattr(
        milvus_client, "_lock_held_by_other_process", lambda path: False
    )
    with pytest.raises(RuntimeError, match="Open local milvus failed"):
        milvus_client.get_milvus_client(db_path + "-2")
    print("✓ Milvus 锁占用翻译为可操作提示")


def test_lock_probe_detects_and_releases(monkeypatch):
    """LOCK 文件被持有时探测为 True；释放后为 False。"""
    import tempfile
    from pathlib import Path

    from utils import milvus_client

    db_dir = Path(tempfile.mkdtemp()) / "kb" / "milvus_lite.db"
    db_dir.mkdir(parents=True)
    lock_path = db_dir / "LOCK"
    lock_path.write_bytes(b"\0")
    assert milvus_client._lock_held_by_other_process(str(db_dir)) is False
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert milvus_client._lock_held_by_other_process(str(db_dir)) is True
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    assert milvus_client._lock_held_by_other_process(str(db_dir)) is False
    print("✓ LOCK 探测：持有为 True、释放为 False")


def test_cooldown_rebuild_keeps_pymilvus_message(monkeypatch):
    """冷却期重建 MilvusException 子类必须用 message 关键字。

    pymilvus 的 ConnectionConfigException 签名是 (code, message)：位置传参
    会把描述文本塞进 code、message 变空串，冷却期内用户只看到空错误。
    """
    from utils import milvus_client as mc

    pymilvus = pytest.importorskip("pymilvus")
    kind = pymilvus.exceptions.ConnectionConfigException
    db_path = "rebuild-test.db"
    try:
        with mc._LOCK:
            mc._FAILED_UNTIL[db_path] = mc.time.monotonic() + 60
            mc._LAST_ERRORS[db_path] = (kind, "知识库正被另一个进程使用")
            exc = mc._cached_error_locked(db_path)
        assert isinstance(exc, kind)
        assert "知识库正被另一个进程使用" in str(exc)
        assert not isinstance(exc.code, str), "描述文本不能落进 code 字段"
    finally:
        with mc._LOCK:
            mc._FAILED_UNTIL.pop(db_path, None)
            mc._LAST_ERRORS.pop(db_path, None)
    print("✓ 冷却期重建异常保留 message")


def test_has_cached_client_reflects_cache(monkeypatch):
    """has_cached_milvus_client 只在缓存命中时为 True（重连路径据此决定
    是否 reset；连接从未成功时 reset 会清掉失败冷却）。"""
    from utils import milvus_client as mc

    path = "cached-check.db"
    assert mc.has_cached_milvus_client(path) is False

    class _Client:
        def close(self):
            pass

    monkeypatch.setattr(mc, "_create_client", lambda _path: _Client())
    try:
        mc.get_milvus_client(path)
        assert mc.has_cached_milvus_client(path) is True
        mc.reset_milvus_client(path)
        assert mc.has_cached_milvus_client(path) is False
    finally:
        mc.reset_milvus_client(path)
        mc.shutdown_milvus_clients()
    print("✓ has_cached_milvus_client 跟随缓存状态")


def test_reset_closes_client_outside_global_lock(monkeypatch):
    """reset 的 close / 本地 server 释放不在全局锁内：慢盘 / server 卡住
    时 peek 与其它路径不被串行阻塞（新建连接仍被按路径门闩挡住）。"""
    import time

    from utils import milvus_client as module

    db_path = f"reset-outside-lock-{os.getpid()}-{threading.get_ident()}"
    closed = {"value": False}

    class _Closable:
        def close(self):
            closed["value"] = True

    module._CLIENTS[db_path] = _Closable()
    entered = threading.Event()
    gate = threading.Event()

    def slow_release(path):
        entered.set()
        gate.wait(5)

    monkeypatch.setattr(module, "_release_local_server", slow_release)
    worker = threading.Thread(
        target=module.reset_milvus_client, args=(db_path,), daemon=True
    )
    worker.start()
    try:
        assert entered.wait(2)
        started = time.monotonic()
        assert module.peek_milvus_client(db_path) is None
        assert time.monotonic() - started < 0.5, "全局锁被 reset 的慢操作持有"
    finally:
        gate.set()
        worker.join(2)
        module._CLIENTS.pop(db_path, None)
    assert closed["value"] is True
    assert db_path not in module._RESETTING
    print("✓ reset 的关闭操作在全局锁之外执行")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for plain_case in (
        test_uses_max_id_not_row_count,
        test_empty_collection_starts_at_one,
        test_query_failure_propagates,
        test_load_failure_still_queries,
        test_scans_from_known_watermark,
        test_large_collection_paginates_beyond_query_limit,
        test_next_entity_id_stops_without_progress,
        test_reset_and_shutdown_clients,
    ):
        plain_case()
    for patched_case in (
        test_client_creation_retries_transient_failure,
        test_client_creation_retry_failure_propagates,
        test_failure_cooldown_skips_repeated_creation,
        test_client_creation_is_single_flight,
        test_watermark_migrates_across_client_reset,
        test_client_uses_dedicated_connection_on_pymilvus3,
        test_milvus_locked_error_has_actionable_message,
        test_lock_probe_detects_and_releases,
        test_reset_and_shutdown_release_local_server,
        test_cooldown_rebuild_keeps_pymilvus_message,
        test_has_cached_client_reflects_cache,
        test_reset_closes_client_outside_global_lock,
    ):
        mp = pytest.MonkeyPatch()
        try:
            patched_case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
