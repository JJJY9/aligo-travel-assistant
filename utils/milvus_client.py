"""
进程内共享的 Milvus Lite 客户端

同一个 ``milvus_lite.db`` 被多个 RAGKnowledgeAgent（Web 多会话、测试）或
知识库状态查询同时打开时，Milvus Lite 会因文件锁冲突失败；这里按数据库路径
缓存客户端，所有调用方复用同一个连接。进程退出时可由操作系统释放句柄，
需要强制关闭时调用 :func:`shutdown_milvus_clients`。
"""
import logging
import os
import sys
import threading
import time
import weakref
from typing import Any

logger = logging.getLogger(__name__)


class MilvusLockedError(RuntimeError):
    """知识库文件锁被另一个进程持有（通常是正在运行的 Web 服务）。"""


class MilvusClientBusyError(RuntimeError):
    """本进程正在创建该知识库连接，等待超时（稍后重试即可）。"""


def _lock_held_by_other_process(db_path: str) -> bool:
    """探测 Milvus Lite 的 LOCK 文件是否被其它进程持有。

    milvus-lite 把真正的 DataDirLockedError 吞成
    ``ConnectionConfigException("Open local milvus failed")``，原因到不了
    调用方；只能按 3.x 的目录布局直接对 ``LOCK`` 文件做一次非阻塞加锁
    探测（2.x 是单文件库，没有 LOCK 子文件 → 返回 False）。
    """
    lock_path = os.path.join(str(db_path), "LOCK")
    if not os.path.isfile(lock_path):
        return False
    try:
        # 锁文件不承载数据，但 0644 会让其他本地用户可直接打开探测；
        # 与 utils/file_lock 同口径按 0600 创建（Windows 忽略 mode）
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return False
    try:
        if sys.platform == "win32":
            import msvcrt

            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            try:
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            return False
        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)

# 已发放的最大实体 id（客户端对象 → (集合, 字段) → id）：弱引用键，避免
# 不同测试 / 重连的新客户端因 CPython 复用 id() 而共享旧计数
_LAST_IDS: "weakref.WeakKeyDictionary[Any, dict[tuple[str, str], int]]" = (
    weakref.WeakKeyDictionary()
)
_ID_LOCK = threading.Lock()

# gRPC 使用的 int32 上限，约 24.8 天；保持长连接避免空闲被断开
_GRPC_MAX_MS = "2147483647"
os.environ.setdefault("GRPC_KEEPALIVE_TIME_MS", _GRPC_MAX_MS)
os.environ.setdefault("GRPC_KEEPALIVE_TIMEOUT_MS", "20000")
os.environ.setdefault("GRPC_KEEPALIVE_PERMIT_WITHOUT_CALLS", "0")
os.environ.setdefault("GRPC_HTTP2_MIN_RECV_PING_INTERVAL_WITHOUT_DATA_MS", _GRPC_MAX_MS)
os.environ.setdefault("GRPC_HTTP2_MIN_PING_INTERVAL_WITHOUT_DATA_MS", _GRPC_MAX_MS)

_CLIENTS: dict[str, Any] = {}
_LOCK = threading.RLock()

# 创建单飞与失败冷却：库文件被其它进程锁住 / 目录损坏时，每次请求都完整
# 重试一遍（含 0.5s sleep）会把知识库面板、问答与共享线程池一起拖慢。与
# Redis / 嵌入模型的既有约定一致：同路径只放行一个创建者，失败结果在短
# 冷却期内直接复用，不再逐个请求重新付费。
_CREATE_WAIT_SEC = 5.0
_FAILURE_COOLDOWN_SEC = 5.0
_CREATING: dict[str, threading.Event] = {}
# reset 门闩：close / release_server 在全局锁之外执行（慢盘上可达数秒），
# 期间新建连接被该路径的 Event 挡住，避免 release_server 杀掉刚建好并
# 登记的新客户端；其它路径的取用不再被全局锁串行
_RESETTING: dict[str, threading.Event] = {}
_FAILED_UNTIL: dict[str, float] = {}
_LAST_ERRORS: dict[str, tuple[type[BaseException], str]] = {}
# reset 换代：创建期间发生 reset 时，本次创建结果必须丢弃（旧 server 可能
# 已被 release），不能写回缓存
_GENERATIONS: dict[str, int] = {}
# reset 清理掉的旧客户端已发放的水位：新客户端接管时迁移，保证「进程内
# 单调不复用」在自动重连后仍成立（已删除的高位 id 不能被重新发放）
_PENDING_LAST_IDS: dict[str, dict[tuple[str, str], int]] = {}


