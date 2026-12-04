"""
JSON 长期记忆写锁测试

覆盖：
1. 三个子进程在同一屏障后各写 20 次，验证跨进程文件锁不丢更新；
2. 写锁超时映射为 MemoryPersistenceError（不触发网络重试 / 熔断）；
3. Windows 读句柄导致 os.replace 短暂失败时自动重试。

运行：python tests/test_long_term_memory_lock.py
"""
import contextlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from context.long_term_memory import LongTermMemory
from utils.errors import MemoryPersistenceError

WORKER = """
import os
import sys
import time

sys.path.insert(0, {root!r})
from context.long_term_memory import LongTermMemory

start = sys.argv[2]
deadline = time.time() + 10
while not os.path.exists(start) and time.time() < deadline:
    time.sleep(0.01)
for _ in range(20):
    # 每次重新构造实例，模拟 Web / CLI 每次请求重新打开存储的读改写路径
    LongTermMemory("lockuser", sys.argv[1]).increment_query_count()
"""


def test_cross_process_increments_are_not_lost():
    code = WORKER.format(root=project_root)
    with tempfile.TemporaryDirectory() as tmp:
        start = Path(tmp, "start")
        processes = [
            subprocess.Popen(
                [sys.executable, "-c", code, tmp, str(start)],
                cwd=project_root,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(3)
        ]
        start.write_text("go", encoding="utf-8")
        try:
            for process in processes:
                _, err = process.communicate(timeout=90)
                assert process.returncode == 0, err.decode("utf-8", "replace")
        finally:
            # 失败路径必须回收未 communicate 的 worker：它们可能仍持有
            # 临时目录内的 .lock/数据文件句柄，TemporaryDirectory 清理
            # 会在 Windows 抛 WinError 32 并掩盖原始断言/超时错误
            for process in processes:
                if process.poll() is None:
                    process.kill()
            for process in processes:
                try:
                    process.communicate(timeout=10)
                except (subprocess.TimeoutExpired, ValueError):
                    pass

        memory = LongTermMemory("lockuser", tmp)
        assert memory.get_statistics()["total_queries"] == 60
    print("✓ 跨进程写锁不丢更新（3 进程 × 20 次，同一屏障启动）")


def test_lock_timeout_maps_to_persistence_error(monkeypatch, tmp_path):
    from utils.llm_resilience import is_retriable_error

    memory = LongTermMemory("timeout", str(tmp_path))

    @contextlib.contextmanager
    def stuck(path, timeout=2.0):
        raise TimeoutError("busy")
        yield

    monkeypatch.setattr("context.long_term_memory.file_lock", stuck)
    with pytest.raises(MemoryPersistenceError):
        memory.save_preference("home_location", "北京")
    assert is_retriable_error(MemoryPersistenceError("lock timeout")) is False
    print("✓ 写锁超时映射为 MemoryPersistenceError（不重试）")


def test_save_retries_transient_replace_errors(monkeypatch, tmp_path):
    memory = LongTermMemory("retry", str(tmp_path))
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):
        calls["count"] += 1
        if calls["count"] <= 2:
            raise PermissionError("reader holds the file")
        return real_replace(src, dst)

    monkeypatch.setattr("context.long_term_memory.os.replace", flaky_replace)
    memory.increment_query_count()

    assert calls["count"] == 3
    reopened = LongTermMemory("retry", str(tmp_path))
    assert reopened.get_statistics()["total_queries"] == 1
    print("✓ os.replace 短暂失败自动重试")


def test_save_fsyncs_before_atomic_replace(monkeypatch, tmp_path):
    """保存先 fsync 再 os.replace：掉电后已确认成功的写入必须可解析。"""
    memory = LongTermMemory("fsync-order", str(tmp_path))
    order: list[str] = []
    real_replace = os.replace
    real_fsync = os.fsync

    def spy_fsync(fd):
        order.append("fsync")
        return real_fsync(fd)

    def spy_replace(src, dst):
        order.append("replace")
        return real_replace(src, dst)

    monkeypatch.setattr("context.long_term_memory.os.fsync", spy_fsync)
    monkeypatch.setattr("context.long_term_memory.os.replace", spy_replace)
    memory.increment_query_count()
    assert "fsync" in order and "replace" in order
    assert order.index("fsync") < order.index("replace"), order
    print("✓ 保存先 fsync 再原子替换")


