"""执行检查点存储测试（v2.0，纯 Python）。

覆盖：落盘 / 读取、步骤合并、TTL 过期、损坏文件清理、条目上限、
目录/键哈希（不把原始 key 用作路径或写入文件）与清除。

运行：python tests/test_execution_checkpoint.py
"""
import asyncio
import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.execution_checkpoint import CheckpointStore


def _store(**kwargs):
    root = tempfile.mkdtemp(prefix="chailv_ckpt_")
    return CheckpointStore(root=root, **kwargs), root


def test_save_load_roundtrip_and_step_merge():
    store, root = _store()
    try:
        store.save("u1:s1:req1", {"status": "running"})
        state = store.load("u1:s1:req1")
        assert state["status"] == "running"
        assert state["key_hash"] == hashlib.sha256(b"u1:s1:req1").hexdigest()
        assert "key" not in state, "原始键（含用户 / 会话标识）不能写进检查点文件"
        store.update_step("u1:s1:req1", "event_collection", {"origin": "北京"})
        store.update_step("u1:s1:req1", "preference", {"hotel": "汉庭"})
        state = store.load("u1:s1:req1")
        assert state["status"] == "running", "顶层字段不能被步骤写入覆盖"
        assert state["steps"]["event_collection"] == {"origin": "北京"}
        assert state["steps"]["preference"] == {"hotel": "汉庭"}
        assert store.load("missing") is None
        store.clear("u1:s1:req1")
        assert store.load("u1:s1:req1") is None
        print("✓ 检查点落盘 / 步骤合并 / 清除")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_ttl_expiry_removes_file():
    store, root = _store(ttl_sec=10)
    try:
        store.save("k", {"status": "ok"})
        path = next(Path(root).glob("*.json"))
        old = time.time() - 60
        os.utime(path, (old, old))
        assert store.load("k") is None
        assert not path.exists(), "过期文件应被清理"
        print("✓ 检查点 TTL 过期清理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_future_mtime_ttl_still_expires():
    """mtime 落在未来（时钟超前 / 同步工具）时 TTL 也要生效。"""
    store, root = _store(ttl_sec=3600)
    try:
        store.save("k", {"status": "ok"})
        path = next(Path(root).glob("*.json"))
        future = time.time() + 86400
        os.utime(path, (future, future))
        assert store.load("k") is None, "未来 mtime 不能绕过 TTL"
        assert not path.exists()
        # 正常新写入的检查点不受影响
        store.save("k2", {"status": "ok"})
        assert store.load("k2")["status"] == "ok"
        print("✓ 未来 mtime 的检查点按过期清理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_corrupted_file_is_cleaned():
    store, root = _store()
    try:
        store.save("k", {"status": "ok"})
        path = next(Path(root).glob("*.json"))
        path.write_text("{not-json", encoding="utf-8")
        assert store.load("k") is None
        assert not path.exists(), "损坏文件应移出"
        print("✓ 损坏检查点按不存在处理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_undecodable_file_is_cleaned():
    """非法 UTF-8 在 read_text 阶段抛 UnicodeDecodeError：按损坏移出，不逃逸。"""
    store, root = _store()
    try:
        store.save("k", {"status": "ok"})
        path = store._path("k")
        path.write_bytes(b"\xff\xfe\x00bad")
        assert store.load("k") is None
        assert not path.exists(), "不可解码的检查点应移出"
        store.update_step("k", "step", {"ok": True})
        assert store.load("k")["steps"]["step"] == {"ok": True}
        print("✓ 非法 UTF-8 检查点按损坏移出并可重新写入")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_deeply_nested_file_is_cleaned():
    """超深嵌套 JSON 的 RecursionError 同样按损坏移出，不阻断调用方。"""
    store, root = _store()
    try:
        store.save("k", {"status": "ok"})
        path = store._path("k")
        path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
        assert store.load("k") is None
        assert not path.exists(), "深嵌套检查点应移出"
        print("✓ 超深嵌套检查点按损坏移出")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_prune_survives_undecodable_file():
    """超限裁剪遇到坏文件不打断构造，坏文件被移出且容量恢复有界。"""
    store, root = _store(max_entries=300)
    try:
        for index in range(300):
            store.save(f"u:idx{index}", {"status": "ok", "index": index})
        bad = Path(root) / ("a" * 64 + ".json")
        bad.write_bytes(b"\xff\xfe\x00bad")
        hydrated = CheckpointStore(root=root, max_entries=256)
        assert len(hydrated) <= 256, len(hydrated)
        assert not bad.exists(), "坏文件应被移出"
        print("✓ 超限裁剪不被坏文件打断")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_clear_scope_survives_undecodable_file():
    """会话删除清理遇到坏文件继续：匹配项照常删除，不因坏文件中止。"""
    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"}, scope="u1:s1")
        store.save("u1:s1:t2:d", {"status": "ok"}, scope="u1:s1")
        store.save("u1:s2:t1:d", {"status": "ok"}, scope="u1:s2")
        bad = store._path("u1:s1:t1:d")
        bad.write_bytes(b"\xff\xfe\x00bad")
        assert store.clear_scope("u1:s1") == 1
        assert store.load("u1:s1:t2:d") is None
        assert store.load("u1:s2:t1:d") is not None
        print("✓ 坏文件不打断作用域清理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_is_checkpoint_payload_rejects_deep_nesting():
    """旧根扫描对深嵌套文件返回 False，不抛 RecursionError。"""
    store, root = _store()
    try:
        deep = Path(root) / ("b" * 64 + ".json")
        deep.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
        assert store._is_checkpoint_payload(deep) is False
        print("✓ 深嵌套文件不被旧根扫描误判")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_max_entries_prunes_oldest():
    store, root = _store(max_entries=2)
    try:
        for index in range(3):
            store.save(f"k{index}", {"status": "ok", "index": index})
        assert len(store) == 2, len(store)
        print("✓ 检查点条目上限淘汰")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_max_entries_prunes_per_owner():
    """超限淘汰只动条目最多的用户：另一用户的检查点不能被挤出。

    检查点是重试时复用已完成子智能体的依据，被挤出会让重试重复
    调用模型（重复计费）。
    """
    store, root = _store(max_entries=2)
    try:
        store.save("bob:s1:t1:d", {"status": "ok"})
        store.save("alice:s1:t1:d", {"status": "ok"})
        store.save("alice:s2:t1:d", {"status": "ok"})  # alice 超限，淘汰自己最旧
        assert store.load("bob:s1:t1:d")["status"] == "ok"
        assert store.load("alice:s2:t1:d")["status"] == "ok"
        assert store.load("alice:s1:t1:d") is None
        assert len(store) == 2
        # scope 提供的归属同样生效（key 不含 ':' 时取 scope 首段）
        store.save("plain-key", {"status": "ok"}, scope="bob:s9")
        assert store.load("alice:s2:t1:d") is not None
        assert store.load("plain-key")["status"] == "ok"
        assert store.load("bob:s1:t1:d") is None
        assert len(store) == 2
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ 检查点按用户公平淘汰")


def test_key_is_hashed_on_disk():
    store, root = _store()
    try:
        tricky = "../../escape:key"
        store.save(tricky, {"status": "ok"})
        files = list(Path(root).glob("*.json"))
        assert len(files) == 1
        assert "escape" not in files[0].name, "原始 key 不能直接作为文件名"
        assert store.load(tricky)["status"] == "ok"
        print("✓ 检查点键哈希落盘")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_raw_key_not_written_to_disk():
    store, root = _store()
    try:
        tricky = "user-秘密:session-1:turn-1"
        store.save(tricky, {"status": "ok"})
        raw = next(Path(root).glob("*.json")).read_text(encoding="utf-8")
        assert "秘密" not in raw, "用户标识不能落盘"
        assert "session-1" not in raw, "会话标识不能落盘"
        assert store.load(tricky)["status"] == "ok"
        print("✓ 检查点文件不写入原始键")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_default_root_follows_data_dir():
    old = os.environ.get("ALIGO_DATA_DIR")
    root = tempfile.mkdtemp(prefix="chailv_ckpt_env_")
    os.environ["ALIGO_DATA_DIR"] = root
    try:
        store = CheckpointStore()
        assert store.root == Path(root) / "runtime" / "checkpoints"
        assert store.root.is_dir()
        print("✓ 默认检查点目录跟随数据根目录")
    finally:
        if old is None:
            os.environ.pop("ALIGO_DATA_DIR", None)
        else:
            os.environ["ALIGO_DATA_DIR"] = old
        shutil.rmtree(root, ignore_errors=True)


def test_default_root_is_owner_only():
    """默认检查点根是应用自有目录：新建时 POSIX 下按 0700 创建。"""
    import stat as stat_module

    if os.name != "posix":
        print("✓ 默认检查点目录 0700（Windows 跳过 POSIX 断言）")
        return
    old = os.environ.get("ALIGO_DATA_DIR")
    root = tempfile.mkdtemp(prefix="chailv_ckpt_perm_")
    os.environ["ALIGO_DATA_DIR"] = root
    try:
        store = CheckpointStore()
        mode = stat_module.S_IMODE(store.root.stat().st_mode)
        assert mode == 0o700, oct(mode)
        print("✓ 默认检查点目录按 0700 创建")
    finally:
        if old is None:
            os.environ.pop("ALIGO_DATA_DIR", None)
        else:
            os.environ["ALIGO_DATA_DIR"] = old
        shutil.rmtree(root, ignore_errors=True)


def test_init_prunes_expired_and_stale_temp():
    root = tempfile.mkdtemp(prefix="chailv_ckpt_init_")
    try:
        store = CheckpointStore(root=root, ttl_sec=10)
        store.save("old", {"status": "ok"})
        path = next(Path(root).glob("*.json"))
        stale_ts = time.time() - 3600
        os.utime(path, (stale_ts, stale_ts))
        stale_tmp = Path(root) / ".stale.json.abc.tmp"
        stale_tmp.write_text("{}", encoding="utf-8")
        os.utime(stale_tmp, (stale_ts, stale_ts))
        # 进程重启（同目录重建）：初始化就要清理过期检查点与崩溃遗留的
        # 临时文件，而不是等下一次写入才淘汰
        CheckpointStore(root=root, ttl_sec=10)
        assert not path.exists(), "过期检查点应在初始化时清理"
        assert not stale_tmp.exists(), "崩溃遗留的临时文件应在初始化时清理"
        print("✓ 初始化清理过期 / 临时检查点")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_init_prunes_future_mtime_temp_files():
    """mtime 落在未来的临时文件同样清理：按差值判断时未来值永不命中。"""
    root = tempfile.mkdtemp(prefix="chailv_ckpt_future_tmp_")
    try:
        CheckpointStore(root=root, ttl_sec=10)
        future_tmp = Path(root) / ".future.json.abc.tmp"
        future_tmp.write_text("{}", encoding="utf-8")
        future_ts = time.time() + 86400
        os.utime(future_tmp, (future_ts, future_ts))
        fresh_tmp = Path(root) / ".fresh.json.abc.tmp"
        fresh_tmp.write_text("{}", encoding="utf-8")
        # 进程重启：未来 mtime 的孤儿临时文件与陈旧条目同等清理，
        # 刚写入的临时文件（可能是活跃写者）保留
        CheckpointStore(root=root, ttl_sec=10)
        assert not future_tmp.exists(), "未来 mtime 的临时文件不能绕过清理"
        assert fresh_tmp.exists(), "新鲜临时文件不能误删"
        print("✓ 未来 mtime 的遗留临时文件按过期清理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_clear_scope_removes_only_matching_session():
    """会话删除按作用域清理：只删该 user:session 的检查点。"""
    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"}, scope="u1:s1")
        store.update_step("u1:s1:t2:d", "a", {"ok": True}, scope="u1:s1")
        store.save("u1:s2:t1:d", {"status": "ok"}, scope="u1:s2")
        store.save("legacy", {"status": "ok"})
        assert store.clear_scope("u1:s1") == 2
        assert store.load("u1:s1:t1:d") is None
        assert store.load("u1:s1:t2:d") is None
        assert store.load("u1:s2:t1:d") is not None
        assert store.load("legacy") is not None, "无作用域的旧检查点不应被误删"
        print("✓ 按会话作用域清理检查点")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_update_step_serializes_across_store_instances():
    """同根目录的两个 CheckpointStore 并发读-改-写同一键不丢步骤。

    每个会话实例持有自己的 store；实例级锁挡不住「load 整份 → 修改 →
    save 整份」被另一实例插入，后写者会用旧快照覆盖。互斥按根目录共享
    后两个步骤都必须保留。
    """
    root = tempfile.mkdtemp(prefix="chailv_ckpt_")
    try:
        first = CheckpointStore(root=root)
        second = CheckpointStore(root=root)
        real_load_a = first._load_unlocked
        real_load_b = second._load_unlocked

        def slow_load_a(key):
            time.sleep(0.15)
            return real_load_a(key)

        def slow_load_b(key):
            time.sleep(0.15)
            return real_load_b(key)

        first._load_unlocked = slow_load_a  # type: ignore[method-assign]
        second._load_unlocked = slow_load_b  # type: ignore[method-assign]
        barrier = threading.Barrier(2)

        def worker(store, step):
            barrier.wait()
            store.update_step("u1:s1:req", step, {"ok": True})

        threads = [
            threading.Thread(target=worker, args=(first, "stepA")),
            threading.Thread(target=worker, args=(second, "stepB")),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
            assert not thread.is_alive(), "检查点写入线程超时"
        state = CheckpointStore(root=root).load("u1:s1:req")
        assert set((state or {}).get("steps") or {}) == {"stepA", "stepB"}, (
            "跨实例并发更新丢步骤：重试会重跑已成功的子智能体"
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ 同根目录多实例的检查点读-改-写互斥不丢步骤")


def test_clear_session_checkpoints_uses_default_store():
    """会话删除的清理入口跟随数据根目录（不要求调用方构造存储）。"""
    from utils.execution_checkpoint import clear_session_checkpoints

    old = os.environ.get("ALIGO_DATA_DIR")
    root = tempfile.mkdtemp(prefix="chailv_ckpt_clean_")
    os.environ["ALIGO_DATA_DIR"] = root
    try:
        store = CheckpointStore()
        store.save("u:s:t:d", {"status": "ok"}, scope="u:s")
        assert clear_session_checkpoints("u", "s") == 1
        assert store.load("u:s:t:d") is None
        print("✓ 会话删除清理入口使用默认存储")
    finally:
        if old is None:
            os.environ.pop("ALIGO_DATA_DIR", None)
        else:
            os.environ["ALIGO_DATA_DIR"] = old
        shutil.rmtree(root, ignore_errors=True)


def test_clear_session_checkpoints_uses_empty_custom_store():
    """空的自定义 store 不能被 `or` 误判为缺省（__len__ 为 0 时为假）。"""
    from utils.execution_checkpoint import clear_session_checkpoints

    class _EmptyStore:
        def __init__(self):
            self.calls = []

        def __len__(self):
            return 0

        def clear_scope(self, scope):
            self.calls.append(scope)
            return 3

    store = _EmptyStore()
    assert clear_session_checkpoints("u1", "s1", store=store) == 3
    assert store.calls == ["u1:s1"]
    print("✓ 清空存储的自定义 store 仍被使用")


def test_orchestration_checkpoint_store_cleans_legacy():
    """编排层检查点用默认存储构造：旧 CWD 目录的过期检查点会被清理。"""
    from agents.orchestration_agent import OrchestrationAgent

    import utils.execution_checkpoint as checkpoint_module

    old_env = os.environ.get("ALIGO_DATA_DIR")
    old_cwd = os.getcwd()
    base = tempfile.mkdtemp(prefix="chailv_ckpt_orch_")
    legacy = Path(base) / "data" / "runtime" / "checkpoints"
    legacy.mkdir(parents=True)
    stale = legacy / f"{hashlib.sha256(b'k').hexdigest()}.json"
    stale.write_text('{"key": "u:s:t:d"}', encoding="utf-8")
    old_ts = time.time() - 7200
    os.utime(stale, (old_ts, old_ts))
    old_package_root = checkpoint_module.package_root
    try:
        checkpoint_module.package_root = lambda: Path(base) / "package"
        os.environ["ALIGO_DATA_DIR"] = str(Path(base) / "newdata")
        os.chdir(base)
        agent = object.__new__(OrchestrationAgent)
        agent._checkpoint_key = "u:s:t:d"
        agent._checkpoint_store = None
        store = asyncio.run(agent._checkpoint_store_for_turn())
        assert store is not None
        assert store.root == Path(base) / "newdata" / "runtime" / "checkpoints", (
            store.root
        )
        assert not stale.exists(), "编排层初始化应清理旧目录的过期检查点"
    finally:
        checkpoint_module.package_root = old_package_root
        os.chdir(old_cwd)
        if old_env is None:
            os.environ.pop("ALIGO_DATA_DIR", None)
        else:
            os.environ["ALIGO_DATA_DIR"] = old_env
        shutil.rmtree(base, ignore_errors=True)
    print("✓ 编排层检查点存储清理旧目录")


def test_default_store_cleans_stale_legacy_checkpoints():
    """默认根只清理旧 CWD 目录中已过 TTL 的检查点，近期文件保留。"""
    import utils.execution_checkpoint as checkpoint_module

    old_env = os.environ.get("ALIGO_DATA_DIR")
    old_cwd = os.getcwd()
    base = tempfile.mkdtemp(prefix="chailv_ckpt_legacy_")
    legacy = Path(base) / "data" / "runtime" / "checkpoints"
    legacy.mkdir(parents=True)
    stale = legacy / f"{hashlib.sha256(b'old').hexdigest()}.json"
    fresh = legacy / f"{hashlib.sha256(b'fresh').hexdigest()}.json"
    stale.write_text('{"key": "u:s:t:d"}', encoding="utf-8")
    fresh.write_text('{"key_hash": "abc"}', encoding="utf-8")
    # 非本模块形态的文件（普通名 / 内容缺键 / 非 dict / 宽匹配的 .tmp）
    # 不能因为「旧目录」这个理由被顺手删掉
    foreign_json = legacy / "notes.json"
    foreign_json.write_text('{"note": "用户自己的文件"}', encoding="utf-8")
    keyless = legacy / f"{hashlib.sha256(b'keyless').hexdigest()}.json"
    keyless.write_text('{"other": 1}', encoding="utf-8")
    non_object = legacy / f"{hashlib.sha256(b'list').hexdigest()}.json"
    non_object.write_text('["not-a-dict"]', encoding="utf-8")
    foreign_tmp = legacy / ".user-notes.txt.tmp"
    foreign_tmp.write_text("user scratch", encoding="utf-8")
    future_tmp = legacy / (
        f".{hashlib.sha256(b'future-tmp').hexdigest()}.json.xyz.tmp"
    )
    future_tmp.write_text('{"key": "u:s:t:d"}', encoding="utf-8")
    fresh_tmp = legacy / (
        f".{hashlib.sha256(b'fresh-tmp').hexdigest()}.json.xyz.tmp"
    )
    fresh_tmp.write_text('{"key": "u:s:t:d"}', encoding="utf-8")
    old_ts = time.time() - 7200
    for path in (foreign_json, keyless, non_object, foreign_tmp):
        os.utime(path, (old_ts, old_ts))
    os.utime(stale, (old_ts, old_ts))
    future_ts = time.time() + 86400
    os.utime(future_tmp, (future_ts, future_ts))
    old_package_root = checkpoint_module.package_root
    try:
        checkpoint_module.package_root = lambda: Path(base) / "package"
        os.environ["ALIGO_DATA_DIR"] = str(Path(base) / "newdata")
        os.chdir(base)
        CheckpointStore()
        assert not stale.exists(), "过期的旧目录检查点应被清理"
        assert fresh.exists(), "TTL 内的旧目录文件不能误删"
        assert not future_tmp.exists(), "未来 mtime 的旧目录临时文件应被清理"
        assert fresh_tmp.exists(), "TTL 内的旧目录临时文件不能误删"
        for path in (foreign_json, keyless, non_object, foreign_tmp):
            assert path.exists(), f"非检查点形态的旧目录文件不能误删：{path.name}"
    finally:
        checkpoint_module.package_root = old_package_root
        os.chdir(old_cwd)
        if old_env is None:
            os.environ.pop("ALIGO_DATA_DIR", None)
        else:
            os.environ["ALIGO_DATA_DIR"] = old_env
        shutil.rmtree(base, ignore_errors=True)
    print("✓ 默认存储清理旧目录过期检查点")


def test_explicit_root_does_not_clean_legacy_checkpoints():
    """显式 root（测试 / 自定义部署）不应触碰 CWD 下的旧目录。"""
    old_cwd = os.getcwd()
    base = tempfile.mkdtemp(prefix="chailv_ckpt_explicit_")
    legacy = Path(base) / "data" / "runtime" / "checkpoints"
    legacy.mkdir(parents=True)
    old = legacy / "old.json"
    old.write_text("{}", encoding="utf-8")
    old_ts = time.time() - 7200
    os.utime(old, (old_ts, old_ts))
    try:
        os.chdir(base)
        CheckpointStore(root=Path(base) / "explicit")
        assert old.exists(), "显式 root 不得清理旧目录"
    finally:
        os.chdir(old_cwd)
        shutil.rmtree(base, ignore_errors=True)
    print("✓ 显式 root 不清理旧目录")


def test_transient_read_error_keeps_checkpoint(monkeypatch):
    """瞬时不可读（Windows 共享冲突）不能当损坏删除：重试应能复用。"""
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"steps": {"a": 1}})
        path = next(_Path(root).glob("*.json"))
        real_read_text = _Path.read_text

        def flaky_read_text(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "被其它进程短暂占用")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(_Path, "read_text", flaky_read_text)
        assert store.load("u1:s1:t1:d") is None
        assert path.exists(), "瞬时读失败不能删除有效检查点"
        monkeypatch.setattr(_Path, "read_text", real_read_text)
        assert store.load("u1:s1:t1:d")["steps"] == {"a": 1}
        print("✓ 瞬时读失败保留检查点，恢复后可复用")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_update_step_does_not_overwrite_unreadable(monkeypatch):
    """瞬时读失败时 update_step 不能把整份状态覆盖成只含当前步骤。

    读失败 ≠ 没有状态：整份覆盖会清空此前已成功写入的步骤，随后重试
    把已完成的子智能体全部重跑（重复模型调用）。
    """
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"steps": {"a": 1}})
        path = next(_Path(root).glob("*.json"))
        real_read_text = _Path.read_text

        def flaky_read_text(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "被其它进程短暂占用")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(_Path, "read_text", flaky_read_text)
        store.update_step("u1:s1:t1:d", "b", {"ok": True})
        monkeypatch.setattr(_Path, "read_text", real_read_text)
        state = store.load("u1:s1:t1:d")
        assert state["steps"] == {"a": 1}, "瞬时读失败不能整份覆盖已保存步骤"
        # 读取恢复后写入正常合并
        store.update_step("u1:s1:t1:d", "b", {"ok": True})
        assert store.load("u1:s1:t1:d")["steps"] == {
            "a": 1,
            "b": {"ok": True},
        }
        print("✓ 瞬时读失败时 update_step 跳过覆盖，恢复后正常合并")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_max_entries_tie_evicts_global_oldest():
    """最大条目数并列时的实际淘汰口径（尽力而为，非绝对保证）。

    每个用户各一条、新用户写入时 counts 全为 1：victim 是全局最旧条目
    的归属——文档承诺已按此修正，行为用用例钉死。
    """
    store, root = _store(max_entries=3)
    try:
        keys = ["alice:s1:t1:d", "bob:s1:t1:d", "carol:s1:t1:d"]
        for key in keys:
            store.save(key, {"status": "ok"})
        # 显式错开 mtime，保证「全局最旧」稳定可断言
        now = time.time()
        for offset, key in enumerate(keys):
            path = Path(root) / f"{hashlib.sha256(key.encode()).hexdigest()}.json"
            ts = now - (len(keys) - offset) * 10
            os.utime(path, (ts, ts))
        store.save("dave:s1:t1:d", {"status": "ok"})
        assert len(store) == 3
        assert store.load("alice:s1:t1:d") is None, "并列时淘汰全局最旧条目"
        for key in keys[1:] + ["dave:s1:t1:d"]:
            assert store.load(key) is not None, key
        print("✓ 条目数并列时淘汰全局最旧（与修正后的文档承诺一致）")
    finally:
        shutil.rmtree(root, ignore_errors=True)



def test_clear_scope_transient_read_error_keeps_other_scope(monkeypatch):
    """会话删除批量读取时，其它作用域文件瞬时不可读不能被顺手删掉。"""
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"}, scope="u1:s1")
        store.save("u1:s2:t1:d", {"status": "ok"}, scope="u1:s2")
        other = store._path("u1:s2:t1:d")
        real_read_text = _Path.read_text

        def flaky_read_text(self, *args, **kwargs):
            if self == other:
                raise PermissionError(13, "被其它进程短暂占用")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(_Path, "read_text", flaky_read_text)
        assert store.clear_scope("u1:s1") == 1
        assert other.exists(), "其它作用域的检查点不能因读失败被删"
        monkeypatch.setattr(_Path, "read_text", real_read_text)
        assert store.load("u1:s2:t1:d")["status"] == "ok"
        print("✓ 按作用域清理不误删瞬时不可读的其它检查点")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_clear_scope_unlink_failure_logs_warning(monkeypatch, caplog):
    """单文件 unlink 失败不再静默：重试一次后记 WARNING（只回显哈希键），
    删除成功后再次清理可恢复；其它作用域不受影响。"""
    import logging
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"}, scope="u1:s1")
        store.save("u1:s1:t2:d", {"status": "ok"}, scope="u1:s1")
        store.save("u1:s2:t1:d", {"status": "ok"}, scope="u1:s2")
        stuck = store._path("u1:s2:t1:d")
        real_unlink = _Path.unlink

        def failing_unlink(self, *args, **kwargs):
            if self == stuck:
                raise PermissionError(13, "被其它进程占用")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(_Path, "unlink", failing_unlink)
        start = len(caplog.records)
        with caplog.at_level(
            logging.WARNING, logger="utils.execution_checkpoint"
        ):
            removed = store.clear_scope("u1:s2")
        assert removed == 0
        assert stuck.exists()
        warnings = [
            record
            for record in caplog.records[start:]
            if record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        message = warnings[0].getMessage()
        assert stuck.name in message
        assert "u1:s2" not in message, "不能回显作用域明文"
        monkeypatch.setattr(_Path, "unlink", real_unlink)
        assert store.clear_scope("u1:s2") == 1
        assert not stuck.exists()
        print("✓ 检查点按作用域清理失败记 WARNING 且可恢复")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_clear_key_unlink_failure_logs_warning(monkeypatch, caplog):
    """单键清理失败不抛出，但必须留下含哈希文件名的 WARNING。"""
    import logging
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"})
        path = store._path("u1:s1:t1:d")

        def failing_unlink(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "被其它进程占用")
            raise AssertionError("unexpected unlink")

        monkeypatch.setattr(_Path, "unlink", failing_unlink)
        start = len(caplog.records)
        with caplog.at_level(
            logging.WARNING, logger="utils.execution_checkpoint"
        ):
            store.clear("u1:s1:t1:d")
        assert path.exists()
        warnings = [
            record
            for record in caplog.records[start:]
            if record.levelno == logging.WARNING
        ]
        assert len(warnings) == 1
        assert path.name in warnings[0].getMessage()
        print("✓ 检查点单键清理失败记 WARNING 且不抛出")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_clear_scope_file_not_found_not_warned(monkeypatch, caplog):
    """并发删除方已删文件（FileNotFoundError）视为目标达成，不报警。"""
    import logging
    from pathlib import Path as _Path

    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "ok"}, scope="u1:s1")
        path = store._path("u1:s1:t1:d")
        real_unlink = _Path.unlink

        def missing_unlink(self, *args, **kwargs):
            if self == path:
                raise FileNotFoundError(2, "已被其它实例删除")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(_Path, "unlink", missing_unlink)
        start = len(caplog.records)
        with caplog.at_level(
            logging.WARNING, logger="utils.execution_checkpoint"
        ):
            assert store.clear_scope("u1:s1") == 0
        assert not [
            record
            for record in caplog.records[start:]
            if record.levelno == logging.WARNING
        ]
        print("✓ 检查点并发已删不误报失败")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_turn_checkpoint_key_and_clear_turn_checkpoint():
    """轮次键只删目标轮次，同 scope 的其它轮次检查点保留。"""
    from utils.execution_checkpoint import (
        clear_turn_checkpoint,
        turn_checkpoint_key,
    )

    store, root = _store()
    try:
        key = turn_checkpoint_key("u1", "s1", "t1", "问题")
        expected = (
            "u1:s1:t1:"
            + hashlib.sha256("问题".encode("utf-8")).hexdigest()[:16]
        )
        assert key == expected
        other = turn_checkpoint_key("u1", "s1", "t2", "问题")
        store.save(key, {"status": "running"}, scope="u1:s1")
        store.save(other, {"status": "running"}, scope="u1:s1")
        assert clear_turn_checkpoint(
            "u1", "s1", "t1", "问题", store=store
        )
        assert store.load(key) is None
        assert store.load(other) is not None
        # 已不存在时是 no-op，不抛异常
        assert clear_turn_checkpoint(
            "u1", "s1", "t1", "问题", store=store
        )
        print("✓ 轮次检查点精确清理")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_unlink_if_unchanged_respects_replaced_file():
    """stat 与 unlink 之间被另一实例 os.replace 的新文件不能被删。"""
    store, root = _store()
    try:
        store.save("u1:s1:t1:d", {"status": "old"})
        path = store._path("u1:s1:t1:d")
        stat_result = path.stat()
        # 模拟另一实例在 stat 之后提交了新检查点
        path.write_text('{"status": "new"}', encoding="utf-8")
        os.utime(path, (time.time() - 5, time.time() - 5))
        assert store._unlink_if_unchanged(path, stat_result) is False
        assert path.exists() and "new" in path.read_text(encoding="utf-8")
        # 未变化时照常删除
        stat_result = path.stat()
        assert store._unlink_if_unchanged(path, stat_result) is True
        assert not path.exists()
        print("✓ 复核身份后才删除检查点")
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_transient_read_logged_once_and_scope_hashed(monkeypatch):
    """瞬时读失败要可见且不刷屏；写路径告警带 scope 哈希、不落原始键。"""
    import logging

    store, root = _store()
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("utils.execution_checkpoint")
    handler = _Collect()
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(logging.INFO)
    try:
        store.save("u1:s1:t1:d", {"steps": {"a": 1}})
        path = store._path("u1:s1:t1:d")
        real_read_text = Path.read_text

        def flaky_read_text(self, *args, **kwargs):
            if self == path:
                raise PermissionError(13, "被其它进程短暂占用")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)
        assert store.load("u1:s1:t1:d") is None
        assert store.load("u1:s1:t1:d") is None  # 同一文件不重复记录
        infos = [r for r in records if r.levelno == logging.INFO]
        assert len(infos) == 1, [r.getMessage() for r in infos]
        assert "已保存的子步骤可能重跑" in infos[0].getMessage()

        records.clear()
        store.update_step("u1:s1:t1:d", "b", {"x": 1}, scope="u1:s1")
        warnings = [r for r in records if r.levelno == logging.WARNING]
        assert len(warnings) == 1, [r.getMessage() for r in warnings]
        message = warnings[0].getMessage()
        assert hashlib.sha256("u1:s1".encode("utf-8")).hexdigest()[:16] in message
        assert "u1:s1" not in message, "原始 user:session 键不能进日志"
        monkeypatch.setattr(Path, "read_text", real_read_text)
        assert store.load("u1:s1:t1:d")["steps"] == {"a": 1}
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
        shutil.rmtree(root, ignore_errors=True)
    print("✓ 瞬时读失败 INFO 只记一次；写告警带 scope 哈希")


def test_corrupted_read_does_not_delete_replaced_file(monkeypatch):
    """解析失败后的清理按 stat 身份复核：并发实例刚替换的新文件不能被删。

    读取与 unlink 之间另一实例可能已用 os.replace 提交新检查点；裸
    unlink 会删掉那份新鲜条目，重试因此重跑已完成的子智能体。
    """
    store, root = _store()
    try:
        store.save("k", {"status": "ok"})
        path = store._path("k")
        path.write_text("{not-json", encoding="utf-8")
        real_read_text = Path.read_text
        state = {"replaced": False}

        def race_read_text(self, *args, **kwargs):
            text = real_read_text(self, *args, **kwargs)
            if self == path and not state["replaced"]:
                state["replaced"] = True
                temp = path.with_name(path.name + ".fresh")
                temp.write_text(
                    json.dumps({"status": "fresh"}), encoding="utf-8"
                )
                os.replace(temp, path)
            return text

        monkeypatch.setattr(Path, "read_text", race_read_text)
        assert store.load("k") is None
        monkeypatch.setattr(Path, "read_text", real_read_text)
        assert path.exists(), "并发实例刚提交的新检查点不能被损坏清理误删"
        assert (
            json.loads(real_read_text(path, encoding="utf-8"))["status"]
            == "fresh"
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ 损坏清理按 stat 身份复核，不误删并发替换的新文件")


def test_prune_does_not_cache_transiently_unreadable_owner(monkeypatch):
    """瞬时不可读的检查点不写入归属缓存：恢复可读后重新解析真实归属。

    把一次 Windows 共享冲突永久缓存成「共享桶」，会让按用户公平淘汰
    误算受害者，淘汰另一用户在途回合的检查点。
    """
    store, root = _store(max_entries=10)
    try:
        store.save("alice:s1:t:d", {"status": "ok"})
        store.save("alice:s2:t:d", {"status": "ok"})
        time.sleep(0.02)
        store.save("bob:s1:t:d", {"status": "ok"})
        bob_path = store._path("bob:s1:t:d")
        real_read_text = Path.read_text

        def failing_read_text(self, *args, **kwargs):
            if self == bob_path:
                raise PermissionError(13, "被其它进程短暂占用")
            return real_read_text(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", failing_read_text)
            cold = CheckpointStore(root=root, max_entries=2)
        assert bob_path.exists()
        assert cold._owner_cache.get(bob_path.name) is None, (
            "瞬时不可读不能永久缓存为空归属"
        )
        # 补两条 carol：下一次裁剪的受害者是 carol，bob 得以重新读取归属
        store.save("carol:s1:t:d", {"status": "ok"})
        store.save("carol:s2:t:d", {"status": "ok"})
        hydrated = CheckpointStore(root=root, max_entries=2)
        assert hydrated._owner_cache.get(bob_path.name) == hydrated._digest("bob")
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ 瞬时不可读的归属不被永久缓存，恢复后重新解析")


def test_lock_wait_timeout_degrades_instead_of_blocking(monkeypatch):
    """持锁线程卡死（如 fsync / 慢盘）时，后继检查点 I/O 必须在有界等待
    后失败而不是无限排队；调用方已把失败按「检查点不可用」既有的宽泛
    捕获处理（丢一步 / 重跑 / 等 TTL）。"""
    import pytest as _pytest

    store = CheckpointStore(root=tempfile.mkdtemp(prefix="chailv_ckpt_lock_"))
    monkeypatch.setattr(
        "utils.execution_checkpoint.LOCK_WAIT_TIMEOUT_SEC", 0.1
    )
    holder_ready = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with store._lock:
            holder_ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert holder_ready.wait(2)
        started = time.monotonic()
        with _pytest.raises(TimeoutError):
            store.load("blocked-key")
        assert time.monotonic() - started < 3, "有界等待应远小于默认超时"
    finally:
        release.set()
        holder.join(2)
    store.save("after", {"steps": {"s": 1}})
    loaded = store.load("after")
    assert loaded is not None and loaded["steps"] == {"s": 1}
    print("✓ 检查点锁有界等待后按不可用降级")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_save_load_roundtrip_and_step_merge()
    test_ttl_expiry_removes_file()
    test_future_mtime_ttl_still_expires()
    test_corrupted_file_is_cleaned()
    test_undecodable_file_is_cleaned()
    test_deeply_nested_file_is_cleaned()
    test_prune_survives_undecodable_file()
    test_clear_scope_survives_undecodable_file()
    test_is_checkpoint_payload_rejects_deep_nesting()
    test_max_entries_prunes_oldest()
    test_max_entries_prunes_per_owner()
    test_max_entries_tie_evicts_global_oldest()
    test_key_is_hashed_on_disk()
    test_raw_key_not_written_to_disk()
    test_default_root_follows_data_dir()
    test_default_root_is_owner_only()
    test_init_prunes_expired_and_stale_temp()
    test_init_prunes_future_mtime_temp_files()
    test_clear_scope_removes_only_matching_session()
    test_clear_session_checkpoints_uses_default_store()
    test_clear_session_checkpoints_uses_empty_custom_store()
    test_update_step_serializes_across_store_instances()
    test_orchestration_checkpoint_store_cleans_legacy()
    test_default_store_cleans_stale_legacy_checkpoints()
    test_explicit_root_does_not_clean_legacy_checkpoints()
    test_turn_checkpoint_key_and_clear_turn_checkpoint()
    test_unlink_if_unchanged_respects_replaced_file()
    _mp = __import__("pytest").MonkeyPatch()
    try:
        test_lock_wait_timeout_degrades_instead_of_blocking(_mp)
    finally:
        _mp.undo()
    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    try:
        test_transient_read_error_keeps_checkpoint(mp)
    finally:
        mp.undo()
    mp = _pytest.MonkeyPatch()
    try:
        test_update_step_does_not_overwrite_unreadable(mp)
    finally:
        mp.undo()
    mp = _pytest.MonkeyPatch()
    try:
        test_clear_scope_transient_read_error_keeps_other_scope(mp)
    finally:
        mp.undo()
    mp = _pytest.MonkeyPatch()
    try:
        test_transient_read_logged_once_and_scope_hashed(mp)
    finally:
        mp.undo()
    mp = _pytest.MonkeyPatch()
    try:
        test_corrupted_read_does_not_delete_replaced_file(mp)
    finally:
        mp.undo()
    mp = _pytest.MonkeyPatch()
    try:
        test_prune_does_not_cache_transiently_unreadable_owner(mp)
    finally:
        mp.undo()
    # caplog 用例用共享替身真实执行：清理失败告警不能跳过（假绿）
    import _caplog_shim

    _shim = _caplog_shim.CaplogShim()
    try:
        mp = _pytest.MonkeyPatch()
        try:
            test_clear_scope_unlink_failure_logs_warning(mp, _shim)
        finally:
            mp.undo()
        mp = _pytest.MonkeyPatch()
        try:
            test_clear_key_unlink_failure_logs_warning(mp, _shim)
        finally:
            mp.undo()
        mp = _pytest.MonkeyPatch()
        try:
            test_clear_scope_file_not_found_not_warned(mp, _shim)
        finally:
            mp.undo()
    finally:
        _shim.close()
    print("\n全部通过")
