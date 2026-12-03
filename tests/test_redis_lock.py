"""
Redis 互斥锁测试

- 不依赖 Redis：客户端故障时回退进程内锁；
- 需要真实 Redis：两个 DistributedLock 实例共享同一把锁（模拟两个 Web 实例）。

运行：
    TEST_REDIS_URL=redis://localhost:6379/0 pytest tests/test_redis_lock.py -q
"""
import os
import sys
import threading
import time
import uuid

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.redis_lock import DistributedLock

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")


class _BrokenRedis:
    def set(self, *args, **kwargs):
        raise ConnectionError("redis down")

    def eval(self, *args, **kwargs):
        raise ConnectionError("redis down")


class _FlakyRedis:
    """可切换故障的假客户端：模拟 SET NX / DEL / EXPIRE。"""

    def __init__(self):
        self.fail = False
        self.store: dict[str, str] = {}
        self.eval_scripts: list[str] = []

    def set(self, key, value, nx=False, ex=None):
        if self.fail:
            raise ConnectionError("redis blip")
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        self.eval_scripts.append(script)
        if self.fail:
            raise ConnectionError("redis blip")
        if self.store.get(key) != args[0]:
            return 0
        if "DEL" in script:
            del self.store[key]
            return 1
        if "EXPIRE" in script:
            return 1
        # 归属复核脚本（只读 GET 比对）
        return 1


class _ApplyThenTimeout:
    """SET 已在服务端生效但客户端等到超时。"""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            # 真实 Redis 的 SET NX 在键存在时返回 False，不覆盖、不抛超时
            return False
        self.store[key] = value
        raise TimeoutError("set response timeout")

    def eval(self, script, numkeys, key, *args):
        if self.store.get(key) == args[0]:
            del self.store[key]
            return 1
        return 0