def test_permanent_disk_io_failure_maps_to_data_dir_error(monkeypatch, tmp_path):
    """磁盘满 / 只读等永久 I/O 失败：带 cause 的可执行 MemoryPersistenceError。

    重试不会自愈，不能压成通用「长期记忆写入失败」再被 Web 当「稍后再试」。
    """
    import errno

    memory = LongTermMemory("diskfull", str(tmp_path))
    memory.save_preference("home_location", "北京")

    def boom(src, dst):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(
        "context.long_term_memory._FILE_LOCK_TIMEOUT_SEC", 0.05
    )
    monkeypatch.setattr("context.long_term_memory.os.replace", boom)
    with pytest.raises(MemoryPersistenceError) as excinfo:
        memory.save_preference("home_location", "上海")
    assert "长期记忆写盘失败" in str(excinfo.value)
    assert "磁盘空间不足或目录只读" in str(excinfo.value)
    cause = excinfo.value.__cause__
    assert isinstance(cause, OSError) and cause.errno == errno.ENOSPC
    # 原子写失败不破坏既有主文件：旧值仍可读
    reopened = LongTermMemory("diskfull", str(tmp_path))
    assert reopened.get_preference("home_location") == "北京"
    print("✓ 永久磁盘 I/O 失败映射为数据目录错误")


def test_shared_access_violation_stays_transient(monkeypatch, tmp_path):
    """EACCES 共享冲突是瞬时占用：仍是通用写入失败，不误报永久磁盘故障。"""
    import errno

    memory = LongTermMemory("eacces", str(tmp_path))

    def boom(src, dst):
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(
        "context.long_term_memory._FILE_LOCK_TIMEOUT_SEC", 0.05
    )
    monkeypatch.setattr("context.long_term_memory.os.replace", boom)
    with pytest.raises(MemoryPersistenceError) as excinfo:
        memory.save_preference("home_location", "北京")
    assert str(excinfo.value) == "长期记忆写入失败"
    print("✓ EACCES 仍按瞬时失败处理")


def test_save_failure_logs_redacted_traceback(monkeypatch, tmp_path, caplog):
    """落盘失败是 _persist 无 cause 异常的唯一诊断来源：脱敏 traceback 必须保留。"""
    import logging

    memory = LongTermMemory("savefail", str(tmp_path))

    def boom(*args, **kwargs):
        raise RuntimeError(
            "disk full: postgresql://alice:S3cr3tPw@db.internal:5432/aligo"
        )

    monkeypatch.setattr("context.long_term_memory.fsync_parent_dir", boom)
    with caplog.at_level(logging.ERROR, logger="context.long_term_memory"):
        with pytest.raises(MemoryPersistenceError):
            memory.save_preference("home_location", "北京")
    text = caplog.text
    assert "Traceback" in text and "RuntimeError" in text, text
    assert "S3cr3tPw" not in text, text
    assert "postgresql://***@" in text, text


