"""
存储后端工厂

按配置选择记忆后端（未配置或连接失败时自动回退，保证本地开箱即用）：

- 短期记忆：配置 ``REDIS_URL`` → RedisShortTermMemory；否则进程内 ShortTermMemory
- 长期记忆：配置 ``DATABASE_URL`` → PostgresLongTermMemory；否则 JSON 文件 LongTermMemory

连接失败会记录一次警告并进入 60 秒冷却，避免每个会话都等待连接超时。
"""
import logging
import re
import threading
import time
from pathlib import Path
from typing import Any

from config import STORAGE_CONFIG
from context.long_term_memory import LongTermMemory
from context.postgres_long_term_memory import PostgresLongTermMemory
from context.short_term_memory import (
    RedisShortTermMemory,
    ShortTermMemory,
    applied_key,
    discard_pending_ops,
    note_redis_operation_failure,
    queue_clear,
    redis_short_term_available,
    redis_short_term_degraded,
    reset_redis_degraded,
    seen_key,
    seen_queue_key,
    session_key,
    tomb_key,
    tomb_queue_key,
)
from utils.access_log import _safe_log_text
from utils.errors import MemoryPersistenceError
from utils.log_redact import redact_secret

logger = logging.getLogger(__name__)

def _redact_url(url: str) -> str:
    """隐藏 Redis URL 中的密码，避免日志泄露。

    用户信息段可能在密码中包含未转义的 ``@``，按最后一个 ``@`` 切分
    （与 ``urlsplit`` / redis-py 的解析一致），不能停在第一个 ``@``；
    redis-py 同样接受查询串里的 ``password=`` / ``pwd=`` 参数，也要脱敏。
    """
    url = re.sub(r"://[^/]*@", "://***@", url)
    return re.sub(
        r"([?&](?:password|passwd|pwd|auth)=)[^&#]*",
        r"\1***",
        url,
        flags=re.IGNORECASE,
    )

ShortTermStore = ShortTermMemory | RedisShortTermMemory
LongTermStore = LongTermMemory | PostgresLongTermMemory

_FAILED_UNTIL: dict[str, float] = {}
_FAILURE_COOLDOWN_SEC = 60.0
# 惰性创建客户端必须互斥：冷却到期后的第一波并发请求各自 from_url + ping
# 会在 Redis 仍不可达时同时排 1.5 秒超时（放大成连接风暴），恢复时又会
# 创建多个连接池而只有一个进缓存、其余被各会话长期持有
_redis_lock = threading.Lock()
# 按 URL 缓存客户端：配置热更新（redis_url 改变 + reset_failure_cache）后
# 旧 URL 的客户端不会再被新配置的调用复用；reset 递增代数，在途创建完成时
# 代数已变则丢弃结果、不写回缓存
_redis_clients: dict[str, Any] = {}
# 单飞事件：同一 URL 的并发创建者等待 leader 完成，而不是各自排队 ping；
# 锁只在读写缓存 / 事件时持有，from_url + ping 的网络等待不占全局锁
_redis_creating: dict[str, threading.Event] = {}
_redis_generation = 0
_CREATE_WAIT_SEC = 5.0
# PostgreSQL 创建单飞：失败冷却到期后的第一波并发请求不能各自发起
# psycopg.connect（connect_timeout=3s）——数据库仍不可用时会把工作线程
# 整批钉在连接超时上，60 秒边界反复制造连接风暴。leader 失败后其余等待者
# 直接按降级处理（strict 抛持久化错误），不再逐个重试。
_pg_lock = threading.Lock()
_pg_creating: dict[str, threading.Event] = {}
_PG_CREATE_WAIT_SEC = 5.0
# 瞬时启动错误的有界重试：docker compose / K8s 的数据库容器会在首次
# initdb 或重启期间返回 57P03（starting up）或短暂 connection refused，
# 一次探测失败就进入 60 秒冷却会让应用在数据库刚就绪时仍写 JSON。
# 只重试明确的「正在启动 / 拒绝连接」，总等待 < 1 秒，不超过 leader 的
# 5 秒等待窗口
_PG_CONNECT_ATTEMPTS = 3
_PG_CONNECT_BACKOFF_SEC = (0.25, 0.5)
# 最近一次实际返回的后端（describe_backends 用真实状态而不是仅凭时间戳
# 推断：冷却过期后、下一次成功创建之前，实际仍在使用回退后端）
_ACTUAL_BACKEND: dict[str, str] = {}
# 本进程还没创建过长期记忆时的一次只读连通性探测（/api/health 与
# /api/metrics 用）：只凭「配置了 DSN 且未进入冷却」推断 postgres 会让
# 数据库不可达的新实例一直报绿，与 doctor 的真实连通性检查结论相反。
# 单飞 + 失败冷却：探测成功写入 _ACTUAL_BACKEND 后不再重复连接。
_pg_probe_lock = threading.Lock()
_PG_PROBE_TIMEOUT_SEC = 2.0
# describe_backends 对「已启用 PG」的节流复验：一次成功建连后
# _ACTUAL_BACKEND 会一直停留 postgres，数据库运行中停机不会被纯健康 /
# 指标轮询发现（只有下一次 store 创建失败才会纠正）。每 30 秒最多复用
# _probe_postgres_backend 复验一次（单飞 + 失败冷却，不放大连接）。
_PG_VERIFY_INTERVAL_SEC = 30.0
_pg_last_verify: dict[str, float] = {}
# 「从未复验」哨兵：monotonic 的零点未定义（Linux 上以开机为起点），
# 用 0.0 当「很久以前」会让开机 30 秒内的首次健康 / 指标轮询把
# 「尚未复验」误判成「刚复验过」，进而上报未降级/已回退的错误结论
_PG_NEVER_VERIFIED = float("-inf")


