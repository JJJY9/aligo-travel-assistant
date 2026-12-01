"""
滑动窗口限流器单元测试（无需 API Key）

运行：python tests/test_rate_limit.py
"""
import os
import sys
import threading
import time

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.rate_limit import (
    RateLimiter,
    RedisRateLimiter,
    create_rate_limiter,
)


def test_window_and_keys():
    limiter = RateLimiter(limit=2, window_sec=0.3)
    assert limiter.check("user-a") is None
    assert limiter.check("user-a") is None
    retry_after = limiter.check("user-a")
    assert retry_after is not None and retry_after > 0

    # 不同 key 互不影响
    assert limiter.check("user-b") is None

    # 窗口过期后恢复
    time.sleep(0.35)
    assert limiter.check("user-a") is None
    print("✓ 窗口计数 / 多 key / 窗口恢复")


def test_reset():
    limiter = RateLimiter(limit=1, window_sec=60)
    assert limiter.check("k") is None
    assert limiter.check("k") is not None
    limiter.reset()
    assert limiter.check("k") is None
    print("✓ 重置限流状态")


def test_key_eviction_bounds_memory():
    """大量随机 key（如轮换用户 ID）不应导致内存无限增长。"""
    limiter = RateLimiter(limit=1, window_sec=0.2, max_keys=8)
    for i in range(50):
        limiter.check(f"user-{i}")
    assert len(limiter) <= 8, f"key 数量应被限制在上限内，实际 {len(limiter)}"

    # 窗口过期后再触发一次扫描，过期 key 应被清空（清理限频 0.5 秒一次）
    time.sleep(0.6)
    limiter.check("fresh")
    assert len(limiter) == 1, f"过期 key 应被清理，实际 {len(limiter)}"
    print("✓ key 数量有上限且过期 key 会被清理")


def test_capacity_is_fail_closed_without_resetting_victims():
    """容量满时拒绝新 key，不能淘汰活跃桶把受害者的限流计数清零。"""
    limiter = RateLimiter(limit=1, window_sec=60, max_keys=2)
    assert limiter.check("victim-a") is None
    assert limiter.check("victim-a") is not None, "a 已被限流"
    assert limiter.check("victim-b") is None
    assert limiter.check("attacker-new") is not None, "满员时新 key 直接拒绝"
    assert len(limiter) == 2
    # 受害者的限流状态必须保留（旧实现淘汰最旧事件会把 a 的计数清零）
    assert limiter.check("victim-a") is not None
    print("✓ 容量满时 fail-closed，不重置受害桶")


def test_status_reports_remaining():
    limiter = RateLimiter(limit=2, window_sec=60)
    assert limiter.status("k") == (2, 0.0)
    assert limiter.check("k") is None
    remaining, reset = limiter.status("k")
    assert remaining == 1 and 0 < reset <= 60
    limiter.check("k")
    assert limiter.status("k")[0] == 0
    print("✓ status 报告剩余次数 / 重置时间")


def test_peek_does_not_record():
    """peek 只检查是否会被限流，不消耗配额。"""
    limiter = RateLimiter(limit=1, window_sec=60)
    assert limiter.peek("k") is None
    assert limiter.check("k") is None
    assert limiter.peek("k") is not None
    assert limiter.peek("k") is not None
    assert limiter.status("k")[0] == 0, "peek 不应改变剩余次数"
    print("✓ peek 只检查不记录")


def test_thread_safe_checks():
    """线程池并发调用时严格放行 limit 次，且不同键之间不串额度。

    barrier 让所有线程同时进入 check，最大化读写交错窗口；额外用第二个键
    验证「一个键打满不影响另一个键」。GIL 下 deque 的追加本身是原子的，
    这里的核心目标是把「读写交错导致误计 / 串桶」这类逻辑错误暴露出来。
    """
    limiter = RateLimiter(limit=50, window_sec=60)
    allowed: list[bool] = []
    result_lock = threading.Lock()
    barrier = threading.Barrier(10, timeout=10)

    def worker():
        barrier.wait()
        local = [limiter.check("k") is None for _ in range(20)]
        with result_lock:
            allowed.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(allowed) == 50, f"应恰好放行 50 次，实际 {sum(allowed)}"
    assert limiter.status("k")[0] == 0
    # 不同键的桶互不影响：另一个键仍然满额
    assert limiter.check("other") is None
    assert limiter.status("other")[0] == 49
    print("✓ 并发 check 严格按额度放行（栅栏并发 + 桶隔离）")


