"""
滑动窗口限流

用于 Web 对话接口的简单防滥用（按 客户端 + 用户、以及纯客户端 IP 两个维度）。

默认使用进程内实现；配置 ``REDIS_URL`` 后由 :class:`RedisRateLimiter` 把计数
写入 Redis 有序集合，多实例共享同一份额度（窗口时间取自 Redis 服务器时钟）。
Redis 运行中不可用时自动回退进程内实现（60 秒后重试），限流故障不影响请求。

key 由请求方提供（用户 ID 可被轮换），因此调用方应同时用客户端 IP 作为独立
限流维度，避免换一个用户 ID 就绕过限流。进程内实现的空 key 会定期清理、且
key 总数有上限（``RATE_LIMIT_MAX_KEYS``，满时对新 key fail-closed）；Redis
实现不设键表上限，靠每个键的窗口 TTL 自动过期。
"""
import logging
import threading
import time
import uuid
from collections import deque
from typing import Any

from utils.access_log import _safe_log_text
from utils.log_redact import redact_secret

logger = logging.getLogger(__name__)

# key 数量上限：超过后清理过期 key；仍满时拒绝新 key（fail-closed）。
# 不能淘汰仍在窗口内的活跃桶：那会把正在被限流的 key 计数清零（额度重置），
# 攻击者轮换 key 即可让受害者与自己的旧桶重新获得配额（限流绕过）。
MAX_KEYS = 10000

# 表满时清理过期桶的最小间隔：轮换 key 的风暴下不能每个新 key 都在全局锁内
# 做 O(表大小) 扫描
_SWEEP_INTERVAL_SEC = 0.5

# Redis 限流键前缀（与其它 aligo: 键一致），name 区分用户桶 / IP 桶。
REDIS_KEY_PREFIX = "aligo:ratelimit"
# Redis 故障后的回退冷却时间：期间直接用进程内限流，避免每个请求都等超时。
REDIS_FAILURE_COOLDOWN_SEC = 60.0
# 只读脚本（peek / status）失败后的短冷却：单次读超时不能证明写路径不可
# 用，不能把整桶打进 60 秒降级（那会把已用额度清零、按实例数放大）；只
# 暂停读探测一小段时间（压制读超时风暴），权威 check / refund 仍打 Redis，
# 写失败才升级为整桶冷却。
REDIS_READ_FAILURE_COOLDOWN_SEC = 2.0
# WRONGTYPE 告警节流：坏键会让该键长期走进程内计数，每请求重复告警会
# 刷爆日志；同一键 60 秒最多一条。
CORRUPT_KEY_LOG_INTERVAL_SEC = 60.0
# 损坏键表上限：外部误写 / 前缀冲突不应撑爆内存
_CORRUPT_KEYS_MAX = 1000


class CapacityRetry(float):
    """键表容量暂满被拒时返回的 Retry-After（float 子类，兼容量超限值）。

    执行层按 ``isinstance(value, CapacityRetry)`` 区分「容量拒绝」与「配额
    耗尽」：两者都是 429，但文案不同，且容量拒绝的等待时间按最早到期键
    估算（不再固定返回整个窗口）。数值语义与普通 Retry-After 完全一致。
    """

# 以下 Lua 脚本用 Redis 服务器时间（TIME），多实例时钟不一致也不会算错窗口。
# 返回值：放行 -1；触发限流时为 Retry-After 秒数字符串（Lua 数字返回会被
# Redis 截断为整数，因此小数秒用 tostring 保留精度）。

_PEEK_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count < limit then
  return '-1'
end
local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
return tostring(tonumber(first[2]) + window - now)
"""

_CHECK_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member = ARGV[3]
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count >= limit then
  local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  return tostring(tonumber(first[2]) + window - now)
end
redis.call('ZADD', key, now, member)
redis.call('PEXPIRE', key, math.ceil(window * 1000) + 1000)
return '-1'
"""

_REFUND_SCRIPT = """
local key = KEYS[1]
redis.call('ZREMRANGEBYRANK', key, -1, -1)
return 1
"""

# 按票据退款：只删除本次 check 写入的成员。事件已过期 / 键被外部改写时
# ZREM 为空操作，不会误删同键其它请求的活事件。
_REFUND_ONE_SCRIPT = """
local key = KEYS[1]
local member = ARGV[1]
return redis.call('ZREM', key, member)
"""