def _failed_recently(key: str) -> bool:
    return _FAILED_UNTIL.get(key, 0.0) > time.monotonic()


def _mark_failed(key: str) -> None:
    _FAILED_UNTIL[key] = time.monotonic() + _FAILURE_COOLDOWN_SEC


def _pg_error_is_transient(exc: BaseException) -> bool:
    """连接失败是否可能只是数据库正在启动 / 短暂拒绝（值得立即重试）。

    只匹配明确的瞬时信号：SQLSTATE 57P03（cannot_connect_now）与驱动
    文案里的 starting up / shutting down / connection refused。认证失败、
    库不存在、超时等一律不重试。
    """
    sqlstate = getattr(exc, "sqlstate", None)
    if not sqlstate:
        sqlstate = getattr(getattr(exc, "diag", None), "sqlstate", None)
    if sqlstate == "57P03":
        return True
    text = str(exc).lower()
    return any(
        marker in text
        for marker in (
            "the database system is starting up",
            "the database system is shutting down",
            "connection refused",
        )
    )


def _create_postgres_memory(user_id: str, dsn: str) -> PostgresLongTermMemory:
    """创建 PostgreSQL 长期记忆，瞬时启动错误按有界退避重试。"""
    last_attempt = _PG_CONNECT_ATTEMPTS - 1
    for attempt in range(_PG_CONNECT_ATTEMPTS):
        try:
            return PostgresLongTermMemory(user_id, dsn)
        except Exception as exc:  # noqa: BLE001 - 由调用方决定回退 / strict
            if attempt >= last_attempt or not _pg_error_is_transient(exc):
                raise
            time.sleep(_PG_CONNECT_BACKOFF_SEC[min(attempt, len(_PG_CONNECT_BACKOFF_SEC) - 1)])
    raise AssertionError("unreachable")


def _get_redis_client(url: str, force: bool = False, wait: bool = True):
    """返回共享 Redis 客户端；``force=True`` 时跳过失败冷却强制尝试一次。

    删除会话 / 故障重放前的墓碑检查这类低频关键路径不能因冷却期返回
    None 而静默跳过共享保护：冷却只该节省高频枚举的等待时间。
    创建 / ping 全程持模块锁（双重检查）：并发波次只允许一个真实创建者，
    其余等待后命中缓存或冷却，避免连接风暴与多连接池泄漏。

    ``wait=False`` 供健康 / 指标等只读视图：创建在途时直接返回当前缓存
    状态（通常为 None，即显示回退后端），不等别人的创建波次——跟随者最多
    等 ``_CREATE_WAIT_SEC``，未限流的健康洪泛会把共享线程池占满。
    """
    global _redis_generation
    if not url:
        # 空 URL（默认本地部署从未配置 Redis）不是故障：不创建客户端、
        # 不进入失败冷却、不打「Redis 不可用」告警
        return None
    with _redis_lock:
        client = _redis_clients.get(url)
        if client is not None:
            return client
        if not force and _failed_recently(f"redis:{url}"):
            return None
        existing = _redis_creating.get(url)
        if existing is None:
            leader = True
            event = threading.Event()
            _redis_creating[url] = event
            generation = _redis_generation
        else:
            leader = False
            event = existing
    if not leader:
        if not wait:
            # 健康 / 指标视图不等创建波次：直接按当前缓存状态返回
            with _redis_lock:
                return _redis_clients.get(url)
        # 从_url + ping 的网络等待不占全局锁：等待同一 URL 的 leader 完成
        event.wait(_CREATE_WAIT_SEC)
        with _redis_lock:
            return _redis_clients.get(url)
    try:
        try:
            import redis
        except ImportError:
            # 缺 redis 包时同样进入失败冷却：否则每个回合都重新 import 并
            # 打一条 WARNING（冷却到期后自动重探，装好即可恢复）
            _mark_failed(f"redis:{url}")
            logger.warning("redis 未安装，短期记忆回退为进程内实现")
            return None
        try:
            client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=1.5,
                socket_timeout=1.5,
            )
            client.ping()
        except Exception as exc:  # noqa: BLE001 - 连接失败回退
            _mark_failed(f"redis:{url}")
            logger.warning(
                "Redis 不可用（%s），短期记忆回退为进程内实现",
                _safe_log_text(redact_secret(exc)),
            )
            return None
        with _redis_lock:
            if generation == _redis_generation:
                _redis_clients[url] = client
            else:
                # reset 发生在创建期间：丢弃旧配置的客户端，不写回缓存
                client = _redis_clients.get(url)
        if client is not None:
            logger.info("Redis 短期记忆已启用: %s", _redact_url(url))
        return client
    finally:
        with _redis_lock:
            if _redis_creating.get(url) is event:
                _redis_creating.pop(url, None)
        event.set()