class _UnavailableRedis:
    """模拟 Redis 运行中故障：所有命令抛连接错误。"""

    def __init__(self) -> None:
        self.eval_calls = 0

    def eval(self, *args, **kwargs):
        self.eval_calls += 1
        raise ConnectionError("redis down")

    def scan_iter(self, **kwargs):
        raise ConnectionError("redis down")

    def delete(self, *keys):
        raise ConnectionError("redis down")


def test_redis_limiter_falls_back_when_unavailable():
    """Redis 故障时回退进程内限流，并在冷却期内不再尝试 Redis。"""
    client = _UnavailableRedis()
    limiter = RedisRateLimiter(client, "unit-fallback", limit=2, window_sec=60)
    assert limiter.degraded is False
    assert limiter.check("k") is None
    assert limiter.degraded is True
    assert client.eval_calls == 1
    assert limiter.check("k") is None
    assert limiter.check("k") is not None, "回退实现也应执行限流"
    assert client.eval_calls == 1, "冷却期内不应再次调用 Redis"
    assert limiter.peek("k") is not None
    assert limiter.status("k")[0] == 0

    limiter.reset()
    assert limiter.check("k") is None, "reset 后回退计数清零"
    assert client.eval_calls == 2, "reset 后应立即重试 Redis"
    print("✓ Redis 故障回退进程内限流并进入冷却")


def test_redis_limiter_recovers_after_cooldown(monkeypatch):
    """运行中故障 → 冷却期内走回退 → 冷却到期自动重试 Redis 并恢复。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(rate_limit_module.time, "monotonic", lambda: times["now"])

    class _Recoverable(_UnavailableRedis):
        def __init__(self):
            super().__init__()
            self.fail = True

        def eval(self, *args, **kwargs):
            self.eval_calls += 1
            if self.fail:
                raise ConnectionError("redis down")
            return -1  # 放行（Retry-After 为负 → None）

    client = _Recoverable()
    limiter = RedisRateLimiter(client, "unit-recover", limit=5, window_sec=60)
    assert limiter.check("k") is None
    assert limiter.degraded is True and client.eval_calls == 1

    times["now"] += 59  # 冷却期内：不再碰 Redis
    assert limiter.check("k") is None
    assert client.eval_calls == 1

    client.fail = False
    times["now"] += 2  # 冷却到期：自动重试成功并恢复共享计数
    assert limiter.check("k") is None
    assert client.eval_calls == 2
    assert limiter.degraded is False
    print("✓ Redis 限流冷却到期后自动恢复")


def test_probe_recovers_idle_bucket_after_cooldown(monkeypatch):
    """低频桶在冷却到期后由健康探测恢复（不需要该桶再收到请求）。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(rate_limit_module.time, "monotonic", lambda: times["now"])

    class _Pingable(_UnavailableRedis):
        def __init__(self):
            super().__init__()
            self.up = False

        def eval(self, *args, **kwargs):
            self.eval_calls += 1
            if not self.up:
                raise ConnectionError("redis down")
            return -1

    client = _Pingable()
    limiter = RedisRateLimiter(client, "unit-probe", limit=2, window_sec=60)
    assert limiter.check("k") is None
    assert limiter.degraded is True
    fail_calls = client.eval_calls

    # 冷却期内不探测（沿用上次失败的结论）
    assert limiter.probe() is False
    assert client.eval_calls == fail_calls

    times["now"] += 61
    assert limiter.probe() is False, "探测失败继续报降级"
    assert client.eval_calls == fail_calls + 1, "冷却到期后应真实调用一次 EVAL"
    assert limiter.degraded is True

    client.up = True
    times["now"] += 61
    assert limiter.probe() is True
    assert limiter.degraded is False
    assert limiter.check("k") is None, "恢复后重新走 Redis 共享计数"
    print("✓ 冷却到期后健康探测恢复低频限流桶")