def _create_client(db_path: str) -> Any:
    import pymilvus
    from pymilvus import MilvusClient

    options: dict[str, Any] = {
        "grpc_options": {
            "keepalive_time": _GRPC_MAX_MS,
            "keepalive_timeout": "20000",
            "keepalive_permit_without_calls": "0",
            "http2_min_recv_ping_interval_without_data": _GRPC_MAX_MS,
            "http2_min_ping_interval_without_data": _GRPC_MAX_MS,
        },
    }
    # pymilvus 3.x 的 ConnectionManager 按 uri 复用共享连接：close() 只解除
    # 客户端引用，不关闭底层 channel，重连会拿回同一条（可能已损坏的）连接，
    # reset_milvus_client 变成空操作。进程内已按路径缓存客户端，用 dedicated
    # 让 close() 真正关闭，重连才能建出新的 channel。2.x 没有该参数。
    try:
        major = int(str(getattr(pymilvus, "__version__", "2")).split(".", 1)[0])
    except ValueError:
        major = 2
    if major >= 3:
        options["dedicated"] = True
    return MilvusClient(db_path, **options)


def _create_client_with_retry(db_path: str) -> Any:
    """创建客户端；另一进程刚释放文件锁时可能瞬时失败，重试一次。"""
    try:
        return _create_client(db_path)
    except Exception:  # noqa: BLE001 - 仅对首次失败做一次短暂重试
        time.sleep(0.5)
        try:
            return _create_client(db_path)
        except Exception as exc:
            # 锁被其它进程（通常是 Web 服务）持有：给出可操作的提示，
            # 而不是把被吞掉原因的 "Open local milvus failed" 直接冒给
            # 状态 / doctor / CLI 用户
            if (
                "open local milvus failed" in str(exc).lower()
                and _lock_held_by_other_process(db_path)
            ):
                raise MilvusLockedError(
                    "知识库正被另一个进程使用（例如正在运行的 Web 服务），"
                    "请先停止该进程后重试"
                ) from exc
            raise


def _cached_error_locked(db_path: str) -> BaseException | None:
    """冷却期内的失败结果（调用方须持有 ``_LOCK``）；按类型重建异常。

    不能把同一个异常对象交给多个线程 ``raise``：traceback 会被并发改写。
    """
    until = _FAILED_UNTIL.get(db_path)
    if until is None or time.monotonic() >= until:
        _FAILED_UNTIL.pop(db_path, None)
        return None
    kind, message = _LAST_ERRORS.get(db_path, (RuntimeError, "知识库连接失败"))
    # 关键字传 message：pymilvus 的 MilvusException 子类（典型如
    # ConnectionConfigException）签名是 (code, message)，位置传参会把
    # 描述文本塞进 code 字段、错误信息变成空串；不支持关键字 message
    # 的自定义异常（RuntimeError 子类）回退为位置传参
    try:
        return kind(message=message)  # type: ignore[call-arg]
    except TypeError:
        try:
            return kind(message)
        except Exception:  # noqa: BLE001 - 异常类型构造签名不兼容时退回通用类型
            return RuntimeError(message)