def get_shared_redis_client(force: bool = False, wait: bool = True) -> Any | None:
    """返回共享 Redis 客户端（供限流等模块复用连接池）。

    未配置 ``REDIS_URL``、Redis 不可用或处于失败冷却期时返回 None；
    ``force=True`` 跳过失败冷却（供删除 / 重放等关键路径重试一次）。
    ``wait=False`` 供健康 / 指标等只读视图：创建在途时直接返回当前缓存
    状态，不等别人的创建波次（跟随者最多等 5 秒，会超出探测预算）。
    """
    url = STORAGE_CONFIG.get("redis_url") or ""
    if not url:
        return None
    return _get_redis_client(url, force=force, wait=wait)


def get_cached_redis_client() -> Any | None:
    """只读返回已缓存的共享客户端；绝不创建、也不等待创建波次。

    供持有存储写锁（JSON 文件锁 / PG 事务锁）的路径使用：锁内不允许
    发起 ``from_url + ping``，也不能跟随最长 5 秒的单飞等待，否则健康
    数据写入会在锁预算内被拖成持久化 503。缓存里没有客户端时按既有
    「共享通道不可用 → 回退进程内墓碑」语义处理。
    """
    url = STORAGE_CONFIG.get("redis_url") or ""
    if not url:
        return None
    with _redis_lock:
        return _redis_clients.get(url)


def shared_redis_configured() -> bool:
    """是否配置了共享 Redis（区分「未配置」与「配置但暂不可用」）。"""
    return bool(STORAGE_CONFIG.get("redis_url") or "")


# 偏好版本键的本地失败冷却：共享客户端一旦被缓存，_failed_recently 不会
# 在取客户端时生效；Redis 中途变黑洞（丢包不复位）会让每次 GET / INCR
# 都等满 1.5 秒 socket 超时——偏好读取每轮 1-2 次、导入每条偏好一次，
# 必须像墓碑 / 限流一样做操作级冷却
_PREF_VERSION_FAILURE_COOLDOWN_SEC = 60.0
_pref_version_failed_until = 0.0


def pref_version_client() -> Any | None:
    """偏好版本键专用客户端：操作失败后的冷却期内直接返回 None。"""
    if time.monotonic() < _pref_version_failed_until:
        return None
    return get_shared_redis_client()


def note_pref_version_failure(exc: BaseException) -> None:
    """偏好版本操作失败：进入 60 秒本地冷却，并同步 Redis 可用性标记。"""
    global _pref_version_failed_until
    _pref_version_failed_until = (
        time.monotonic() + _PREF_VERSION_FAILURE_COOLDOWN_SEC
    )
    note_redis_operation_failure(exc)


def note_pref_version_success() -> None:
    """偏好版本操作成功：复位 Redis 可用性标记（健康接口口径）。"""
    try:
        from context.short_term_memory import note_redis_operation_success

        note_redis_operation_success()
    except Exception:  # noqa: BLE001 - 标记失败不影响主流程
        pass


def reset_pref_version_failure() -> None:
    """清空偏好版本冷却（测试隔离 / 配置热更新）。"""
    global _pref_version_failed_until
    _pref_version_failed_until = 0.0


# 会话列表 / 用量缓存的跨进程版本键：导入 + 迟到删除回滚可能让「条数 +
# 首尾」指纹回到原值（净零），执行导入的进程本地失效无法通知其它 worker。
# 与 aligo:prefver 同一约定：导入结束后 INCR，读侧把版本并入缓存指纹。
_SESSION_VERSION_KEY_PREFIX = "aligo:sessver"
_SESSION_VERSION_TTL_SEC = 86400
_SESSION_VERSION_FAILURE_COOLDOWN_SEC = 60.0
_session_version_failed_until = 0.0