_STATUS_SCRIPT = """
local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
local count = redis.call('ZCARD', key)
if count == 0 then
  return {limit, '0'}
end
local first = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
local reset = tonumber(first[2]) + window - now
if reset < 0 then
  reset = 0
end
return {limit - count, tostring(reset)}
"""

# 恢复探测脚本：必须覆盖真实 CHECK 会用到的**写路径**。只用 STATUS（纯读）
# 探测时，maxmemory 拒绝写（OOM）、只读副本、ACL 禁写等场景会谎报「已恢复」
# 并清除降级标记，随后每个真实 CHECK 又失败回退。ZADD 与 CHECK 一样受
# denyoom 约束；PEXPIRE 在前保证 ACL 拒绝 PEXPIRE 时不会留下无 TTL 成员；
# ZREM 后空 ZSET 自动删除，5s TTL 兜底。键名与成员都按调用唯一，多实例
# 并发探测互不干扰，且仍落在 aligo:ratelimit:<bucket>: 前缀内。
_PROBE_SCRIPT = """
local key = KEYS[1]
local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000
redis.call('PEXPIRE', key, 5000)
redis.call('ZADD', key, now, ARGV[1])
redis.call('PEXPIRE', key, 5000)
redis.call('ZREM', key, ARGV[1])
return 1
"""


def _is_wrongtype_error(exc: BaseException) -> bool:
    """是否为键类型损坏（WRONGTYPE）：只影响该键，不代表后端不可用。

    redis-py 对 WRONGTYPE 用通用 ``ResponseError``；OOM / 只读副本 / ACL
    是专用子类（OutOfMemoryError / ReadOnlyError / NoPermissionError），
    消息前缀也不是 WRONGTYPE。
    """
    return type(exc).__name__ == "ResponseError" and str(exc).startswith(
        "WRONGTYPE"
    )