def _remember_failure_locked(
    db_path: str, generation: int, exc: BaseException
) -> None:
    if _GENERATIONS.get(db_path, 0) != generation:
        # 创建期间 reset 过：本次失败属于上一代，不污染新连接的冷却
        return
    _FAILED_UNTIL[db_path] = time.monotonic() + _FAILURE_COOLDOWN_SEC
    _LAST_ERRORS[db_path] = (type(exc), str(exc))


def _adopt_pending_ids_locked(db_path: str, client: Any) -> None:
    """把 reset 前旧客户端的 id 水位迁移给新客户端（调用方须持有 ``_LOCK``）。

    锁序固定为 ``_LOCK`` → ``_ID_LOCK``；``next_entity_id`` 等只取
    ``_ID_LOCK``，不会反向加锁。
    """
    with _ID_LOCK:
        pending = _PENDING_LAST_IDS.pop(db_path, None)
        if not pending:
            return
        per_client = _LAST_IDS.get(client)
        if per_client is None:
            per_client = {}
            _LAST_IDS[client] = per_client
        for key, value in pending.items():
            per_client[key] = max(per_client.get(key, 0), value)


def get_milvus_client(db_path: str) -> Any:
    """获取（或创建）进程内共享的 Milvus Lite 客户端。

    同一路径只放行一个创建者：创建（含一次重试）在全局锁之外执行，
    其余调用方有界等待；创建失败进入 5 秒冷却，冷却期内的请求按上次
    异常类型/文案快速失败，不再逐请求重试。
    """
    for _attempt in range(2):
        with _LOCK:
            resetting = _RESETTING.get(db_path)
        if resetting is not None:
            # 本路径正在重置：有界等待结束后重走循环（客户端缓存在锁内
            # 读取，重置线程清掉门闩后新连接才允许创建）
            resetting.wait(_CREATE_WAIT_SEC)
            with _LOCK:
                still_resetting = _RESETTING.get(db_path) is not None
            if still_resetting:
                raise MilvusClientBusyError("知识库正在重连，请稍后重试")
            continue
        with _LOCK:
            client = _CLIENTS.get(db_path)
            if client is not None:
                return client
            cached_error = _cached_error_locked(db_path)
            if cached_error is not None:
                raise cached_error
            event = _CREATING.get(db_path)
            if event is None:
                event = threading.Event()
                _CREATING[db_path] = event
                generation = _GENERATIONS.get(db_path, 0)
                leader = True
            else:
                leader = False
        if not leader:
            # 跟随者：等待领导者完成（成功写入缓存 / 失败写冷却），有界等待
            event.wait(_CREATE_WAIT_SEC)
            with _LOCK:
                client = _CLIENTS.get(db_path)
                if client is not None:
                    return client
                cached_error = _cached_error_locked(db_path)
            if cached_error is not None:
                raise cached_error
            raise MilvusClientBusyError("知识库正在连接，请稍后重试")
        try:
            created = _create_client_with_retry(db_path)
        except BaseException as exc:
            with _LOCK:
                if isinstance(exc, Exception):
                    _remember_failure_locked(db_path, generation, exc)
                if _CREATING.get(db_path) is event:
                    _CREATING.pop(db_path, None)
            event.set()
            raise
        with _LOCK:
            adopted = _GENERATIONS.get(db_path, 0) == generation
            if adopted:
                _CLIENTS[db_path] = created
                _FAILED_UNTIL.pop(db_path, None)
                _LAST_ERRORS.pop(db_path, None)
                _adopt_pending_ids_locked(db_path, created)
            if _CREATING.get(db_path) is event:
                _CREATING.pop(db_path, None)
        event.set()
        if adopted:
            return created
        # reset 在创建期间发生：本次连接可能指向已释放的 server，丢弃重试
        try:
            created.close()
        except Exception:  # noqa: BLE001 - 丢弃路径的关闭失败不影响重试
            pass
    raise MilvusClientBusyError("知识库正在连接，请稍后重试")


def peek_milvus_client(db_path: str) -> Any | None:
    """返回已缓存的共享客户端；不创建新连接。"""
    with _LOCK:
        return _CLIENTS.get(db_path)