# INCR 与 EXPIRE 同一脚本：两条命令之间断开会留下无 TTL 的永久版本键。
# 新键（或 24h 后过期重建）不能恒从 "1" 起：旧缓存里的版本可能是
# "1"/"2"，回绕后等值判断会把「已失效」误判为未变。INCR 得 1 时改写成
# 当前毫秒种子（真实时间必然大于任何旧版本），后续 bump 继续在其上
# INCR，仍单调
_SESSION_VERSION_BUMP_LUA = """
local v = redis.call('INCR', KEYS[1])
if v == 1 then
  redis.call('SET', KEYS[1], ARGV[2])
end
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
return 1
"""


def bump_shared_version_key(client: Any, key: str, ttl_sec: int) -> None:
    """原子推进共享版本键（INCR + 新键毫秒种子 + EXPIRE）。

    版本值只做等值比较：普通 INCR 在键过期 / 逐出后从 "1" 重新计数，
    可能与旧缓存里的 "1"/"2" 撞车，让「已失效」被误判为未变。新键改写
    为当前毫秒种子（真实时间必然大于任何旧版本），后续 bump 继续在其上
    INCR；种子在滚动升级期间与旧写者并存也安全。

    不支持 EVAL 的客户端（测试假实现 / 受限代理）退回 INCR/EXPIRE；
    可写 ``set`` 时同样在新键上写入种子。
    """
    seed = str(int(time.time() * 1000))
    eval_fn = getattr(client, "eval", None)
    if callable(eval_fn):
        try:
            eval_fn(_SESSION_VERSION_BUMP_LUA, 1, key, str(ttl_sec), seed)
            return
        except Exception:  # noqa: BLE001 - 退回两命令口径
            logger.debug(
                "版本键 Lua 推进失败，退回 INCR/EXPIRE", exc_info=True
            )
    value = client.incr(key)
    setter = getattr(client, "set", None)
    if value == 1 and callable(setter):
        setter(key, seed)
    client.expire(key, ttl_sec)


def session_version_client() -> Any | None:
    """会话版本键专用客户端：操作失败后的冷却期内直接返回 None。"""
    if time.monotonic() < _session_version_failed_until:
        return None
    return get_shared_redis_client()


def note_session_version_failure(exc: BaseException) -> None:
    """会话版本操作失败：进入 60 秒本地冷却，并同步 Redis 可用性标记。"""
    global _session_version_failed_until
    _session_version_failed_until = (
        time.monotonic() + _SESSION_VERSION_FAILURE_COOLDOWN_SEC
    )
    note_redis_operation_failure(exc)


def note_session_version_success() -> None:
    """会话版本操作成功：复位 Redis 可用性标记（健康接口口径）。"""
    try:
        from context.short_term_memory import note_redis_operation_success

        note_redis_operation_success()
    except Exception:  # noqa: BLE001 - 标记失败不影响主流程
        pass


def reset_session_version_failure() -> None:
    """清空会话版本冷却（测试隔离 / 配置热更新）。"""
    global _session_version_failed_until
    _session_version_failed_until = 0.0


def _session_version_key(user_id: str, session_id: str | None = None) -> str:
    key = f"{_SESSION_VERSION_KEY_PREFIX}:{user_id}"
    if session_id:
        key = f"{key}:{session_id}"
    return key


def read_session_cache_version(
    user_id: str, *, session_id: str | None = None
) -> str | None:
    """读取跨进程会话缓存版本；未配置 Redis / 读取失败返回 None。

    不给 ``session_id`` 时为用户级版本（跨会话长期总结 / 会话聚合缓存）；
    给定时为会话级版本（当前会话的滚动摘要），其它会话的删除不影响它。

    键不存在按 "0" 处理（与首次导入前一致）；读取失败退回进程内指纹
    语义，不能把故障当成「版本变了」让每次请求都全量重算。
    """
    try:
        client = session_version_client()
        if client is None:
            return None
        raw = client.get(_session_version_key(user_id, session_id))
    except Exception as exc:  # noqa: BLE001 - Redis 故障退回本地指纹
        note_session_version_failure(exc)
        return None
    note_session_version_success()
    if raw is None:
        return "0"
    if isinstance(raw, bytes):
        return raw.decode("ascii", "replace")
    return str(raw)