class _ApplyThenRenewRedis:
    """SET 已在服务端生效但响应超时；续期脚本按 token 校验后返回成功。"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.renew_ok = 0

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            # 真实 Redis 的 SET NX 在键存在时返回 False，不覆盖、不抛超时
            return False
        self.store[key] = value
        raise TimeoutError("set response timeout")

    def eval(self, script, numkeys, key, *args):
        if self.store.get(key) != args[0]:
            return 0
        if "DEL" in script:
            del self.store[key]
            return 1
        if "EXPIRE" in script:
            self.renew_ok += 1
            return 1
        return 0


def test_factory_failure_falls_back_to_local():
    """客户端工厂自身失败：本次回退进程内锁，degraded 标记为 True。"""
    from utils.redis_lock import _LOCAL_TOKEN

    def boom():
        raise RuntimeError("factory down")

    lock = DistributedLock(None, "aligo:test:factory", ttl_sec=5, client_factory=boom)
    token = lock.acquire()
    assert token == _LOCAL_TOKEN
    assert lock.degraded is True
    assert lock.acquire() is None, "回退锁同样互斥"
    lock.release(token)
    again = lock.acquire()
    assert again == _LOCAL_TOKEN
    lock.release(again)
    print("✓ 客户端工厂失败回退进程内锁")


def test_contended_redis_lock_releases_local():
    """Redis 键已被其它实例占用：返回 None，且不占着进程内锁。"""

    class _Held:
        def set(self, *args, **kwargs):
            return False

        def eval(self, *args, **kwargs):
            return 0

    lock = DistributedLock(_Held(), "aligo:test:held", ttl_sec=5)
    assert lock.acquire() is None
    assert lock.degraded is False
    assert lock._local.locked() is False, "未拿到共享锁时必须归还进程内锁"
    print("✓ 共享锁被占用时归还进程内锁")


def test_release_none_and_local_token():
    """release(None) 是 no-op；本地回退 token 释放后本地锁可再次获取。"""
    from utils.redis_lock import _LOCAL_TOKEN

    lock = DistributedLock(None, "aligo:test:local-release", ttl_sec=5)
    lock.release(None)
    token = lock.acquire()
    assert token == _LOCAL_TOKEN
    lock.release(token)
    again = lock.acquire()
    assert again == _LOCAL_TOKEN, "释放后必须能再次获取"
    lock.release(again)
    print("✓ release(None) 与本地 token 释放")


def test_fallback_when_redis_unavailable():
    lock = DistributedLock(_BrokenRedis(), "aligo:test:fallback", ttl_sec=30)
    token = lock.acquire()
    assert token
    assert lock.acquire() is None, "回退锁也应互斥"
    lock.release(token)
    again = lock.acquire()
    assert again
    lock.release(again)
    print("✓ Redis 故障回退进程内互斥锁")


def test_local_mutex_blocks_even_if_redis_errors():
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:mixed", ttl_sec=30)
    first = lock.acquire()
    assert first and first != "__local__"

    client.fail = True
    assert lock.acquire() is None, "同进程已持有锁时必须拒绝，即使 Redis 抖动"

    client.fail = False
    lock.release(first)
    print("✓ Redis 抖动时同进程仍互斥")


def test_redis_path_recovers_after_transient_failure():
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:recover", ttl_sec=30)

    client.fail = True
    token = lock.acquire()
    assert token and token != "__local__"
    assert lock.degraded is True
    lock.release(token)

    client.fail = False
    token2 = lock.acquire()
    assert token2 and token2 != "__local__"
    assert lock.degraded is False, "Redis 恢复后应重新走共享锁"
    lock.release(token2)
    assert "aligo:test:recover" not in client.store
    print("✓ 瞬时故障后恢复 Redis 共享锁")


def test_release_cleans_key_after_set_timeout():
    client = _ApplyThenTimeout()
    lock = DistributedLock(client, "aligo:test:ambiguous", ttl_sec=30)
    token = lock.acquire()
    assert token and token != "__local__"
    assert "aligo:test:ambiguous" in client.store, "SET 可能已在服务端生效"
    # SET 抛异常但可能已生效：必须启动心跳，否则长任务超过 TTL 后共享锁
    # 静默过期且 lost 永远为 False
    assert lock._heartbeat_thread is not None, "异常路径也要启动续期"

    lock.release(token)
    assert "aligo:test:ambiguous" not in client.store, "释放应尽力清理已生效的锁键"
    print("✓ SET 超时后释放仍清理锁键")


def test_heartbeat_renews_lock_ttl():
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:renew", ttl_sec=1)

    renew_times = []
    real_eval = client.eval

    def timed_eval(script, *args, **kwargs):
        if "EXPIRE" in script or "expire" in script.lower():
            renew_times.append(time.monotonic())
        return real_eval(script, *args, **kwargs)

    client.eval = timed_eval
    acquired_at = time.monotonic()
    token = lock.acquire()
    assert token

    time.sleep(1.5)
    assert renew_times, "持有期间应续期"
    # 首次续期必须发生在 TTL 到期之前——「锁过期后才续期」的变异会在此失败
    first_gap = renew_times[0] - acquired_at
    assert first_gap < 1.0, f"首次续期应早于 TTL（实际 {first_gap:.2f}s）"
    assert lock.lost is False, "正常续期期间锁不应被标记丢失"

    lock.release(token)
    assert "aligo:test:renew" not in client.store
    print("✓ 长任务持有期间在 TTL 到期前自动续期")


@pytest.mark.skipif(not TEST_REDIS_URL, reason="未设置 TEST_REDIS_URL")
def test_cross_instance_lock():
    import redis

    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    client.ping()
    key = f"aligo:test:eval-lock:{uuid.uuid4().hex[:8]}"
    try:
        first = DistributedLock(client, key, ttl_sec=30)
        second = DistributedLock(client, key, ttl_sec=30)

        token = first.acquire()
        assert token
        assert second.acquire() is None, "另一个实例应看到同一个锁"

        first.release(token)
        other = second.acquire()
        assert other, "释放后另一个实例应能加锁"
        second.release(other)
        print("✓ 两个实例通过 Redis 共享互斥锁")
    finally:
        client.delete(key)


class _LostLockRedis:
    """续期时锁已过期并被其它实例拿走（EXPIRE 返回 0）。"""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        if "DEL" in script:
            self.store.pop(key, None)
            return 1
        if "EXPIRE" in script:
            return 0
        return 0


def test_heartbeat_detects_lost_lock():
    """续期发现锁已被别人拿走时必须置 lost，不能继续假定自己独占。"""
    client = _LostLockRedis()
    lock = DistributedLock(client, "aligo:test:lost", ttl_sec=1)
    token = lock.acquire()
    assert token
    assert lock.lost is False

    time.sleep(1.5)
    assert lock.lost is True, "续期失败（锁已失效）应标记 lost"
    lock.release(token)
    print("✓ 续期失败时标记锁已丢失")


class _StalledRenewRedis:
    """第一次续期被卡住（模拟释放时仍在途的旧续期），之后续期正常。"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.renew_calls = 0
        self.renew_entered = threading.Event()
        self.finish_renew = threading.Event()

    def set(self, key, value, nx=False, ex=None):
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        if "EXPIRE" in script:
            self.renew_calls += 1
            if self.renew_calls == 1:
                self.renew_entered.set()
                self.finish_renew.wait(timeout=10)
                return 0
            return 1
        if "DEL" in script:
            self.store.pop(key, None)
            return 1
        return 0