class RateLimiter:
    """滑动窗口限流器：窗口内最多允许 ``limit`` 次请求。"""

    backend = "memory"
    degraded = False

    def __init__(self, limit: int, window_sec: float, max_keys: int = MAX_KEYS) -> None:
        self.limit = max(1, int(limit))
        self.window_sec = max(0.01, float(window_sec))
        self.max_keys = max(1, int(max_keys))
        # KB 等同步接口在 FastAPI 线程池并发执行，内存桶必须自己加锁
        self._lock = threading.Lock()
        # (时间戳, 票据)：票据让 refund 只删除本次请求写入的事件，迟到
        # 退款不会抹掉同键其它请求的活事件
        self._events: dict[str, deque[tuple[float, str]]] = {}
        # 上一次全表清理的时刻：轮换 key 的风暴下不能每个新 key 都在全局
        # 锁内做 O(表大小) 扫描
        self._last_sweep = 0.0
        # 下一次有键到期的最早时刻（_sweep 后计算）：容量拒绝时据此给出
        # 真实的恢复等待，而不是固定整个窗口
        self._next_expiry: float | None = None
        # 容量拒绝日志节流
        self._last_full_log = 0.0

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)

    def _capacity_retry(self, now: float) -> "CapacityRetry":
        """表满时的 Retry-After：按最早到期键估算（无信息时退化为整窗口）。"""
        expiry = self._next_expiry
        if expiry is None:
            expiry = now + self.window_sec
        wait = min(self.window_sec, expiry - now)
        return CapacityRetry(round(max(0.1, wait), 1))

    def _warn_capacity(self, now: float) -> None:
        if now - self._last_full_log < 30.0:
            return
        self._last_full_log = now
        logger.warning(
            "限流器键表已满（max_keys=%d，窗口 %.1fs）：新客户端会被暂时"
            "拒绝；调大 RATE_LIMIT_MAX_KEYS 或改用 Redis 后端",
            self.max_keys,
            self.window_sec,
        )

    def check(self, key: str) -> float | None:
        """记录一次请求。

        Returns:
            None 表示放行；超限时返回建议的 Retry-After 秒数（保留 1 位小数）。
        """
        retry_after, _ = self.check_ticket(key)
        return retry_after

    def check_ticket(self, key: str) -> tuple[float | None, str | None]:
        """记录一次请求，并返回（Retry-After, 事件票据）。

        票据用于 :meth:`refund` 精确归还本次请求写入的事件；放行时为
        非 None，被限流 / 容量拒绝时为 None（此时没有写入事件）。
        """
        with self._lock:
            now = time.monotonic()
            events = self._events.get(key)
            if events is None:
                # 只有接近容量上限时才清理过期桶：每个新 key 都全表扫描会
                # 让限流器在持有全局锁的情况下付出 O(表大小)（大量用户的
                # 常态请求也会中招）；仍然满员则拒绝新 key——淘汰活跃桶会
                # 重置其计数（本次被限流的请求重新获得额度）。
                # 清理本身限频：轮换 key 的风暴下最多每 0.5 秒扫描一次
                if len(self._events) >= self.max_keys // 2:
                    if now - self._last_sweep >= _SWEEP_INTERVAL_SEC:
                        self._sweep(now)
                        self._last_sweep = now
                if len(self._events) >= self.max_keys:
                    self._warn_capacity(now)
                    # 容量拒绝不是配额耗尽：按最早到期键给出真实等待，
                    # 不再固定返回整个窗口（大窗口下等于永久封锁新客户端）
                    return self._capacity_retry(now), None
                events = deque()
                self._events[key] = events

            while events and now - events[0][0] >= self.window_sec:
                events.popleft()

            if len(events) >= self.limit:
                return (
                    round(
                        max(0.1, self.window_sec - (now - events[0][0])), 1
                    ),
                    None,
                )

            ticket = uuid.uuid4().hex
            events.append((now, ticket))
            return None, ticket

    def refund(self, key: str, ticket: str | None = None) -> None:
        """归还一次 :meth:`check` 记录的额度（罕见竞态分支专用）。

        用于「已记账、但随后零 LLM 开销地拒绝」的路径（如锁内二次熔断
        复核），避免重试者在服务恢复后仍被 429 锁在滑动窗口里。

        ``ticket`` 为 :meth:`check_ticket` 返回的事件票据：只删除该事件；
        事件已过期 / 已被清理时空操作——迟到的退款不会误删同键其它请求
        的活事件。省略 ``ticket`` 时保留旧语义（弹出最新事件），供没有
        票据的兼容路径使用。
        """
        with self._lock:
            events = self._events.get(key)
            if not events:
                return
            if ticket is None:
                events.pop()
            else:
                for index in range(len(events) - 1, -1, -1):
                    if events[index][1] == ticket:
                        del events[index]
                        break
                else:
                    return
            if not events:
                self._events.pop(key, None)

    def peek(self, key: str) -> float | None:
        """不记录请求，返回现在发起请求会被限流的 Retry-After（否则 None）。

        多桶限流时先用 peek 检查所有桶，全部有额度再 check 记录，
        避免一个桶已经拒绝、另一个桶却仍被消耗配额。容量状态与
        :meth:`check` 保持完全一致：表满时对新 key 同样返回
        ``CapacityRetry``（只清理过期桶，不记录请求）。
        """
        with self._lock:
            now = time.monotonic()
            events = self._events.get(key)
            if events is None:
                if len(self._events) >= self.max_keys // 2:
                    if now - self._last_sweep >= _SWEEP_INTERVAL_SEC:
                        self._sweep(now)
                        self._last_sweep = now
                if len(self._events) >= self.max_keys:
                    return self._capacity_retry(now)
                return None
            while events and now - events[0][0] >= self.window_sec:
                events.popleft()
            if len(events) >= self.limit:
                return round(
                    max(0.1, self.window_sec - (now - events[0][0])), 1
                )
            return None

    def status(self, key: str) -> tuple[int, float]:
        """返回 (剩余次数, 窗口重置剩余秒数)，不记录新请求。"""
        with self._lock:
            now = time.monotonic()
            events = self._events.get(key)
            if events is None:
                return self.limit, 0.0
            while events and now - events[0][0] >= self.window_sec:
                events.popleft()
            if not events:
                return self.limit, 0.0
            reset = max(0.0, self.window_sec - (now - events[0][0]))
            return max(0, self.limit - len(events)), reset

    def _sweep(self, now: float) -> None:
        """清理已过期 / 空 key；活跃桶一律保留（容量满时由调用方拒绝新 key）。"""
        for key in list(self._events):
            events = self._events[key]
            while events and now - events[0][0] >= self.window_sec:
                events.popleft()
            if not events:
                del self._events[key]
        # 下次有键到期的最早时刻：容量拒绝据此给出真实恢复等待。被删键
        # 已不存在、新增事件的到期只会更晚，因此该值在下次 sweep 前是
        # 保守下界（提前重试最多再吃一次容量拒绝）
        self._next_expiry = min(
            (
                events[0][0] + self.window_sec
                for events in self._events.values()
                if events
            ),
            default=None,
        )

    def reset(self) -> None:
        """清空所有限流状态（测试或运维需要时使用）。"""
        with self._lock:
            self._events.clear()