def bump_session_cache_version(
    user_id: str, *, session_id: str | None = None, force: bool = False
) -> bool:
    """推进跨进程会话缓存版本（导入 / 迟到回滚结束后调用）。

    不给 ``session_id`` 时推进用户级版本（长总结 / 聚合缓存）；给定时
    只推进该会话的滚动摘要版本。

    ``force=True`` 跳过失败冷却真实尝试一次（删除 / 导入等关键路径，
    尤其版本键已在故障冷却期内）；失败返回 False，不影响调用方的主
    流程（缓存最多停留到 TTL 过期）；关键路径失败至少留一条 warning。
    """
    try:
        client = (
            get_shared_redis_client(force=True)
            if force
            else session_version_client()
        )
        if client is None:
            if force:
                logger.warning(
                    "推进会话缓存版本失败：Redis 不可用（%s）",
                    _session_version_key(user_id, session_id),
                )
            return False
        bump_shared_version_key(
            client,
            _session_version_key(user_id, session_id),
            _SESSION_VERSION_TTL_SEC,
        )
    except Exception as exc:  # noqa: BLE001 - 版本推进失败不阻断导入
        note_session_version_failure(exc)
        if force:
            logger.warning(
                "推进会话缓存版本失败（%s）: %s",
                _session_version_key(user_id, session_id),
                _safe_log_text(redact_secret(exc)),
            )
        return False
    note_session_version_success()
    return True


def create_short_term_memory(
    session_id: str, max_turns: int = 10, user_id: str = ""
) -> ShortTermStore:
    """创建短期记忆：优先 Redis（如已配置且可用），否则进程内滑动窗口。"""
    url = STORAGE_CONFIG.get("redis_url") or ""
    if url:
        client = _get_redis_client(url)
        ttl = int(STORAGE_CONFIG.get("redis_ttl_sec", 3600))
        if ttl < 1:
            # 常见误解「0 = 永不过期」：Redis 的 EXPIRE 收到非正数会直接
            # 删键，短期记忆会静默全空。这里显式告警并按 1 秒生效。
            logger.warning(
                "REDIS_TTL_SEC=%s 非法（必须 >= 1），已按 1 秒处理", ttl
            )
            ttl = 1
        # 连接暂不可用（启动失败 / 工厂 60 秒冷却）时仍返回 Redis 实现：
        # 调用会走故障路径（影子缓存 + 操作日志），恢复后由后续实例重放。
        # 回退纯内存实现会让故障期的删除 / 清空彻底丢失（与
        # clear_short_term_session 的 queue_clear 兜底不对称）。
        # 保留客户端工厂：实例启动时拿不到客户端也可以在工厂恢复后自动
        # 重新接入，而不是永久停留在影子缓存。
        _ACTUAL_BACKEND["short_term"] = "redis"
        return RedisShortTermMemory(
            client,
            session_id,
            max_turns=max_turns,
            ttl_sec=ttl,
            user_id=user_id,
            client_factory=get_shared_redis_client,
        )
    _ACTUAL_BACKEND["short_term"] = "memory"
    return ShortTermMemory(max_turns=max_turns)


def _clear_json_quarantine_marker(
    user_id: str, storage_path: str | Path | None
) -> None:
    """PostgreSQL 成功接管后清理 JSON 回退载体的隔离标记。

    标记是「JSON 回退文件刚被隔离」的跨实例证据；权威数据在 PostgreSQL
    时它只会让之后每次 PG 故障把账号整账号 503（且恢复入口同样不可用，
    提示的恢复动作无从执行）。``.corrupt-*`` 备份保留，供人工恢复。
    """
    try:
        if storage_path is None:
            from utils.paths import default_data_root

            storage = default_data_root() / "memory"
        else:
            storage = Path(storage_path)
            if not storage.is_absolute():
                storage = Path(__file__).resolve().parent.parent / storage
        marker = storage / f"{user_id}.json.quarantine"
        # Windows 并发读取共享冲突：短暂重试（与存储层清标记同口径）
        deadline = time.monotonic() + 1.5
        while True:
            try:
                marker.unlink(missing_ok=True)
                return
            except OSError as exc:
                if time.monotonic() >= deadline:
                    logger.warning("清理 JSON 隔离标记失败: %s", exc)
                    return
                time.sleep(0.03)
    except OSError:
        pass