def test_probe_is_throttled_per_second(monkeypatch):
    """健康探针同秒内不重复访问 Redis（未限流的健康接口不能被洪泛放大）。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(rate_limit_module.time, "monotonic", lambda: times["now"])

    class _Client(_UnavailableRedis):
        def __init__(self):
            super().__init__()
            self.up = False

        def eval(self, *args, **kwargs):
            self.eval_calls += 1
            if not self.up:
                raise ConnectionError("redis down")
            return -1

    client = _Client()
    limiter = RedisRateLimiter(
        client, "unit-probe-throttle", limit=2, window_sec=60
    )
    limiter.check("k")  # 进入降级
    times["now"] += 61
    assert limiter.probe() is False
    calls = client.eval_calls
    assert limiter.probe() is False
    assert client.eval_calls == calls, "1 秒内重复探测不应再访问 Redis"
    times["now"] += 61
    client.up = True
    assert limiter.probe() is True
    print("✓ 健康探针按秒节流")


def test_create_rate_limiter_backends():
    memory = create_rate_limiter("unit", 1, 60)
    assert isinstance(memory, RateLimiter)
    assert memory.backend == "memory"

    shared = create_rate_limiter("unit", 1, 60, redis_client=object())
    assert isinstance(shared, RedisRateLimiter)
    assert shared.backend == "redis"

    # 只有工厂（配置了 Redis 但启动时不可达）：先回退，恢复后自动接入
    pending = create_rate_limiter("unit", 1, 60, client_factory=lambda: None)
    assert isinstance(pending, RedisRateLimiter)
    assert pending.degraded is True
    print("✓ 限流器工厂按是否提供 Redis 客户端 / 工厂选择后端")


class _RecoverableRedis:
    def __init__(self) -> None:
        self.calls = 0

    def eval(self, *args, **kwargs):
        self.calls += 1
        return "-1"


def test_redis_limiter_reconnects_via_factory():
    """启动时没有客户端：工厂可用后限流器自动重新接入共享计数。"""
    client = _RecoverableRedis()
    limiter = RedisRateLimiter(
        None, "unit-late", limit=2, window_sec=60, client_factory=lambda: client
    )
    assert limiter.degraded is True
    assert limiter.check("k") is None
    assert client.calls == 1
    assert limiter.degraded is False, "成功调用一次后应恢复共享计数"
    print("✓ Redis 恢复后限流器通过工厂重新接入")


def test_degraded_survives_cooldown_without_success():
    """冷却到期但从未成功重试成功时仍应报告降级（监控不能误报健康）。"""
    client = _UnavailableRedis()
    limiter = RedisRateLimiter(client, "unit-persist", limit=2, window_sec=60)
    assert limiter.check("k") is None
    assert limiter.degraded is True
    limiter._degraded_until = 0.0  # noqa: SLF001 - 模拟冷却到期
    assert limiter.degraded is True, "没有一次成功调用前应保持降级"
    print("✓ 冷却到期未恢复时仍报告降级")


class _BytesRedis:
    """模拟未开启 decode_responses 的 Redis 客户端：返回 bytes。"""

    def __init__(self, result) -> None:
        self.result = result

    def eval(self, *args, **kwargs):
        return self.result


def test_redis_limiter_handles_bytes_replies():
    peek = RedisRateLimiter(_BytesRedis(b"1.5"), "unit-bytes", limit=2, window_sec=60)
    assert peek.peek("k") == 1.5

    allowed = RedisRateLimiter(_BytesRedis(b"-1"), "unit-bytes", limit=2, window_sec=60)
    assert allowed.check("k") is None

    status = RedisRateLimiter(
        _BytesRedis([b"1", b"2.5"]), "unit-bytes", limit=2, window_sec=60
    )
    assert status.status("k") == (1, 2.5)
    print("✓ 兼容未解码（bytes）的 Redis 返回值")


def test_peek_and_status_expired_events():
    """peek / status 对未知 key 与过期事件的边界分支。"""
    limiter = RateLimiter(limit=1, window_sec=0.25)
    assert limiter.peek("unknown") is None
    assert limiter.status("unknown") == (1, 0.0)

    assert limiter.check("k1") is None
    assert limiter.check("k2") is None
    assert limiter.peek("k1") is not None, "已达上限应返回 Retry-After"

    time.sleep(0.3)
    # 两条路径分别在独立的 key 上覆盖「过期事件清理」：
    # peek 的 while-pop 清理，以及 status 的 while-pop + 全空分支
    assert limiter.peek("k1") is None, "事件过期后应清理并放行"
    assert limiter.status("k2") == (1, 0.0)
    print("✓ peek / status 的未知 key 与过期清理分支")


def test_redis_factory_failure_degrades_then_reset_without_client():
    """工厂抛异常 / 返回 None：限流器回退但不崩溃；reset 在无客户端时为空操作。"""

    def broken_factory():
        raise RuntimeError("factory boom")

    broken = RedisRateLimiter(
        None, "unit-broken", limit=2, window_sec=60, client_factory=broken_factory
    )
    assert broken.check("k") is None, "前端回退实现应放行"
    assert broken.degraded is True
    broken.reset()

    no_client = RedisRateLimiter(
        None, "unit-none", limit=2, window_sec=60, client_factory=lambda: None
    )
    no_client.reset()
    assert no_client.degraded is True
    print("✓ Redis 工厂失败回退与无客户端 reset")


def test_redis_cooldown_short_circuit_and_scan_failure():
    """冷却期内的请求不再打 Redis；reset 的扫描/删除失败被吞掉。"""

    class _CountingDownRedis:
        def __init__(self):
            self.eval_calls = 0

        def eval(self, *args, **kwargs):
            self.eval_calls += 1
            raise RuntimeError("down")

        def scan_iter(self, *args, **kwargs):
            raise RuntimeError("scan down")

    client = _CountingDownRedis()
    limiter = RedisRateLimiter(client, "unit-cooldown", limit=2, window_sec=60)
    assert limiter.check("k") is None
    assert client.eval_calls == 1
    assert limiter.check("k") is None
    assert client.eval_calls == 1, "冷却期内不应再次访问 Redis"
    assert limiter.degraded is True

    # scan_iter 抛异常：reset 不传播（清理失败不影响服务）
    limiter.reset()

    # 正常路径：扫描到键后逐个删除
    class _ScannableRedis:
        def __init__(self):
            self.deleted = []

        def eval(self, *args, **kwargs):
            return 0

        def scan_iter(self, *args, **kwargs):
            return iter([b"aligo:rl:unit:unit-scan:k1", b"aligo:rl:unit:unit-scan:k2"])

        def delete(self, *keys):
            self.deleted.extend(keys)

    scannable = _ScannableRedis()
    RedisRateLimiter(scannable, "unit-scan", limit=2, window_sec=60).reset()
    assert len(scannable.deleted) == 2, "reset 应删除扫描到的键"
    print("✓ 冷却短路、reset 清理失败容错与正常删除")


def test_rate_window_non_positive_is_clamped():
    """CHAT_RATE_WINDOW_SEC<=0 会形同不限流：导入时按下限 1 秒处理。"""
    import subprocess

    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import config; print(config.RATE_LIMIT_CONFIG['window_sec'])",
        ],
        cwd=project_root,
        env=dict(os.environ, CHAT_RATE_WINDOW_SEC="0"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "1", completed.stdout
    print("✓ 非法限流窗口按下限 1 秒钳制")


_DIRECT_RUN_SKIP: dict[str, str] = {
}

def test_capacity_full_retry_uses_earliest_expiry(monkeypatch):
    """键表满载时按最早到期键给出 Retry-After（不再固定整窗口）。"""
    from utils import rate_limit as module

    clock = {"now": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])
    limiter = RateLimiter(limit=5, window_sec=60, max_keys=2)
    assert limiter.check("a") is None
    clock["now"] += 1.0
    assert limiter.check("b") is None
    clock["now"] += 50.0  # a 已存在 51s，9s 后到期
    result = limiter.check("c")
    assert isinstance(result, module.CapacityRetry)
    assert 8.0 <= result <= 10.0, result
    # peek 与 check 在容量状态上保持一致（peek 不记录请求）
    peeked = limiter.peek("d")
    assert isinstance(peeked, module.CapacityRetry)
    assert 8.0 <= peeked <= 10.0, peeked
    assert len(limiter) == 2, "容量拒绝不建键、不淘汰活跃桶"
    print("✓ 容量拒绝按最早到期键给出等待（check / peek 一致）")


def test_capacity_rejects_briefly_after_stale_sweep_then_recovers(monkeypatch):
    """清理节流窗内全部键已过期：短暂容量拒绝后下一次清理即放行。"""
    from utils import rate_limit as module

    clock = {"now": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])
    limiter = RateLimiter(limit=5, window_sec=1.0, max_keys=2)
    assert limiter.check("a") is None
    clock["now"] += 0.3
    assert limiter.check("b") is None
    clock["now"] = 1000.7  # 距上次清理 0.7s（>= 0.5）：本次会真正清理
    result = limiter.check("c")
    assert isinstance(result, module.CapacityRetry)
    assert result <= 0.5, "全部键将于 0.3s 内到期，不应返回整窗口"
    clock["now"] = 1001.2  # 再过 0.5s：清理后放行
    assert limiter.check("d") is None
    print("✓ 过期键在清理节流后立即放行")


def test_redis_probe_exercises_write_path(monkeypatch):
    """恢复探测必须覆盖写路径：OOM 拒绝写时不能谎报已恢复。"""
    from utils import rate_limit as module

    clock = {"now": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])

    class _ReadOnlyRedis:
        def eval(self, script, numkeys, *args):
            if "ZADD" in script:
                raise ConnectionError("OOM command not allowed")
            return ["5", "0"]

    limiter = RedisRateLimiter(_ReadOnlyRedis(), "user", 5, 60)
    assert limiter.check("k") is None  # 写路径失败 → 进程内回退放行
    assert limiter.degraded is True
    limiter._degraded_until = 0.0
    limiter._last_probe = 0.0
    assert limiter.probe() is False, "写被拒时探测不能谎报已恢复"

    class _Healthy:
        def eval(self, script, numkeys, *args):
            assert "ZADD" in script, "探测脚本必须包含写命令"
            return 1

    limiter._client = _Healthy()
    clock["now"] += 2.0
    limiter._degraded_until = 0.0
    limiter._last_probe = 0.0
    assert limiter.probe() is True
    assert limiter.degraded is False
    print("✓ 限流恢复探测走写路径")


def test_wrongtype_key_falls_back_without_degrading_bucket():
    """单个键 WRONGTYPE 只回退该键，不把整桶打进 60 秒冷却。"""

    class ResponseError(Exception):
        pass

    class _FakeRedis:
        def eval(self, script, numkeys, key, *args):
            if key.endswith(":bad"):
                raise ResponseError(
                    "WRONGTYPE Operation against a key holding the wrong kind of value"
                )
            return "-1"

    limiter = RedisRateLimiter(_FakeRedis(), "user", 5, 60)
    assert limiter.check("bad") is None
    assert limiter.degraded is False, "单键类型错误不应降级整桶"
    assert limiter.check("good") is None
    assert limiter.degraded is False

    class _Down:
        def eval(self, script, numkeys, *args):
            raise ConnectionError("down")

    sick = RedisRateLimiter(_Down(), "user", 5, 60)
    sick.check("k")
    assert sick.degraded is True, "连接类故障仍应降级"
    print("✓ WRONGTYPE 单键回退不降级整桶")


def test_corrupt_key_log_prune_is_thread_safe():
    """告警节流的裁剪与并发登记交错时不能抛 dict changed size。"""
    import logging

    from utils import rate_limit as module

    class _GILReleasingDict(dict):
        def __getitem__(self, name):
            value = super().__getitem__(name)
            time.sleep(0)  # 释放 GIL，给写线程插入新键的机会
            return value

    limiter = RedisRateLimiter(None, "unit-corrupt", 5, 60)
    limiter._corrupt_log_at = _GILReleasingDict(
        {f"seed:{i}": float(i) for i in range(module._CORRUPT_KEYS_MAX + 5)}
    )
    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        index = 0
        while not stop.is_set():
            limiter._corrupt_log_at[f"writer:{index}"] = time.monotonic()
            index += 1
            time.sleep(0)

    thread = threading.Thread(target=writer)
    thread.start()
    logging.disable(logging.CRITICAL)
    try:
        for index in range(200):
            try:
                limiter._note_corrupt_key(f"fresh-{index}")
            except BaseException as exc:  # noqa: BLE001 - 记录后统一断言
                errors.append(exc)
                break
    finally:
        stop.set()
        thread.join(5)
        logging.disable(logging.NOTSET)
        limiter._corrupt_keys.clear()
        limiter._corrupt_log_at.clear()
    assert not errors, f"并发裁剪不应抛异常：{errors!r}"
    print("✓ 损坏键告警裁剪在多线程下安全")


def test_create_rate_limiter_passes_max_keys():
    """max_keys 透传到进程内实现与 Redis 回退实例。"""
    memory_limiter = create_rate_limiter("x", 5, 60, max_keys=123)
    assert memory_limiter.max_keys == 123
    redis_limiter = create_rate_limiter("x", 5, 60, object(), max_keys=456)
    assert isinstance(redis_limiter, RedisRateLimiter)
    assert redis_limiter._fallback.max_keys == 456
    print("✓ max_keys 透传（内存 / Redis 回退）")


def test_refund_returns_one_slot():
    """refund 归还一单位额度（锁内 503 分支不再白扣重试者的配额）。"""
    limiter = RateLimiter(limit=1, window_sec=60)
    assert limiter.check("u") is None
    assert limiter.check("u") is not None
    limiter.refund("u")
    assert limiter.check("u") is None, "归还后应重新有额度"
    limiter.refund("missing")
    print("✓ refund 归还一单位限流额度")


def test_refund_ticket_only_removes_own_event(monkeypatch):
    """退款按票据精确归还：事件已过期时不能删同键其它请求的活事件。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(
        rate_limit_module.time, "monotonic", lambda: times["now"]
    )

    limiter = RateLimiter(limit=2, window_sec=10)
    retry0, ticket0 = limiter.check_ticket("k")
    assert retry0 is None and ticket0
    assert limiter.check_ticket("k")[0] is None

    # 事件过期后新窗口只有一条事件；迟到的 ticket0 退款必须空操作
    times["now"] += 11.0
    assert limiter.check("k") is None
    limiter.refund("k", ticket0)
    assert limiter.status("k")[0] == 1, "过期票据不能删除别人的活事件"
    assert limiter.check("k") is None
    assert limiter.check("k") is not None, "窗口内仍应恰好放行 limit 次"

    # 即时退款仍然生效
    limiter2 = RateLimiter(limit=1, window_sec=60)
    retry, ticket = limiter2.check_ticket("u")
    assert retry is None and ticket
    limiter2.refund("u", ticket)
    assert limiter2.status("u")[0] == 1
    print("✓ 票据退款只删除本次请求的事件")