def next_entity_id(
    client: Any,
    collection_name: str,
    id_field: str = "id",
    max_scan: int = 16384,
) -> int:
    """返回集合内下一个可用 ``id``（空集合从 1 开始；进程内单调不复用）。

    先 ``load_collection``：Milvus Lite 3.x 新进程中集合默认 released，
    未加载时 query 会直接报错。查询失败时向上抛出，而不是退回行数兜底——
    删除过片段后 row_count 小于最大 id，按行数递增会与已有主键冲突，
    而 Milvus 对重复主键的 insert 会静默覆盖旧实体（数据丢失）。

    单次 query 最多返回 ``max_scan`` 行且顺序不确定；集合超过该规模时
    按 ``id >= 上一批最大值 + 1`` 逐批扫描，避免只看到任意子集而取到
    一个偏小的「最大值」、与已有主键冲突。
    """
    try:
        client.load_collection(collection_name)
    except Exception as exc:  # noqa: BLE001 - 2.x 无该调用；查询失败会在下面暴露
        logger.debug("load_collection before next id skipped: %s", exc)
    with _ID_LOCK:
        per_client = _LAST_IDS.get(client)
        watermark = (
            per_client.get((collection_name, id_field), 0) if per_client else 0
        )
    # 水位单调不减：从已分配的进程内最大 id 起扫仍能找到更大 id，且不必
    # 每次插入都从 0 重扫整库（批量导入时退化为 O(n²)）
    max_id = watermark
    while True:
        rows = client.query(
            collection_name=collection_name,
            filter=f"{id_field} >= {max_id + 1}",
            output_fields=[id_field],
            limit=max_scan,
        )
        if not rows:
            break
        batch_max = max(int(row.get(id_field, 0) or 0) for row in rows)
        if batch_max <= max_id:
            break
        max_id = batch_max
        if len(rows) < max_scan:
            break
    # 进程内单调递增：删除当前最大 id 后也不复用——否则持有旧 id 的客户端
    # 会把删改操作落到另一条新知识上；客户端自动重连（reset）时水位由
    # _PENDING_LAST_IDS 迁移给新客户端，同一数据库路径的进程内单调性不丢
    with _ID_LOCK:
        per_client = _LAST_IDS.get(client)
        if per_client is None:
            per_client = {}
            _LAST_IDS[client] = per_client
        state_key = (collection_name, id_field)
        candidate = max(max_id + 1, per_client.get(state_key, 0) + 1)
        per_client[state_key] = candidate
    return candidate


def record_used_entity_id(
    client: Any,
    collection_name: str,
    last_used: int,
    id_field: str = "id",
) -> None:
    """登记一批插入实际占用的最大 id：批量插入后水位要越过整批。

    ``next_entity_id`` 只把返回的「下一个」登记为水位；一次插入 N 条时
    其余 N-1 个 id 不在水位里，删除整批后新增会复用这些已删除的 id，
    持有旧 id 的标签页 / 脚本会把改删静默落到新知识上。
    """
    with _ID_LOCK:
        per_client = _LAST_IDS.get(client)
        if per_client is None:
            per_client = {}
            _LAST_IDS[client] = per_client
        state_key = (collection_name, id_field)
        per_client[state_key] = max(per_client.get(state_key, 0), int(last_used))


def _release_local_server(db_path: str) -> None:
    """停止该路径的进程内 milvus-lite server，释放数据目录锁与文件句柄。

    milvus-lite 3.x 的 local server 由 ``server_manager`` 按绝对路径缓存；
    ``MilvusClient.close()`` 只关闭 dedicated gRPC 通道，server 与数据库
    句柄会一直保留到进程退出（数据目录的 LOCK 不释放）。Windows 上这会
    让初始化脚本「把不可读的库目录改名后重建」的自愈永远失败——占用者
    正是初始化进程自己。2.x 单文件库暴露同名 API；未安装 milvus-lite
    （CI / 精简环境）或路径未缓存时静默跳过。
    """
    try:
        from milvus_lite.server_manager import server_manager_instance
    except Exception:  # noqa: BLE001 - 未安装 milvus-lite / 旧版本无该模块
        return
    try:
        server_manager_instance.release_server(db_path)
    except Exception:  # noqa: BLE001 - 未缓存 / 已释放：重连不依赖它
        logger.debug("release milvus-lite server failed: %s", db_path, exc_info=True)