def create_long_term_memory(
    user_id: str,
    storage_path: str | Path | None = None,
    strict: bool = False,
    allow_quarantined: bool = False,
) -> LongTermStore:
    """创建长期记忆：优先 PostgreSQL（如已配置且可用），否则 JSON 文件。

    ``strict=True`` 用于删除等破坏性操作：配置了 PostgreSQL 但当前不可用
    （连接失败 / 失败冷却期）时抛 ``MemoryPersistenceError``，而不是静默
    回退到 JSON——在回退库上「删除成功」会留下 PostgreSQL 里的数据，冷却
    结束后会话 / 消息重新出现。

    ``allow_quarantined=True`` 仅用于恢复入口（user-import / /api/import）：
    记忆文件损坏被隔离后，只有恢复备份能重建主文件；普通实例在「主文件
    缺失 + 存在 .corrupt-* 隔离备份」时拒绝写回重建。
    """
    dsn = STORAGE_CONFIG.get("postgres_dsn") or ""
    if dsn and not _failed_recently(f"postgres:{dsn}"):
        # 冷却到期后的第一波并发只让一个 leader 真正连接；其余等待其
        # 结果——leader 失败会重新进入冷却，等待者直接降级而不是各自再排
        # 3 秒连接超时（PG 仍不可用时的连接风暴）
        with _pg_lock:
            existing = _pg_creating.get(dsn)
            if existing is None:
                leader = True
                gate = threading.Event()
                _pg_creating[dsn] = gate
            else:
                leader = False
                gate = existing
        if not leader:
            gate.wait(_PG_CREATE_WAIT_SEC)
            if _failed_recently(f"postgres:{dsn}"):
                _ACTUAL_BACKEND["long_term"] = "json"
                if strict:
                    raise MemoryPersistenceError(
                        "PostgreSQL 处于故障冷却期，操作暂不可用，请稍后再试"
                    )
                return LongTermMemory(
                    user_id,
                    storage_path,
                    allow_quarantined=allow_quarantined,
                    pg_fallback=True,
                )
            with _pg_lock:
                leader_in_flight = _pg_creating.get(dsn) is gate
            if leader_in_flight:
                # leader 的连接 / 首次建表超过等待窗口（冷 DNS、DDL 慢）：
                # 等待者不能再各自发起连接（单飞在最需要它的场景下反而
                # 放大成连接风暴），按暂不可用降级。leader 稍后成功会把
                # _ACTUAL_BACKEND 切回 postgres。
                _ACTUAL_BACKEND["long_term"] = "json"
                if strict:
                    raise MemoryPersistenceError(
                        "PostgreSQL 初始化仍在进行，操作暂不可用，请稍后再试"
                    )
                return LongTermMemory(
                    user_id,
                    storage_path,
                    allow_quarantined=allow_quarantined,
                    pg_fallback=True,
                )
        try:
            memory = _create_postgres_memory(user_id, dsn)
            _ACTUAL_BACKEND["long_term"] = "postgres"
            _pg_last_verify[dsn] = time.monotonic()
            _clear_json_quarantine_marker(user_id, storage_path)
            logger.info("PostgreSQL 长期记忆已启用")
            return memory
        except Exception as exc:  # noqa: BLE001 - 连接失败回退
            _mark_failed(f"postgres:{dsn}")
            logger.warning(
                "PostgreSQL 不可用（%s），长期记忆回退为 JSON 文件",
                _safe_log_text(redact_secret(exc)),
            )
            if strict:
                _ACTUAL_BACKEND["long_term"] = "json"
                raise MemoryPersistenceError(
                    f"PostgreSQL 不可用：{redact_secret(exc)}"
                ) from exc
        finally:
            if leader:
                with _pg_lock:
                    _pg_creating.pop(dsn, None)
                gate.set()
    elif dsn and strict:
        # 健康检查 / 指标按真实后端上报：冷却期内即使只有 strict 请求，
        # 也不能继续显示 postgres（此前 _ACTUAL_BACKEND 停留旧值）
        _ACTUAL_BACKEND["long_term"] = "json"
        raise MemoryPersistenceError(
            "PostgreSQL 处于故障冷却期，删除操作暂不可用，请稍后再试"
        )
    _ACTUAL_BACKEND["long_term"] = "json"
    return LongTermMemory(
        user_id,
        storage_path,
        allow_quarantined=allow_quarantined,
        pg_fallback=bool(dsn),
    )


def reset_failure_cache() -> None:
    """清空失败冷却、缓存的 Redis 客户端与最近后端记录（测试 / 配置热更新）。

    持模块锁清空：与在途的 ``_get_redis_client`` 创建互斥，旧 URL 的客户端
    不会被 reset 之后完成的创建写回缓存。已经直接缓存客户端的消费方
    （限流器实例、已建会话的短期记忆、Web 状态）仍持有旧客户端，热更新后
    需重启进程才能全部切到新实例。
    """
    global _redis_generation
    with _redis_lock:
        _FAILED_UNTIL.clear()
        _redis_clients.clear()
        _ACTUAL_BACKEND.clear()
        _pg_last_verify.clear()
        # 在途创建完成时按代数丢弃结果，reset 之后旧客户端不会写回缓存
        _redis_generation += 1
    reset_redis_degraded()
    reset_pref_version_failure()
    reset_session_version_failure()