class RedisRateLimiter:
    """基于 Redis 有序集合的滑动窗口限流（多实例共享计数）。

    接口与 :class:`RateLimiter` 一致。Redis 调用失败时回退到进程内实现并
    进入冷却（``REDIS_FAILURE_COOLDOWN_SEC``），冷却结束后重新尝试 Redis。
    ``name`` 用于区分不同的桶（如 ``user`` / ``ip``），同名实例共享计数。
    """

    backend = "redis"

    def __init__(
        self,
        client: Any,
        name: str,
        limit: int,
        window_sec: float,
        client_factory: Any = None,
        max_keys: int = MAX_KEYS,
        probe_factory: Any = None,
    ) -> None:
        self._client = client
        # 启动时 Redis 不可用时通过工厂在后续请求中重试接入，避免整个
        # 生命周期固化为进程内限流（多实例额度会被放大）
        self._client_factory = client_factory
        # 健康 / 指标探测专用的取客户端工厂：调用方传入 wait=False 的
        # get_shared_redis_client，探测不被别人的创建波次阻塞（跟随者最多
        # 等 5 秒），从而守住健康检查的 2 秒预算；权威记账（check / refund）
        # 仍用 client_factory（wait=True），共享计数语义不变
        self._probe_factory = probe_factory
        self.name = name
        self.limit = max(1, int(limit))
        self.window_sec = max(0.01, float(window_sec))
        # 故障回退的进程内桶同样受键表上限约束（可用 RATE_LIMIT_MAX_KEYS 调大）
        self._fallback = RateLimiter(
            limit=self.limit, window_sec=self.window_sec, max_keys=max_keys
        )
        self._degraded_until = 0.0
        # 只读脚本失败后的短冷却（不降级整桶，见模块常量）
        self._read_failed_until = 0.0
        # 是否正处于回退状态：失败后置 True，只有一次成功的 Redis 调用
        # 才会清除。不能用冷却窗口判断——冷却到期但从未重试成功时仍是降级
        self._degraded = client is None
        # 降级恢复期的单飞：冷却到期后的第一个真实调用执行探测，其余并发
        # 请求直接走进程内回退，避免每个线程各自等满 socket 超时
        self._recovery_lock = threading.Lock()
        # 健康探测节流：/api/health 等接口未限流，廉价 GET 洪泛不能让每个
        # 请求都做一次 Redis 往返（最坏 1.5s socket 超时会占满线程池）
        self._last_probe = 0.0
        # 键类型损坏（WRONGTYPE）的键：仅该键回退进程内计数（不降级整桶），
        # 在健康 / 指标里可见；成功调用后自动移除
        self._corrupt_keys: dict[str, float] = {}
        self._corrupt_log_at: dict[str, float] = {}

    @property
    def degraded(self) -> bool:
        """是否处于进程内回退（启动不可达 / 运行中故障且尚未恢复）。"""
        return self._degraded

    @property
    def corrupt_keys(self) -> tuple[str, ...]:
        """当前因键类型损坏（WRONGTYPE）回退进程内计数的键。

        不并入 ``degraded``：桶本身仍健康、其它键继续共享 Redis，只是
        这些键按实例计数；供健康 / 指标单独展示，避免「键坏了但全绿」。
        """
        return tuple(sorted(self._corrupt_keys))

    def _get_client(self, *, for_probe: bool = False) -> Any:
        """返回 Redis 客户端；启动时不可用则通过工厂重试获取。

        ``for_probe=True``（健康 / 指标探测）优先用 ``probe_factory``：
        wait=False 的工厂在别的线程创建在途时立即返回当前缓存状态，不再
        跟随等待创建波次。
        """
        if self._client is None:
            factory = (
                self._probe_factory if for_probe else None
            ) or self._client_factory
            if factory is not None:
                try:
                    self._client = factory()
                except Exception as exc:  # noqa: BLE001 - 工厂失败按不可用处理
                    logger.warning(
                        "获取 Redis 限流客户端失败：%s",
                        _safe_log_text(redact_secret(exc)),
                    )
                    self._client = None
        return self._client

    def _key(self, key: str) -> str:
        return f"{REDIS_KEY_PREFIX}:{self.name}:{key}"

    def _eval(
        self,
        script: str,
        key: str,
        *args: Any,
        read_only: bool = False,
        authoritative: bool = True,
        probe: bool = False,
    ) -> Any:
        """执行 Lua 脚本；Redis 不可用时返回 None 表示应使用回退实现。

        ``read_only=True`` 用于 peek / status：这类调用失败只说明只读探测
        不可靠，不代表权威记账（check / refund）不可用，因此只进入短冷却、
        不降级整桶（降级会用空进程内桶，已用额度被清零）。

        ``authoritative=False`` 用于 refund：它执行的脚本只做 ZREMRANGEBYRANK
        （不受 maxmemory / denyoom 限制），成功不能证明权威记账（ZADD 写
        路径）可用——降级期间不借它清除降级标记，直接退还进程内桶。

        ``probe=True`` 让取客户端走 ``probe_factory``（健康 / 指标探测
        不等别人的 Redis 创建波次）。
        """
        # 冷却判定放在取客户端之前：启动不可达的路径不应每个请求都走一遍
        # 工厂（工厂内部虽有单飞，但连接惰性创建在冷却期也会被反复触发）
        now = time.monotonic()
        if now < self._degraded_until:
            return None
        if read_only and now < self._read_failed_until:
            return None
        if self._degraded and read_only:
            # 已降级时只读查询不尝试恢复：Redis 可读不代表可写（OOM /
            # 只读副本），恢复只能由真实的 check / probe 完成
            return None
        if self._degraded and not authoritative:
            # refund 的写命令不受 denyoom 约束，成功不代表 ZADD 可用：
            # 降级期间直接退还进程内桶（本请求的 check 也记在那里）
            return None
        client = self._get_client(for_probe=probe)
        if client is None:
            self._degraded = True
            return None
        if self._degraded:
            # 冷却到期后的恢复探测单飞（仅写路径到这里）：并发请求不各自
            # 等满 socket 超时
            if not self._recovery_lock.acquire(blocking=False):
                return None
            try:
                return self._eval_client(
                    client,
                    script,
                    key,
                    *args,
                    read_only=read_only,
                    authoritative=authoritative,
                )
            finally:
                self._recovery_lock.release()
        return self._eval_client(
            client,
            script,
            key,
            *args,
            read_only=read_only,
            authoritative=authoritative,
        )

    def _note_corrupt_key(self, key: str) -> None:
        """记录键类型损坏并做告警节流（该键回退进程内计数）。"""
        full = self._key(key)
        now = time.monotonic()
        if (
            full in self._corrupt_keys
            or len(self._corrupt_keys) < _CORRUPT_KEYS_MAX
        ):
            self._corrupt_keys[full] = now
        last = self._corrupt_log_at.get(full)
        if last is None or now - last >= CORRUPT_KEY_LOG_INTERVAL_SEC:
            self._corrupt_log_at[full] = now
            logger.warning(
                "限流键类型损坏（%s），该键回退为进程内计数", full
            )
            if len(self._corrupt_log_at) > _CORRUPT_KEYS_MAX:
                # 并发请求线程也在增删该表：直接对活字典迭代 + 在 lambda
                # 里回查会抛 RuntimeError / KeyError（并冒泡成 500）。先做
                # C 层原子快照，再在私有副本上选最早项
                snapshot = dict(self._corrupt_log_at)
                oldest = min(snapshot, key=snapshot.__getitem__)
                self._corrupt_log_at.pop(oldest, None)

    def _eval_client(
        self,
        client: Any,
        script: str,
        key: str,
        *args: Any,
        read_only: bool = False,
        authoritative: bool = True,
    ) -> Any:
        try:
            result = client.eval(script, 1, self._key(key), *args)
        except Exception as exc:  # noqa: BLE001 - 限流后端故障不能影响请求
            if _is_wrongtype_error(exc):
                # 单个键被其它数据占用：本次走进程内回退，但桶本身仍健康，
                # 其它键继续共享 Redis；不要把整桶打进 60 秒冷却
                self._note_corrupt_key(key)
                return None
            if read_only:
                # 只读探测失败：不认定写路径不可用，只短暂暂停读探测，
                # 权威 check / refund 仍走 Redis（成功即恢复共享计数）
                self._read_failed_until = (
                    time.monotonic() + REDIS_READ_FAILURE_COOLDOWN_SEC
                )
                logger.warning(
                    "Redis 限流只读查询失败（%s），%s 秒内沿用本地计数：%s",
                    self._key(key),
                    REDIS_READ_FAILURE_COOLDOWN_SEC,
                    _safe_log_text(redact_secret(exc)),
                )
                return None
            self._degraded_until = time.monotonic() + REDIS_FAILURE_COOLDOWN_SEC
            self._degraded = True
            logger.warning(
                "Redis 限流不可用（%s），%d 秒内回退为进程内限流",
                _safe_log_text(redact_secret(exc)),
                REDIS_FAILURE_COOLDOWN_SEC,
            )
            return None
        if not read_only and authoritative:
            # 只有真实写路径（check / probe 的 ZADD）成功才能证明已恢复：
            # refund 的 ZREMRANGEBYRANK 不受 denyoom 限制，成功不代表
            # 权威记账可用，不能借它清除降级标记（否则健康 / 指标谎报恢复）
            self._degraded = False
            self._degraded_until = 0.0
        self._read_failed_until = 0.0
        self._corrupt_keys.pop(self._key(key), None)
        return result

    @staticmethod
    def _as_float(value: Any) -> float:
        """兼容未开启 decode_responses 的 Redis 客户端（返回 bytes）。"""
        if isinstance(value, bytes):
            value = value.decode()
        return float(value)

    @classmethod
    def _retry_after(cls, result: Any) -> float | None:
        retry = cls._as_float(result)
        if retry < 0:
            return None
        return round(max(0.1, retry), 1)

    def peek(self, key: str) -> float | None:
        """不记录请求，返回现在发起请求会被限流的 Retry-After（否则 None）。"""
        result = self._eval(
            _PEEK_SCRIPT, key, self.window_sec, self.limit, read_only=True
        )
        if result is None:
            return self._fallback.peek(key)
        return self._retry_after(result)

    def refund(
        self,
        key: str,
        ticket: tuple[str, str] | None = None,
    ) -> None:
        """归还一次 :meth:`check` 记录的额度（罕见竞态分支专用）。

        ``ticket`` 为 :meth:`check_ticket` 返回的（后端, 成员）票据：只归还
        本次 check 实际记账的那个后端——检查时写 Redis、退款时已降级不会
        错退进程内桶，反之亦然；成员已过期时为空操作，不会误删同键其它
        请求的活事件。省略 ``ticket`` 时保留旧语义（删除 Redis 最新成员，
        不可用时退还进程内桶），供无票据的兼容路径使用。
        """
        if ticket is not None:
            backend, member = ticket
            if backend == "memory":
                self._fallback.refund(key, member)
                return
            # Redis 不可用（降级 / 冷却）时 _eval 直接返回 None：成员会
            # 随窗口 TTL 自然过期，绝不能改退进程内桶——那不是它的账本
            self._eval(
                _REFUND_ONE_SCRIPT, key, member, authoritative=False
            )
            return
        result = self._eval(_REFUND_SCRIPT, key, authoritative=False)
        if result is None:
            self._fallback.refund(key)

    def probe(self) -> bool:
        """主动探测 Redis 限流是否已恢复；未降级时直接返回 True。

        ``degraded`` 只会在「同一个桶」的 Redis 调用成功时清除；weather /
        import 等低频桶在 Redis 恢复后可能很久没有请求，健康检查若只看
        标记会永远报降级。冷却期内沿用上次失败的结论，冷却到期后用一次
        真实**写路径**探测（ZADD + PEXPIRE + ZREM，唯一键与成员）刷新
        状态：不能用 PING 或纯读的 STATUS 脚本代替——PING 成功而 EVAL
        不可用、或 EVAL 可读但 OOM / 只读副本 / ACL 拒绝写时，健康检查
        会谎报限流已恢复。
        """
        if not self._degraded:
            return True
        now = time.monotonic()
        if now < self._degraded_until:
            return False
        # 同 1 秒内的重复探测直接沿用当前状态（并发的健康 / 指标请求不会
        # 各自发起一次 Redis 往返）
        if now - self._last_probe < 1.0:
            return not self._degraded
        self._last_probe = now
        result = self._eval(
            _PROBE_SCRIPT,
            f"__probe__:{uuid.uuid4().hex}",
            uuid.uuid4().hex,
            probe=True,
        )
        return result is not None

    def check(self, key: str) -> float | None:
        """记录一次请求；放行返回 None，超限返回建议的 Retry-After 秒数。"""
        retry_after, _ = self.check_ticket(key)
        return retry_after

    def check_ticket(
        self, key: str
    ) -> tuple[float | None, tuple[str, str] | None]:
        """记录一次请求，并返回（Retry-After, 票据）。

        票据为 ``("redis", 成员)`` 或 ``("memory", 事件票据)``：退款按票据
        回到 check 实际记账的后端。放行时为非 None，被限流 / 容量拒绝时
        为 None（没有写入事件）。
        """
        member = uuid.uuid4().hex
        result = self._eval(
            _CHECK_SCRIPT, key, self.window_sec, self.limit, member
        )
        if result is None:
            retry_after, token = self._fallback.check_ticket(key)
            if token is not None:
                return retry_after, ("memory", token)
            return retry_after, None
        retry_after = self._retry_after(result)
        if retry_after is not None:
            return retry_after, None
        return None, ("redis", member)

    def status(self, key: str) -> tuple[int, float]:
        """返回 (剩余次数, 窗口重置剩余秒数)，不记录新请求。"""
        result = self._eval(
            _STATUS_SCRIPT, key, self.window_sec, self.limit, read_only=True
        )
        if result is None:
            return self._fallback.status(key)
        remaining, reset = result
        return max(0, int(self._as_float(remaining))), max(
            0.0, self._as_float(reset)
        )

    def reset(self) -> None:
        """清空该实例的进程内回退状态，并删除 Redis 中同名桶的全部键。"""
        self._fallback.reset()
        self._degraded_until = 0.0
        self._read_failed_until = 0.0
        self._degraded = self._get_client() is None
        self._corrupt_keys.clear()
        self._corrupt_log_at.clear()
        client = self._client
        if client is None:
            return
        try:
            keys = list(
                client.scan_iter(
                    match=f"{REDIS_KEY_PREFIX}:{self.name}:*", count=500
                )
            )
            if keys:
                client.delete(*keys)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响服务
            logger.warning(
                "清理 Redis 限流键失败：%s",
                _safe_log_text(redact_secret(exc)),
            )


def create_rate_limiter(
    name: str,
    limit: int,
    window_sec: float,
    redis_client: Any = None,
    client_factory: Any = None,
    max_keys: int = MAX_KEYS,
    probe_factory: Any = None,
) -> RateLimiter | RedisRateLimiter:
    """优先创建 Redis 共享限流器；未提供客户端 / 工厂时使用进程内实现。

    配置了 ``REDIS_URL`` 但启动时不可达时传 ``client_factory``（如
    ``get_shared_redis_client``）：先回退进程内计数，工厂可用后自动重新
    接入共享计数，而不是整个进程生命周期固化为本地限流。
    ``probe_factory`` 是健康 / 指标探测专用的取客户端工厂（应传
    ``wait=False`` 版本，避免探测跟随别人的创建波次超出预算）。
    ``max_keys`` 只约束进程内实现（含 Redis 故障回退时的本地桶）。
    """
    if redis_client is not None or client_factory is not None:
        return RedisRateLimiter(
            redis_client,
            name,
            limit,
            window_sec,
            client_factory=client_factory,
            max_keys=max_keys,
            probe_factory=probe_factory,
        )
    return RateLimiter(limit=limit, window_sec=window_sec, max_keys=max_keys)