def test_redis_refund_ticket_uses_check_backend(monkeypatch):
    """Redis 票据退 Redis、内存票据退本地：降级切换不串账。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(
        rate_limit_module.time, "monotonic", lambda: times["now"]
    )

    redis_scripts: list[str] = []

    class _Healthy:
        def eval(self, script, numkeys, key, *args):
            redis_scripts.append(script)
            return "-1"

    limiter = RedisRateLimiter(_Healthy(), "unit-ticket", 5, 60)
    retry, ticket = limiter.check_ticket("k")
    assert retry is None and ticket is not None and ticket[0] == "redis"
    redis_scripts.clear()
    limiter.refund("k", ticket)
    assert any("ZREM" in script for script in redis_scripts), (
        "Redis 票据应删除自己的成员"
    )

    class _Down:
        def eval(self, *args, **kwargs):
            raise ConnectionError("down")

    sick = RedisRateLimiter(_Down(), "unit-ticket-down", 5, 60)
    retry, ticket = sick.check_ticket("k")
    assert retry is None and ticket is not None and ticket[0] == "memory"
    # Redis 恢复后迟到的内存票据仍只退进程内桶
    sick._client = _Healthy()
    sick._degraded = False
    sick._degraded_until = 0.0
    redis_scripts.clear()
    before = sick._fallback.status("k")[0]
    sick.refund("k", ticket)
    assert redis_scripts == [], "内存票据不能退到 Redis"
    assert sick._fallback.status("k")[0] == before + 1
    print("✓ 退款票据绑定 check 实际后端")


def test_read_only_blip_does_not_degrade_or_reset_quota(monkeypatch):
    """只读探测（peek / status）瞬时失败不降级整桶、不清零已用额度。

    单次读超时不能证明写路径不可用：只短暂暂停读探测，权威 check 仍打
    Redis；若按旧逻辑整桶进入 60 秒进程内回退，空本地桶会让已用满的额度
    被完全忘记（多实例下按实例数放大）。
    """
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(
        rate_limit_module.time, "monotonic", lambda: times["now"]
    )

    class _BlipRedis:
        def __init__(self):
            self.reads = 0
            self.writes = 0
            self.fail_reads = True

        def eval(self, script, numkeys, *args):
            if "ZADD" in script:
                self.writes += 1
                return "-1"
            self.reads += 1
            if self.fail_reads:
                raise TimeoutError("read timeout")
            return "-1"

    client = _BlipRedis()
    limiter = RedisRateLimiter(client, "unit-read-blip", limit=5, window_sec=60)
    assert limiter.peek("k") is None, "读超时回退进程内桶放行"
    assert limiter.degraded is False, "只读失败不能把整桶打进降级"
    assert limiter._degraded_until == 0.0
    # 权威 check 仍打 Redis（写成功即恢复正常共享计数）
    assert limiter.check("k") is None
    assert client.writes == 1
    client.fail_reads = False
    assert limiter.peek("k") is None
    assert client.reads == 2, "check 成功后读探测立即恢复"
    print("✓ 只读探测瞬时失败不降级整桶")


def test_read_only_failure_cooldown_suppresses_storm(monkeypatch):
    """读超时风暴：2 秒冷却内的后续 peek 不再逐个付 socket 超时。"""
    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(
        rate_limit_module.time, "monotonic", lambda: times["now"]
    )

    class _Down:
        def __init__(self):
            self.reads = 0

        def eval(self, script, numkeys, *args):
            self.reads += 1
            raise TimeoutError("read timeout")

    client = _Down()
    limiter = RedisRateLimiter(client, "unit-read-storm", limit=5, window_sec=60)
    assert limiter.peek("k") is None
    assert client.reads == 1
    assert limiter.peek("k") is None
    assert client.reads == 1, "短冷却内的读探测直接走本地桶"
    times["now"] += rate_limit_module.REDIS_READ_FAILURE_COOLDOWN_SEC + 0.1
    assert limiter.peek("k") is None
    assert client.reads == 2, "冷却到期后重新尝试 Redis"
    print("✓ 只读失败短冷却压制探测风暴")


def test_wrongtype_warning_throttled_and_key_visible(monkeypatch):
    """WRONGTYPE 告警按 60 秒节流，损坏键单独可见且恢复后自动移除。"""
    import logging

    import utils.rate_limit as rate_limit_module

    times = {"now": 1000.0}
    monkeypatch.setattr(
        rate_limit_module.time, "monotonic", lambda: times["now"]
    )

    class ResponseError(Exception):
        pass

    class _FakeRedis:
        def eval(self, script, numkeys, key, *args):
            if key.endswith(":bad"):
                raise ResponseError(
                    "WRONGTYPE Operation against a key holding the wrong "
                    "kind of value"
                )
            return "-1"

    limiter = RedisRateLimiter(_FakeRedis(), "user", 5, 60)
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    target = logging.getLogger("utils.rate_limit")
    target.addHandler(handler)
    try:
        for _ in range(5):
            assert limiter.check("bad") is None
    finally:
        target.removeHandler(handler)
    warnings = [
        record
        for record in records
        if "限流键类型损坏" in record.getMessage()
    ]
    assert len(warnings) == 1, "同一损坏键 60 秒内只告警一次"
    assert limiter.degraded is False
    assert any(name.endswith(":bad") for name in limiter.corrupt_keys)

    class _Healthy:
        def eval(self, script, numkeys, key, *args):
            return "-1"

    limiter._client = _Healthy()
    assert limiter.check("bad") is None
    assert limiter.corrupt_keys == (), "成功调用后损坏键自动移除"
    print("✓ WRONGTYPE 告警限频且损坏键可见")


def test_refund_success_does_not_clear_degraded(monkeypatch):
    """refund 的 ZREMRANGEBYRANK 不受 denyoom 限制：成功不能当作写路径恢复。"""
    from utils import rate_limit as module

    clock = {"now": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])

    calls: list[str] = []

    class _OomRedis:
        def eval(self, script, numkeys, key, *args):
            calls.append(script)
            if "ZADD" in script:
                raise ConnectionError("OOM command not allowed")
            return 1

    limiter = RedisRateLimiter(_OomRedis(), "user", 1, 60)
    assert limiter.check("k") is None  # 写路径失败 → 进程内回退放行
    assert limiter.degraded is True

    clock["now"] += module.REDIS_FAILURE_COOLDOWN_SEC + 1
    limiter._degraded_until = 0.0  # 冷却到期
    before = len(calls)
    limiter.refund("k")
    assert len(calls) == before, "降级期间 refund 不应访问 Redis"
    assert limiter.degraded is True, "refund 成功证明不了 ZADD 可用"
    assert limiter._fallback.check("k") is None, "退款应记在进程内桶"

    limiter._last_probe = 0.0
    assert limiter.probe() is False, "权威写路径仍失败，探测不得谎报恢复"
    assert limiter.degraded is True
    print("✓ refund 成功不清除降级标记（健康 / 指标不谎报恢复）")


def test_probe_uses_probe_factory(monkeypatch):
    """健康 / 指标探测走 probe_factory（wait=False），权威记账仍走主工厂。"""
    from utils import rate_limit as module

    clock = {"now": 1000.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: clock["now"])

    calls = {"authoritative": 0, "probe": 0}

    class _Healthy:
        def eval(self, script, numkeys, key, *args):
            return "-1"

    def authoritative_factory():
        calls["authoritative"] += 1
        return _Healthy()

    def probe_factory():
        calls["probe"] += 1
        return None

    limiter = RedisRateLimiter(
        None,
        "user",
        5,
        60,
        client_factory=authoritative_factory,
        probe_factory=probe_factory,
    )
    assert limiter.probe() is False
    assert calls == {"authoritative": 0, "probe": 1}, (
        "探测只能用 probe_factory，不能跟随 wait=True 的创建波次"
    )
    assert limiter.check("k") is None
    assert calls["authoritative"] == 1, "权威记账仍用主工厂"
    assert limiter.degraded is False
    print("✓ 限流探测走独立 probe_factory")


def test_create_rate_limiter_passes_probe_factory():
    """probe_factory 透传到 Redis 实现；进程内实现不需要它。"""
    limiter = create_rate_limiter(
        "x",
        5,
        60,
        None,
        client_factory=lambda: None,
        probe_factory=lambda: None,
    )
    assert isinstance(limiter, RedisRateLimiter)
    assert limiter._probe_factory is not None
    print("✓ probe_factory 透传")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    import pytest
    test_window_and_keys()
    test_reset()
    test_key_eviction_bounds_memory()
    test_capacity_is_fail_closed_without_resetting_victims()
    test_status_reports_remaining()
    test_peek_does_not_record()
    test_thread_safe_checks()
    test_redis_limiter_falls_back_when_unavailable()
    test_create_rate_limiter_backends()
    test_redis_limiter_reconnects_via_factory()
    test_degraded_survives_cooldown_without_success()
    test_redis_limiter_handles_bytes_replies()
    test_peek_and_status_expired_events()
    test_redis_factory_failure_degrades_then_reset_without_client()
    test_redis_cooldown_short_circuit_and_scan_failure()
    test_rate_window_non_positive_is_clamped()
    _mp = pytest.MonkeyPatch()
    try:
        test_probe_is_throttled_per_second(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_probe_recovers_idle_bucket_after_cooldown(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_redis_limiter_recovers_after_cooldown(_mp)
    finally:
        _mp.undo()
    for _case in (
        test_capacity_full_retry_uses_earliest_expiry,
        test_capacity_rejects_briefly_after_stale_sweep_then_recovers,
        test_redis_probe_exercises_write_path,
    ):
        _mp = pytest.MonkeyPatch()
        try:
            _case(_mp)
        finally:
            _mp.undo()
    test_wrongtype_key_falls_back_without_degrading_bucket()
    test_corrupt_key_log_prune_is_thread_safe()
    test_create_rate_limiter_passes_max_keys()
    test_create_rate_limiter_passes_probe_factory()
    test_refund_returns_one_slot()
    _mp = pytest.MonkeyPatch()
    try:
        test_refund_ticket_only_removes_own_event(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_redis_refund_ticket_uses_check_backend(_mp)
    finally:
        _mp.undo()
    for _case in (
        test_refund_success_does_not_clear_degraded,
        test_probe_uses_probe_factory,
    ):
        _mp = pytest.MonkeyPatch()
        try:
            _case(_mp)
        finally:
            _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_read_only_blip_does_not_degrade_or_reset_quota(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_read_only_failure_cooldown_suppresses_storm(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_wrongtype_warning_throttled_and_key_visible(_mp)
    finally:
        _mp.undo()
    print("\n全部通过")