def _probe_postgres_backend(dsn: str) -> bool | None:
    """只读探测 PostgreSQL 连通性（不建表），供从未创建过长期记忆时上报。

    与 ``create_long_term_memory`` 用各自的失败冷却键：健康 / 指标轮询
    的探测失败不能把真正的记忆写入一起推入冷却（探测用的只读连接失败
    时，写入路径的首个请求仍应有机会自行建立连接）；探测成功写入
    ``_ACTUAL_BACKEND``。

    返回三态：``True`` 探测成功；``False`` 真实尝试且失败；``None`` 处于
    自身失败冷却期而跳过探测——调用方不能把 ``None`` 当成“刚失败”，
    那会把已被成功写入证实可用的后端误报成回退。
    """
    key = f"postgres-probe:{dsn}"
    with _pg_probe_lock:
        if _failed_recently(key):
            return None
        if (
            time.monotonic() - _pg_last_verify.get(dsn, _PG_NEVER_VERIFIED)
            < _PG_VERIFY_INTERVAL_SEC
        ):
            # 并发健康 / 指标请求共享最近一次成功复验：节流窗口内不再建立
            # 连接（此前 interval 在锁外判定，N 个并发请求会串行连 N 次）
            return _ACTUAL_BACKEND.get("long_term") == "postgres"
        try:
            import psycopg

            conn = psycopg.connect(
                dsn,
                connect_timeout=int(_PG_PROBE_TIMEOUT_SEC),
                options="-c statement_timeout=2000",
            )
            conn.close()
        except Exception as exc:  # noqa: BLE001 - 探测失败按回退处理
            _mark_failed(key)
            logger.warning(
                "PostgreSQL 健康探测失败（%s），长期记忆按 JSON 上报",
                _safe_log_text(redact_secret(exc)),
            )
            return False
        _ACTUAL_BACKEND["long_term"] = "postgres"
        _pg_last_verify[dsn] = time.monotonic()
        return True


def describe_backends(wait_for_create: bool = True) -> dict[str, Any]:
    """返回当前实际使用的后端名称（供 /api/health 与界面展示）。

    ``*_configured`` 表示是否配置了对应后端：配置了但当前回退本地时，
    界面可提示「已配置后端暂不可用」。``wait_for_create=False`` 供健康 /
    指标路径：Redis 客户端正在别的线程创建时不等待其完成（见
    :func:`_get_redis_client`），最坏在极短窗口内显示回退后端。

    长期后端在「本进程尚未创建过」时会做一次有界（≤2 秒）只读连通性
    探测并缓存结果，不再只凭配置推断 ``postgres``——否则数据库不可达的
    新实例会一直上报「未降级」，与 doctor 的实时检查口径相反。已缓存
    为回退（json）且不在故障冷却期时同样按节流复验：PostgreSQL 恢复后
    健康 / 指标轮询能把报告切回 ``postgres``，不会永久误报降级。
    """
    url = STORAGE_CONFIG.get("redis_url") or ""
    dsn = STORAGE_CONFIG.get("postgres_dsn") or ""
    redis_client = (
        _get_redis_client(url)
        if wait_for_create
        else _get_redis_client(url, wait=False)
    )
    short_term = "redis" if url and redis_client is not None else "memory"
    long_term = _ACTUAL_BACKEND.get("long_term")
    if (
        long_term == "postgres"
        and dsn
        and not _failed_recently(f"postgres:{dsn}")
        and time.monotonic() - _pg_last_verify.get(dsn, _PG_NEVER_VERIFIED)
        >= _PG_VERIFY_INTERVAL_SEC
    ):
        # 已启用的 PG 也要定期复验：纯健康 / 指标轮询不会创建 store，
        # 数据库运行中停机后 _ACTUAL_BACKEND 会永远停在 postgres，与
        # doctor 的真连结论相反。复用只读探测（单飞 + 失败冷却）。
        # 探测冷却期（None）不能当作复验失败：那会把已被成功写入证实
        # 可用的后端误报成 json 回退（写入路径用的是独立冷却键）。
        probed = _probe_postgres_backend(dsn)
        if probed is True:
            long_term = "postgres"
        elif probed is False:
            _ACTUAL_BACKEND["long_term"] = "json"
            long_term = "json"
    elif (
        long_term == "json"
        and dsn
        and not _failed_recently(f"postgres:{dsn}")
    ):
        # 回退缓存同样要复验：纯健康 / 指标轮询不会创建 store，PostgreSQL
        # 运行中停机一次后即使恢复，报告也会永远停在 json（与 doctor 的真
        # 连口径相反）。探测失败时函数自身续 60 秒冷却，持续不可用时最多
        # 每 60 秒一次有界（≤2 秒）连接，与「从未创建过」分支同一预算
        if _probe_postgres_backend(dsn):
            long_term = "postgres"
    if long_term is None:
        # 本进程还没创建过长期记忆：不能只凭配置推断 postgres——数据库
        # 不可达的新实例会一直报「已降级=false」，与 doctor 的连通性检查
        # 相反。做一次有界只读探测，失败进入冷却并按回退上报。
        if not dsn or _failed_recently(f"postgres:{dsn}"):
            long_term = "json"
        elif _probe_postgres_backend(dsn):
            long_term = "postgres"
        else:
            long_term = "json"
    return {
        "short_term": short_term,
        "long_term": long_term,
        "short_term_configured": bool(url),
        "long_term_configured": bool(dsn),
        # 配置了 Redis 但当前用不上（启动时不可达 / 运行中故障回退进程内）。
        # 三条判据缺一不可：degraded() 只看冷却窗口（到期后即使从未成功过
        # 也返回 False）、available() 看最近一次 Redis 操作是否成功
        "short_term_degraded": bool(url)
        and (
            short_term != "redis"
            or redis_short_term_degraded()
            or not redis_short_term_available()
        ),
        # 配置了 PostgreSQL 但连接失败、长期记忆已回退本地 JSON
        "long_term_degraded": bool(dsn) and long_term == "json",
    }