def test_stale_renewal_does_not_mark_new_hold_lost():
    """释放时卡住的旧续期返回 0，不能把重新加锁后的新持有点标记为 lost。"""
    client = _StalledRenewRedis()
    lock = DistributedLock(client, "aligo:test:stale-renew", ttl_sec=1)
    first = lock.acquire()
    assert first
    assert client.renew_entered.wait(timeout=5), "续期线程应启动"

    lock.release(first)  # join 超时后返回，本地锁释放
    second = lock.acquire()
    assert second and second != first
    assert lock.lost is False

    client.finish_renew.set()  # 旧续期此刻才返回 0
    time.sleep(0.3)
    assert lock.lost is False, "旧续期不能污染新的持有"
    lock.release(second)
    print("✓ 旧续期返回 0 不污染新的持有点")


class _OutageRenewRedis:
    """SET 成功后续期一直抛异常（Redis 断连，无法用「返回 0」发现易主）。"""

    def __init__(self):
        self.store: dict[str, str] = {}

    def set(self, key, value, nx=False, ex=None):
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        if "EXPIRE" in script:
            raise ConnectionError("redis down")
        if "DEL" in script:
            self.store.pop(key, None)
            return 1
        return 0


def test_heartbeat_marks_lost_after_renew_outage():
    """续期连续失败超过 TTL：键必然已过期，保守标记互斥丢失。"""
    client = _OutageRenewRedis()
    lock = DistributedLock(client, "aligo:test:outage", ttl_sec=1)
    token = lock.acquire()
    assert token
    assert lock.lost is False

    time.sleep(1.6)
    assert lock.lost is True, "连续续期失败超过 TTL 应标记 lost"
    lock.release(token)
    print("✓ 续期持续失败超过 TTL 时标记锁已丢失")


class _TransientOutageRedis:
    """第一次续期抛异常（瞬时抖动），之后恢复正常。"""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.renew_calls = 0

    def set(self, key, value, nx=False, ex=None):
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        if "EXPIRE" in script:
            self.renew_calls += 1
            if self.renew_calls == 1:
                raise ConnectionError("redis blip")
            return 1
        if "DEL" in script:
            self.store.pop(key, None)
            return 1
        return 0


def test_transient_renew_failure_keeps_lock():
    """一次续期抖动（未超过 TTL）不标记丢失，恢复后续期继续生效。"""
    client = _TransientOutageRedis()
    lock = DistributedLock(client, "aligo:test:blip", ttl_sec=3)
    token = lock.acquire()
    assert token

    time.sleep(2.4)  # t≈1.0 第一次续期抖动，t≈2.0 恢复成功
    assert client.renew_calls >= 2
    assert lock.lost is False, "TTL 内的续期抖动不能标记丢失"
    lock.release(token)
    print("✓ 瞬时续期抖动不标记丢失")