def test_load_closes_handle_before_parse(monkeypatch, tmp_path):
    """解析前关闭读句柄：Windows 上打开中的句柄会阻塞其它进程的替换。"""
    import builtins
    import json as json_module

    from context import long_term_memory as module

    memory = LongTermMemory("close-first", str(tmp_path))
    memory.save_preference("home_location", "北京")
    path = memory.db_path
    real_open = builtins.open
    opened = []

    class _Tracked:
        def __init__(self, handle):
            self._handle = handle

        def __getattr__(self, name):
            return getattr(self._handle, name)

        def __enter__(self):
            self._handle.__enter__()
            return self

        def __exit__(self, *args):
            return self._handle.__exit__(*args)

        def read(self, *args):
            return self._handle.read(*args)

        @property
        def closed(self):
            return self._handle.closed

    def tracking_open(file, *args, **kwargs):
        handle = real_open(file, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if str(file) == path and "r" in str(mode):
            wrapped = _Tracked(handle)
            opened.append(wrapped)
            return wrapped
        return handle

    real_loads = json_module.loads
    closed_states: list[bool] = []

    def spy_loads(text):
        closed_states.extend(handle.closed for handle in opened)
        return real_loads(text)

    monkeypatch.setattr(builtins, "open", tracking_open)
    monkeypatch.setattr(module.json, "loads", spy_loads)
    reopened = LongTermMemory("close-first", str(tmp_path))
    assert reopened.get_preference("home_location") == "北京"
    assert closed_states and all(closed_states), "解析时读句柄必须已关闭"
    print("✓ 读句柄在解析前关闭")


def test_default_lock_timeout_covers_network_guard(tmp_path):
    """默认锁等待必须覆盖锁内 Redis 守卫的网络等待（旧 2 秒不够）。"""
    import threading
    import time as time_module

    from utils import file_lock as lock_module

    assert lock_module.DEFAULT_TIMEOUT_SEC >= 5.0

    target = str(tmp_path / "slow-holder.json")
    held = threading.Event()
    release = threading.Event()

    def holder():
        with lock_module.file_lock(target, timeout=5):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    timer = threading.Timer(2.2, release.set)
    timer.start()
    begin = time_module.monotonic()
    with lock_module.file_lock(target):
        waited = time_module.monotonic() - begin
    thread.join(5)
    timer.cancel()
    assert waited >= 2.0, "默认等待应超过旧实现的 2 秒上限"
    print("✓ 默认文件锁等待覆盖网络守卫场景")


def test_file_lock_normalizes_oserror(monkeypatch, tmp_path):
    """权限 / 路径类 OSError 也按契约转成 TimeoutError（调用方只捕获它）。"""
    from utils import file_lock as lock_module

    def denied(path):
        raise PermissionError("denied")

    monkeypatch.setattr(lock_module, "_open_lock", denied)
    with pytest.raises(TimeoutError):
        with lock_module.file_lock(str(tmp_path / "demo.json")):
            pass
    print("✓ 文件锁把 OSError 归一为 TimeoutError")


def test_file_lock_creates_owner_only_lock_file(tmp_path):
    """锁文件收紧为 0600：其他本地用户不能只读持 flock 阻塞该账号写入。"""
    import stat as stat_module

    from utils import file_lock as lock_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")
    target = tmp_path / "demo.json"
    legacy = Path(f"{target}.lock")
    legacy.write_bytes(b"\0")
    os.chmod(legacy, 0o644)

    with lock_module.file_lock(str(target)):
        pass

    mode = stat_module.S_IMODE(legacy.stat().st_mode)
    assert mode == 0o600, oct(mode)
    print("✓ 锁文件收紧为 0600")


def test_file_lock_close_error_does_not_mask_timeout(monkeypatch, tmp_path):
    """初始字节写盘失败时 close 重抛的 OSError 不能覆盖 TimeoutError 契约。"""
    from utils import file_lock as lock_module

    class _FailingHandle:
        def close(self):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr("builtins.open", lambda *args, **kwargs: _FailingHandle())

    def fail_write(handle):
        raise OSError(28, "No space left on device")

    # 加锁本身用替身成功（假句柄没有 seek/fileno），直接走到补字节失败；
    # 锁由 finally 关闭句柄释放
    monkeypatch.setattr(lock_module, "_acquire", lambda handle, timeout: None)
    monkeypatch.setattr(lock_module, "_ensure_lockable", fail_write)
    with pytest.raises(TimeoutError):
        with lock_module.file_lock(str(tmp_path / "demo.json")):
            pass
    print("✓ close 重抛 OSError 不覆盖 TimeoutError 契约")


def _first_lock_timeout(monkeypatch):
    """让第一次 file_lock 抛 TimeoutError（模拟加载时等锁超时）。"""
    from context import long_term_memory as lt

    real_lock = lt.file_lock
    calls = {"count": 0}

    @contextlib.contextmanager
    def first_timeout(path, timeout=2.0):
        calls["count"] += 1
        if calls["count"] == 1:
            raise TimeoutError("busy")
        with real_lock(path, timeout=timeout):
            yield

    monkeypatch.setattr("context.long_term_memory.file_lock", first_timeout)
    return calls


def test_corrupt_file_backed_up_before_overwrite(monkeypatch, tmp_path):
    """加载等锁超时 → 首次写入持锁补备份，不能直接覆盖损坏文件。"""
    from context import long_term_memory as lt

    path = Path(tmp_path) / "pending.json"
    path.write_text("{not json", encoding="utf-8")
    calls = _first_lock_timeout(monkeypatch)

    memory = lt.LongTermMemory("pending", str(tmp_path))
    assert calls["count"] == 1
    assert memory._corrupt_pending is True
    assert memory.get_chat_history() == []

    memory.add_chat_message("user", "hi", "s1")
    backups = list(Path(tmp_path).glob("pending.json.corrupt-*"))
    assert len(backups) == 1, "损坏文件必须先备份再覆盖"
    assert backups[0].read_text(encoding="utf-8") == "{not json"
    assert memory._corrupt_pending is False
    repaired = LongTermMemory("pending", str(tmp_path))
    assert [item["content"] for item in repaired.get_chat_history()] == ["hi"]
    print("✓ 等锁超时后首次写入补备份损坏文件")


def test_corrupt_file_write_refused_when_backup_fails(monkeypatch, tmp_path):
    """备份始终失败（文件被其它进程持有）：拒绝覆盖，损坏文件保持原样。"""
    from context import long_term_memory as lt

    path = Path(tmp_path) / "blocked.json"
    path.write_text("{not json", encoding="utf-8")
    _first_lock_timeout(monkeypatch)

    memory = lt.LongTermMemory("blocked", str(tmp_path))

    def locked_replace(src, dst):
        raise PermissionError("held by another process")

    monkeypatch.setattr("context.long_term_memory.os.replace", locked_replace)
    with pytest.raises(MemoryPersistenceError) as info:
        memory.add_chat_message("user", "hi", "s1")
    assert "无法备份" in str(info.value)
    assert path.read_text(encoding="utf-8") == "{not json", "损坏文件不能被覆盖"
    assert memory._corrupt_pending is True, "失败后保持标记，下次写入重试备份"
    print("✓ 备份失败时拒绝覆盖损坏文件")


def test_file_lock_times_out_while_held(tmp_path):
    """锁被同一进程的另一个句柄持有时等待到超时；释放后可再次获取。"""
    import time

    from utils import file_lock as lock_module

    target = str(tmp_path / "held.json")
    with lock_module.file_lock(target):
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with lock_module.file_lock(target, timeout=0.15):
                pass
        assert time.monotonic() - started >= 0.1, "应按 timeout 等待而不是立即失败"
    # 释放（_release 正常路径）后可重新获取同一个锁文件
    with lock_module.file_lock(target, timeout=0.5):
        pass
    print("✓ 锁竞争超时与释放后重入")


def test_file_lock_unlock_failure_is_swallowed(monkeypatch, tmp_path):
    """解锁失败只意味着句柄失效（关闭时由系统释放），不能覆盖业务异常。"""
    from utils import file_lock as lock_module

    if os.name == "nt":
        target_module = lock_module.msvcrt
        real_unlock = target_module.locking
        unlock_flag = target_module.LK_UNLCK

        def _flaky_locking(fd, mode, size):
            if mode == unlock_flag:
                raise OSError("handle gone")
            return real_unlock(fd, mode, size)

        monkeypatch.setattr(target_module, "locking", _flaky_locking)
    else:
        target_module = lock_module.fcntl
        real_unlock = target_module.flock
        unlock_flag = target_module.LOCK_UN

        def _flaky_flock(fd, op):
            if op & unlock_flag:
                raise OSError("handle gone")
            return real_unlock(fd, op)

        monkeypatch.setattr(target_module, "flock", _flaky_flock)

    with lock_module.file_lock(str(tmp_path / "unlock-fail.json")):
        pass  # 退出上下文不得抛异常
    print("✓ 解锁失败被吞掉（不会覆盖业务异常）")


def test_case_collision_user_id_is_refused(tmp_path):
    """大小写不敏感文件系统：仅大小写不同的用户 ID 不能读写同一份记忆。"""
    import shutil

    store = LongTermMemory("alice", str(tmp_path))
    store.save_preference("home_location", "北京")
    target = tmp_path / "alice.json"
    assert target.exists()
    # 模拟 Windows / macOS 的大小写不敏感：Alice 指向同一文件
    alias = tmp_path / "Alice.json"
    if not alias.exists():
        shutil.copyfile(target, alias)

    with pytest.raises(MemoryPersistenceError, match="大小写"):
        LongTermMemory("Alice", str(tmp_path))
    # 完全一致的 ID 不受影响
    again = LongTermMemory("alice", str(tmp_path))
    assert again.get_preference()["home_location"] == "北京"
    print("✓ 用户 ID 大小写冲突拒绝访问同一记忆文件")

def test_canonically_equivalent_user_ids_are_refused(tmp_path):
    """macOS 文件名对 NFC/NFD 规范化不敏感：规范等价的 ID 不能读写同一记忆。"""
    import shutil
    import unicodedata

    nfc = "José"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd and nfc.casefold() != nfd.casefold()

    store = LongTermMemory(nfc, str(tmp_path))
    store.save_preference("home_location", "天津")
    target = tmp_path / f"{nfc}.json"
    alias = tmp_path / f"{nfd}.json"
    if not alias.exists():
        # 模拟 APFS/HFS+ 的规范化不敏感：NFD 拼写解析到同一文件
        shutil.copyfile(target, alias)

    with pytest.raises(MemoryPersistenceError, match="规范化"):
        LongTermMemory(nfd, str(tmp_path))
    print("✓ NFC/NFD 规范等价用户 ID 拒绝访问同一记忆文件")


def test_pg_fallback_case_conflict_is_retryable_message(tmp_path):
    """PostgreSQL 故障回退时的大小写冲突是瞬时状态：文案指向稍后重试。"""
    import shutil

    store = LongTermMemory("alice", str(tmp_path))
    store.save_preference("home_location", "北京")
    target = tmp_path / "alice.json"
    alias = tmp_path / "Alice.json"
    if not alias.exists():
        shutil.copyfile(target, alias)

    with pytest.raises(MemoryPersistenceError, match="稍后重试"):
        LongTermMemory("Alice", str(tmp_path), pg_fallback=True)
    print("✓ PG 回退期大小写冲突给出可重试文案")


def test_in_process_lock_wait_is_bounded(monkeypatch, tmp_path):
    """进程内写锁同样有 6 秒上限：导入长持锁时其它请求有界失败而非排队。"""
    import threading
    import time

    import context.long_term_memory as ltm

    monkeypatch.setattr(ltm, "_IN_PROCESS_LOCK_TIMEOUT_SEC", 0.2)
    memory = LongTermMemory("bounded-user", str(tmp_path))
    memory.save_preference("home_location", "北京")

    holding = threading.Event()
    release = threading.Event()

    def hold():
        with memory._write_lock:
            holding.set()
            release.wait(10)

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    try:
        assert holding.wait(5)
        started = time.monotonic()
        with pytest.raises(MemoryPersistenceError):
            memory.save_preference("home_location", "上海")
        elapsed = time.monotonic() - started
        assert elapsed < 2.0, f"有界等待应在阈值附近失败（实际 {elapsed:.2f}s）"
        # 读路径（每次请求构造实例都会走 _load）同样有界
        with pytest.raises(MemoryPersistenceError):
            LongTermMemory("bounded-user", str(tmp_path))
    finally:
        release.set()
        thread.join(5)
    memory.save_preference("home_location", "上海")
    assert memory.get_preference()["home_location"] == "上海"


def test_orphan_atomic_temp_files_cleaned_on_write(tmp_path):
    """崩溃遗留的旧记忆快照临时文件在下次写入时清理，新鲜 / 他人前缀保留。"""
    user = "orphan-user"
    stale = tmp_path / f".{user}.deadbeef.tmp"
    stale.write_text("old snapshot", encoding="utf-8")
    os.utime(stale, (1_000_000.0, 1_000_000.0))
    fresh = tmp_path / f".{user}.cafebabe.tmp"
    fresh.write_text("active writer", encoding="utf-8")
    foreign = tmp_path / ".other-user.deadbeef.tmp"
    foreign.write_text("other account", encoding="utf-8")
    os.utime(foreign, (1_000_000.0, 1_000_000.0))

    memory = LongTermMemory(user, str(tmp_path))
    memory.save_preference("home_location", "北京")

    assert not stale.exists(), "超过阈值的本账号临时文件应被清理"
    assert fresh.exists(), "新鲜临时文件可能是活跃写者，不能删"
    assert foreign.exists(), "其它账号前缀的临时文件不能删"


def test_orphan_atomic_temp_files_cleaned_in_write_batch(tmp_path):
    """批量写（聊天主路径）同样触发崩溃残留清理。"""
    import context.long_term_memory as ltm

    user = "orphan-batch"
    memory = LongTermMemory(user, str(tmp_path))
    stale = tmp_path / f".{user}.deadbeef.tmp"
    stale.write_text("old snapshot", encoding="utf-8")
    os.utime(stale, (1_000_000.0, 1_000_000.0))
    # 构造期已扫过一次；这里模拟扫描失败后的重试窗口 + 目录节流到期
    memory._orphan_temps_checked = False
    ltm._ORPHAN_SCAN_LAST.clear()

    with memory.write_batch():
        memory.save_preference("home_location", "上海")

    assert not stale.exists(), "批量写路径也必须清理陈旧临时文件"


def test_orphan_temp_cleanup_on_read_path_is_throttled(tmp_path):
    """只读账号按目录节流清扫：首次读路径清理，节流窗口内不重复扫描。"""
    import context.long_term_memory as ltm

    user = "orphan-read"
    memory = LongTermMemory(user, str(tmp_path))
    ltm._ORPHAN_SCAN_LAST.clear()
    # 模拟构造期清扫尚未执行（扫描失败或旧实例）的读路径实例
    memory._orphan_temps_checked = False

    stale = tmp_path / f".{user}.deadbeef.tmp"
    stale.write_text("old snapshot", encoding="utf-8")
    os.utime(stale, (1_000_000.0, 1_000_000.0))
    memory.export_snapshot()
    assert not stale.exists(), "只读路径应清理陈旧临时文件"

    again = tmp_path / f".{user}.feedface.tmp"
    again.write_text("old snapshot", encoding="utf-8")
    os.utime(again, (1_000_000.0, 1_000_000.0))
    memory.export_snapshot()
    assert again.exists(), "同一节流窗口内不应重复扫描"
    print("✓ 只读路径的残留清理按目录节流")


def test_orphan_scan_retries_after_transient_oserror(tmp_path, monkeypatch):
    """扫描瞬时失败后复位标志，下一次写入可重试并完成清理。"""
    import context.long_term_memory as ltm

    user = "orphan-retry"
    real_scandir = os.scandir
    monkeypatch.setattr(
        ltm.os, "scandir", lambda *a, **k: (_ for _ in ()).throw(OSError("busy"))
    )
    memory = LongTermMemory(user, str(tmp_path))
    assert memory._orphan_temps_checked is False, "扫描失败必须允许重试"
    monkeypatch.setattr(ltm.os, "scandir", real_scandir)

    stale = tmp_path / f".{user}.deadbeef.tmp"
    stale.write_text("old snapshot", encoding="utf-8")
    os.utime(stale, (1_000_000.0, 1_000_000.0))
    memory.save_preference("home_location", "深圳")
    assert not stale.exists()


def test_orphan_temp_scan_on_write_path_is_directory_throttled(
    tmp_path, monkeypatch
):
    """Web 每个写请求新建实例：写路径清扫按目录节流，不再逐请求 scandir。"""
    import context.long_term_memory as ltm

    user = "orphan-write-throttle"
    ltm._ORPHAN_SCAN_LAST.clear()
    scans: list[str] = []
    real_cleanup = ltm.LongTermMemory._cleanup_orphan_temp_files

    def counting_cleanup(self) -> bool:
        scans.append(self.user_id)
        return real_cleanup(self)

    monkeypatch.setattr(
        ltm.LongTermMemory, "_cleanup_orphan_temp_files", counting_cleanup
    )
    # 构造第一个实例时完成目录清扫；随后新建实例（模拟每个 Web 写请求）
    # 在节流窗口内写入，不应再触碰目录
    LongTermMemory(user, str(tmp_path))
    first = LongTermMemory(user, str(tmp_path))
    first.save_preference("home_location", "北京")
    second = LongTermMemory(user, str(tmp_path))
    second.save_preference("seat_preference", "靠窗")
    assert len(scans) == 1, scans
    print("✓ 写路径的残留清扫按目录节流")


def test_orphan_scan_table_is_capped(tmp_path):
    """轮换 user_id 时清扫节流表也必须淘汰到上限以内。"""
    import context.long_term_memory as ltm

    ltm._ORPHAN_SCAN_LAST.clear()
    try:
        # 全新条目不会过期：只淘汰过期项时上限形同虚设
        for index in range(ltm._ORPHAN_SCAN_LAST_MAX + 20):
            LongTermMemory(f"cap-user-{index}", str(tmp_path))
        assert len(ltm._ORPHAN_SCAN_LAST) <= ltm._ORPHAN_SCAN_LAST_MAX
    finally:
        ltm._ORPHAN_SCAN_LAST.clear()
    print("✓ 孤儿清扫节流表受上限约束")


def test_orphan_scan_throttle_is_per_user(tmp_path):
    """节流键必须带账号：活跃账号不能饿死其它账号的残留清扫。"""
    import context.long_term_memory as ltm

    ltm._ORPHAN_SCAN_LAST.clear()
    try:
        # alice 先占用（她自己的）清扫窗口
        LongTermMemory("alice", str(tmp_path))
        stale = tmp_path / ".bob.deadbeef.tmp"
        stale.write_text("bob snapshot", encoding="utf-8")
        os.utime(stale, (1_000_000.0, 1_000_000.0))
        LongTermMemory("bob", str(tmp_path))
        assert not stale.exists(), (
            "其它账号的节流窗口不能阻挡 bob 清理自己的残留"
        )
    finally:
        ltm._ORPHAN_SCAN_LAST.clear()
    print("✓ 孤儿清扫节流按账号隔离")


def test_orphan_scan_noop_does_not_extend_window(tmp_path):
    """已扫过的长寿命实例不做目录 IO，也不续占节流窗口。"""
    import time

    import context.long_term_memory as ltm

    ltm._ORPHAN_SCAN_LAST.clear()
    try:
        memory = LongTermMemory("alice", str(tmp_path))
        scan_key = (os.path.abspath(str(tmp_path)), "alice")
        expired = time.time() - ltm._ORPHAN_SCAN_INTERVAL_SEC - 1.0
        with ltm._ORPHAN_SCAN_LOCK:
            ltm._ORPHAN_SCAN_LAST[scan_key] = expired
        memory.save_preference("home_location", "上海")
        with ltm._ORPHAN_SCAN_LOCK:
            assert ltm._ORPHAN_SCAN_LAST[scan_key] == expired, (
                "已扫过的实例不应在窗口到期后无扫描地续占窗口"
            )
    finally:
        ltm._ORPHAN_SCAN_LAST.clear()
    print("✓ 已扫过的实例不再续占清扫窗口")


def test_orphan_scan_claims_before_scanning(tmp_path, monkeypatch):
    """窗口到期时并发请求只应有一个真正扫描（先占位再扫描）。"""
    import threading
    import time

    import context.long_term_memory as ltm

    ltm._ORPHAN_SCAN_LAST.clear()
    entered = threading.Event()
    release = threading.Event()
    counter_lock = threading.Lock()
    entered_count = 0

    def blocking(self):
        nonlocal entered_count
        with counter_lock:
            entered_count += 1
        entered.set()
        release.wait(5)
        return True

    monkeypatch.setattr(
        ltm.LongTermMemory, "_cleanup_orphan_temp_files", blocking
    )
    barrier = threading.Barrier(8)
    threads = [
        threading.Thread(
            target=lambda: (
                barrier.wait(),
                LongTermMemory("u-same", str(tmp_path)),
            )
        )
        for _ in range(8)
    ]
    try:
        for thread in threads:
            thread.start()
        assert entered.wait(5), "至少一个实例应进入扫描"
        time.sleep(0.2)
        with counter_lock:
            assert entered_count == 1, (
                f"并发窗口到期只应有一个扫描，实际 {entered_count}"
            )
        release.set()
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
        ltm._ORPHAN_SCAN_LAST.clear()
    print("✓ 清扫窗口先占位，并发请求只扫描一次")


def test_migration_backup_retried_on_write_after_load_lock_timeout(
    tmp_path, monkeypatch
):
    """加载期跨进程锁超时跳过的破坏性迁移备份，首次写盘时补做。"""
    import json

    import context.long_term_memory as ltm

    user = "mig-pending"
    db_path = tmp_path / f"{user}.json"
    original = {
        "user_id": user,
        "preferences": [
            {"type": "airlines", "value": "东航"},
            {"type": "airlines", "value": "国航"},
        ],
    }
    db_path.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")
    real_file_lock = ltm.file_lock

    class _BusyLock:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            raise TimeoutError("lock busy")

        def __exit__(self, *_exc):
            return False

    monkeypatch.setattr(ltm, "file_lock", _BusyLock)
    memory = LongTermMemory(user, str(tmp_path))
    backup = Path(str(db_path) + ".migrate-backup")
    assert not backup.exists(), "锁超时期间不得写出备份"
    assert memory._migration_backup_pending is True

    monkeypatch.setattr(ltm, "file_lock", real_file_lock)
    memory.save_preference("home_location", "北京")

    assert backup.exists(), "写路径（已持锁）必须补做迁移备份"
    assert json.loads(backup.read_text(encoding="utf-8")) == original
    assert memory._migration_backup_pending is False


def test_file_lock_empty_lock_file_concurrent_first_open(tmp_path):
    """空锁文件可直接加锁；并发首次打开不会把预置字节写进别人的锁区。"""
    import threading
    import time as _time

    from utils.file_lock import file_lock

    target = str(tmp_path / "user.json")
    errors: list[BaseException] = []
    acquired: list[int] = []

    def worker(index: int) -> None:
        try:
            with file_lock(target, timeout=5.0):
                acquired.append(index)
                _time.sleep(0.05)
        except BaseException as exc:  # noqa: BLE001 - 断言统一收集
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert not errors, errors
    assert sorted(acquired) == [0, 1, 2, 3], acquired


def test_load_retries_transient_read_permission_error(monkeypatch, tmp_path):
    """读路径与写路径同口径：瞬时 PermissionError 有界重试后成功加载。"""
    import builtins

    memory = LongTermMemory("read-retry", str(tmp_path))
    memory.save_preference("home_location", "北京")
    db_path = memory.db_path
    real_open = builtins.open
    calls = {"n": 0}

    def flaky_open(file, *args, **kwargs):
        if str(file) == db_path:
            mode = args[0] if args else kwargs.get("mode", "r")
            if "r" in str(mode):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sync client holds the file")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    reopened = LongTermMemory("read-retry", str(tmp_path))
    assert calls["n"] == 3, calls
    assert any(
        pref["type"] == "home_location"
        for pref in reopened.data["preferences"]
    ), reopened.data["preferences"]
    print("✓ 读路径瞬时占用有界重试")


def test_load_read_retry_budget_exhausted_is_persistence_error(
    monkeypatch, tmp_path
):
    """持续不可读最终按 MemoryPersistenceError 上报，不能触发损坏隔离。"""
    import builtins

    memory = LongTermMemory("read-blocked", str(tmp_path))
    memory.save_preference("home_location", "上海")
    db_path = memory.db_path
    real_open = builtins.open

    def blocked_open(file, *args, **kwargs):
        if str(file) == db_path:
            raise PermissionError(13, "exclusive holder")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", blocked_open)
    monkeypatch.setattr(
        "context.long_term_memory._READ_RETRY_WINDOW_SEC", 0.05
    )
    with pytest.raises(MemoryPersistenceError):
        LongTermMemory("read-blocked", str(tmp_path))
    assert Path(db_path).exists(), "读不了不等于损坏，文件不能被移走"
    assert not list(Path(tmp_path).glob("*.corrupt-*"))
    print("✓ 读重试预算耗尽按持久化失败处理")


def test_reload_latest_retries_transient_read_permission_error(
    monkeypatch, tmp_path
):
    """写入前的重载同样重试瞬时占用，不把整条写请求打成 503。"""
    import builtins
    import time as _time

    memory = LongTermMemory("reload-retry", str(tmp_path))
    memory.save_preference("home_location", "上海")
    db_path = memory.db_path
    # 模拟其它进程刚改写：指纹变化强制走 _reload_latest
    future = _time.time() + 5
    os.utime(db_path, (future, future))
    real_open = builtins.open
    calls = {"n": 0}

    def flaky_open(file, *args, **kwargs):
        if str(file) == db_path:
            mode = args[0] if args else kwargs.get("mode", "r")
            if "r" in str(mode):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sync client holds the file")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    memory.save_preference("seat_preference", "靠窗")
    assert calls["n"] >= 3, calls
    print("✓ 写前重载瞬时占用有界重试")


def test_migration_backup_uses_source_snapshot_under_lock(
    monkeypatch, tmp_path
):
    """迁移备份取触发迁移的原始快照，并在跨进程文件锁内写出。"""
    import json

    from context import long_term_memory as module

    memory = LongTermMemory("mig-source", str(tmp_path))
    db_path = memory.db_path
    original = {
        "user_id": "mig-source",
        "session_titles": ["broken-type"],
        "preferences": [{"type": "home_location", "value": "天津"}],
    }
    Path(db_path).write_text(json.dumps(original), encoding="utf-8")
    calls: list[str] = []
    real_lock = module.file_lock

    @contextlib.contextmanager
    def spying_lock(path, timeout=6.0):
        calls.append(str(path))
        with real_lock(path, timeout):
            yield

    monkeypatch.setattr(module, "file_lock", spying_lock)
    reopened = LongTermMemory("mig-source", str(tmp_path))
    backup = Path(db_path + ".migrate-backup")
    assert backup.exists(), "破坏性迁移前必须生成备份"
    assert json.loads(backup.read_text(encoding="utf-8")) == original
    assert calls, "迁移备份必须持有跨进程文件锁"
    assert reopened.data["session_titles"] == {}
    print("✓ 迁移备份绑定原始快照并持跨进程锁")


def test_migration_backup_lock_is_reentrant_in_write_path(tmp_path):
    """写路径已持文件锁时，内部迁移备份再取锁必须直接放行（不能 6 秒超时）。"""
    import json

    memory = LongTermMemory("mig-reentrant", str(tmp_path))
    db_path = memory.db_path
    original = {"user_id": "mig-reentrant", "session_titles": ["broken-type"]}
    Path(db_path).write_text(json.dumps(original), encoding="utf-8")
    backup = Path(db_path + ".migrate-backup")
    reopened = LongTermMemory("mig-reentrant", str(tmp_path))
    assert backup.exists()
    backup.unlink()
    # 指纹变化强制写路径重载 → 再次触发破坏性迁移备份（此时已持文件锁）
    os.utime(db_path, (1_000_000.0, 1_000_000.0))
    reopened.save_preference("seat_preference", "靠窗")
    assert backup.exists(), "写路径内嵌套备份锁必须可重入"
    assert json.loads(backup.read_text(encoding="utf-8")) == original
    print("✓ 写路径内迁移备份锁可重入")


def test_replace_retry_budget_matches_file_lock_timeout():
    """replace 重试预算与跨进程文件锁等待上限同口径：读者不持锁，读取
    大文件可能超过旧的 1.5 秒预算，写侧不能提前放弃并误报 503。"""
    from context.long_term_memory import _FILE_LOCK_TIMEOUT_SEC
    from utils.file_lock import DEFAULT_TIMEOUT_SEC

    assert _FILE_LOCK_TIMEOUT_SEC == DEFAULT_TIMEOUT_SEC
    assert _FILE_LOCK_TIMEOUT_SEC >= 6.0
    print("✓ replace 重试预算与文件锁等待上限对齐")


if __name__ == "__main__":
    import inspect
    import shutil

    import _caplog_shim
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    # 自动发现全部用例：monkeypatch / tmp_path / caplog 在直跑下按最小
    # 替身注入，不再整份清单硬编码「需要夹具」跳过（此前 33 个用例只跑 1 个）
    ran = 0
    skipped_names: list[str] = []
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        fixture = None
        caplog_shim = None
        kwargs: dict = {}
        tmp_dirs: list[Path] = []
        unsupported = False
        for param in inspect.signature(func).parameters:
            if param == "monkeypatch":
                fixture = pytest.MonkeyPatch()
                kwargs[param] = fixture
            elif param == "tmp_path":
                tmp_dir = Path(tempfile.mkdtemp())
                tmp_dirs.append(tmp_dir)
                kwargs[param] = tmp_dir
            elif param == "caplog":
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
            for tmp_dir in tmp_dirs:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            skipped_names.append(f"{name}（需其它 pytest 专用夹具）")
            continue
        try:
            func(**kwargs)
            ran += 1
        except pytest.skip.Exception as exc:
            skipped_names.append(f"{name}（条件跳过：{exc}）")
        finally:
            if caplog_shim is not None:
                caplog_shim.close()
            if fixture is not None:
                fixture.undo()
            for tmp_dir in tmp_dirs:
                shutil.rmtree(tmp_dir, ignore_errors=True)
    total = ran + len(skipped_names)
    if skipped_names:
        print(f"\n执行完成（{ran}/{total} 个用例通过）")
        print("未执行：")
        for item in skipped_names:
            print(f"  - {item}")
    else:
        print(f"\n全部通过（{ran}/{total} 个用例）")