def clear_short_term_session(session_id: str, user_id: str = "") -> None:
    """删除某个会话的 Redis 短期记忆（未启用 Redis 时为空操作）。

    同时清理旧格式键（``aligo:session:{id}:messages``），便于升级后回收遗留
    数据；并丢弃本进程内该键排队的故障期操作——删除会话后同一 session_id
    再被使用时，旧会话排队的消息 / 删除动作不能重放进新会话。
    """
    keys = {session_key(session_id)}
    # 排队操作只登记给「后续实例会使用」的键：带 user_id 时实例一律使用
    # 用户维度键，旧格式键没有任何重放者，登记只会占用注册表槽位
    replay_key = session_key(session_id, user_id) if user_id else session_key(session_id)
    if user_id:
        keys.add(replay_key)
    for key in keys:
        discard_pending_ops(key)
    url = STORAGE_CONFIG.get("redis_url") or ""
    if not url:
        return
    client = _get_redis_client(url)
    if client is None:
        # 启动 / 重连失败时客户端尚不可用（工厂 60 秒冷却）：同样要登记
        # 整键删除，否则冷却结束、会话 ID 被复用后会读到已删除的旧对话
        logger.warning("Redis 客户端不可用，登记会话清理（%s）", session_id)
        queue_clear(replay_key)
        return
    try:
        # applied / seen / seenq 必须随消息键一起删除：seen 残留会让之后
        # 回填 / 重放的同批历史被内容指纹永久跳过，空窗口再也进不了历史
        client.delete(
            *keys,
            *[applied_key(key) for key in keys],
            *[seen_key(key) for key in keys],
            *[seen_queue_key(key) for key in keys],
            *[tomb_key(key) for key in keys],
            *[tomb_queue_key(key) for key in keys],
        )
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响主流程
        logger.warning("清理 Redis 会话失败（%s）: %s", session_id, exc)
        # 这是一次真实 Redis 操作失败：健康接口的可用性标志必须跟着变
        # （连接级故障进入冷却），不能只登记重放让状态显示正常
        note_redis_operation_failure(exc)
        # 删除失败时登记整键删除：墓碑（3600 秒）过期后复用同一
        # session_id 时，下一次访问会先重放它，不会读到旧对话
        queue_clear(replay_key)


def discard_short_term_tombstones(
    session_id: str, user_id: str, content_ids: list[str]
) -> None:
    """解除指定消息指纹的删除墓碑（备份恢复后调用；未启用 Redis 时为空操作）。

    只删备份里确实恢复的消息指纹：其它被删除轮次的墓碑保持原样，故障
    重放 / 回填不会复活用户真正删掉的内容。不做失败重放——这是尽力而为
    的解禁，失败时下一次导入会再次尝试（墓碑 TTL 内未解除的轮次只是
    暂时回填不进去，不影响长期记忆与 UI）。
    """
    ids = sorted({str(cid) for cid in content_ids if cid})
    if not ids:
        return
    url = STORAGE_CONFIG.get("redis_url") or ""
    if not url:
        return
    key = session_key(session_id, user_id) if user_id else session_key(session_id)
    client = _get_redis_client(url)
    if client is None:
        return
    try:
        # 集合与队列项一次 pipeline 发完：备份恢复按会话传入恢复的**全部**
        # 消息指纹（单账号上限 20 万条），逐条 LREM 会把导入 worker 串行
        # 阻塞在 N+1 次往返上（45k 指纹回环实测约 8 秒）。transaction=False
        # 保持「尽力而为」语义：异常仍整体落入下方 except 并登记健康降级
        pipe = client.pipeline(transaction=False)
        pipe.srem(tomb_key(key), *ids)
        # 队列与集合一一对应：解禁墓碑时同步移除队列项
        for cid in ids:
            pipe.lrem(tomb_queue_key(key), 0, cid)
        pipe.execute()
    except Exception as exc:  # noqa: BLE001 - 解禁失败不影响已完成的恢复
        logger.warning("解除短期记忆墓碑失败（%s）: %s", session_id, exc)
        # 这是一次真实 Redis 操作失败：健康接口的可用性标志必须跟着变
        note_redis_operation_failure(exc)