def reset_milvus_client(db_path: str) -> None:
    """关闭并移除某个数据库路径的共享客户端（重连时使用）。

    只有慢操作（``client.close`` + 停止本地 server）移出全局 ``_LOCK``：
    持锁期间 ``_RESETTING`` 门闩挡住该路径的新建连接，peek / has_cached
    与其它路径的取用不再被数秒级的 server 释放串行阻塞。已经持有旧
    客户端的在途请求无法阻止（Milvus Lite 不支持事务性替换）——调用方
    失败后由 ``_ensure_connection`` 重试。关闭后同时停止该路径的进程内
    server，确保下一次连接拿到新的 server / channel。
    """
    client: Any = None
    event = threading.Event()
    with _LOCK:
        running = _RESETTING.get(db_path)
        if running is not None:
            # 另一个 reset 正在进行：等它收尾（有界）后直接返回，保持幂等
            wait_for: threading.Event | None = running
        else:
            wait_for = None
            _RESETTING[db_path] = event
            # 换代：创建期间发生的 reset 让在途创建结果作废；同时清掉失败
            # 冷却，重连路径（``_ensure_connection``）复位后必须能立即重试
            _GENERATIONS[db_path] = _GENERATIONS.get(db_path, 0) + 1
            _FAILED_UNTIL.pop(db_path, None)
            _LAST_ERRORS.pop(db_path, None)
            client = _CLIENTS.pop(db_path, None)
            if client is not None:
                # 先取水位再关闭：新客户端接管时迁移，已删除的高位 id 不重新发放
                with _ID_LOCK:
                    last_ids = _LAST_IDS.get(client)
                    if last_ids:
                        pending = _PENDING_LAST_IDS.setdefault(db_path, {})
                        for key, value in last_ids.items():
                            pending[key] = max(pending.get(key, 0), value)
    if wait_for is not None:
        wait_for.wait(_CREATE_WAIT_SEC)
        return
    try:
        if client is not None:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响重连
                pass
            _release_local_server(db_path)
    finally:
        with _LOCK:
            if _RESETTING.get(db_path) is event:
                _RESETTING.pop(db_path, None)
        event.set()


def has_cached_milvus_client(db_path: str) -> bool:
    """该路径是否有缓存中的共享客户端（不含创建中 / 失败冷却中）。

    连接从未成功过（典型是库被另一个进程占锁）时，重连路径不应 reset：
    那会清掉失败冷却并作废在途创建，每次调用都重新付出连接超时，且与
    真实原因（锁被占用）无关。
    """
    with _LOCK:
        return db_path in _CLIENTS


def shutdown_milvus_clients() -> None:
    """关闭并清空所有共享客户端（测试或进程退出前使用）。

    关闭同样放在锁内，避免与并发的 ``get_milvus_client`` 交错，并逐个
    停止对应的进程内 milvus-lite server：只 ``close()`` 时 server 与数据
    目录锁会保持到进程退出，初始化脚本的「改名不可读库后重建」在
    Windows 上必然失败、也删不掉本次新建的库目录。
    """
    with _LOCK:
        clients = list(_CLIENTS.items())
        _CLIENTS.clear()
        _FAILED_UNTIL.clear()
        _LAST_ERRORS.clear()
        _PENDING_LAST_IDS.clear()
        for db_path, _client in clients:
            _GENERATIONS[db_path] = _GENERATIONS.get(db_path, 0) + 1
        for _db_path, client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响退出
                pass
        for db_path, _client in clients:
            _release_local_server(db_path)
