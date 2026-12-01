"""跨进程会话缓存版本键（aligo:sessver）单元测试。

覆盖：键不存在按 "0"、导入后推进版本、Redis 故障退回 None 且进入
操作级冷却、恢复后重新读取。

运行：python tests/test_session_cache_version.py
"""
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from context import storage as storage_module


class _FakeRedis:
    """最小 Redis 替身：只实现会话版本用到的 GET / EVAL（INCR+SET+EXPIRE）。"""

    def __init__(self):
        self.data: dict[str, str] = {}
        self.eval_calls: list[tuple[str, str, str]] = []

    def get(self, key):
        return self.data.get(key)

    def eval(self, script, numkeys, *keys_and_args):
        key = keys_and_args[0]
        ttl = keys_and_args[1]
        seed = keys_and_args[2]
        value = int(self.data.get(key, "0")) + 1
        self.data[key] = seed if value == 1 else str(value)
        self.eval_calls.append((key, ttl, seed))
        return 1


class _BrokenRedis:
    def __init__(self):
        self.get_calls = 0
        self.eval_calls = 0

    def get(self, key):
        self.get_calls += 1
        raise ConnectionError("redis down")

    def eval(self, script, numkeys, *keys_and_args):
        self.eval_calls += 1
        raise ConnectionError("redis down")


def _with_redis(monkeypatch, client):
    # 冷却状态跨用例共享：每个用例从干净的冷却状态开始
    storage_module.reset_session_version_failure()
    monkeypatch.setattr(
        storage_module, "get_shared_redis_client", lambda *a, **k: client
    )


def test_missing_key_reads_as_zero(monkeypatch):
    """版本键不存在按 "0" 处理（与首次导入前一致），不是「读取失败」。"""
    client = _FakeRedis()
    _with_redis(monkeypatch, client)
    assert storage_module.read_session_cache_version("u1") == "0"


def test_bump_increments_and_sets_ttl(monkeypatch):
    """推进版本用单脚本 INCR+SET 种子+EXPIRE：键格式与 TTL 固定，读侧立即可见。"""
    client = _FakeRedis()
    _with_redis(monkeypatch, client)
    assert storage_module.bump_session_cache_version("u1") is True
    key, ttl, seed = client.eval_calls[0]
    assert key == "aligo:sessver:u1"
    assert ttl == str(storage_module._SESSION_VERSION_TTL_SEC)
    # 新键不能恒从 "1" 起：24h 过期重建后与旧缓存 "1"/"2" 撞车会把
    # 「已失效」误判为未变；种子取毫秒时间戳
    assert seed.isdigit() and len(seed) >= 12
    assert storage_module.read_session_cache_version("u1") == seed
    assert storage_module.bump_session_cache_version("u1") is True
    assert storage_module.read_session_cache_version("u1") == str(
        int(seed) + 1
    )


def test_session_scoped_version_isolated_from_user_level(monkeypatch):
    """会话级版本与会话隔离：推进 s1 不影响 s2 / 用户级版本。"""
    client = _FakeRedis()
    _with_redis(monkeypatch, client)
    assert storage_module.read_session_cache_version(
        "u1", session_id="s1"
    ) == "0"
    assert (
        storage_module.bump_session_cache_version(
            "u1", session_id="s1"
        )
        is True
    )
    s1 = storage_module.read_session_cache_version("u1", session_id="s1")
    assert s1 != "0"
    assert (
        storage_module.read_session_cache_version("u1", session_id="s2")
        == "0"
    )
    assert storage_module.read_session_cache_version("u1") == "0"


def test_redis_failure_returns_none_and_cools_down(monkeypatch):
    """Redis 故障：读取返回 None（退回进程内指纹），冷却期内不再打 Redis。"""
    client = _BrokenRedis()
    _with_redis(monkeypatch, client)
    assert storage_module.read_session_cache_version("u1") is None
    calls_after_failure = client.get_calls
    assert calls_after_failure == 1
    assert storage_module.read_session_cache_version("u1") is None
    assert client.get_calls == calls_after_failure, "冷却期内不应再次访问 Redis"
    # 推进版本同样失败但不抛异常，进入冷却
    assert storage_module.bump_session_cache_version("u1") is False
    # 复位后重新尝试
    storage_module.reset_session_version_failure()
    assert storage_module.read_session_cache_version("u1") is None
    assert client.get_calls == calls_after_failure + 1


def test_force_bump_bypasses_failure_cooldown(monkeypatch):
    """force=True 跳过 60 秒故障冷却真实尝试一次（删除 / 导入关键路径）。"""
    storage_module.reset_session_version_failure()
    good = _FakeRedis()
    broken = _BrokenRedis()
    state = {"broken": True}

    def factory(force=False, **kwargs):
        return broken if state["broken"] else good

    monkeypatch.setattr(storage_module, "get_shared_redis_client", factory)
    assert storage_module.read_session_cache_version("u1") is None
    # 冷却期内非 force 直接短路；force 仍真实尝试
    assert storage_module.bump_session_cache_version("u1") is False
    state["broken"] = False
    assert (
        storage_module.bump_session_cache_version("u1", force=True) is True
    )
    assert good.eval_calls


def test_no_redis_configured_returns_none(monkeypatch):
    """未配置 Redis：读取返回 None，推进返回 False，不报错。"""
    storage_module.reset_session_version_failure()
    monkeypatch.setattr(
        storage_module, "get_shared_redis_client", lambda *a, **k: None
    )
    assert storage_module.read_session_cache_version("u1") is None
    assert storage_module.bump_session_cache_version("u1") is False