def test_heartbeat_start_failure_rolls_back(monkeypatch):
    """心跳线程起不来时回滚：不留「本地锁已持有但调用方拿不到 token」的半状态。"""
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:hb-start-fail", ttl_sec=30)

    def boom(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", boom)
    with pytest.raises(RuntimeError):
        lock.acquire()
    assert lock._local.locked() is False, "acquire 失败必须归还进程内锁"
    assert "aligo:test:hb-start-fail" not in client.store, "已生效的键要尽力清理"
    assert lock._heartbeat_thread is None, "半状态的心跳登记也要清掉"

    monkeypatch.undo()
    token = lock.acquire()
    assert token, "回滚后必须能再次加锁（不能永久占住本地互斥）"
    lock.release(token)
    print("✓ 心跳线程启动失败时回滚本地锁与键")


def test_heartbeat_start_failure_on_degraded_path_rolls_back(monkeypatch):
    """SET 超时但可能已生效的降级路径：启动心跳失败同样回滚并清理键。"""
    client = _ApplyThenTimeout()
    lock = DistributedLock(client, "aligo:test:hb-start-fail-degraded", ttl_sec=30)

    def boom(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", boom)
    with pytest.raises(RuntimeError):
        lock.acquire()
    assert lock._local.locked() is False
    assert "aligo:test:hb-start-fail-degraded" not in client.store
    print("✓ 降级路径心跳启动失败回滚")


def test_set_timeout_degraded_clears_after_successful_renew():
    """续期成功证明本实例确实持有共享键：SET 超时置位的 degraded 应解除。"""
    client = _ApplyThenRenewRedis()
    lock = DistributedLock(client, "aligo:test:ambiguous-renew", ttl_sec=1)
    token = lock.acquire()
    assert token and token != "__local__"
    assert lock.degraded is True, "SET 超时先按降级处理"

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and client.renew_ok == 0:
        time.sleep(0.05)
    assert client.renew_ok >= 1, "持有期间应续期成功"
    time.sleep(0.05)
    assert lock.lost is False
    assert lock.degraded is False, "续期成功应解除降级判定（评测结果不被误标并发）"

    lock.release(token)
    assert "aligo:test:ambiguous-renew" not in client.store
    print("✓ SET 超时后成功续期解除降级标记")


class _ReleaseFailsRedis:
    """SET NX 语义真实，可让 release 的 CAS DEL 连续失败（模拟 Redis 抖动）。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.release_failures = 0

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    def eval(self, script, numkeys, key, *args):
        if "DEL" in script:
            if self.release_failures > 0:
                self.release_failures -= 1
                raise ConnectionError("redis blip")
            if self.store.get(key) == args[0]:
                del self.store[key]
                return 1
            return 0
        if "EXPIRE" in script:
            return 1 if self.store.get(key) == args[0] else 0
        return 1 if self.store.get(key) == args[0] else 0


def test_release_failure_then_reacquire_cleans_own_residual_key():
    """release 的 CAS DEL 失败后，本实例下次加锁应先清掉自己的残留键。

    否则键要等 TTL（最长约 5 分钟）自然过期，期间评测端点一直误报
    「已有检索评测在运行」。
    """
    client = _ReleaseFailsRedis()
    key = "aligo:test:stale-release"
    lock = DistributedLock(client, key, ttl_sec=30)
    first = lock.acquire()
    assert first and first != "__local__"

    client.release_failures = 1
    lock.release(first)
    assert client.store.get(key) == first, "释放失败时键应残留至 TTL"
    assert lock._local.locked() is False, "本地互斥必须归还"

    second = lock.acquire()
    assert second and second != "__local__", (
        "本实例应清理自己的残留键后重新加锁，而不是等 TTL"
    )
    assert client.store.get(key) == second
    assert lock.degraded is False
    lock.release(second)
    assert key not in client.store
    print("✓ 释放失败后的残留键由本实例下一次加锁清理")


def test_residual_token_does_not_delete_other_instance_key():
    """残留 token 已不匹配（键被其它实例取得）时不得删除他人的锁。"""
    client = _ReleaseFailsRedis()
    key = "aligo:test:stale-other"
    lock = DistributedLock(client, key, ttl_sec=30)
    first = lock.acquire()
    client.release_failures = 1
    lock.release(first)

    client.store[key] = "another-instance"
    assert lock.acquire() is None, "他人持有时必须返回 None"
    assert client.store[key] == "another-instance", "不得误删其它实例的锁"
    assert lock._local.locked() is False
    assert lock._stale_release_token is None, "已失效的待清理 token 应被丢弃"
    print("✓ 残留 token 失效时不误删他人的锁")


def test_verify_owned_detects_takeover():
    """收尾复核发现锁已被他人取得时置 lost，且释放不误删他人键。"""
    client = _FlakyRedis()
    key = "aligo:test:verify"
    lock = DistributedLock(client, key, ttl_sec=300)
    token = lock.acquire()
    assert token
    assert lock.verify_owned(token) is True

    client.store[key] = "other-instance"
    assert lock.verify_owned(token) is False
    assert lock.lost is True
    lock.release(token)
    assert client.store[key] == "other-instance"
    print("✓ 收尾复核检测锁被他人取得")


def test_verify_owned_unreachable_keeps_lost_state():
    """复核时 Redis 不可达：无法判断，不得误置 lost。"""
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:verify-down", ttl_sec=300)
    token = lock.acquire()
    assert token
    client.fail = True
    assert lock.verify_owned(token) is None
    assert lock.lost is False
    client.fail = False
    lock.release(token)
    print("✓ 复核不可达时维持既有 lost 状态")


def test_verify_owned_local_token_is_true():
    """进程内回退锁（未配置 Redis）的复核恒为 True。"""
    from utils.redis_lock import _LOCAL_TOKEN

    lock = DistributedLock(None, "aligo:test:verify-local", ttl_sec=30)
    token = lock.acquire()
    assert token == _LOCAL_TOKEN
    assert lock.verify_owned(token) is True
    lock.release(token)
    print("✓ 本地回退锁的归属复核恒为真")


def test_stale_token_release_keeps_new_holder():
    """迟到 / 重复释放旧 token 不能停掉新持有的心跳或放开进程内互斥。"""
    client = _FlakyRedis()
    lock = DistributedLock(client, "aligo:test:stale-release", ttl_sec=30)
    token1 = lock.acquire()
    assert token1 and token1 not in (None, "__local__")
    lock.release(token1)
    token2 = lock.acquire()
    assert token2 and token2 != token1
    try:
        # 旧 token 的迟到释放：只应尝试清理旧键（CAS 不命中），不得拆除
        # 新持有者的心跳续期，也不得放开新持有者的进程内互斥
        lock.release(token1)
        assert client.store.get("aligo:test:stale-release") == token2
        assert lock._heartbeat_thread is not None, "新持有的心跳被停掉"
        assert lock._heartbeat_thread.is_alive()
        assert lock._local.locked(), "新持有的进程内互斥被放开"
        assert lock.acquire() is None, "持有期间不应再次加锁成功"
    finally:
        lock.release(token2)
    assert not lock._local.locked()
    print("✓ 旧 token 迟到释放不影响新持有者")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_cross_instance_lock": "需要真实 Redis（TEST_REDIS_URL）",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_fallback_when_redis_unavailable()
    test_factory_failure_falls_back_to_local()
    test_contended_redis_lock_releases_local()
    test_release_none_and_local_token()
    test_local_mutex_blocks_even_if_redis_errors()
    test_redis_path_recovers_after_transient_failure()
    test_release_cleans_key_after_set_timeout()
    test_heartbeat_renews_lock_ttl()
    test_heartbeat_detects_lost_lock()
    test_heartbeat_marks_lost_after_renew_outage()
    test_transient_renew_failure_keeps_lock()
    test_stale_renewal_does_not_mark_new_hold_lost()
    test_set_timeout_degraded_clears_after_successful_renew()
    test_release_failure_then_reacquire_cleans_own_residual_key()
    test_residual_token_does_not_delete_other_instance_key()
    test_verify_owned_detects_takeover()
    test_verify_owned_unreachable_keeps_lost_state()
    test_verify_owned_local_token_is_true()
    test_stale_token_release_keeps_new_holder()
    _mp = pytest.MonkeyPatch()
    try:
        test_heartbeat_start_failure_rolls_back(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_heartbeat_start_failure_on_degraded_path_rolls_back(_mp)
    finally:
        _mp.undo()
    print("\n全部通过（Redis 集成用例需 TEST_REDIS_URL）")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
