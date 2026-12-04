"""
PostgreSQL 长期记忆后端

启用方式：设置环境变量 ``DATABASE_URL``，例如
    postgresql://aligo:aligo@localhost:5432/aligo

- 表结构首次连接时自动创建（``aligo_`` 前缀，可重复执行）；
- 未配置或连接失败时，由 ``context.storage`` 的工厂回退到 JSON 文件实现；
- 偏好值以 JSONB 存储（字符串 / 列表等类型原样保留）。
"""
import contextlib
import functools
import logging
import secrets
import threading
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import Any

from utils.access_log import _safe_log_text
from utils.chat_import import (
    filter_import_messages,
    message_content_key,
    prepare_import_messages,
    session_dedupe_key,
)
from utils.errors import MemoryPersistenceError, PartialImportError
from utils.entity_normalize import (
    _CITY_ALIASES,
    _CJK_CLASS,
    _CJK_SPACE_CLASS,
    _PROVINCE_PREFIXES,
    _TRAD_FROM,
    _TRAD_TO,
    normalize_city_display,
)
from utils.log_redact import redact_secret
from utils.preference_values import (
    canonical_preference_value,
    expand_legacy_preference_wrapper,
    has_preference_value,
    is_manageable_pref_type,
    merge_preference_value,
    preference_items_equal,
    preference_value_problem,
)
from utils.timestamps import (
    FUTURE_SKEW,
    chronological_key,
    localize_naive,
    parse_iso_datetime,
)
from utils.trip_export import (
    LEGACY_UID_KEY,
    is_calendar_uid,
    normalized_uid_token,
)
from utils.trip_dedupe import MAX_TRIP_ID_DIGITS, trip_id_number
from utils.trip_sort import trip_sort_key
from utils.turn_meta import extract_turn_meta


def _forget_legacy_pref_marks(dsn: str) -> None:
    """丢弃某 DSN 的旧版偏好包裹行迁移标记。

    表结构失效 / 连接重建可能伴随带外数据回退（pg_restore 旧 dump、
    故障切到旧备份）：若进程仍记得「该账号已展开包裹行」，精确偏好读
    会跳过包裹行兜底而在整个进程生命周期内读不到。这里只做快照 + 原子
    discard/pop（set.discard / dict.pop 在 CPython 下原子），不在调用方
    已持有实例锁 / 迁移锁时反向获取新锁。
    """
    if not dsn:
        return
    for mark in _LEGACY_PREF_WRAPPER_READY.copy():
        if mark[0] == dsn:
            _LEGACY_PREF_WRAPPER_READY.discard(mark)
    for mark in list(_LEGACY_PREF_WRAPPER_SKIP_UNTIL):
        if mark[0] == dsn:
            _LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(mark, None)


def _pg_timestamp(value: str) -> str:
    """naive 本地时间戳按本机时区解释后再写入 TIMESTAMPTZ。

    PostgreSQL 对无时区输入按会话 TimeZone（容器默认 UTC）解释；JSON 后端
    导出的 ``datetime.now().isoformat()`` 是本机时间，直接入库会整体偏移。
    """
    text = str(value)
    parsed = parse_iso_datetime(text)
    if parsed is None:
        return text
    if parsed.tzinfo is None:
        parsed = localize_naive(parsed)
    return parsed.isoformat()

logger = logging.getLogger(__name__)

# 长导入事务（chat_messages 锁）可能超过单次 30s 等锁预算：整轮落库在
# 55P03 后有界重试同一事务，而不是把已生成的回答直接丢弃。总预算与导入
# 请求体上限同量级；lock_timeout 触发时事务已回滚，重跑不会半写。
_IMPORT_LOCK_RETRY_BUDGET_SEC = 300.0


def _is_lock_timeout_error(exc: BaseException) -> bool:
    """是否为事务内 lock_timeout 触发的 55P03 LockNotAvailable。"""
    cause = exc.__cause__
    sqlstate = getattr(cause, "sqlstate", None)
    if sqlstate is None:
        sqlstate = getattr(getattr(cause, "diag", None), "sqlstate", None)
    return sqlstate == "55P03" or "lock timeout" in str(exc).lower()

# 偏好版本键 TTL：与墓碑会话纪元同口径（1 天）。MemoryManager 的快照缓存
# 只有 5 秒，键过期只会让下一次读取多一次重读，不会把旧版本当新版本用。
# 重建时由共享推进助手写入毫秒种子，避免新键从 "1" 起与旧缓存等值。
_PREF_VERSION_TTL_SEC = 86400


def _trip_start_is_valid(value: Any) -> bool:
    """行程出发日期是否为可解析的 YYYY-MM-DD（与 JSON 后端同一统计口径）。

    常去目的地计数只认严格 ISO 日期（备份保真的斜杠旧格式不计入）。
    """
    try:
        datetime.strptime(str(value or ""), "%Y-%m-%d")
    except ValueError:
        return False
    return True


def _trip_date_value(value: object) -> datetime | None:
    """按身份口径解析行程日期（补零 / 斜杠归一）；不可解析返回 None。"""
    from utils.trip_import import normalize_identity_date

    try:
        return datetime.strptime(normalize_identity_date(value), "%Y-%m-%d")
    except ValueError:
        return None


# 行程路线身份投影的控制字符集：与 utils.console.strip_terminal_controls
# 相同（C0 除 \t \n、DEL 与 C1 区），不含 NUL——PostgreSQL 的 TEXT 存不了
# NUL，JSON 后端的那部分差异在 SQL 侧不存在
_TRIP_ROUTE_CONTROL_CHARS = "".join(
    chr(code) for code in (*range(0x01, 0x09), *range(0x0B, 0x20), *range(0x7F, 0xA0))
)
# 与 utils.trip_export.normalize_identity_text 同一投影的 SQL 形式：CRLF /
# CR → LF、U+2028 / U+2029 → 空格、剥离控制字符、折叠首尾空白。Python 侧
# 入参已按投影清洗，DB 里的存量行可能没洗过——两侧不投影会让「同一行程」
# 在候选查询里被漏掉，重复插入（JSON 后端在 Python 侧比对，不受影响）。
# 首尾空白与 Python str.strip() 同一字符集（含 C0 分隔符、NBSP、全角空格），
# 否则备份保真保留的「 上海」这类行在 SQL 候选查询里永远命中不了。
_TRIP_ROUTE_EDGE_SPACES_SQL = "||".join(
    f"chr({code})"
    for code in (
        *range(0x09, 0x0E),
        *range(0x1C, 0x20),
        0x20,
        0x85,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
    )
)
# 控制字符集同样写成常量表达式（chr 链）：路线投影要用于表达式索引，
# 绑定参数（%s）参与的子表达式无法被规划器当作索引键匹配常量折叠
_TRIP_ROUTE_CONTROL_CHARS_SQL = "||".join(
    f"chr({code})"
    for code in (*range(0x01, 0x09), *range(0x0B, 0x20), *range(0x7F, 0xA0))
)
# 后缀与省级前缀的折叠顺序必须与 utils.entity_normalize.normalize_city 一致
_TRIP_CITY_SUFFIXES = ("特别行政区", "自治区", "省", "市")
_TRIP_CITY_SUFFIX_SQL_ALTERNATION = "|".join(_TRIP_CITY_SUFFIXES)
_TRIP_PROVINCE_SQL_ALTERNATION = "|".join(_PROVINCE_PREFIXES)


def _build_trip_route_key_sql_template() -> str:
    """构造与 Python normalize_city 同口径的 SQL 投影（占位符 __COLUMN__）。"""
    edge = _TRIP_ROUTE_EDGE_SPACES_SQL
    expr = "translate(__COLUMN__, '" + _TRAD_FROM + "', '" + _TRAD_TO + "')"
    expr = (
        "REPLACE(REPLACE(REPLACE(REPLACE(REPLACE("
        + expr
        + ", E'\\r\\n', E'\\n'), E'\\r', E'\\n'), chr(8232), ' '), chr(8233), "
        "' '), chr(65279), '')"
    )
    expr = "translate(" + expr + ", " + _TRIP_ROUTE_CONTROL_CHARS_SQL + ", '')"
    expr = "btrim(" + expr + ", " + edge + ")"
    gap = (
        "'(["
        + _CJK_CLASS
        + "])["
        + _CJK_SPACE_CLASS
        + "]+(["
        + _CJK_CLASS
        + "])'"
    )
    # SQL 不支持后行断言：同一「汉字 空白 汉字」规则多遍执行，覆盖连续
    # 间隙（与 Python _collapse_cjk_spaces 的循环同语义）。
    for _ in range(3):
        expr = "regexp_replace(" + expr + ", " + gap + ", '\\1\\2', 'g')"
    expr = "btrim(" + expr + ", " + edge + ")"
    expr = (
        "regexp_replace("
        + expr
        + ", '^(?:"
        + _TRIP_PROVINCE_SQL_ALTERNATION
        + ")(.{2,})$', '\\1', 's')"
    )
    expr = "btrim(" + expr + ", " + edge + ")"
    expr = (
        "regexp_replace("
        + expr
        + ", '^(.{2,})("
        + _TRIP_CITY_SUFFIX_SQL_ALTERNATION
        + ")$', '\\1', 's')"
    )
    expr = "btrim(" + expr + ", " + edge + ")"
    for alias, short in _CITY_ALIASES.items():
        expr = (
            "regexp_replace("
            + expr
            + ", '^"
            + alias
            + "$', '"
            + short
            + "')"
        )
    return "btrim(" + expr + ", " + edge + ")"


_TRIP_ROUTE_KEY_SQL_TEMPLATE = _build_trip_route_key_sql_template()


def _trip_route_key_sql(column: str) -> str:
    return _TRIP_ROUTE_KEY_SQL_TEMPLATE.replace("__COLUMN__", column)


def _trip_route_hash_sql(column: str) -> str:
    """路线投影的定长 md5 哈希（表达式索引键）。

    表达式索引的单行有 8160 字节上限：直接索引两份完整投影时，实测索引
    行约 14760 字节，PostgreSQL 报 ``row is too big``、索引建不起来。
    md5 固定 32 字符，索引可稳定创建；查询同时保留原 ``IN`` 谓词做精确
    比对，哈希只负责把候选行缩小到同哈希桶，语义不变（哈希碰撞由原
    谓词兜底）。
    """
    return "md5(" + _trip_route_key_sql(column) + ")"


# SQL 投影与 Python 身份层（normalize_identity_text）完全同口径：控制符 /
# BOM 剥离、繁简折叠、CJK 内部空白、首尾空白、行政后缀与省级前缀折叠、
# 自治区别名。两边不一致会让「浙江省杭州市」「杭州 市」这类存量行在候选
# 查询里永远命中不了，每次保存都重复插入（JSON 后端两侧都走 Python 归一，
# 不受影响）。
# 后缀剥离用 regexp_replace 的「至少两字 + 后缀锚定」形式表达 Python 的
# ``len(text) - len(suffix) >= 2`` 守卫，避免在 SQL 里重复投影表达式
# （重复会让 ``%s`` 占位符个数翻倍、破坏调用方参数契约）。


def _trip_route_key_candidates(key: str) -> tuple[str, ...]:
    # SQL 固定 5 个占位符：候选查询形状与参数个数保持不变。SQL 投影已与
    # Python 身份归一完全同口径（含 BOM / 后缀前空白），5 个参数同值即可。
    return (key,) * (len(_TRIP_CITY_SUFFIXES) + 1)


_TRIP_DESTINATION_KEY = "destination"
_TRIP_ORIGIN_KEY = "COALESCE(origin, '')"

# 进程内「该 DSN 的表结构已就绪」标记：Web 每个读写接口 / 每个新会话都会
# 构造 PostgresLongTermMemory。若每次都跑整套 DDL，即使对象已存在，
# ALTER TABLE ... ADD COLUMN 仍取 aligo_trips 的 ACCESS EXCLUSIVE 锁、
# CREATE INDEX 仍取消息表 ShareLock，与导入 / 删除的长事务互相阻塞，把
# 所有新建存储的请求拖死。表结构只在进程首次连接某个 DSN 时创建一次；
# 版本升级新增表由重新部署（进程重启）触发。
_SCHEMA_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()
# 等 schema 锁超时跳过一次 DDL 后的进程内退避窗口：跳过路径必须 O(1)，
# 否则滚动扩容窗口内每个新会话构造都会再等满一次锁超时，把 Web 的
# 会话构建线程池（6 个 worker）逐个钉住
_SCHEMA_SKIP_UNTIL: dict[str, float] = {}
_SCHEMA_SKIP_SEC = 30.0
# 索引就绪与建表就绪分开：索引 DDL 失败（CONCURRENTLY 中断 / 历史重复
# trip_id / 5s 等锁超时）不阻止后端启用，但也不能把 DSN 永久标记为索引
# 已建——Web 单进程常驻数周，失败后必须按退避在进程内重试，否则会话 /
# 删除 / 导入回滚路径会长期没有覆盖索引（逐行回堆，随规模退化）
_INDEXES_READY: set[str] = set()
_INDEX_RETRY_AFTER: dict[str, float] = {}
_INDEX_RETRY_SEC = 300.0
# 多实例同时首次启动时串行化建表（跨进程）；滚动发布中旧实例不持此锁，
# 目录竞争错误按「对象已存在」容忍并重试一次
_SCHEMA_ADVISORY_LOCK = "aligo:schema_ddl"
# uid_token 列的进程内懒迁移标记：整批 _SCHEMA_SQL 可能因表结构锁等待
# 超时被跳过（滚动发布 / 长事务），旧表还没有该列时行程接口会
# UndefinedColumn；每个 DSN 首次触碰行程接口时补建一次
_TRIP_UID_COLUMN_READY: set[str] = set()
_TRIP_UID_COLUMN_LOCK = threading.Lock()
# 进程内等 schema 锁的上限：整批 DDL（含 CREATE INDEX CONCURRENTLY）可能在
# 大表上远超构造路径的 5 秒 gate。重连 / 漂移路径持着实例连接锁排队等
# 这把锁时不能无界阻塞（注释「跳过路径必须 O(1)」的同一前提）。
_SCHEMA_LOCK_WAIT_SEC = 5.0
# 行程编号水位上限：合法 trip_<n> 编号 ≤ 18 位（与导入端 / JSON 后端同
# 口径），大于此值的计数器或被手改的存量编号不参与水位，避免 BIGINT 溢出
_MAX_TRIP_NUMBER = 10**MAX_TRIP_ID_DIGITS - 1


def _trip_counter_number(value: Any) -> int:
    """读取 aligo_trip_counters 水位：非整数 / 越界按 0（不参与水位）。"""
    try:
        number = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if 0 <= number <= _MAX_TRIP_NUMBER:
        return number
    return 0
# 旧版 preferences 包裹行的进程内懒迁移标记（键：(dsn, user_id)）。PG 读
# 路径不经过 JSON 加载期展开，历史包裹行会让真实偏好对面板 / 精确认读
# 不可见；每个账号首次读偏好时展开一次（写回独立类型行并删除包裹行）
_LEGACY_PREF_WRAPPER_READY: set[tuple[str, str]] = set()
_LEGACY_PREF_WRAPPER_LOCK = threading.Lock()
# 迁移写失败（只读副本 / 锁超时）后的进程内退避：读取路径仍按展开口径
# 兜底，但不能每个请求都重试迁移并刷一条 WARNING
_LEGACY_PREF_WRAPPER_SKIP_UNTIL: dict[tuple[str, str], float] = {}
_LEGACY_PREF_WRAPPER_SKIP_SEC = 60.0
# 两个进程内登记表的硬上限：user_id 由请求方提供、可以轮换，无界集合会让
# Web 进程内存随「曾读过偏好的不同 user_id 数」单调增长（慢速 DoS）。
# 被淘汰的账号下次读偏好会重跑一次幂等迁移（最多多一次 SELECT），行为安全。
_LEGACY_PREF_WRAPPER_READY_MAX = 4096
_LEGACY_PREF_WRAPPER_SKIP_MAX = 4096


def _remember_legacy_pref_ready(key: tuple[str, str]) -> None:
    """登记已完成懒迁移的账号；调用方必须已持有 ``_LEGACY_PREF_WRAPPER_LOCK``。"""
    if (
        key not in _LEGACY_PREF_WRAPPER_READY
        and len(_LEGACY_PREF_WRAPPER_READY) >= _LEGACY_PREF_WRAPPER_READY_MAX
    ):
        # 满额整体清空（与 JSON 后端 _BACKUP_VALID_CACHE 同风格）：
        # 逐条 LRU 需要额外记账，而重跑迁移只是幂等只读 + 无包裹行时不写
        _LEGACY_PREF_WRAPPER_READY.clear()
    _LEGACY_PREF_WRAPPER_READY.add(key)


def _bounded_legacy_pref_skip() -> None:
    """失败退避表满额时先清过期项、仍满则整体清空；调用方须持全局锁。

    退避只为降噪：清空最多让后续几个失败请求多刷一条 WARNING 并重试一次。
    """
    if len(_LEGACY_PREF_WRAPPER_SKIP_UNTIL) < _LEGACY_PREF_WRAPPER_SKIP_MAX:
        return
    now = time.monotonic()
    for expired_key in [
        item
        for item, until in _LEGACY_PREF_WRAPPER_SKIP_UNTIL.items()
        if until <= now
    ]:
        _LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(expired_key, None)
    if len(_LEGACY_PREF_WRAPPER_SKIP_UNTIL) >= _LEGACY_PREF_WRAPPER_SKIP_MAX:
        _LEGACY_PREF_WRAPPER_SKIP_UNTIL.clear()

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS aligo_preferences (
    user_id TEXT NOT NULL,
    pref_type TEXT NOT NULL,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, pref_type)
);

CREATE TABLE IF NOT EXISTS aligo_trips (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    trip_id TEXT NOT NULL,
    origin TEXT,
    destination TEXT,
    start_date TEXT,
    end_date TEXT,
    purpose TEXT,
    session_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE aligo_trips ADD COLUMN IF NOT EXISTS session_id TEXT;
ALTER TABLE aligo_trips ADD COLUMN IF NOT EXISTS uid_token TEXT;
CREATE INDEX IF NOT EXISTS idx_aligo_trips_user ON aligo_trips (user_id, id);

CREATE TABLE IF NOT EXISTS aligo_trip_counters (
    user_id TEXT PRIMARY KEY,
    last_number BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS aligo_message_counters (
    user_id TEXT PRIMARY KEY,
    total BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS aligo_chat_messages (
    id BIGSERIAL PRIMARY KEY,
    user_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    session_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_aligo_chat_user ON aligo_chat_messages (user_id, id);

CREATE TABLE IF NOT EXISTS aligo_user_stats (
    user_id TEXT PRIMARY KEY,
    total_queries INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS aligo_session_titles (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    title TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, session_id)
);

CREATE TABLE IF NOT EXISTS aligo_pinned_sessions (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    pinned_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, session_id)
);

CREATE TABLE IF NOT EXISTS aligo_archived_sessions (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    archived_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, session_id)
);
"""


def _session_meta_guard(func):
    """会话元数据写入装饰器：在用户级 advisory lock 内执行（与删除串行化）。

    会话级锁（``_advisory_lock``）与删除路径事务内的
    ``pg_advisory_xact_lock`` 使用同一 key、互相阻塞；选会话级是为了复用
    ``_advisory_lock`` 的重连重获逻辑（写入语句在重试时会换连接，事务级
    锁会随旧连接丢失）。

    与批量导入互斥还需 ``chat_messages`` 锁：setter 用 INSERT…WHERE EXISTS
    判断会话是否存在，导入事务提交前这些消息不可见，只看 session_meta
    会把正在恢复的新会话误报成不存在（404）。锁序与 add_chat_turn /
    delete_chat_session 一致：session_meta → chat_messages。
    """

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):
        with self._advisory_lock(f"aligo:session_meta:{self.user_id}"):
            with self._advisory_lock(f"aligo:chat_messages:{self.user_id}"):
                return func(self, *args, **kwargs)

    return wrapper


class PostgresLongTermMemory:
    """基于 PostgreSQL 的长期记忆（偏好 / 行程 / 对话历史 / 统计）。

    各方法在调用时直接查询数据库（无常驻内存快照），多会话 / 多进程写入天然一致。
    """

    # 直接查询数据库，无内存快照，无需在多轮对话前重建
    snapshot_based = False

    def __init__(self, user_id: str, dsn: str, statement_timeout_ms: int | None = None):
        import psycopg

        self.user_id = user_id
        self.dsn = dsn
        # 连接级 statement_timeout（毫秒）：为 None 时沿用服务端默认；自检
        # 探测等最坏场景需要给 DDL / 查询设上限，避免网络半通时无限等待
        self._statement_timeout_ms = statement_timeout_ms
        # psycopg 连接不是线程安全的：Web 的落库走 asyncio.to_thread，用户锁
        # 过期 / drain 超时后旧线程可能与新回合同时使用同一实例的连接。
        # 实例级 RLock 串行化所有数据库操作（含整个事务块），跨实例仍由
        # advisory lock 保证互斥
        self._conn_lock = threading.RLock()
        # 关闭标志：close 之后迟到的写入（drain 超时线程、LRU 淘汰后的
        # 延迟提交）不能再自动重连——那会在会话生命周期外新建一条不受
        # max_sessions 计数的 PG 连接，直到对象被 GC 才释放
        self._closed = False
        self._conn = self._connect()
        # 连接代次：每次 _reconnect 递增。「读-合并-写」在读取前记录代次、
        # 写入检查时比对——不管重连发生在加锁前、加锁中还是复核后，基于
        # 过期快照的写都会被发现；直接 replace 不依赖快照，不参与比对
        self._conn_generation = 0
        self._retry_errors = (psycopg.OperationalError, psycopg.InterfaceError)
        # 语句级等待超时（lock_timeout 的 55P03 LockNotAvailable、
        # statement_timeout 的 57014 QueryCanceled）不是连接故障：按连接
        # 错误重连重试只会让等待时间翻倍并无谓 churn 连接。单独识别后
        # 直接按持久化失败上抛。死锁（40P01 DeadlockDetected 是
        # OperationalError 子类）同理：服务器已回滚事务、连接仍健康，
        # 断连重连只会让情况更糟
        errors_module = getattr(psycopg, "errors", None)
        self._non_retry_db_errors = tuple(
            cls
            for name in ("LockNotAvailable", "QueryCanceled", "DeadlockDetected")
            if errors_module is not None
            and (cls := getattr(errors_module, name, None)) is not None
        )
        # 表结构漂移（表 / 列不存在）单独识别：数据库被重建为同 DSN 的空
        # 实例（docker compose down -v、故障转移到空库、表被误删）后，
        # 进程级 _SCHEMA_READY 仍短路建表，全部读写持续失败到重启。这里
        # 失效本 DSN 的“已建表”标记，让下一次 store 构造 / 重连重跑幂等 DDL
        self._schema_drift_errors = tuple(
            cls
            for name in ("UndefinedTable", "UndefinedColumn")
            if errors_module is not None
            and (cls := getattr(errors_module, name, None)) is not None
        )
        # 当前连接持有的会话级 advisory lock（锁名 -> 重入计数）。advisory lock
        # 随连接失效由服务端释放，重连后必须重新获取，否则读改写失去互斥。
        self._held_locks: dict[str, int] = {}
        try:
            self._ensure_schema()
        except BaseException:
            # 构造失败（DDL 权限不足 / 建表中途连接错误）：实例不会返回给
            # 调用方，显式关闭已建连接，不依赖 GC 时机（psycopg 只在 GC
            # 时才 PQfinish）。异常原样上抛，工厂的冷却 / 回退语义不变。
            self.close()
            raise
        logger.info("PostgreSQL long-term memory initialized for user: %s", user_id)

    # ---------- 内部工具 ----------

    def _connect(self):
        import psycopg

        # connect_timeout 只覆盖建立连接：语句等表锁 / advisory lock 与网络
        # 半开时的读取还需要额外上限。lock_timeout 让等锁在 3 秒内报错
        # （由 _run_with_retry 包装为持久化失败，工厂随之冷却降级），
        # TCP keepalive 让半开连接在一分钟内被内核发现（系统默认约 2 小时，
        # 期间旧后端会继续持有 advisory lock / 行锁把重连也卡住）。
        # statement_timeout 只按调用方显式传入设置：大备份导入等合法长
        # 事务需要跑满，默认上限会误杀。
        options = ["-c lock_timeout=3000"]
        if self._statement_timeout_ms:
            options.append(
                f"-c statement_timeout={int(self._statement_timeout_ms)}"
            )
        kwargs: dict[str, Any] = {
            "autocommit": True,
            "connect_timeout": 3,
            "options": " ".join(options),
            "keepalives": 1,
            "keepalives_idle": 30,
            "keepalives_interval": 10,
            "keepalives_count": 3,
        }
        return psycopg.connect(self.dsn, **kwargs)

    def _ensure_schema(self) -> None:
        """创建表 / 索引；同一进程内每个 DSN 只执行一次。

        表结构已存在时的 DDL 仍会取强锁（见模块顶部注释），不能放在每次
        构造 / 重连路径上；首次初始化在进程内用锁串行，跨进程用 advisory
        lock 串行，滚动发布中旧实例不持锁造成的目录竞争按「已存在」容忍。
        """
        key = self.dsn
        if key in _SCHEMA_READY:
            if key in _INDEXES_READY:
                return
            if _INDEX_RETRY_AFTER.get(key, 0.0) > time.monotonic():
                # 索引建失败后的退避窗口：跳过路径必须 O(1)，到期后只重试索引
                return
        if not _SCHEMA_LOCK.acquire(timeout=_SCHEMA_LOCK_WAIT_SEC):
            # 另一线程正在执行整批 DDL（含 CREATE INDEX CONCURRENTLY）：
            # 重连 / 漂移路径持着实例连接锁排队，不能无限等这把进程锁。
            # 与「等锁超时跳过 DDL」同口径写退避窗口，后续调用 O(1) 返回。
            _SCHEMA_SKIP_UNTIL[key] = time.monotonic() + _SCHEMA_SKIP_SEC
            return
        try:
            if key in _SCHEMA_READY and key in _INDEXES_READY:
                return
            if key in _SCHEMA_READY:
                # 表结构已就绪、索引未就绪：只重试索引 DDL，不重跑建表 /
                # 加列（ACCESS EXCLUSIVE 锁不能进入启动 / 会话构造路径）
                if _INDEX_RETRY_AFTER.get(key, 0.0) > time.monotonic():
                    return
                if self._retry_indexes():
                    _INDEXES_READY.add(key)
                    _INDEX_RETRY_AFTER.pop(key, None)
                else:
                    _INDEX_RETRY_AFTER[key] = time.monotonic() + _INDEX_RETRY_SEC
                return
            if _SCHEMA_SKIP_UNTIL.get(key, 0.0) > time.monotonic():
                # 上一次等锁超时跳过了 DDL：退避窗口内直接返回，避免每个
                # 新会话构造都再等满一次锁超时
                return
            # 等锁超时跳过 DDL 时不标记完成：下次构造重试
            if self._create_schema():
                _SCHEMA_READY.add(key)
                if getattr(self, "_indexes_ok", True):
                    _INDEXES_READY.add(key)
                    _INDEX_RETRY_AFTER.pop(key, None)
                else:
                    _INDEX_RETRY_AFTER[key] = time.monotonic() + _INDEX_RETRY_SEC
            else:
                _SCHEMA_SKIP_UNTIL[key] = time.monotonic() + _SCHEMA_SKIP_SEC
        finally:
            _SCHEMA_LOCK.release()

    def _ensure_trip_uid_column(self) -> None:
        """懒迁移：DDL 被跳过时补建行程表的历史兼容列（每 DSN 进程内一次）。

        首次连接时整批 ``_SCHEMA_SQL`` 可能因表结构 advisory 锁等待超时被
        跳过，而本进程照常启用；旧表若缺 ``uid_token`` 或 ``session_id``，
        行程读写全部 UndefinedColumn（列表 / 导出 / 恢复 503）。这里按
        DSN 在进程内补建一次（两条语句并入同一次执行）；整批 DDL 仍由
        下一次 ``_ensure_schema`` 重试。
        """
        key = getattr(self, "dsn", "")
        if not key:
            # 测试 / 替身对象（object.__new__）没有 DSN：无从执行 DDL，跳过
            return
        if key in _SCHEMA_READY or key in _TRIP_UID_COLUMN_READY:
            return
        conn_lock = getattr(self, "_conn_lock", None)
        if conn_lock is None:
            # 测试替身 / 部分构造实例：与 _run_with_retry 同一惰性补齐
            conn_lock = threading.RLock()
            self._conn_lock = conn_lock
        # 锁序固定为「实例 _conn_lock → 模块 _TRIP_UID_COLUMN_LOCK」：独立
        # 读取线程会经 _fetchall 反向取实例锁，反向顺序构成无超时 ABBA
        with conn_lock, _TRIP_UID_COLUMN_LOCK:
            if key in _SCHEMA_READY or key in _TRIP_UID_COLUMN_READY:
                return
            if self._connection_in_explicit_transaction():
                # 显式事务（export_snapshot 的 REPEATABLE READ）内不发 DDL、
                # 也不置 READY：失败可能回滚，且与旧偏好迁移同一守卫
                return
            # 先只读探测列是否齐全：ADD COLUMN IF NOT EXISTS 即使列已存在
            # 仍取 aligo_trips 的 ACCESS EXCLUSIVE，升级窗口内被长事务
            # 拖住会超时并让行程读写持续 503。探测不取表锁，齐全即完成。
            present: set[str] | None = None
            try:
                rows = self._fetchall(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_schema = current_schema()"
                    " AND table_name = 'aligo_trips'"
                    " AND column_name IN ('session_id', 'uid_token')"
                )
                present = {str(row[0]) for row in rows}
            except Exception as exc:  # noqa: BLE001 - 探测失败按缺列走原路径
                logger.debug(
                    "行程表列探测失败，按缺列处理：%s", _safe_log_text(exc)
                )
            if present is not None and present >= {"session_id", "uid_token"}:
                _TRIP_UID_COLUMN_READY.add(key)
                return
            if _SCHEMA_SKIP_UNTIL.get(key, 0.0) > time.monotonic():
                # 整批 DDL 刚因锁等待被跳过：退避窗口内不重复发起同一条
                # 必然等待锁的 DDL；缺列读取仍走既有漂移路径
                return
            try:
                self._execute(
                    "ALTER TABLE aligo_trips ADD COLUMN IF NOT EXISTS session_id TEXT; "
                    "ALTER TABLE aligo_trips ADD COLUMN IF NOT EXISTS uid_token TEXT"
                )
            except MemoryPersistenceError as exc:
                import psycopg

                cause = exc.__cause__
                if not isinstance(
                    cause,
                    (psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled),
                ):
                    raise
                # 等锁 / 语句超时：列可能已由其它实例补齐，按未完成返回，
                # 由既有漂移 / 重连路径在退避窗口后重试，不再逐请求 503
                logger.warning(
                    "补建行程表列等待锁超时，稍后重试：%s",
                    redact_secret(exc),
                )
                return
            _TRIP_UID_COLUMN_READY.add(key)

    def _create_schema(self) -> bool:
        import psycopg

        duplicate_errors: tuple[type[BaseException], ...] = tuple(
            error
            for error in (
                getattr(psycopg.errors, "DuplicateTable", None),
                getattr(psycopg.errors, "DuplicateObject", None),
                getattr(psycopg.errors, "UniqueViolation", None),
            )
            if isinstance(error, type)
        )
        # 并发实例的 DDL（ALTER TABLE / CREATE INDEX 需要强锁）可能把本实例
        # 的初始化语句卡到 lock_timeout（55P03）或 statement_timeout（57014）：
        # 连接本身健康、表结构由持锁方推进，不能让它冒到构造函数被工厂
        # 当作连接故障（冷却 60 秒并回退 JSON）
        contention_errors: tuple[type[BaseException], ...] = tuple(
            error
            for error in (
                getattr(psycopg.errors, "LockNotAvailable", None),
                getattr(psycopg.errors, "QueryCanceled", None),
            )
            if isinstance(error, type)
        )
        with self._conn.cursor() as cursor:
            # 建索引可能让持锁方占用较久：等待 schema 锁期间放宽
            # lock_timeout（连接默认 3 秒，等待锁超时会冒到构造函数、
            # 让工厂把健康的 PostgreSQL 误判为故障并回退 JSON）。只等 5 秒：
            # 拿不到锁就跳过本次 DDL（表结构由持锁实例推进，幂等稍后重试），
            # 不能让每个构造请求都卡满 60 秒
            cursor.execute("SET lock_timeout = '5s'")
            locked = False
            try:
                try:
                    cursor.execute(
                        "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                        (_SCHEMA_ADVISORY_LOCK,),
                    )
                    locked = True
                except Exception as exc:  # noqa: BLE001 - 等锁超时不能拖垮后端
                    # 其它实例正在初始化且耗时较长：跳过本次 DDL（表结构
                    # 由其创建）；本进程照常启用，读取最多稍慢。不标记
                    # schema 完成，下次构造重试。
                    logger.warning(
                        "等待表结构初始化锁超时，跳过 DDL: %s",
                        _safe_log_text(redact_secret(exc))
                    )
                    return False
                if locked:
                    try:
                        try:
                            cursor.execute(_SCHEMA_SQL)
                        except duplicate_errors:
                            # 旧实例（不持本锁）并发建表：批次在失败语句处中止，
                            # 重跑一次补齐后面的建表语句
                            logger.info("表结构已被并发创建，重试剩余 DDL")
                            try:
                                cursor.execute(_SCHEMA_SQL)
                            except duplicate_errors + contention_errors:
                                # 重试窗口内又撞上其它实例的目录竞争（或等锁
                                # 超时）：连接本身健康，跳过本次 DDL、不标记
                                # schema 完成，下次构造重试；不能让异常冒到
                                # 构造函数被工厂当作连接故障冷却 60 秒
                                logger.warning(
                                    "表结构并发创建 / 等待锁超时，跳过本次初始化"
                                    "（下次构造重试）"
                                )
                                return False
                        except contention_errors:
                            logger.warning(
                                "表结构 DDL 等待锁超时，跳过本次初始化"
                                "（下次构造重试）"
                            )
                            return False
                        self._indexes_ok = self._create_indexes(cursor)
                    finally:
                        with contextlib.suppress(Exception):
                            cursor.execute(
                                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                                (_SCHEMA_ADVISORY_LOCK,),
                            )
            finally:
                with contextlib.suppress(Exception):
                    cursor.execute("SET lock_timeout = 3000")
        return True

    def _retry_indexes(self) -> bool:
        """表结构已就绪、索引未就绪时只重试索引 DDL。

        不重跑 ``CREATE TABLE`` / ``ALTER TABLE``（ACCESS EXCLUSIVE 锁不能
        进入启动 / 会话构造路径）；索引批次与首次建表共用同一 advisory
        lock 与 5 秒等锁预算，拿不到锁按未就绪返回、退避窗口后再试。
        """
        with self._conn.cursor() as cursor:
            cursor.execute("SET lock_timeout = '5s'")
            locked = False
            try:
                try:
                    cursor.execute(
                        "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                        (_SCHEMA_ADVISORY_LOCK,),
                    )
                    locked = True
                except Exception as exc:  # noqa: BLE001 - 等锁超时不能拖垮后端
                    logger.warning(
                        "等待索引重建锁超时，稍后重试: %s",
                        _safe_log_text(redact_secret(exc)),
                    )
                    return False
                if not locked:
                    return False
                return self._create_indexes(cursor)
            finally:
                if locked:
                    with contextlib.suppress(Exception):
                        cursor.execute(
                            "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                            (_SCHEMA_ADVISORY_LOCK,),
                        )
                with contextlib.suppress(Exception):
                    cursor.execute("SET lock_timeout = 3000")

    def _create_indexes(self, cursor: Any) -> bool:
        """创建查询覆盖所需的索引；返回全部索引是否可用。

        调用方必须已持有 schema advisory lock 并设置好 lock_timeout。
        单个索引失败只告警并标记未就绪，由 ``_ensure_schema`` 的退避重试
        在进程内稍后再试（CONCURRENTLY 中断留下的无效索引先删除）。
        """
        ok = True

        def drop_invalid(name: str) -> None:
            cursor.execute(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s",
                (name,),
            )
            row = cursor.fetchone()
            if row is not None and not row[0]:
                cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")

        def create(name: str, definition: str) -> bool:
            nonlocal ok
            try:
                # CONCURRENTLY 不阻塞并发写入；构建失败只记录（读取仍正确、
                # 可能稍慢），退避窗口后在进程内重试
                drop_invalid(name)
                cursor.execute(
                    f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} {definition}"
                )
                return True
            except Exception as exc:  # noqa: BLE001 - 仅影响读取性能
                logger.warning(
                    "无法创建索引 %s（读取会稍慢）: %s",
                    name,
                    _safe_log_text(redact_secret(exc)),
                )
                ok = False
                return False

        # 历史库可能已有重复 trip_id：唯一索引建不起来时退化为非唯一
        # 覆盖索引（去重正确性由 advisory lock 保证，索引只服务查询）
        try:
            cursor.execute(
                "SELECT i.indisvalid FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s",
                ("idx_aligo_trips_user_trip",),
            )
            trip_index = cursor.fetchone()
        except Exception as exc:  # noqa: BLE001 - 目录查询失败按未建处理
            trip_index = None
            logger.warning(
                "无法确认 trip_id 索引状态（尝试重建）: %s",
                _safe_log_text(redact_secret(exc)),
            )
        if not (trip_index is not None and trip_index[0]):
            if trip_index is not None:
                # 上次 CONCURRENTLY 中断留下的无效唯一索引：同名
                # IF NOT EXISTS 不会重建，先删掉再按重复情况选择索引
                try:
                    cursor.execute(
                        "DROP INDEX CONCURRENTLY IF EXISTS "
                        "idx_aligo_trips_user_trip"
                    )
                except Exception as exc:  # noqa: BLE001 - 删除失败按未就绪
                    logger.warning(
                        "无法清理无效 trip_id 索引: %s",
                        _safe_log_text(redact_secret(exc)),
                    )
                    ok = False
            has_duplicates = False
            try:
                cursor.execute(
                    "SELECT EXISTS (SELECT 1 FROM aligo_trips "
                    "GROUP BY user_id, trip_id HAVING count(*) > 1)"
                )
                row = cursor.fetchone()
                has_duplicates = bool(row and row[0])
            except Exception:  # noqa: BLE001 - 探测失败按无重复处理
                has_duplicates = False
            if has_duplicates:
                create(
                    "idx_aligo_trips_user_trip_lookup",
                    "ON aligo_trips (user_id, trip_id, id)",
                )
            else:
                try:
                    cursor.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS "
                        "idx_aligo_trips_user_trip "
                        "ON aligo_trips (user_id, trip_id)"
                    )
                except Exception as exc:  # noqa: BLE001 - 仅提示，写入仍有 advisory lock 保护
                    logger.warning(
                        "无法创建 trip_id 唯一索引: %s",
                        _safe_log_text(redact_secret(exc))
                    )
                    ok = False

        # 行程去重候选查询按路线投影过滤：投影里的控制字符集改为常量后
        # 表达式可作为索引键——保存 / 更新的候选查询不再对该用户全部
        # 行程逐行重算十余个函数与正则（每用户 5000 条时每次保存省约
        # 48 万次函数调用），仅未建索引时退化为原全量投影
        create(
            "idx_aligo_trips_user_route",
            "ON aligo_trips (user_id, "
            + _trip_route_hash_sql(_TRIP_DESTINATION_KEY)
            + ", "
            + _trip_route_hash_sql(_TRIP_ORIGIN_KEY)
            + ")",
        )

        # 读取按 created_at 排序（恢复的旧消息 created_at 很旧、id 最大）
        create(
            "idx_aligo_chat_user_created",
            "ON aligo_chat_messages (user_id, created_at, id)",
        )
        # 跨会话总结用 session_id IS DISTINCT FROM 排除当前会话：DistinctExpr
        # 不能作索引条件，INCLUDE 后「取 id 窗口」的子查询可 index-only
        create(
            "idx_aligo_chat_user_created_session",
            "ON aligo_chat_messages (user_id, created_at, id) "
            "INCLUDE (session_id)",
        )
        # 会话级操作（详情 / 删除 / 编辑末条 / 改名 / 置顶 / 归档）都按
        # user_id + session_id 过滤：缺索引时每次扫一遍该用户全部消息
        create(
            "idx_aligo_chat_user_session",
            "ON aligo_chat_messages (user_id, session_id, created_at, id)",
        )
        # 导入回滚按会话删「最旧 N 条」并按 id 排序：会话内 id 顺序直接
        # 由索引提供，避免又走 (user_id, id) 用户级扫描后排序
        create(
            "idx_aligo_chat_user_session_id",
            "ON aligo_chat_messages (user_id, session_id, id)",
        )
        # 置顶 / 归档列表按时间排序：主键不提供 pinned_at / archived_at 顺序
        create(
            "idx_aligo_pinned_user_time",
            "ON aligo_pinned_sessions (user_id, pinned_at, session_id)",
        )
        create(
            "idx_aligo_archived_user_time",
            "ON aligo_archived_sessions (user_id, archived_at, session_id)",
        )
        return ok

    def _execute(
        self, sql: str, params: tuple | None = None, replay_safe: bool = True
    ) -> None:
        def run() -> None:
            with self._conn.cursor() as cursor:
                cursor.execute(sql, params)

        self._run_with_retry(run, replay_safe=replay_safe)

    def _execute_rowcount(
        self, sql: str, params: tuple | None = None, replay_safe: bool = True
    ) -> int:
        """执行写语句并返回受影响行数（重连重放语义与 _execute 一致）。"""

        def run() -> int:
            with self._conn.cursor() as cursor:
                cursor.execute(sql, params)
                return int(cursor.rowcount)

        return self._run_with_retry(run, replay_safe=replay_safe)

    def _fetchall(self, sql: str, params: tuple | None = None) -> list[tuple]:
        def run() -> list[tuple]:
            with self._conn.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchall()

        return self._run_with_retry(run)

    def _fetchone(
        self, sql: str, params: tuple | None = None, replay_safe: bool = True
    ):
        def run():
            with self._conn.cursor() as cursor:
                cursor.execute(sql, params)
                return cursor.fetchone()

        return self._run_with_retry(run, replay_safe=replay_safe)

    def _reconnect(self) -> None:
        """连接失效（数据库重启 / 被服务端终止）时重建连接并确保表结构。"""
        with contextlib.suppress(Exception):
            self._conn.close()
        self._conn = self._connect()
        self._conn_generation = getattr(self, "_conn_generation", 0) + 1
        # 连接重建可能伴随故障切换 / 库回灌：旧版包裹行可能重新出现，
        # 清掉本 DSN 的展开标记，精确偏好读会重新做一次幂等迁移
        _forget_legacy_pref_marks(getattr(self, "dsn", ""))
        self._ensure_schema()
        # 旧连接上的 advisory lock 已被服务端释放：在新的连接上按重入计数
        # 重新获取，否则重试的读改写会在没有互斥保护的情况下执行（trip_N /
        # 偏好并发重复）；计数为 2 时只恢复一次会让内层解锁把锁彻底释放。
        # 直接使用游标而不再走 _run_with_retry，避免数据库不可用时无限递归重连。
        for lock_name, count in list(self._held_locks.items()):
            with self._conn.cursor() as cursor:
                cursor.execute("SET lock_timeout = '30s'")
                for _ in range(max(1, count)):
                    cursor.execute(
                        "SELECT pg_advisory_lock(hashtextextended(%s, 0))", (lock_name,)
                    )
                cursor.execute("SET lock_timeout = 3000")
        # 导入互斥锁绑定在连接上：连接重建意味着空档里另一个导入可能已经
        # 完成，本导入开始时的体积基线（late_snapshot）已过期。导入本身
        # 幂等，直接中止让调用方重试，重试会带新基线重新做锁内合并体积
        # 复核，而不是按旧基线继续写入、让账号导出体积永久越限。
        # 先重取锁再抛错：若 export_snapshot 内部吞掉本异常并重试，读到的
        # 已是新快照，不会基于过期基线。
        if any(name.startswith("aligo-import!") for name in self._held_locks):
            raise MemoryPersistenceError(
                "PostgreSQL 连接在导入持锁期间被重建，本次导入已中止，请重试"
            )
        logger.info("PostgreSQL 连接已重建（user=%s）", self.user_id)

    def _run_with_retry(self, operation, replay_safe: bool = True):
        """执行一次数据库操作；连接级错误时重连并重试一次。

        ``replay_safe=False`` 用于非幂等写入（如不带去重的批量插入）：
        提交后的连接错误无法区分「是否已提交」，重放会产生重复数据，
        直接按持久化失败上报，由调用方决定是否整体重试。

        重试后仍失败统一包装为 ``MemoryPersistenceError``：调用方按「存储
        暂时不可用」降级（Web 返回 503、对话运行时不计入 LLM 熔断器），
        而不是把裸 ``psycopg.OperationalError`` 当成未知 500 或 LLM 故障。
        确定性数据错误（DataError：文本含 NUL、JSONB 拒绝的 \u0000 等）
        重试不会成功，同样包装为持久化失败，而不是裸 500。
        """
        lock = getattr(self, "_conn_lock", None)
        if lock is None:
            # 部分构造的实例（测试替身）没有初始化锁：惰性补齐
            lock = threading.RLock()
            self._conn_lock = lock
        with lock:
            if getattr(self, "_closed", False):
                # 实例已关闭：迟到的后台写入不能再触发 _reconnect 新建连接，
                # 按持久化失败上报（调用方已有既定的降级 / 告警路径）
                raise MemoryPersistenceError("数据库连接已关闭")
            return self._run_with_retry_locked(operation, replay_safe)

    def _invalidate_schema_state(self) -> None:
        """表结构丢失：失效本 DSN 的进程级建表标记，交给下次构造/重连重试。

        只操作模块级标记（set.discard/pop 在 CPython 下原子），不在已持
        实例锁时反向获取 schema / 行程列锁，避免死锁。
        """
        key = getattr(self, "dsn", "")
        if not key:
            return
        _SCHEMA_READY.discard(key)
        _INDEXES_READY.discard(key)
        _INDEX_RETRY_AFTER.pop(key, None)
        _TRIP_UID_COLUMN_READY.discard(key)
        _SCHEMA_SKIP_UNTIL.pop(key, None)
        # 表结构 / 数据被外部替换后，包裹行可能重新出现：清掉该 DSN 的
        # 展开标记，让精确偏好读重新走一次幂等迁移（见 _forget_legacy_pref_marks）
        _forget_legacy_pref_marks(key)

    def _run_with_retry_locked(self, operation, replay_safe: bool) -> Any:
        import psycopg

        def _wrap(exc: Exception) -> None:
            if isinstance(exc, psycopg.Error):
                # 驱动异常常内嵌连接串 / 未编码密码片段：包装成本地错误前
                # 先脱敏（该文本会进服务端日志与 doctor 诊断）
                raise MemoryPersistenceError(
                    f"PostgreSQL 操作失败：{redact_secret(exc)}"
                ) from exc
            raise exc

        def _drift(exc: Exception) -> Any:
            # 表结构漂移（空库重建 / 表被删）：失效本 DSN 的建表标记并
            # 立即重跑幂等 DDL，让「发现漂移」的这个请求自愈，而不是把
            # 既有实例（Web 常驻会话）钉在持续 503 直到进程重启
            self._invalidate_schema_state()
            if self._connection_in_explicit_transaction():
                # PostgreSQL 事务已中止（25P02）：此刻执行任何 DDL（连
                # SET lock_timeout）都必然失败。交给 export_snapshot 的
                # 重连路径或下一次构造完成自愈，别在死事务里空等进程锁。
                raise MemoryPersistenceError(
                    f"PostgreSQL 操作失败：{redact_secret(exc)}"
                ) from exc
            try:
                self._ensure_schema()
            except Exception as ensure_exc:  # noqa: BLE001 - 保留原始漂移错误
                logger.warning(
                    "PostgreSQL 表结构漂移后重建失败：%s",
                    redact_secret(ensure_exc),
                )
                raise MemoryPersistenceError(
                    f"PostgreSQL 操作失败：{redact_secret(exc)}"
                ) from exc
            # 只读副本 / 无 DDL 权限等：重建未完成，按持久化失败上报
            if replay_safe and self.dsn in _SCHEMA_READY:
                try:
                    return operation()
                except self._retry_errors as retry_exc:
                    raise MemoryPersistenceError(
                        f"PostgreSQL 操作失败：{redact_secret(retry_exc)}"
                    ) from retry_exc
                except getattr(self, "_schema_drift_errors", ()) as drift_exc:
                    raise MemoryPersistenceError(
                        f"PostgreSQL 操作失败：{redact_secret(drift_exc)}"
                    ) from drift_exc
                except Exception as op_exc:  # noqa: BLE001 - 数据错误按持久化失败上报
                    _wrap(op_exc)
            raise MemoryPersistenceError(
                f"PostgreSQL 操作失败：{redact_secret(exc)}"
            ) from exc

        try:
            return operation()
        except getattr(self, "_non_retry_db_errors", ()) as busy_exc:
            # 等锁 / 语句超时：连接本身健康，不重连不重试
            raise MemoryPersistenceError(
                f"PostgreSQL 操作失败：{redact_secret(busy_exc)}"
            ) from busy_exc
        except self._retry_errors as first_exc:
            if not replay_safe:
                raise MemoryPersistenceError(
                    f"PostgreSQL 操作失败：{redact_secret(first_exc)}"
                ) from first_exc
            try:
                self._reconnect()
                return operation()
            except self._retry_errors as retry_exc:
                raise MemoryPersistenceError(
                    f"PostgreSQL 操作失败：{redact_secret(retry_exc)}"
                ) from retry_exc
            except getattr(self, "_schema_drift_errors", ()) as drift_exc:
                return _drift(drift_exc)
            except Exception as exc:  # noqa: BLE001 - 数据错误按持久化失败上报
                _wrap(exc)
        except getattr(self, "_schema_drift_errors", ()) as drift_exc:
            return _drift(drift_exc)
        except Exception as exc:  # noqa: BLE001 - 数据错误按持久化失败上报
            _wrap(exc)
        raise AssertionError("unreachable")

    @staticmethod
    def _json(value: Any) -> Any:
        from psycopg.types.json import Json

        return Json(value)

    def _conn_generation_now(self) -> int:
        return getattr(self, "_conn_generation", 0)

    def _abort_if_generation_changed(self, generation: int) -> None:
        """读-合并-写期间连接重建：合并值可能过期，按可重试失败上报。"""
        if self._conn_generation_now() != generation:
            raise MemoryPersistenceError(
                "数据库连接已重建，本轮写入可能基于过期数据，请重试"
            )

    def _abort_if_reconnected(self, start_conn: object) -> None:
        """锁内读改写跨连接重建时中止本次写入。

        旧连接失效后 _reconnect 会先释放、再重新获取会话级 advisory lock：
        这段空档里其它实例可以完成自己的读改写。本调用按重连前读到的快照
        继续写，会基于过期数据（覆盖别人的更新 / 造出重复行），与
        save_trip_histories 的批量防护同一口径，直接按持久化失败上报让
        调用方重试。
        """
        if getattr(self, "_conn", None) is not start_conn:
            raise MemoryPersistenceError(
                "数据库连接已重建，本轮写入可能基于过期数据，请重试"
            )

    @contextlib.contextmanager
    def _advisory_lock(self, lock_name: str):
        """会话级 advisory lock：同一连接内可重入，连接重建后自动重新获取。

        同一实例的多个线程共用一个连接：PostgreSQL 对同一会话的重复加锁
        总是立即成功（重入计数 +1），两个线程都能「持有」同一把锁，读改写
        会交错（并发保存同一行程可静默插入两条身份相同的行）。外层实例
        RLock 把整个临界区串行化；_execute 内部是同一把可重入锁，不会死锁。
        """
        with self._conn_lock:
            # 会话级锁在 autocommit 连接上等待：SET LOCAL 无效，用会话级
            # SET 把等待预算放宽到 30s（长删除 / 长导入持锁期间 3s 即
            # 失败会让标题 / 置顶 / 删除等操作无谓 503），获得锁后恢复
            # 连接默认值 3000。
            #
            # 预算 SET 与阻塞加锁必须是同一个可重试操作：等待期间连接被
            # 服务端终止时 _run_with_retry 会重连并重放整个闭包——SET 若
            # 留在闭包外，重试的 pg_advisory_lock 只剩新连接的默认 3s
            # 预算，持锁方 3s 内不释放就 55P03。
            def acquire() -> None:
                with self._conn.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '30s'")
                    cursor.execute(
                        "SELECT pg_advisory_lock(hashtextextended(%s, 0))",
                        (lock_name,),
                    )

            try:
                self._run_with_retry(acquire)
            except BaseException:
                with contextlib.suppress(Exception):
                    self._execute("SET lock_timeout = 3000")
                raise
            self._held_locks[lock_name] = self._held_locks.get(lock_name, 0) + 1
            try:
                # 获锁后立即恢复连接默认预算：30s 只覆盖等待锁本身，
                # 受保护体内的语句（标题 / 置顶 / 归档 / 批量导入的
                # UPDATE/INSERT）维持 3000，与 _reconnect 重获锁后的
                # 恢复语义一致
                self._execute("SET lock_timeout = 3000")
            except BaseException:
                count = self._held_locks.get(lock_name, 0) - 1
                if count > 0:
                    self._held_locks[lock_name] = count
                else:
                    self._held_locks.pop(lock_name, None)
                raise
            try:
                yield
            finally:
                count = self._held_locks.get(lock_name, 0) - 1
                if count > 0:
                    self._held_locks[lock_name] = count
                else:
                    self._held_locks.pop(lock_name, None)
                with contextlib.suppress(Exception):
                    # 非重放：连接已断时服务端随会话释放全部锁，_reconnect
                    # 会按剩余记账重新获取外层持有；若这里重连后重放 unlock，
                    # 会把外层刚重获的唯一一次持有又释放掉（锁记账与实际
                    # 持有脱节、外层临界区失去跨进程互斥）
                    self._execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                        (lock_name,),
                        replay_safe=False,
                    )
                with contextlib.suppress(Exception):
                    self._execute("SET lock_timeout = 3000")

    @contextlib.contextmanager
    def _preference_lock(self, pref_type: str):
        """同一用户同一偏好类型的读改写跨会话串行（会话级 advisory lock，可重入）。"""
        with self._advisory_lock(f"aligo-pref-{self.user_id}-{pref_type}"):
            yield

    @contextlib.contextmanager
    def _preference_cap_lock(self):
        """用户级偏好写锁：类型上限是用户级全局计数，按 pref_type 分名的锁
        只对同类型互斥——两个并发请求各新增不同类型时互不阻塞，都能读到
        上限减一后各自插入、越过 200 后 /api/export 永久 413。锁顺序固定
        「类型级在外、用户级在内」（append_preference 持类型锁调
        save_preference），不会出现反向获取。"""
        with self._advisory_lock(f"aligo-pref-cap!{self.user_id}"):
            yield

    # ---------- 偏好 ----------

    def _bump_shared_preference_version(self) -> None:
        """偏好变更后推进跨进程版本键（配置 Redis 时）。

        其它实例 / CLI 进程的 5 秒偏好快照按该键立即失效；未配置 Redis
        或 Redis 故障时保持原有 TTL + 本进程失效语义，版本推进失败不
        影响本次写入。
        """
        try:
            from context.storage import (
                bump_shared_version_key,
                note_pref_version_failure,
                note_pref_version_success,
                pref_version_client,
            )
        except Exception:  # noqa: BLE001 - 存储模块不可用时放弃推进
            return
        try:
            client = pref_version_client()
            if client is None:
                return
            key = f"aligo:prefver:{self.user_id}"
            # INCR、新键毫秒种子与 EXPIRE 原子执行（与会话版本键同一助手）：
            # 普通 INCR 在键过期 / 逐出后从 "1" 重新计数，会与旧快照缓存
            # 里的版本等值，漏掉一次跨进程失效；种子保证重建后的值必然
            # 与任何旧缓存不同
            bump_shared_version_key(client, key, _PREF_VERSION_TTL_SEC)
        except Exception as exc:  # noqa: BLE001 - 版本推进失败由 TTL 兜底
            # 操作级冷却：故障期不再让每次偏好写入都等满 socket 超时
            note_pref_version_failure(exc)
            logger.debug(
                "推进偏好版本失败（%s）", self.user_id, exc_info=True
            )
        else:
            # 成功推进同样复位 Redis 可用性标记（与失败标记对称）
            note_pref_version_success()

    def save_preference(
        self,
        pref_type: str,
        value: Any,
        *,
        expected_generation: int | None = None,
        expected_value: Any = None,
    ) -> None:
        """写入偏好。类型上限在用户级写锁内复核：调用方锁外预检与按类型
        的锁都挡不住不同新类型的并发新增。

        偏好 UPSERT 一律禁止重放——连接重建会释放用户级锁，空档里其它
        实例可能把类型数补到上限；即便本次是既有类型，也可能在空档里被
        删除后重放成新增行（或删除 + 其它实例补位后再插入），都会越过
        上面的上限复核。

        ``expected_generation``（append_preference 的「读-合并-写」传读取
        前的连接代次）要求写入期间连接未重建：合并值基于重连前的快照，
        空档里其它实例可能已改动同一偏好（覆盖）或删除该类型（首次
        INSERT 会复活它），按可重试失败上报。直接 replace 的写入值不
        依赖快照，不传该参数、重连后照常执行。

        ``expected_value``（面板行内编辑的乐观并发）在偏好类型锁内比对
        当前值：不一致说明编辑期间被其它标签页 / 对话侧修改，抛 ValueError
        （Web 映射 409），不能整值覆盖并发追加。"""
        if pref_type == "preferences":
            # 保留类型：JSON 存储层加载时会把列表值展开成独立偏好类型，
            # 两个后端口径一致；Web PUT / CLI pref-set / 导入解析均已拒绝
            raise ValueError("preferences 是保留的偏好类型，请使用具体类型名")
        # 存储层是直连调用方的最后一道守卫：不可寻址类型在 PG 会留下
        # 面板改不掉也删不掉的脏行（JSON 后端则「保存成功」后静默丢弃）
        if not is_manageable_pref_type(pref_type):
            raise ValueError(
                "偏好类型不合法（不能为 . / ..，不能含 / 或控制字符，最长 64 字符）"
            )
        if not has_preference_value(value):
            raise ValueError("偏好值不能为空（清空请使用 delete_preference）")
        # 与 JSON 后端 / Web / CLI / 备份恢复同一口径：超限值落库后该偏好
        # 永远无法在面板 / CLI 编辑，还会持续撑大每轮意图 prompt
        problem = preference_value_problem(value)
        if problem:
            raise ValueError(problem)
        with self._preference_lock(pref_type):
            snapshot_generation = self._conn_generation_now()
            if expected_value is not None:
                # 直接查值而不是 get_preference()：后者会触发旧版包裹行
                # 迁移，而在类型锁 / 用户级锁内重入迁移没有好处；这里只
                # 需要「当前值」做比对
                row = self._fetchone(
                    "SELECT value FROM aligo_preferences"
                    " WHERE user_id = %s AND pref_type = %s",
                    (self.user_id, pref_type),
                )
                current = row[0] if row is not None else None
                if canonical_preference_value(current) != canonical_preference_value(
                    expected_value
                ):
                    raise ValueError("偏好已在其它会话被修改，请刷新后重试")
            with self._preference_cap_lock():
                shadow_keys = self._enforce_preference_cap(pref_type)
                if expected_generation is not None:
                    self._abort_if_generation_changed(expected_generation)
                elif expected_value is not None:
                    # 比对读之后的连接重建（空档里 advisory lock 被释放并
                    # 重取）意味着其它实例可能已改动同一类型：此时再写会
                    # 静默覆盖并发修改并返回 200，违背 expect 的 409 契约
                    # （append_preference 的读-合并-写同为此模式）
                    self._abort_if_generation_changed(snapshot_generation)
                shadow_delete = (
                    list(shadow_keys)
                    if isinstance(shadow_keys, list) and shadow_keys
                    else None
                )

                def run() -> None:
                    # 影子行删除与 UPSERT 必须同一事务：连接是自动提交的，
                    # 拆成两条语句时 DELETE 先落库、UPSERT 因连接重置 /
                    # 磁盘满 / 语句错误失败，该偏好的唯一副本（影子行）
                    # 消失且接口只报「可重试」，重试前偏好凭空丢失
                    with self._conn.transaction(), self._conn.cursor() as cursor:
                        if shadow_delete:
                            cursor.execute(
                                "DELETE FROM aligo_preferences"
                                " WHERE user_id = %s AND pref_type = ANY(%s)",
                                (self.user_id, shadow_delete),
                            )
                        cursor.execute(
                            """
                            INSERT INTO aligo_preferences (user_id, pref_type, value)
                            VALUES (%s, %s, %s)
                            ON CONFLICT (user_id, pref_type)
                            DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                            """,
                            (self.user_id, pref_type, self._json(value)),
                        )

                # 偏好 UPSERT 一律禁止重放：重连空档里类型可能被删 / 被
                # 补位，重放会变成未经过上限复核的新增行
                connection = getattr(self, "_conn", None)
                if hasattr(connection, "transaction") and hasattr(
                    connection, "cursor"
                ):
                    self._run_with_retry(run, replay_safe=False)
                else:
                    # 测试替身 / 部分构造实例没有 psycopg 连接，无法开启
                    # 显式事务：退回逐条执行（真实连接始终具备 transaction）
                    if shadow_delete:
                        self._execute(
                            "DELETE FROM aligo_preferences"
                            " WHERE user_id = %s AND pref_type = ANY(%s)",
                            (self.user_id, shadow_delete),
                            replay_safe=False,
                        )
                    self._execute(
                        """
                        INSERT INTO aligo_preferences (user_id, pref_type, value)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (user_id, pref_type)
                        DO UPDATE SET value = EXCLUDED.value, updated_at = now()
                        """,
                        (self.user_id, pref_type, self._json(value)),
                        replay_safe=False,
                    )
        # 提交成功后再推进版本：其它实例的快照缓存据此立即失效
        self._bump_shared_preference_version()

    def _enforce_preference_cap(self, pref_type: str) -> list[str]:
        """新建偏好类型前复核类型数上限（用户级写锁内，跨类型并发安全）。

        返回恰好满额时被本次写入「替换」的影子原始键（调用方在同一锁块
        内删除它们，名额回收不依赖 best-effort 调用方清理）。调用方的
        INSERT 一律禁止重放：既有类型也可能在重连空档被删除，重放会成为
        未经过上限复核的新增行，所以这里没有「可安全重试」的返回值。"""
        try:
            from utils.user_import import _MAX_PREFERENCES
        except Exception:  # noqa: BLE001 - 依赖缺失时按无上限
            return []
        row = self._fetchone(
            "SELECT 1 FROM aligo_preferences WHERE user_id = %s AND pref_type = %s",
            (self.user_id, pref_type),
        )
        if row is not None:
            return []
        rows = self._fetchall(
            "SELECT pref_type, value FROM aligo_preferences WHERE user_id = %s",
            (self.user_id,),
        )
        from utils.preference_values import (
            has_preference_value,
            is_manageable_pref_type,
        )

        hidden = [
            str(pref_type_value[0])
            for pref_type_value in rows
            if not is_manageable_pref_type(pref_type_value[0])
            or not has_preference_value(pref_type_value[1])
        ]
        if hidden:
            # 与 JSON 后端的加载期清洗、Web PUT 的「写入时顺带释放名额」
            # 同口径：面板 / 提示词不可见的历史脏行不占类型上限，否则
            # 同一逻辑数据在 PG 下会被不可见行挤到 409
            self._execute(
                "DELETE FROM aligo_preferences"
                " WHERE user_id = %s AND pref_type = ANY(%s)",
                (self.user_id, hidden),
                replay_safe=False,
            )
        # 旧版 preferences 包裹行按展开后的类型计数：迁移尚未执行时，
        # 包裹行里的真实偏好同样占名额，否则恰好满额时新类型会被误拒
        expanded = expand_legacy_preference_wrapper(
            {str(item[0]): item[1] for item in rows}
        )
        # hidden 行已在上面按原始行收集；空包裹行会被 expand 整个丢弃，
        # 不能再从 current 重复扣减一次（否则恰好满额时少算 1）
        hidden_set = set(hidden)
        current = len(expanded) - sum(1 for key in expanded if key in hidden_set)
        # 与 Web PUT / CLI pref-set 的「编辑影子行 = 替换」预检同口径：与
        # 规范键仅差首尾空白的存量行会在本次写入后释放名额，恰好满额时
        # 不能让该行永远无法编辑。hidden 行本就不占名额、删除它不会释放
        # 可见名额，不能当作替换（否则可多写一个类型）
        shadow_keys = [
            str(row[0])
            for row in rows
            if str(row[0]) != pref_type
            and str(row[0]).strip() == pref_type
            and str(row[0]) not in hidden_set
        ]
        # 只拦「导入前未越限、本次新增会推过上限」：已越限的历史账号
        # 不再被永久拒绝，与导入侧按轴基线豁免一致
        if current == _MAX_PREFERENCES and not shadow_keys:
            raise ValueError(
                f"偏好条目已达上限（{_MAX_PREFERENCES}），请先删除不用的偏好"
            )
        return shadow_keys

    def _migrate_legacy_preference_wrapper(self) -> None:
        """懒迁移：把旧版 ``preferences`` 包裹行展开为独立偏好类型。

        与 JSON 后端加载期迁移同口径（``expand_legacy_preference_wrapper``）。
        只在真实实例（有 DSN）上执行一次；迁移写失败（只读副本 / 锁超时）
        由读路径的展开兜底，下个请求重试，绝不影响读取本身。

        跳过已被显式事务包裹的连接（如 export_snapshot 的 REPEATABLE READ
        快照）：迁移写会加入外层事务，而进程级 READY 标记不受回滚影响——
        事务回滚后包裹行恢复原状、独立类型行不存在，但 READY 已置位，
        精确读路径此后直接返回 None（面板编辑持续 409、append 以空基线
        覆盖旧列表）。读路径本来就有包裹行展开兜底，等下一次自动提交的
        读取再迁移，READY 就只对应确已提交的写入。
        """
        dsn = getattr(self, "dsn", "") or ""
        if not dsn:
            # 测试替身 / object.__new__ 实例没有 DSN：无（也不应有）写入
            return
        key = (dsn, self.user_id)
        if key in _LEGACY_PREF_WRAPPER_READY:
            return
        skip_until = _LEGACY_PREF_WRAPPER_SKIP_UNTIL.get(key)
        if skip_until is not None:
            if skip_until > time.monotonic():
                return
            # 过期退避顺手清掉：SKIP 表同样以客户端可控 user_id 为键
            _LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
        conn_lock = getattr(self, "_conn_lock", None)
        if conn_lock is None:
            # 部分构造的实例（测试替身）没有初始化锁：惰性补齐
            conn_lock = threading.RLock()
            self._conn_lock = conn_lock
        # 锁序固定为「实例 _conn_lock → 模块 _LEGACY_PREF_WRAPPER_LOCK」：
        # append_preference / export_snapshot 会先持实例锁再经 get_preference
        # 进入本方法，反向（先取全局锁再经 _run_with_retry 取实例锁）会在
        # 同一实例的两线程间构成 ABBA 永久死锁
        with conn_lock, _LEGACY_PREF_WRAPPER_LOCK:
            if key in _LEGACY_PREF_WRAPPER_READY:
                return
            skip_until = _LEGACY_PREF_WRAPPER_SKIP_UNTIL.get(key)
            if skip_until is not None:
                if skip_until > time.monotonic():
                    return
                _LEGACY_PREF_WRAPPER_SKIP_UNTIL.pop(key, None)
            if self._connection_in_explicit_transaction():
                return
            try:
                wrapper = self._fetchone(
                    "SELECT value FROM aligo_preferences"
                    " WHERE user_id = %s AND pref_type = 'preferences'",
                    (self.user_id,),
                )
                if wrapper is None or not isinstance(wrapper[0], list):
                    _remember_legacy_pref_ready(key)
                    return
                rows = self._fetchall(
                    "SELECT pref_type, value FROM aligo_preferences"
                    " WHERE user_id = %s",
                    (self.user_id,),
                )
                raw_existing = {str(row[0]): row[1] for row in rows}
                # 与 JSON 加载期清洗同口径：不可寻址 / 空值的显式行会被
                # 读入时丢弃，不能算「显式顶层行优先」，否则包裹行里的
                # 有效值在迁移时被丢掉
                existing = {
                    name: value
                    for name, value in raw_existing.items()
                    if is_manageable_pref_type(name)
                    and has_preference_value(value)
                }
                shadowed_empty = {
                    name
                    for name, value in raw_existing.items()
                    if name != "preferences"
                    and is_manageable_pref_type(name)
                    and not has_preference_value(value)
                }
                expanded = expand_legacy_preference_wrapper(existing)
                for name, value in expanded.items():
                    if name == "preferences" or name in existing:
                        # 显式顶层行优先；包裹行最后统一删除
                        continue
                    if name in shadowed_empty:
                        # 同键的显式空值行在 JSON 口径下等于「未设置」，
                        # 迁移时被嵌套值替换（否则空行影子覆盖有效值）
                        update = (
                            " ON CONFLICT (user_id, pref_type)"
                            " DO UPDATE SET value = EXCLUDED.value,"
                            " updated_at = now()"
                        )
                    else:
                        update = " ON CONFLICT (user_id, pref_type) DO NOTHING"
                    self._execute(
                        "INSERT INTO aligo_preferences (user_id, pref_type, value)"
                        " VALUES (%s, %s, %s)" + update,
                        (self.user_id, name, self._json(value)),
                    )
                self._execute(
                    "DELETE FROM aligo_preferences"
                    " WHERE user_id = %s AND pref_type = 'preferences'",
                    (self.user_id,),
                )
            except Exception as exc:  # noqa: BLE001 - 迁移失败由读路径兜底
                logger.warning(
                    "展开旧版 preferences 包裹行失败（%s）: %s",
                    self.user_id,
                    exc,
                )
                _bounded_legacy_pref_skip()
                _LEGACY_PREF_WRAPPER_SKIP_UNTIL[key] = (
                    time.monotonic() + _LEGACY_PREF_WRAPPER_SKIP_SEC
                )
                return
            _remember_legacy_pref_ready(key)
        # 其它实例的快照缓存需要立刻看到展开后的类型
        self._bump_shared_preference_version()

    def _connection_in_explicit_transaction(self) -> bool:
        """连接是否处于显式事务块内（读连接信息，不建立新事务）。

        替身 / 关闭的连接拿不到 ``info`` 时按「不在事务中」处理，保持
        原有行为。
        """
        info = getattr(getattr(self, "_conn", None), "info", None)
        status = getattr(info, "transaction_status", None)
        if status is None:
            return False
        try:
            import psycopg

            return status != psycopg.pq.TransactionStatus.IDLE
        except Exception:  # noqa: BLE001 - 无法判定时按不在事务中
            return False

    def get_preference(self, pref_type: str | None = None) -> Any:
        self._migrate_legacy_preference_wrapper()
        if pref_type is None:
            # ORDER BY：无排序时行序未定义（UPDATE 会挪行版本），面板行序
            # 每次编辑后跳动、备份 diff 出噪声；COLLATE "C" 让排序按 UTF-8
            # 字节序，与 JSON 后端 get_preference 的 Python 码点升序逐项
            # 一致（默认 locale 排序对非 ASCII 键会分叉）
            rows = self._fetchall(
                'SELECT pref_type, value FROM aligo_preferences'
                ' WHERE user_id = %s ORDER BY pref_type COLLATE "C"',
                (self.user_id,),
            )
            return expand_legacy_preference_wrapper(
                {row[0]: row[1] for row in rows}
            )
        row = self._fetchone(
            "SELECT value FROM aligo_preferences WHERE user_id = %s AND pref_type = %s",
            (self.user_id, pref_type),
        )
        if row is not None:
            return row[0]
        if pref_type == "preferences":
            # 迁移未完成时该行本身不是可用偏好：不能把它当类型回显
            return None
        if (
            (getattr(self, "dsn", "") or "", self.user_id)
            in _LEGACY_PREF_WRAPPER_READY
        ):
            # 已确认没有包裹行（或已展开）：精确键缺失就是真的没有该偏好
            return None
        # 迁移写失败（只读副本 / 锁超时）时的读路径兜底：精确键按同一
        # 展开口径取嵌套值，plan-trip 的酒店 / 航司偏好与 JSON 后端一致
        wrapper = self._fetchone(
            "SELECT value FROM aligo_preferences"
            " WHERE user_id = %s AND pref_type = 'preferences'",
            (self.user_id,),
        )
        if wrapper is not None:
            expanded = expand_legacy_preference_wrapper(
                {"preferences": wrapper[0]}
            )
            return expanded.get(pref_type)
        return None

    def _ensure_legacy_preferences_deletable(self, pref_types: set[str]) -> None:
        """旧版包裹行未展开完成时拒绝精确删除，避免已删偏好被再次展开。

        懒迁移逐条 INSERT 后再删包裹行：中途失败会留下「精确行已存在、
        包裹行仍在」的中间态。此时只删精确行，下一次成功迁移会把包裹行里
        的类型重新插回——面板收到 deleted=true 后偏好却又出现。删除前先
        尝试一次迁移（幂等；跳过冷却窗口内为空操作），仍无法确认展开完成
        且待删类型仍在包裹行里时 fail-closed，让调用方拿到可重试的失败。
        """
        dsn = getattr(self, "dsn", "") or ""
        if not dsn or "preferences" in pref_types:
            # 删除 ``preferences`` 容器本身正是在消除复活源
            return
        key = (dsn, self.user_id)
        if key in _LEGACY_PREF_WRAPPER_READY:
            return
        self._migrate_legacy_preference_wrapper()
        if key in _LEGACY_PREF_WRAPPER_READY:
            return
        wrapper = self._fetchone(
            "SELECT value FROM aligo_preferences"
            " WHERE user_id = %s AND pref_type = 'preferences'",
            (self.user_id,),
        )
        if wrapper is None or not isinstance(wrapper[0], list):
            return
        expanded = expand_legacy_preference_wrapper(
            {"preferences": wrapper[0]}
        )
        if any(name in expanded for name in pref_types):
            raise MemoryPersistenceError(
                "旧版偏好包裹行尚未展开，删除可能被回滚，请稍后重试"
            )

    def delete_preference(self, pref_type: str) -> bool:
        """删除指定类型的偏好，返回是否确实删除。"""

        def run() -> int:
            with self._conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM aligo_preferences WHERE user_id = %s AND pref_type = %s",
                    (self.user_id, pref_type),
                )
                return cursor.rowcount or 0

        with self._preference_lock(pref_type):
            self._ensure_legacy_preferences_deletable({pref_type})
            # 与 delete_chat_session 同口径：提交后的断连不能重放成
            # 「0 行删除 → 偏好仍存在」的假象
            try:
                removed = self._run_with_retry(run, replay_safe=False)
            except MemoryPersistenceError:
                # 提交后断连等「结果未知」：删除可能已生效，推进共享版本
                # 让其它实例尽快丢旧快照；异常语义保持不变
                self._bump_shared_preference_version()
                raise
        if removed:
            logger.info("Deleted preference from PostgreSQL: %s", pref_type)
            # 删除同样推进版本：其它实例的快照里还留着该类型
            self._bump_shared_preference_version()
        return bool(removed)

    def delete_preferences(self, pref_types: set[str] | list[str]) -> set[str]:
        """批量删除偏好类型（单条 DELETE），返回实际删除的键集合。

        只取用户级偏好写锁（``_preference_cap_lock``），不逐类型加锁：
        逐键 advisory lock 本身就要 4 次以上往返，批量语义下得不偿失。
        删除对象是隐形 / 影子键——并发 append 若恰好复活其中一条，它在
        下一次面板写入时仍会被当作隐形键清掉，不改变可见偏好口径。
        """
        keys = sorted({str(pref_type) for pref_type in pref_types})
        if not keys:
            return set()

        def run() -> list[str]:
            with self._conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM aligo_preferences"
                    " WHERE user_id = %s AND pref_type = ANY(%s)"
                    " RETURNING pref_type",
                    (self.user_id, keys),
                )
                return [str(row[0]) for row in cursor.fetchall()]

        with self._preference_cap_lock():
            self._ensure_legacy_preferences_deletable(set(keys))
            # 与 delete_preference 同口径：提交后的断连不能重放成
            # 「0 行删除 → 偏好仍存在」的假象
            try:
                removed = self._run_with_retry(run, replay_safe=False)
            except MemoryPersistenceError:
                self._bump_shared_preference_version()
                raise
        removed_set = set(removed)
        if removed_set:
            logger.info(
                "Deleted preferences from PostgreSQL: %s", sorted(removed_set)
            )
            self._bump_shared_preference_version()
        return removed_set

    def append_preference(
        self, pref_type: str, value: Any, *, expected_value: Any = None
    ) -> Any:
        """原子地追加一个偏好值（列表语义），返回合并后的值。

        用会话级 advisory lock 包住「读 + 写」，避免与本轮 LLM 调用期间
        用户在记忆面板修改同一类型偏好互相覆盖。

        ``expected_value`` 是调用方打开编辑时的值快照（乐观并发）：给定且
        与锁内当前值不一致时抛 ValueError（Web 映射 409），条件追加不能
        退化为无条件追加。
        """
        with self._preference_lock(pref_type):
            generation = self._conn_generation_now()
            current = self.get_preference(pref_type)
            # 读期间连接重建：旧 advisory lock 已释放，空档里其它实例可能
            # 已追加同类型偏好，按旧值合并会覆盖别人的更新
            self._abort_if_generation_changed(generation)
            if expected_value is not None and (
                canonical_preference_value(current)
                != canonical_preference_value(expected_value)
            ):
                raise ValueError("偏好已在其它会话被修改，请刷新后重试")
            merged = merge_preference_value(current, value)
            if not has_preference_value(merged):
                # 空值 append 是 no-op（不落库、不抛错），与 JSON 后端一致
                return merged
            # 写入全程（含 save 内再次加锁）的连接代次必须与读取时一致
            self.save_preference(
                pref_type,
                merged,
                expected_generation=generation,
            )
            return merged

    def _append_locked(self, pref_type: str, item: str) -> None:
        """类型锁内的「读-合并-写」：阈值同 append_preference，代次不符即
        中止——读取在锁外时重连空档里的并发追加会被整值覆盖。"""
        if not has_preference_value([item]):
            # 空项是 no-op：与 append_preference / JSON add_hotel_brand 同口径
            return
        with self._preference_lock(pref_type):
            generation = self._conn_generation_now()
            current = self.get_preference(pref_type)
            self._abort_if_generation_changed(generation)
            values = (
                list(current)
                if isinstance(current, list)
                else ([current] if current else [])
            )
            if not any(
                preference_items_equal(item, existing) for existing in values
            ):
                values.append(item)
            self.save_preference(
                pref_type,
                values,
                expected_generation=generation,
            )

    def add_hotel_brand(self, brand: str) -> None:
        self._append_locked("hotel_brands", brand)

    def add_airline(self, airline: str) -> None:
        self._append_locked("airlines", airline)

    # ---------- 消息计数（总量上限校验的 O(1) 维护） ----------

    def _message_count_locked(self, cursor: Any) -> int:
        """当前用户消息总数（调用方必须已持有 chat_messages 用户锁）。

        计数器行缺失（首次部署 / 清空历史后）时用一次精确 COUNT 惰性回填；
        之后的写入只做主键点查，不再每回合全用户 COUNT。所有插入 / 删除
        都在同一事务、同一用户锁内提交或回滚，计数不会与行分叉，也不会有
        「行在、计数不在」的中间态。
        """
        cursor.execute(
            "SELECT total FROM aligo_message_counters WHERE user_id = %s",
            (self.user_id,),
        )
        row = cursor.fetchone()
        if row is None:
            cursor.execute(
                "INSERT INTO aligo_message_counters (user_id, total) "
                "SELECT %s, COUNT(*) FROM aligo_chat_messages "
                "WHERE user_id = %s ON CONFLICT (user_id) DO NOTHING",
                (self.user_id, self.user_id),
            )
            cursor.execute(
                "SELECT total FROM aligo_message_counters WHERE user_id = %s",
                (self.user_id,),
            )
            row = cursor.fetchone()
        return int(row[0] or 0) if row else 0

    def _message_count_exact_locked(self, cursor: Any) -> int:
        """精确 COUNT 并顺带校正计数器（只在写入将跨越上限时调用）。"""
        cursor.execute(
            "SELECT COUNT(*) FROM aligo_chat_messages WHERE user_id = %s",
            (self.user_id,),
        )
        row = cursor.fetchone()
        exact = int(row[0] or 0) if row else 0
        cursor.execute(
            "UPDATE aligo_message_counters SET total = %s WHERE user_id = %s",
            (exact, self.user_id),
        )
        return exact

    def _message_count_add_locked(self, cursor: Any, delta: int) -> None:
        """按本次实际写入 / 删除条数调整计数器（GREATEST 防止变负）。"""
        cursor.execute(
            "UPDATE aligo_message_counters SET total = GREATEST(total + %s, 0) "
            "WHERE user_id = %s",
            (delta, self.user_id),
        )

    # ---------- 对话历史 ----------

    def add_chat_message(
        self,
        role: str,
        content: str,
        session_id: str | None = None,
        timestamp: str | None = None,
    ) -> None:
        from utils.user_import import _MAX_MESSAGES

        def run() -> None:
            # 与批量恢复同一个用户级事务锁：「计数 + 插入」与并发导入 /
            # 并发写入串行化，否则两个写入方都能在对方的未提交行不可见
            # 时通过上限检查、合计越限后 /api/export 会永久 413
            with self._conn.transaction(), self._conn.cursor() as cursor:
                # 单条写入等的是「导入事务」这类长持锁者：默认连接级
                # lock_timeout（3s）会让正常的长导入期间的单条写入直接
                # 失败。SET LOCAL 只作用于本事务，给这把锁 30s 预算
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                total = self._message_count_locked(cursor)
                # 只拦「导入前未越限、本次会推过上限」的写入：已越限的
                # 历史账号不再被永久拒绝，与导入侧按轴基线豁免一致。
                # 计数器可能滞后（历史版本 / 手工改库）：将跨越上限时
                # 用精确 COUNT 校正后再判定
                if total + 1 > _MAX_MESSAGES:
                    total = self._message_count_exact_locked(cursor)
                if total <= _MAX_MESSAGES and total + 1 > _MAX_MESSAGES:
                    raise MemoryPersistenceError(
                        f"聊天消息总数已达上限 {_MAX_MESSAGES}，"
                        "请先清理历史消息"
                    )
                if timestamp:
                    # 备份恢复：保留原始时间戳（naive 按本机时区解释）。
                    # INSERT 非幂等：提交后响应丢失不能自动重放（会产生
                    # 重复消息）
                    cursor.execute(
                        "INSERT INTO aligo_chat_messages "
                        "(user_id, role, content, session_id, created_at) "
                        "VALUES (%s, %s, %s, %s, %s)",
                        (
                            self.user_id,
                            role,
                            content,
                            session_id,
                            _pg_timestamp(timestamp),
                        ),
                    )
                else:
                    cursor.execute(
                        "INSERT INTO aligo_chat_messages "
                        "(user_id, role, content, session_id) "
                        "VALUES (%s, %s, %s, %s)",
                        (self.user_id, role, content, session_id),
                    )
                self._message_count_add_locked(cursor, 1)

        self._run_with_retry(run, replay_safe=False)

    def add_chat_turn(
        self,
        user_content: str,
        assistant_content: str,
        session_id: str | None = None,
        should_commit: Callable[[], bool] | None = None,
        user_timestamp: str | None = None,
        assistant_timestamp: str | None = None,
    ) -> bool:
        """同一事务写入一轮完整问答（用户 + 助手两条消息）。

        分开两次 INSERT 时，两次之间被取消 / 第二次失败会留下没有回答的
        孤儿提问；单事务保证两条一起提交或一起回滚。连接错误后不重放
        （无法区分事务是否已提交，重放会产生重复问答）。

        ``should_commit`` 在事务内、写入前调用：会话刚被删除（墓碑有效）
        时返回 False，整轮不写入——删除与在途落库并发时不会把已删除的
        会话写回。

        Returns:
            是否真的写入
        """
        if should_commit is not None:
            # 守卫（Web 的 persist_guard → 共享墓碑 / 纪元）在事务内、持有
            # 用户级 advisory 锁之后执行。先把共享客户端在锁外解析好：
            # from_url+ping 与最长 5 秒的创建单飞等待不能计入用户级锁的
            # 持有时长（排队事务 30 秒后 55P03，整轮回答不落库）
            try:
                from context.storage import get_shared_redis_client

                get_shared_redis_client()
            except Exception:  # noqa: BLE001 - 预解析失败由守卫按不可读写处理
                pass

        def run() -> bool:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                # 等锁预算必须先于第一把锁放宽：会话元数据锁的持有者
                # 可能是长删除事务（单会话 20 万条），默认连接级 3s
                # 会让「回答已生成」的一轮在落库处整轮失败
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                # 与 delete_chat_session / delete_last_turn 的会话元数据锁同一个
                # 键：「墓碑判定 + 插入」与并发删除串行化，避免守卫通过后删除
                # 先提交、写入再把已删除会话的两条消息写回
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:session_meta:{self.user_id}",),
                )
                if should_commit is not None and not should_commit():
                    return False
                # 与 add_chat_message / add_chat_messages 共用同一把用户级
                # 消息锁：只拿会话元数据锁时，批量导入（chat_messages 锁）
                # 与单轮写入（session_meta 锁）在 READ COMMITTED 下都看不到
                # 对方未提交行、各自通过上限检查后合计越限。固定锁序
                # session_meta → chat_messages：导入只取后者、删除 / 会话
                # 元数据只取前者，无反向获取，不会死锁。
                # 这把锁的持有者可能是整个导入事务：本事务的等待预算
                # 已在事务开头放宽到 30s，覆盖 session_meta 与
                # chat_messages 两把锁
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                from utils.user_import import _MAX_MESSAGES

                total = self._message_count_locked(cursor)
                # 写入层硬上限（与批量恢复同口径）：每轮两条，合计越限后
                # /api/export 会永久 413，账号再也导不出可恢复的备份；
                # 将跨越上限时先用精确 COUNT 校正可能滞后的计数器
                if total + 2 > _MAX_MESSAGES:
                    total = self._message_count_exact_locked(cursor)
                if total <= _MAX_MESSAGES and total + 2 > _MAX_MESSAGES:
                    raise MemoryPersistenceError(
                        f"聊天消息总数已达上限 {_MAX_MESSAGES}，"
                        "请先清理历史消息"
                    )
                # 与 JSON 后端 add_chat_turn 同口径处理时间戳：用户时间戳
                # 缺失时回退为助手时间戳，用户晚于助手（时钟回拨 / 参数
                # 颠倒）时把助手钳到用户。否则用户行 created_at 落到数据库
                # now()，必然晚于调用方生成的助手时间戳：读出的历史变成
                # 「答案在前、提问在后」，delete_last_turn 的 DESC LIMIT 2
                # 只删掉提问、留下孤儿回答。两值都缺失时才继续由 now() 兜底
                user_ts = user_timestamp or assistant_timestamp
                assistant_ts = assistant_timestamp
                if (
                    user_ts
                    and assistant_ts
                    and chronological_key(user_ts)
                    > chronological_key(assistant_ts)
                ):
                    assistant_ts = user_ts
                cursor.executemany(
                    "INSERT INTO aligo_chat_messages "
                    "(user_id, role, content, session_id, created_at) "
                    "VALUES (%s, %s, %s, %s, COALESCE(%s, now()))",
                    [
                        (
                            self.user_id,
                            "user",
                            user_content,
                            session_id,
                            _pg_timestamp(user_ts) if user_ts else None,
                        ),
                        (
                            self.user_id,
                            "assistant",
                            assistant_content,
                            session_id,
                            _pg_timestamp(assistant_ts) if assistant_ts else None,
                        ),
                    ],
                )
                self._message_count_add_locked(cursor, 2)
            return True

        return bool(self._run_with_import_wait_retry(run))

    def _run_with_import_wait_retry(self, operation) -> Any:
        """等导入长事务释放用户级锁：55P03 时按总预算有界重试。

        持锁方是单事务里的整批导入（最长分钟级），等待方原先只有单次
        30s 预算，超时即把已生成的整轮回答丢弃。lock_timeout 触发时事务
        已回滚、未提交，重跑不存在「提交确认丢失」的歧义，因此对
        replay_safe=False 的写入同样安全；其它错误立即上抛。
        """
        deadline = time.monotonic() + _IMPORT_LOCK_RETRY_BUDGET_SEC
        while True:
            try:
                return self._run_with_retry(operation, replay_safe=False)
            except MemoryPersistenceError as exc:
                if (
                    not _is_lock_timeout_error(exc)
                    or time.monotonic() >= deadline
                ):
                    raise
                logger.warning(
                    "整轮落库等待导入事务释放锁超时，1 秒后重试（剩余预算 %.0fs）",
                    max(0.0, deadline - time.monotonic()),
                )
                time.sleep(1.0)

    def add_chat_messages(
        self,
        messages: list[dict[str, Any]],
        dedupe: bool = False,
        *,
        added_by_session: dict[str, int] | None = None,
        matched_out: list[int] | None = None,
        added_messages_out: list[dict[str, Any]] | None = None,
    ) -> int:
        """批量追加聊天消息（备份恢复）：单事务 executemany。

        ``dedupe=True`` 在同一事务内先读出（会话, 角色, 内容）多重集再过滤，
        重复导入同一备份不会追加重复消息；提问已被去重的轮次连同备份里的
        旧回答一起跳过（见 :mod:`utils.chat_import`），避免恢复出没有对应
        提问的重复回答。读取顺序按 ``created_at`` 排序，恢复的旧消息回到
        会话中的历史位置。``added_by_session`` 传入 dict 时清空并回填本次
        **实际写入**的按会话计数（重连重放路径沿用首次尝试的计数）。
        ``matched_out`` 传入列表时写回命中已有库内容的条数（幂等重导
        新增为 0 时导入端仍可重试上次失败的墓碑解禁）。
        ``added_messages_out`` 传入列表时回填本次实际写入的消息身份，
        供迟到删除回滚精确删除（不再整会话删除、抹掉导入前既有历史）。
        返回实际写入的条数。
        """
        if added_by_session is not None:
            added_by_session.clear()
        incoming = [
            message
            for message in prepare_import_messages(messages)
            if str(message.get("role") or "") in {"user", "assistant"}
        ]
        if not incoming:
            if matched_out is not None:
                matched_out.clear()
                matched_out.append(0)
            if added_messages_out is not None:
                added_messages_out.clear()
            return 0

        # 首次尝试实际保留的条数：「提交后 COMMIT ack 丢失」时 _run_with_retry
        # 会重连重放，重放的判重 SELECT 已能看到那批行并全部过滤（kept 为空）。
        # 数据已在库里，不能把实际已写入的消息全报成跳过
        attempts: dict[str, Any] = {
            "previous_kept": 0,
            "previous_by_session": {},
        }

        def run() -> int:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                kept: list[dict[str, Any]] = incoming
                # 与单条 / 单轮写入同一等锁预算：长导入互相排队时不能
                # 在默认 3s 处失败
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                # READ COMMITTED 下两个并发导入都能在 SELECT 里看不到对方
                # 尚未提交的行：先拿用户级事务锁串行化「查重 + 计数 + 插入」，
                # 否则并发恢复同一备份会把消息插成两倍、也绕开总量上限
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                if dedupe:
                    cursor.execute(
                        "SELECT session_id, role, content FROM aligo_chat_messages "
                        "WHERE user_id = %s",
                        (self.user_id,),
                    )
                    existing = Counter(
                        (
                            session_dedupe_key(session_id),
                            role,
                            message_content_key(role, content),
                        )
                        for session_id, role, content in cursor.fetchall()
                    )
                    kept = filter_import_messages(incoming, existing)
                if matched_out is not None:
                    # 重放路径（首次尝试已提交、ack 丢失）以最后一次成功
                    # 尝试为准：此时 SELECT 已能看到那批行、kept 为空
                    matched_out.clear()
                    matched_out.append(len(incoming) - len(kept))
                if not kept:
                    # 幂等路径（全部已存在）或重放路径（首次尝试已提交、
                    # ack 丢失）：按首次尝试的保留条数报告
                    if added_by_session is not None:
                        added_by_session.clear()
                        added_by_session.update(
                            attempts.get("previous_by_session") or {}
                        )
                    if added_messages_out is not None:
                        added_messages_out.clear()
                        added_messages_out.extend(
                            attempts.get("previous_messages") or []
                        )
                    return attempts["previous_kept"]
                attempts["previous_kept"] = len(kept)
                from utils.user_import import _MAX_MESSAGES

                total = self._message_count_locked(cursor)
                # 写入层硬上限：合计越限后 /api/export 会永久 413。
                # 将跨越上限时先用精确 COUNT 校正可能滞后的计数器
                if total + len(kept) > _MAX_MESSAGES:
                    total = self._message_count_exact_locked(cursor)
                if (
                    total <= _MAX_MESSAGES
                    and total + len(kept) > _MAX_MESSAGES
                ):
                    raise ValueError(
                        f"导入后聊天消息总数将超过上限 {_MAX_MESSAGES}"
                    )
                fallback = datetime.now().isoformat()
                rows = [
                    (
                        str(message.get("role") or ""),
                        str(message.get("content") or ""),
                        message.get("session_id"),
                        _pg_timestamp(message.get("timestamp") or fallback),
                    )
                    for message in kept
                ]
                cursor.executemany(
                    "INSERT INTO aligo_chat_messages "
                    "(user_id, role, content, session_id, created_at) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    [(self.user_id, *row) for row in rows],
                )
                self._message_count_add_locked(cursor, len(rows))
                by_session: dict[str, int] = {}
                for message in kept:
                    sid = message.get("session_id")
                    if sid is None:
                        continue
                    key = str(sid)
                    by_session[key] = by_session.get(key, 0) + 1
                attempts["previous_by_session"] = by_session
                identities = [
                    {
                        "session_id": row[2],
                        "role": row[0],
                        "content": row[1],
                    }
                    for row in rows
                ]
                attempts["previous_messages"] = identities
                if added_messages_out is not None:
                    added_messages_out.clear()
                    added_messages_out.extend(identities)
                if added_by_session is not None:
                    added_by_session.clear()
                    added_by_session.update(by_session)
                return len(rows)

        # dedupe=True 的重放会在 SELECT 里看到已提交行并全部跳过，天然幂等；
        # 不带去重的批量插入重放会产生重复消息，禁止自动重放
        return int(self._run_with_retry(run, replay_safe=dedupe) or 0)

    def delete_imported_messages(self, messages: list[dict[str, Any]]) -> int:
        """精确删除本次导入实际写入的消息（迟到删除回滚用）。

        按（会话, 角色, 内容）多重集逐组删除对应条数，绝不整会话删除：
        导入前的既有历史与其它进程并发追加的消息不受影响（同键既有消息
        在导入去重时已被跳过，不会出现在本列表里）。与导入同一把
        ``chat_messages`` advisory 锁串行，锁外的新增不会与本删除交错。
        """
        groups: Counter[tuple[str | None, str, str]] = Counter()
        for message in messages or []:
            session_id = message.get("session_id")
            groups[
                (
                    str(session_id) if session_id is not None else None,
                    str(message.get("role") or ""),
                    str(message.get("content") or ""),
                )
            ] += 1
        if not groups:
            return 0

        def run() -> int:
            removed = 0
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                for (session_id, role, content), count in groups.items():
                    # 空安全等值拆成可索引形式：IS NOT DISTINCT FROM 生成
                    # DistinctExpr，不能作为 btree 索引条件，会话索引失效后
                    # 每组删除都退化为该用户全量消息扫描（导入回滚在写锁内，
                    # 组数 × 消息数放大）。NULL 会话单独走 IS NULL
                    if session_id is None:
                        session_clause = "session_id IS NULL"
                        params: tuple[Any, ...] = (
                            self.user_id,
                            role,
                            content,
                            count,
                        )
                    else:
                        session_clause = "session_id = %s"
                        params = (self.user_id, session_id, role, content, count)
                    cursor.execute(
                        "DELETE FROM aligo_chat_messages WHERE id IN ("
                        " SELECT id FROM aligo_chat_messages"
                        f" WHERE user_id = %s AND {session_clause}"
                        " AND role = %s AND content = %s"
                        " ORDER BY id LIMIT %s)",
                        params,
                    )
                    removed += cursor.rowcount or 0
                if removed:
                    self._message_count_add_locked(cursor, -removed)
            return removed

        rollback = int(self._run_with_retry(run, replay_safe=False) or 0)
        if rollback:
            logger.info(
                "Rolled back %d imported chat messages from PostgreSQL",
                rollback,
            )
        return rollback

    def clear_session_metadata(self, session_id: str) -> bool:
        """只清理会话标题 / 置顶 / 归档，不触碰消息与行程链接。

        与 JSON 后端同口径：迟到删除回滚在仅由导入写入、现已无消息的
        会话上清理元数据幽灵，避免误删并发写入的消息。
        """

        def run() -> int:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "DELETE FROM aligo_session_titles"
                    " WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                removed = cursor.rowcount or 0
                cursor.execute(
                    "DELETE FROM aligo_pinned_sessions"
                    " WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                removed += cursor.rowcount or 0
                cursor.execute(
                    "DELETE FROM aligo_archived_sessions"
                    " WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                removed += cursor.rowcount or 0
                return removed

        return bool(self._run_with_retry(run, replay_safe=True) or 0)

    def get_chat_history(
        self,
        limit: int | None = None,
        session_id: str | None = None,
        exclude_session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        where = "user_id = %s"
        params: list[Any] = [self.user_id]
        if session_id:
            where += " AND session_id = %s"
            params.append(session_id)
        elif exclude_session_id:
            # IS DISTINCT FROM 保留 session_id 为 NULL 的历史消息（旧版本写入）
            where += " AND session_id IS DISTINCT FROM %s"
            params.append(exclude_session_id)

        if limit:
            # 上界排除未来时间戳（导入允许 ≤2100，留 1 小时时钟偏差与
            # memory_manager 的未来过滤同口径）：created_at 排序下 2030
            # 这类未来行会永久占据「最近 N 条」，把此后所有真实消息挤出
            # 汇总窗口 / 短期回填（JSON 后端随新消息追加自然恢复，PG 不会）。
            # 上界按应用进程时钟计算：实时写入的 created_at 也是应用时钟，
            # 用数据库 now() 会让 DB 主机时钟落后超过容差时把真实新消息
            # 全判为未来（远端库 / VM 快照恢复 / 时钟漂移）
            cutoff = datetime.now().astimezone() + FUTURE_SKEW
            if exclude_session_id:
                # 跨会话总结每轮用 session_id IS DISTINCT FROM 排除当前
                # 会话：DistinctExpr 不能作索引条件，直接取正文会让每行
                # 回堆。先用只含 id / created_at 的物化 CTE 截窗口
                # （INCLUDE (session_id) 覆盖索引可 index-only），再按
                # 主键回查窗口内的 50 行正文；谓词与排序完全不变
                rows = self._fetchall(
                    "WITH window_rows AS MATERIALIZED ("
                    " SELECT id, created_at FROM aligo_chat_messages "
                    f"WHERE {where} AND created_at <= %s "
                    "ORDER BY created_at DESC, id DESC LIMIT %s"
                    ") "
                    "SELECT m.role, m.content, m.session_id, m.created_at "
                    "FROM aligo_chat_messages m "
                    "JOIN window_rows w ON w.id = m.id "
                    "ORDER BY w.created_at DESC, w.id DESC",
                    (*params, cutoff, limit),
                )
            else:
                rows = self._fetchall(
                    "SELECT role, content, session_id, created_at FROM aligo_chat_messages "
                    f"WHERE {where} AND created_at <= %s "
                    "ORDER BY created_at DESC, id DESC LIMIT %s",
                    (*params, cutoff, limit),
                )
            rows = list(reversed(rows))
        else:
            # 按时间排序而不是插入顺序：备份恢复会把旧消息以旧 created_at
            # 写到表尾，按 id 读会让会话详情把旧消息显示在最新消息之后
            rows = self._fetchall(
                "SELECT role, content, session_id, created_at FROM aligo_chat_messages "
                f"WHERE {where} ORDER BY created_at, id",
                tuple(params),
            )

        return [
            {
                "role": role,
                "content": content,
                "session_id": session_id_value,
                "timestamp": created_at.isoformat(),
            }
            for role, content, session_id_value, created_at in rows
        ]

    def get_chat_summary(self) -> dict[str, Any]:
        """轻量会话概览：消息总数与有消息的会话 ID 集合（不读取消息正文）。

        CLI stats 此前用 ``get_chat_history()`` 整表取回全部正文，只为数
        条数与会话集合：数十万条历史时峰值内存超过 1GB。

        计数与会话集合合成一条语句：连接是 autocommit，分两条查询会各取
        一个快照，并发删除恰好落在中间时 CLI 可报出任何单一时刻都不存在
        的组合（消息数含已删会话、会话集合已不含它），与 Web 的单快照
        口径分叉。
        """
        row = self._fetchone(
            "SELECT COUNT(*), "
            "array_agg(DISTINCT session_id) FILTER (WHERE session_id IS NOT NULL) "
            "FROM aligo_chat_messages WHERE user_id = %s",
            (self.user_id,),
        )
        sessions = row[1] if row and row[1] else ()
        return {
            "messages": int(row[0]) if row else 0,
            "sessions": {str(session_id) for session_id in sessions if session_id},
        }

    def delete_chat_session(self, session_id: str) -> int:
        """删除某个会话的全部聊天记录与元数据（单事务），返回删除条数。

        引用该会话的行程保留、在同一事务内清空会话链接（与会话删除后
        不可见 / 备份恢复跳过已删除会话的口径一致）。
        """

        def run() -> int:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                # 与写入 / 批量导入同一等锁预算：长持锁事务期间不能 3s
                # 即报持久化失败
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:session_meta:{self.user_id}",),
                )
                # 与批量导入（add_chat_messages 只取 chat_messages 锁）互斥：
                # 否则导入事务的去重快照与删除交错，会把已删除的消息判重跳过、
                # 只提交备份中新增的消息，产生「部分复活」的混合态（两种串行
                # 顺序都得不出该状态）。锁顺序与 add_chat_turn 一致：
                # session_meta → chat_messages
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                cursor.execute(
                    "DELETE FROM aligo_chat_messages "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                removed = cursor.rowcount or 0
                if removed:
                    self._message_count_add_locked(cursor, -removed)
                cursor.execute(
                    "DELETE FROM aligo_session_titles "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                cursor.execute(
                    "DELETE FROM aligo_pinned_sessions "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                cursor.execute(
                    "DELETE FROM aligo_archived_sessions "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                # 行程本身独立于会话保留，但会话链接必须清空：否则面板里
                # 出现永远打不开的行程会话链接
                cursor.execute(
                    "UPDATE aligo_trips SET session_id = NULL "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, session_id),
                )
                return removed

        # 非重放：DELETE 已在服务端提交、但连接在 COMMIT 响应阶段断开时，
        # 重连重放会匹配 0 行并把真实删除数报成 0（JSON 后端没有这条路径，
        # 总是返回真实条数；Web DELETE 与导入墓碑回滚都用该计数）。与
        # delete_last_turn 同口径：连接错误按持久化失败上报、由调用方重试
        removed = self._run_with_retry(run, replay_safe=False)
        if removed:
            logger.info(
                "Deleted chat session from PostgreSQL: %s (%s messages)", session_id, removed
            )
        return removed

    def clear_session_trip_links(self, session_id: str) -> int:
        """把引用该会话的行程链接置空，返回清理条数（行程本身保留）。

        与 JSON 后端同口径：会话删除后的迟到延迟记忆写入可能把链接重新
        指回已删除会话；提交后复查墓碑命中时做定向清理。UPDATE 幂等，
        连接错误可安全重放。
        """
        target = str(session_id)

        def run() -> int:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "UPDATE aligo_trips SET session_id = NULL "
                    "WHERE user_id = %s AND session_id = %s",
                    (self.user_id, target),
                )
                return cursor.rowcount or 0

        return int(self._run_with_retry(run, replay_safe=True) or 0)

    def delete_last_turn(
        self,
        session_id: str,
        expect: str | None = None,
        *,
        turn_id: str | None = None,
    ) -> int:
        """删除某个会话最后一轮对话（助手回答 + 对应用户提问），返回删除条数。

        「最后一轮」按 ``created_at, id`` 认定，与 :meth:`get_chat_history`
        的读取顺序一致：备份恢复会把旧消息以旧时间戳、新 id 写到表尾，
        按 id 认定会删掉刚恢复的旧一轮而不是界面显示的最后一轮。
        ``expect`` 不为 None 时先校验最后一轮的用户提问内容，不一致直接
        返回 0；``turn_id``（最后一轮助手消息的 ``_meta.client_turn_id``）
        在同一事务、取得 chat_messages 写入锁之后复核，另一进程并发追加
        同文提问时不会删错轮次，不一致返回 -1；删除语句带「没有更新消息」
        条件，避免与并发写入交错。
        """

        def run() -> int:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:session_meta:{self.user_id}",),
                )
                # 与批量导入互斥（见 delete_chat_session）：导入的 dedupe
                # 快照不能与本删除交错；锁顺序 session_meta → chat_messages
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                # 最后一轮必须在取得写入锁之后读取：锁外的预检与真正删除
                # 之间若有另一个进程（CLI / 另一实例）追加同文提问，删除
                # 会把对方的轮次当成「最后一轮」而误删
                cursor.execute(
                    "SELECT id, role, content, created_at FROM aligo_chat_messages "
                    "WHERE user_id = %s AND session_id = %s "
                    # 不再排除未来时间戳：界面（get_chat_history 无 limit）会展示
                    # 导入的 2030 行并把它当最后一轮，这里排除会让「编辑 / 重新
                    # 生成」删到更早的真实轮次（expect 永远 mismatch）。只保留
                    # 读取侧（limit）的未来过滤，供会话总结 / 短期回填窗口使用
                    "ORDER BY created_at DESC, id DESC LIMIT 2",
                    (self.user_id, session_id),
                )
                rows = list(cursor.fetchall())
                if not rows:
                    return 0
                ids = [rows[0][0]]
                last_user_content: str | None = None
                if len(rows) >= 2 and rows[0][1] == "assistant" and rows[1][1] == "user":
                    ids.append(rows[1][0])
                    last_user_content = str(rows[1][2])
                elif rows[0][1] == "user":
                    last_user_content = str(rows[0][2])
                if turn_id is not None:
                    assistant_content: str | None = None
                    if rows[0][1] == "assistant":
                        assistant_content = str(rows[0][2])
                    else:
                        # 最后一轮只有孤儿提问（上一轮助手写入失败）：与 Web
                        # 原预检同口径，按会话内最后一条助手消息比对回合 id
                        cursor.execute(
                            "SELECT content FROM aligo_chat_messages "
                            "WHERE user_id = %s AND session_id = %s "
                            "AND role = 'assistant' "
                            "ORDER BY created_at DESC, id DESC LIMIT 1",
                            (self.user_id, session_id),
                        )
                        assistant = cursor.fetchone()
                        if assistant is not None:
                            assistant_content = str(assistant[0])
                    meta = (
                        extract_turn_meta(assistant_content or "")
                        if assistant_content is not None
                        else None
                    )
                    if (
                        not isinstance(meta, dict)
                        or str(meta.get("client_turn_id") or "") != turn_id
                    ):
                        logger.info(
                            "Skip deleting last turn of session %s: turn id mismatch",
                            session_id,
                        )
                        return -1
                if expect is not None:
                    if last_user_content is None or last_user_content.strip() != expect.strip():
                        logger.info(
                            "Skip deleting last turn of session %s: content mismatch", session_id
                        )
                        return 0
                # 「更新」按与读取一致的 created_at, id 排序判定：只看 id
                # 会把恢复写入的旧消息误当成新消息，导致删除被意外拒绝
                cursor.execute(
                    "DELETE FROM aligo_chat_messages "
                    "WHERE user_id = %s AND id = ANY(%s) "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM aligo_chat_messages "
                    "  WHERE user_id = %s AND session_id = %s "
                    "  AND (created_at, id) > (%s, %s)"
                    ")",
                    (
                        self.user_id,
                        ids,
                        self.user_id,
                        session_id,
                        rows[0][3],
                        rows[0][0],
                    ),
                )
                removed = cursor.rowcount or 0
                if removed:
                    self._message_count_add_locked(cursor, -removed)
                # 会话消息已被删空时同步清理标题 / 置顶 / 归档标记。清理
                # 无条件执行（语句自带 NOT EXISTS，会话仍有消息时是 no-op）：
                # 即使 DELETE 影响 0 行（并发已删），标记也不该残留
                for table in (
                    "aligo_session_titles",
                    "aligo_pinned_sessions",
                    "aligo_archived_sessions",
                ):
                    cursor.execute(
                        f"DELETE FROM {table} "
                        "WHERE user_id = %s AND session_id = %s "
                        "AND NOT EXISTS ("
                        "  SELECT 1 FROM aligo_chat_messages "
                        "  WHERE user_id = %s AND session_id = %s"
                        ")",
                        (self.user_id, session_id, self.user_id, session_id),
                    )
                # 与整会话删除同口径：会话删空后清空引用它的行程链接，
                # 否则面板留下永远打不开的「查看对应对话」
                cursor.execute(
                    "UPDATE aligo_trips SET session_id = NULL "
                    "WHERE user_id = %s AND session_id = %s "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM aligo_chat_messages "
                    "  WHERE user_id = %s AND session_id = %s"
                    ")",
                    (self.user_id, session_id, self.user_id, session_id),
                )
                return removed

        # DELETE 匹配的是「当前最后一轮」：提交后响应丢失时重放可能删掉
        # 期间新到的同文本回合，不能自动重放（按持久化失败上报）
        removed = self._run_with_retry(run, replay_safe=False)
        logger.info("Deleted last turn of session %s (%s messages)", session_id, removed)
        return removed

    def save_trip_histories(
        self,
        trips: list[dict[str, Any]],
        *,
        default_new_purpose: str | None = None,
    ) -> tuple[int, int]:
        """批量保存行程（备份恢复 / 导入）：返回 ``(新增数, 更新数)``。

        逐条调用单条保存时，每条都要按路线查候选、并全量扫描 ``trip_id``
        生成下一个编号（O(行数 × 历史条数)），整批还持着用户 advisory lock，
        几千条导入会把并发的行程写入阻塞数秒到数十秒。这里在锁内一次读出
        历史行程构建「去重键 → 行 id」索引与编号水位，再逐条 UPDATE / INSERT；
        语义与单条保存一致（未补零日期归一、未提供的目的 / 会话保留原值、
        编号不复用）。计数直接来自本批操作，不再用锁外总数差推算。

        ``default_new_purpose`` 只作用于本批新增的行（INSERT 时 purpose
        为空才补）：调用方不能在锁外按陈旧快照预填，否则并发期间用户刚
        设置的 purpose 会被当成显式更新覆盖。
        """
        count = len(trips)
        if not count:
            return 0, 0
        self._ensure_trip_uid_column()
        from utils.trip_import import (
            normalize_identity_date,
            normalize_identity_end,
            normalize_identity_text,
        )

        def _key(
            destination: Any, origin: Any, start_date: Any, end_date: Any
        ) -> tuple[str, str, str, str] | None:
            if not destination or not start_date:
                return None
            start_key = normalize_identity_date(start_date)
            end_key = normalize_identity_end(end_date, start_key)
            return (
                normalize_identity_text(destination),
                normalize_identity_text(origin),
                start_key,
                end_key,
            )

        with self._advisory_lock(f"aligo-trip-{self.user_id}"):
            # 连接中途重建会换掉同一把 advisory lock 的持有者：快照（索引 /
            # 编号水位）来自旧连接，期间其它实例可能已写入，继续用过期水位
            # 会生成重复 trip_id。检测到重建就中止本批（已写入部分按去重更新）。
            start_conn = self._conn

            def _abort_if_reconnected() -> None:
                if self._conn is not start_conn:
                    raise MemoryPersistenceError(
                        "PostgreSQL 连接在批量保存中被重建，请重试导入"
                    )

            rows = self._fetchall(
                "SELECT id, trip_id, origin, destination, start_date, end_date, uid_token "
                "FROM aligo_trips WHERE user_id = %s ORDER BY id",
                (self.user_id,),
            )
            index: dict[tuple[str, str, str, str], int] = {}
            # 已占用行的 token（备份恢复更新分支：既有行缺失 token 时继承
            # 备份里的合法值；既有合法 token 一律不覆盖）
            token_by_id: dict[int, str] = {}
            # 同库已占用的完整日历 UID（从 ICS 导入的行程）：批量新增再带
            # 同一 UID 时必须让位，否则两条行程导出后共用 UID，日历客户端
            # 会按同事件合并、其中一条丢失
            used_calendar_uids: set[str] = set()
            # 已占用的 trip_id：备份原编号只在未被其它行程占用时沿用，
            # 否则两趟不同行程共享 trip_id（按 id 删除 / 更新会误伤）
            used_trip_ids: set[str] = set()
            max_number = 0
            for row_id, trip_id, origin, destination, start, end, uid_token in rows:
                trip_id_text = str(trip_id or "")
                if trip_id_text:
                    used_trip_ids.add(trip_id_text)
                number = trip_id_number(trip_id_text)
                if number is not None:
                    max_number = max(max_number, number)
                token_by_id[int(row_id)] = str(uid_token or "")
                if is_calendar_uid(uid_token):
                    used_calendar_uids.add(str(uid_token))
                key = _key(destination, origin, start, end)
                if key is not None:
                    index.setdefault(key, int(row_id))
            counter = self._fetchone(
                "SELECT last_number FROM aligo_trip_counters WHERE user_id = %s",
                (self.user_id,),
            )
            _abort_if_reconnected()
            if counter is not None:
                max_number = max(max_number, _trip_counter_number(counter[0]))

            from utils.trip_import import MAX_TOTAL_TRIPS

            planned_seen: set[tuple[str, str, str, str]] = set()
            planned_created = 0
            for trip in trips:
                key = _key(
                    trip.get("destination"),
                    trip.get("origin"),
                    trip.get("start_date"),
                    trip.get("end_date") or trip.get("start_date"),
                )
                if key is not None:
                    if key in index or key in planned_seen:
                        continue
                    planned_seen.add(key)
                planned_created += 1
            # 写入层硬上限：并发恢复 / 直连调用方合计越限后账号将永远
            # 无法导出全量备份
            if (
                len(rows) <= MAX_TOTAL_TRIPS
                and len(rows) + planned_created > MAX_TOTAL_TRIPS
            ):
                raise ValueError(
                    f"导入后行程总数将超过上限 {MAX_TOTAL_TRIPS}"
                )

            created = 0
            updated = 0
            # 编号规划 pass：写入前先把本批新增行的最终编号算定并预写水位。
            # 逐行自动提交下「先写行、循环结束才写 aligo_trip_counters」，
            # 循环中途失败会留下已提交的行而水位未推进——用户清掉残留行后
            # 编号回落到 trip_1，与旧面板 / 导出里引用的历史 trip_id 冲突
            # （update/delete 按 trip_id 命中会错改错删）。预写水位只可能
            # 留下编号空洞，与「删除后的编号不复用」的承诺一致。
            planned_ids: list[str | None] = []
            planned_max = max_number
            planning_used = set(used_trip_ids)
            planned_index = set(index)
            for trip in trips:
                key = _key(
                    trip.get("destination"),
                    trip.get("origin"),
                    trip.get("start_date"),
                    trip.get("end_date") or trip.get("start_date"),
                )
                if key is not None and key in planned_index:
                    # 同批重复 / 已存在的路线+日期：写入时走更新分支
                    planned_ids.append(None)
                    continue
                if key is not None:
                    planned_index.add(key)
                planned_max += 1
                requested_id = str(trip.get("trip_id") or "")
                requested_number = trip_id_number(requested_id)
                if (
                    requested_number is not None
                    and requested_id not in planning_used
                ):
                    planned_candidate = requested_id
                    planned_max = max(planned_max, requested_number)
                else:
                    planned_candidate = f"trip_{planned_max}"
                planning_used.add(planned_candidate)
                planned_ids.append(planned_candidate)
            if any(item is not None for item in planned_ids):
                # 先预留编号水位（GREATEST 幂等）：即使写入循环中途失败，
                # 已提交行的编号也已包含在水位里，删除残留后不会复用
                _abort_if_reconnected()
                self._execute(
                    "INSERT INTO aligo_trip_counters (user_id, last_number) "
                    "VALUES (%s, %s) "
                    "ON CONFLICT (user_id) DO UPDATE SET last_number = GREATEST("
                    "aligo_trip_counters.last_number, EXCLUDED.last_number)",
                    (self.user_id, planned_max),
                )
            try:
                for position, trip in enumerate(trips):
                    destination = trip.get("destination")
                    start_date = str(trip.get("start_date") or "")
                    origin = trip.get("origin")
                    end_date = trip.get("end_date") or start_date
                    key = _key(destination, origin, start_date, end_date)
                    existing_id = index.get(key) if key is not None else None
                    if existing_id is not None:
                        # 与 JSON 批量保存同口径：purpose 未提供（None）保留原值；
                        # session_id 键存在即覆盖（含显式 None——备份恢复时该
                        # 会话已被删除，需要清除关联，COALESCE 会把 None 当
                        # 未提供而保留旧值，留下指向已删除会话的死链）；
                        # timestamp 有值用备份时间、否则按恢复时刻刷新（JSON
                        # 同样更新既有记录的 timestamp）
                        updated_timestamp = trip.get("timestamp")
                        updated_at = (
                            _pg_timestamp(updated_timestamp)
                            if updated_timestamp
                            and parse_iso_datetime(updated_timestamp) is not None
                            else None
                        )
                        # 既有行缺失 token 时继承备份里的合法值（恢复后
                        # 日历 UID 与备份一致）；既有合法 token 不覆盖。
                        # 完整日历 UID 已被同库另一条行程占用时不继承
                        incoming_token = normalized_uid_token(
                            trip.get("uid_token")
                        )
                        inherit_token = bool(
                            incoming_token
                            and not normalized_uid_token(
                                token_by_id.get(existing_id)
                            )
                            and not (
                                is_calendar_uid(incoming_token)
                                and incoming_token in used_calendar_uids
                            )
                        )
                        token_set = ", uid_token = %s" if inherit_token else ""
                        token_params = (
                            (incoming_token,) if inherit_token else ()
                        )
                        if inherit_token:
                            token_by_id[existing_id] = incoming_token
                            if is_calendar_uid(incoming_token):
                                used_calendar_uids.add(incoming_token)
                        if "session_id" in trip:
                            self._execute(
                                "UPDATE aligo_trips SET "
                                "purpose = COALESCE(%s, purpose), "
                                "session_id = %s, "
                                "created_at = COALESCE(%s, now())"
                                + token_set
                                + " WHERE id = %s",
                                (
                                    trip.get("purpose"),
                                    trip.get("session_id"),
                                    updated_at,
                                )
                                + token_params
                                + (existing_id,),
                                # 目标 id 来自重连前的索引快照：重放的写随后
                                # 会被 _abort_if_reconnected 判定无效，但已经
                                # 落库值会覆盖空档里其它实例的并发编辑
                                replay_safe=False,
                            )
                        else:
                            self._execute(
                                "UPDATE aligo_trips SET "
                                "purpose = COALESCE(%s, purpose), "
                                "created_at = COALESCE(%s, now())"
                                + token_set
                                + " WHERE id = %s",
                                (trip.get("purpose"), updated_at)
                                + token_params
                                + (existing_id,),
                                replay_safe=False,
                            )
                        _abort_if_reconnected()
                        updated += 1
                        continue
                    # 编号已在规划 pass 算定（水位也已预写）：这里只取用，
                    # 不再在循环里推进 max_number
                    planned_trip_id: str | None = planned_ids[position]
                    if planned_trip_id is None:
                        # 规划后索引不会变化（同一用户级锁内单线程写），
                        # 兜底仍按水位临时编号，避免产生 None trip_id
                        planned_max += 1
                        planned_trip_id = f"trip_{planned_max}"
                    trip_id = planned_trip_id
                    used_trip_ids.add(trip_id)
                    created_timestamp = trip.get("timestamp")
                    created_at = (
                        _pg_timestamp(created_timestamp)
                        if created_timestamp
                        and parse_iso_datetime(created_timestamp) is not None
                        else None
                    )
                    # 备份里的 token 合法时沿用（恢复后日历 UID 一致），
                    # 缺失 / 非法时补发；去重更新路径不刷新既有 token。
                    # LEGACY_UID_KEY：升级前导出的备份没有 token，不得
                    # 补发（恢复不是日期 / 路线改写，补发会切换整库日历
                    # UID）。完整 UID 已被同库另一条行程占用时回退随机 token
                    insert_token = normalized_uid_token(trip.get("uid_token"))
                    if trip.pop(LEGACY_UID_KEY, False):
                        insert_token = ""
                    elif (
                        insert_token
                        and is_calendar_uid(insert_token)
                        and insert_token in used_calendar_uids
                    ):
                        insert_token = ""
                    insert_token = insert_token or secrets.token_hex(8)
                    if is_calendar_uid(insert_token):
                        used_calendar_uids.add(insert_token)
                    inserted = self._fetchone(
                        "INSERT INTO aligo_trips "
                        "(user_id, trip_id, origin, destination, start_date, end_date, purpose, session_id, uid_token, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, now())) RETURNING id",
                        (
                            self.user_id,
                            trip_id,
                            trip.get("origin"),
                            destination,
                            trip.get("start_date"),
                            trip.get("end_date"),
                            trip.get("purpose")
                            if trip.get("purpose") is not None
                            else default_new_purpose,
                            trip.get("session_id"),
                            insert_token,
                            created_at,
                        ),
                        # 非幂等写入：连接在提交后丢失时无法区分是否已写入，重放会
                        # 产生重复行程 / 重复 trip_id，直接按持久化失败上报
                        replay_safe=False,
                    )
                    _abort_if_reconnected()
                    if key is not None and inserted is not None:
                        index[key] = int(inserted[0])
                    created += 1
            except Exception as exc:  # noqa: BLE001 - 已提交部分要如实上报
                raise PartialImportError(
                    f"批量保存在第 {created + updated} 条后失败：{exc}",
                    created,
                    updated,
                ) from exc
        return created, updated

    @_session_meta_guard
    def set_session_titles(
        self, titles: dict[str, str], *, applied_out: set[str] | None = None
    ) -> int:
        """批量设置会话标题（备份恢复）：只对存在的会话生效，返回生效数。

        ``applied_out`` 回填实际写入的会话（导入迟到回滚按实际生效集合
        扣减计数）。整批共用一次 advisory lock 与一条 unnest 写入：逐条
        调用会为每个标题付 3 次同步往返（存在性 + UPSERT），备份里几百
        个标题就把恢复时长放大到秒级。
        """
        entries = [
            (str(session_id), str(title).strip()[:60])
            for session_id, title in titles.items()
            if str(title).strip() and str(session_id)
        ]
        if not entries:
            return 0
        existing = self._existing_sessions([session_id for session_id, _ in entries])
        rows = [(session_id, title) for session_id, title in entries if session_id in existing]
        if not rows:
            return 0
        self._execute(
            """
            INSERT INTO aligo_session_titles (user_id, session_id, title)
            SELECT %s, x.s, x.t FROM unnest(%s::text[], %s::text[]) AS x(s, t)
            WHERE EXISTS (
                SELECT 1 FROM aligo_chat_messages m
                WHERE m.user_id = %s AND m.session_id = x.s
            )
            ON CONFLICT (user_id, session_id)
            DO UPDATE SET title = EXCLUDED.title, updated_at = now()
            """,
            (
                self.user_id,
                [session_id for session_id, _ in rows],
                [title for _, title in rows],
                # 存在性过滤必须跟着写语句一起重放：重连空档里被删除的
                # 会话不应再写回标题（幽灵元数据）
                self.user_id,
            ),
        )
        if applied_out is not None:
            applied_out.update(session_id for session_id, _ in rows)
        return len(rows)

    @_session_meta_guard
    def set_sessions_pinned(
        self,
        session_ids: list[str],
        pinned: bool = True,
        *,
        applied_out: set[str] | None = None,
    ) -> int:
        """批量置顶 / 取消置顶（备份恢复）：返回实际生效数。

        与逐条版本同口径：已置顶的会话仍计入生效（幂等），不存在的
        会话不计；重复 ID 按出现次数计数。置顶时间按列表顺序递增，
        ``get_pinned_sessions`` 的排序与逐条插入一致。
        """
        ids = [str(session_id) for session_id in session_ids if session_id]
        if not ids:
            return 0
        existing = self._existing_sessions(list(dict.fromkeys(ids)))
        applied = [session_id for session_id in ids if session_id in existing]
        if not applied:
            return 0
        unique_ids = list(dict.fromkeys(applied))
        if pinned:
            self._execute(
                """
                INSERT INTO aligo_pinned_sessions (user_id, session_id, pinned_at)
                SELECT %s, x.s, now() + (ord - 1) * interval '1 microsecond'
                FROM unnest(%s::text[]) WITH ORDINALITY AS x(s, ord)
                WHERE EXISTS (
                    SELECT 1 FROM aligo_chat_messages m
                    WHERE m.user_id = %s AND m.session_id = x.s
                )
                ON CONFLICT DO NOTHING
                """,
                (self.user_id, unique_ids, self.user_id),
            )
        else:
            self._execute(
                "DELETE FROM aligo_pinned_sessions "
                "WHERE user_id = %s AND session_id = ANY(%s)",
                (self.user_id, unique_ids),
            )
        if applied_out is not None:
            applied_out.update(applied)
        return len(applied)

    @_session_meta_guard
    def set_sessions_archived(
        self,
        session_ids: list[str],
        archived: bool = True,
        *,
        applied_out: set[str] | None = None,
    ) -> int:
        """批量归档 / 恢复（备份恢复）：返回实际生效数。

        计数与排序语义同 :meth:`set_sessions_pinned`（归档时间按列表
        顺序递增，导出 / 恢复往返顺序稳定）。
        """
        ids = [str(session_id) for session_id in session_ids if session_id]
        if not ids:
            return 0
        existing = self._existing_sessions(list(dict.fromkeys(ids)))
        applied = [session_id for session_id in ids if session_id in existing]
        if not applied:
            return 0
        unique_ids = list(dict.fromkeys(applied))
        if archived:
            self._execute(
                """
                INSERT INTO aligo_archived_sessions (user_id, session_id, archived_at)
                SELECT %s, x.s, now() + (ord - 1) * interval '1 microsecond'
                FROM unnest(%s::text[]) WITH ORDINALITY AS x(s, ord)
                WHERE EXISTS (
                    SELECT 1 FROM aligo_chat_messages m
                    WHERE m.user_id = %s AND m.session_id = x.s
                )
                ON CONFLICT DO NOTHING
                """,
                (self.user_id, unique_ids, self.user_id),
            )
        else:
            self._execute(
                "DELETE FROM aligo_archived_sessions "
                "WHERE user_id = %s AND session_id = ANY(%s)",
                (self.user_id, unique_ids),
            )
        if applied_out is not None:
            applied_out.update(applied)
        return len(applied)

    def _existing_sessions(self, session_ids: list[str]) -> set[str]:
        """批量存在性查询：一次 DISTINCT 扫描取回仍持有消息的会话 ID。"""
        if not session_ids:
            return set()
        rows = self._fetchall(
            "SELECT DISTINCT session_id FROM aligo_chat_messages "
            "WHERE user_id = %s AND session_id = ANY(%s)",
            (self.user_id, session_ids),
        )
        return {str(row[0]) for row in rows}

    def _session_exists(self, session_id: str) -> bool:
        row = self._fetchone(
            "SELECT 1 FROM aligo_chat_messages "
            "WHERE user_id = %s AND session_id = %s LIMIT 1",
            (self.user_id, session_id),
        )
        return row is not None

    @_session_meta_guard
    def set_session_title(self, session_id: str, title: str) -> bool:
        """设置会话自定义标题；空标题表示恢复自动标题。返回会话是否存在。"""
        cleaned = title.strip()
        if not cleaned:
            if not self._session_exists(session_id):
                return False
            self._execute(
                "DELETE FROM aligo_session_titles WHERE user_id = %s AND session_id = %s",
                (self.user_id, session_id),
            )
            return True
        row = self._fetchone(
            """
            INSERT INTO aligo_session_titles (user_id, session_id, title)
            SELECT %s, %s, %s
            WHERE EXISTS (
                SELECT 1 FROM aligo_chat_messages
                WHERE user_id = %s AND session_id = %s
            )
            ON CONFLICT (user_id, session_id)
            DO UPDATE SET title = EXCLUDED.title, updated_at = now()
            RETURNING 1
            """,
            (self.user_id, session_id, cleaned[:60], self.user_id, session_id),
        )
        return row is not None

    def get_session_titles(self) -> dict[str, str]:
        """返回全部会话自定义标题。"""
        rows = self._fetchall(
            "SELECT session_id, title FROM aligo_session_titles WHERE user_id = %s",
            (self.user_id,),
        )
        return {session_id: title for session_id, title in rows}

    def get_session_title(self, session_id: str) -> str:
        """单会话自定义标题（主键点查）；无自定义标题返回空串。

        会话详情 / 改标题 / 导出每请求只关心一个会话：全量取标题表再
        字典查找在会话多的账号上白读整表。
        """
        row = self._fetchone(
            "SELECT title FROM aligo_session_titles "
            "WHERE user_id = %s AND session_id = %s",
            (self.user_id, session_id),
        )
        return str(row[0]) if row else ""

    @_session_meta_guard
    def set_session_pinned(self, session_id: str, pinned: bool) -> bool:
        """置顶 / 取消置顶会话。返回会话是否存在。"""
        if pinned:
            row = self._fetchone(
                """
                INSERT INTO aligo_pinned_sessions (user_id, session_id)
                SELECT %s, %s
                WHERE EXISTS (
                    SELECT 1 FROM aligo_chat_messages
                    WHERE user_id = %s AND session_id = %s
                )
                ON CONFLICT DO NOTHING
                RETURNING 1
                """,
                (self.user_id, session_id, self.user_id, session_id),
            )
            if row is not None:
                return True
            # 已置顶时 ON CONFLICT DO NOTHING 不返回行：会话存在即视为成功（幂等）
            return self._session_exists(session_id)
        if not self._session_exists(session_id):
            return False
        self._execute(
            "DELETE FROM aligo_pinned_sessions WHERE user_id = %s AND session_id = %s",
            (self.user_id, session_id),
        )
        return True

    def get_pinned_sessions(self) -> list[str]:
        """返回置顶会话 ID（按置顶时间先后）。"""
        rows = self._fetchall(
            "SELECT session_id FROM aligo_pinned_sessions WHERE user_id = %s "
            "ORDER BY pinned_at, session_id",
            (self.user_id,),
        )
        return [row[0] for row in rows]

    def is_session_pinned(self, session_id: str) -> bool:
        """单会话是否置顶（主键点查）。"""
        row = self._fetchone(
            "SELECT 1 FROM aligo_pinned_sessions "
            "WHERE user_id = %s AND session_id = %s LIMIT 1",
            (self.user_id, session_id),
        )
        return row is not None

    @_session_meta_guard
    def set_session_archived(self, session_id: str, archived: bool) -> bool:
        """归档 / 恢复会话；归档只影响会话列表展示，不删除消息。返回会话是否存在。"""
        if archived:
            row = self._fetchone(
                """
                INSERT INTO aligo_archived_sessions (user_id, session_id)
                SELECT %s, %s
                WHERE EXISTS (
                    SELECT 1 FROM aligo_chat_messages
                    WHERE user_id = %s AND session_id = %s
                )
                ON CONFLICT DO NOTHING
                RETURNING 1
                """,
                (self.user_id, session_id, self.user_id, session_id),
            )
            if row is not None:
                return True
            # 已归档时 ON CONFLICT DO NOTHING 不返回行：会话存在即视为成功（幂等）
            return self._session_exists(session_id)
        if not self._session_exists(session_id):
            return False
        self._execute(
            "DELETE FROM aligo_archived_sessions WHERE user_id = %s AND session_id = %s",
            (self.user_id, session_id),
        )
        return True

    def get_archived_sessions(self) -> list[str]:
        """返回归档会话 ID（按归档时间先后，最早归档在前）。

        与 JSON 后端的追加顺序、pinned 列表的升序口径一致：导出 / 恢复
        往返时顺序稳定（此前 DESC 让 PG 恢复出的归档列表整体反转）。
        """
        rows = self._fetchall(
            "SELECT session_id FROM aligo_archived_sessions WHERE user_id = %s "
            "ORDER BY archived_at, session_id",
            (self.user_id,),
        )
        return [row[0] for row in rows]

    def is_session_archived(self, session_id: str) -> bool:
        """单会话是否归档（主键点查）。"""
        row = self._fetchone(
            "SELECT 1 FROM aligo_archived_sessions "
            "WHERE user_id = %s AND session_id = %s LIMIT 1",
            (self.user_id, session_id),
        )
        return row is not None

    # ---------- 历史行程 ----------

    def save_trip_history(
        self,
        trip_info: dict[str, Any],
        *,
        max_total: int | None = None,
        created_out: list[bool] | None = None,
        default_new_purpose: str | None = None,
    ) -> str:
        """保存行程历史，返回 trip_id；同路线 + 同起止日期视为重复记录，更新而不是新增。

        ``max_total`` 给出时在会话级 advisory lock 内拒绝新建超过上限
        （调用方锁外先读再写的检查挡不住并发创建）。``created_out`` 给出
        时把锁内确定的「新增 / 更新」追加进去（与 JSON 后端同口径）。
        ``default_new_purpose`` 只作用于锁内确认新增的记录。
        """
        self._ensure_trip_uid_column()
        # 与 JSON 后端同口径：未提供目的时原样保存（None），不写默认值
        purpose = trip_info.get("purpose")
        destination = trip_info.get("destination")
        # 会话级 advisory lock：多线程 / 多进程同时写入同一用户时串行生成 trip_N
        if max_total is None:
            # 主写入路径不传参也要拦截：超过上限后导出接口永久 413
            try:
                from utils.trip_import import MAX_TOTAL_TRIPS

                max_total = MAX_TOTAL_TRIPS
            except Exception:  # noqa: BLE001 - 依赖缺失时按无上限
                max_total = None
        with self._advisory_lock(f"aligo-trip-{self.user_id}"):
            if max_total is not None:
                self._enforce_trip_cap_locked(trip_info, destination, max_total)
            return self._save_trip_history_locked(
                trip_info,
                purpose,
                destination,
                created_out=created_out,
                default_new_purpose=default_new_purpose,
            )

    def _enforce_trip_cap_locked(
        self, trip_info: dict[str, Any], destination: Any, max_total: int
    ) -> None:
        """在 advisory lock 内按「去重命中的算更新」口径检查新增上限。"""
        start_date = str(trip_info.get("start_date") or "")
        if destination and start_date:
            from utils.trip_import import (
                normalize_identity_date,
                normalize_identity_end,
                normalize_identity_text,
            )

            origin = normalize_identity_text(
                str(trip_info.get("origin") or "")
            )
            dest_key = normalize_identity_text(destination)
            candidates = self._fetchall(
                "SELECT start_date, end_date FROM aligo_trips "
                "WHERE user_id = %s "
                f"AND {_trip_route_hash_sql(_TRIP_DESTINATION_KEY)} = md5(%s) "
                f"AND {_trip_route_key_sql(_TRIP_DESTINATION_KEY)} "
                "IN (%s, %s, %s, %s, %s) "
                f"AND {_trip_route_hash_sql(_TRIP_ORIGIN_KEY)} = md5(%s) "
                f"AND {_trip_route_key_sql(_TRIP_ORIGIN_KEY)} "
                "IN (%s, %s, %s, %s, %s)",
                (
                    self.user_id,
                    dest_key,
                    *_trip_route_key_candidates(dest_key),
                    origin,
                    *_trip_route_key_candidates(origin),
                ),
            )
            want_start = normalize_identity_date(start_date)
            want_end = normalize_identity_end(
                str(trip_info.get("end_date") or start_date), want_start
            )
            for row in candidates:
                if (
                    normalize_identity_date(row[0]) == want_start
                    and normalize_identity_end(row[1], row[0]) == want_end
                ):
                    # 本行程将按去重更新写入，不增加条数
                    return
        row = self._fetchone(
            "SELECT COUNT(*) FROM aligo_trips WHERE user_id = %s",
            (self.user_id,),
        )
        if row is not None and int(row[0] or 0) == max_total:
            # 只拦「上限内、本次会推过上限」的新增：已越限的历史账号
            # 不再被永久拒绝，与导入侧基线豁免一致
            raise ValueError(f"行程数量已达上限（{max_total}），请先删除旧行程")

    def _save_trip_history_locked(
        self,
        trip_info: dict[str, Any],
        purpose: str | None,
        destination: Any,
        *,
        created_out: list[bool] | None = None,
        default_new_purpose: str | None = None,
    ) -> str:
        start_conn = getattr(self, "_conn", None)
        start_date = str(trip_info.get("start_date") or "")
        origin = str(trip_info.get("origin") or "")
        end_date = str(trip_info.get("end_date") or start_date)
        if destination and start_date:
            from utils.trip_import import (
                normalize_identity_date,
                normalize_identity_end,
                normalize_identity_text,
            )

            # 历史行可能是未补零日期（2026-1-5），SQL 等值比较会把补零后的
            # 导入当成新行程：按路线取出候选行，在 Python 侧归一日期再比对。
            # 路线字段同样按存储身份口径（CRLF / CR → LF）归一后比较，否则
            # 换行写法不同的同一趟行程会被重复插入；城市行政后缀由
            # _trip_route_key_candidates 以 IN 变体覆盖存量行
            dest_key = normalize_identity_text(destination)
            origin_key = normalize_identity_text(origin)
            candidates = self._fetchall(
                "SELECT id, trip_id, start_date, end_date FROM aligo_trips "
                "WHERE user_id = %s "
                f"AND {_trip_route_hash_sql(_TRIP_DESTINATION_KEY)} = md5(%s) "
                f"AND {_trip_route_key_sql(_TRIP_DESTINATION_KEY)} "
                "IN (%s, %s, %s, %s, %s) "
                f"AND {_trip_route_hash_sql(_TRIP_ORIGIN_KEY)} = md5(%s) "
                f"AND {_trip_route_key_sql(_TRIP_ORIGIN_KEY)} "
                "IN (%s, %s, %s, %s, %s)",
                (
                    self.user_id,
                    dest_key,
                    *_trip_route_key_candidates(dest_key),
                    origin_key,
                    *_trip_route_key_candidates(origin_key),
                ),
            )
            # 候选快照跨连接重建即失效：空档里其它实例可能已插入同行程 /
            # 删掉候选行，按旧快照更新或插入会造出重复
            self._abort_if_reconnected(start_conn)
            want_start = normalize_identity_date(start_date)
            want_end = normalize_identity_end(end_date, want_start)
            existing = next(
                (
                    row
                    for row in candidates
                    if normalize_identity_date(row[2]) == want_start
                    and normalize_identity_end(row[3], row[2]) == want_end
                ),
                None,
            )
            if existing:
                # 与 JSON 后端一致：未提供的字段（None）保留原值，不能被默认值
                # 覆盖（手动补录同一行程会丢失来源会话 / 用户修改过的目的）；
                # timestamp 有值用备份时间、否则按更新时刻刷新（JSON 单条
                # 保存同样刷新既有记录的 timestamp）
                updated_timestamp = trip_info.get("timestamp")
                updated_at = (
                    _pg_timestamp(updated_timestamp)
                    if updated_timestamp
                    and parse_iso_datetime(updated_timestamp) is not None
                    else None
                )
                # 非重放：候选行来自重连前的快照，断开期间其它实例可能
                # 已删除该行——重连后重放会匹配 0 行却仍按旧 trip_id 报告
                # 成功；按持久化失败上报，由调用方整体重试（重新取快照）
                self._execute(
                    "UPDATE aligo_trips SET "
                    "purpose = COALESCE(%s, purpose), "
                    "session_id = COALESCE(%s, session_id), "
                    "created_at = COALESCE(%s, now()) "
                    "WHERE id = %s",
                    (
                        trip_info.get("purpose"),
                        trip_info.get("session_id"),
                        updated_at,
                        existing[0],
                    ),
                    replay_safe=False,
                )
                trip_id = str(existing[1] or "")
                if not trip_id:
                    # 旧行可能没有 trip_id：补发编号，否则调用方拿到空串、
                    # 定位不到刚保存的行并把自己报成冲突
                    trip_id = f"trip_{self._next_trip_number()}"
                    # 取号内部可能重连并重放计数 UPSERT：按旧快照继续
                    # UPDATE 会与并发实例的编号冲突
                    self._abort_if_reconnected(start_conn)
                    self._execute(
                        "UPDATE aligo_trips SET trip_id = %s WHERE id = %s",
                        (trip_id, existing[0]),
                        replay_safe=False,
                    )
                if created_out is not None:
                    # UPDATE 提交成功后才登记「更新」：重连 / 重放失败
                    # 路径不登记，调用方按既有失败语义处理
                    created_out.append(False)
                return trip_id

        trip_number = self._next_trip_number()
        # 取号内部可能因连接失效而重连（并重放计数器 UPSERT）：去重快照
        # 与编号都基于旧连接，空档里其它实例可能已插入同身份行程 / 占用
        # 该编号——按旧快照继续 INSERT 会造出重复身份或撞唯一索引
        self._abort_if_reconnected(start_conn)
        trip_id = f"trip_{trip_number}"
        # INSERT 非幂等：提交后响应丢失自动重放会插出重复行（或撞唯一索引
        # 报错却已写入），按持久化失败上报由调用方整体重试
        self._execute(
            """
            INSERT INTO aligo_trips
                (user_id, trip_id, origin, destination, start_date, end_date, purpose, session_id, uid_token)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                self.user_id,
                trip_id,
                trip_info.get("origin"),
                destination,
                trip_info.get("start_date"),
                trip_info.get("end_date"),
                purpose if purpose is not None else default_new_purpose,
                trip_info.get("session_id"),
                # 不可变 UID 标识：调用方传入的非法 / 缺失值一律补发，
                # 导出端据此生成稳定的日历 UID（编辑行程不换事件身份）
                normalized_uid_token(trip_info.get("uid_token"))
                or secrets.token_hex(8),
            ),
            replay_safe=False,
        )
        if created_out is not None:
            created_out.append(True)
        return trip_id

    def _next_trip_number(self) -> int:
        """下一个行程序号：持久化计数与现有最大值取大后 +1（删除后不复用）。"""
        rows = self._fetchall(
            "SELECT trip_id FROM aligo_trips WHERE user_id = %s", (self.user_id,)
        )
        max_number = 0
        for (trip_id,) in rows:
            number = trip_id_number(trip_id)
            if number is not None:
                max_number = max(max_number, number)
        row = self._fetchone(
            "SELECT last_number FROM aligo_trip_counters WHERE user_id = %s",
            (self.user_id,),
        )
        if row is not None:
            max_number = max(max_number, _trip_counter_number(row[0]))
        number = max_number + 1
        self._execute(
            """
            INSERT INTO aligo_trip_counters (user_id, last_number)
            VALUES (%s, %s)
            ON CONFLICT (user_id)
            DO UPDATE SET last_number = GREATEST(
                aligo_trip_counters.last_number, EXCLUDED.last_number
            )
            """,
            (self.user_id, number),
        )
        return number

    def delete_trip(self, trip_id: str) -> bool:
        """删除一条历史行程；返回是否删除（统计由查询动态计算）。

        历史库可能存在重复的 trip_id（旧版按 COUNT 生成），只删除最早插入的
        那一行，不能按 trip_id 批量删除，否则一次操作会抹掉多条不同行程。
        与 save_trip_history / update_trip 共用同一条 advisory lock，避免
        与并发写入交错。
        """
        with self._advisory_lock(f"aligo-trip-{self.user_id}"):
            row = self._fetchone(
                "SELECT id FROM aligo_trips WHERE user_id = %s AND trip_id = %s "
                "ORDER BY id LIMIT 1",
                (self.user_id, trip_id),
            )
            if not row:
                return False
            self._execute(
                "DELETE FROM aligo_trips WHERE user_id = %s AND id = %s",
                (self.user_id, row[0]),
            )
            return True

    def delete_duplicate_trip(self, trip_id: str) -> bool:
        """删除重复 trip_id 中最后插入的一条（去重时保留最早记录）。

        ``delete_trip`` 删除最早一条：去重命令要保留组内第一条、删掉后面
        的副本，用它会把要保留的那条删掉、留下后来的重复行。

        只剩一条同 id 行时返回 False（不删除）：并发的两个去重请求
        （双标签页 / CLI+Web 各自计划）都会调用一次，计数与删除必须原子，
        第二次不能再把仅剩的保留行删光。

        计数、选行与删除在同一条 SQL 里完成：连接闪断时 _run_with_retry
        会重连并重放这条语句，计数子查询在重放时重新求值——先用 COUNT 读
        出计数、再 SELECT/DELETE 的写法会在重连空档里用过期计数删掉并发
        去重实例刚留下的保留行（同一 trip_id 全部消失）。

        但整条语句本身**不重放**（replay_safe=False）：提交确认丢失时若
        重放，COUNT 会按已删除后的行数重新求值，2 条副本时返回 0（少报且
        与已提交事实不符），3 条时还会多删一条。歧义提交按持久化失败上报，
        由 apply_trip_dedupe 的「结果未知按失败」口径承接。
        """
        with self._advisory_lock(f"aligo-trip-{self.user_id}"):
            deleted = self._execute_rowcount(
                "DELETE FROM aligo_trips WHERE user_id = %s AND id = ("
                "    SELECT id FROM aligo_trips WHERE user_id = %s AND trip_id = %s"
                "    ORDER BY id DESC LIMIT 1"
                ") AND ("
                "    SELECT COUNT(*) FROM aligo_trips"
                "    WHERE user_id = %s AND trip_id = %s"
                ") >= 2",
                (self.user_id, self.user_id, trip_id, self.user_id, trip_id),
                replay_safe=False,
            )
            return deleted > 0

    def delete_trips_verified(
        self, targets: list[dict[str, Any]]
    ) -> tuple[int, str | None]:
        """批量按身份复核删除（去重专用）。

        在一次 advisory lock 内取出全部行程的身份快照，逐条复核后按主键
        删除：并发去重 / 编辑被同一把锁串行化，复核与删除之间不存在可
        穿插的写者（此前 verify 与 delete 分两次加锁，被编辑后的行程仍会
        被按 id 删掉）。连接中途重建时中止本批（已删除的保留），调用方
        重试即可。返回 ``(删除数, 失败原因或 None)``。
        """
        from utils.trip_import import dedupe_identity

        if not targets:
            return 0, None
        removed = 0
        try:
            with self._advisory_lock(f"aligo-trip-{self.user_id}"):
                start_conn = getattr(self, "_conn", None)
                rows = self._fetchall(
                    "SELECT id, trip_id, origin, destination, start_date, end_date "
                    "FROM aligo_trips WHERE user_id = %s ORDER BY id",
                    (self.user_id,),
                )
                self._abort_if_reconnected(start_conn)
                working = [
                    {
                        "id": int(row[0]),
                        "trip_id": str(row[1] or ""),
                        "origin": row[2],
                        "destination": row[3],
                        "start_date": row[4],
                        "end_date": row[5],
                    }
                    for row in rows
                ]
                for target in targets:
                    trip_id = str(target.get("trip_id") or "")
                    if not trip_id:
                        continue
                    want = dedupe_identity(target)
                    matches = [
                        row
                        for row in working
                        if row["trip_id"] == trip_id
                        and dedupe_identity(row) == want
                    ]
                    if not matches:
                        continue
                    kept_id = str(target.get("kept_id") or "")
                    if kept_id and not any(
                        row["trip_id"] == kept_id
                        and dedupe_identity(row) == want
                        for row in working
                    ):
                        continue
                    prefer_last = bool(target.get("prefer_last"))
                    if prefer_last and len(matches) < 2:
                        continue
                    chosen = matches[-1] if prefer_last else matches[0]
                    self._execute(
                        "DELETE FROM aligo_trips WHERE user_id = %s AND id = %s",
                        (self.user_id, chosen["id"]),
                        # 目标行按删除前的身份快照选定：重连后的空档里它
                        # 可能已被改成别的行程，重放会误删（与
                        # delete_chat_session / delete_preference 同口径）
                        replay_safe=False,
                    )
                    self._abort_if_reconnected(start_conn)
                    working.remove(chosen)
                    removed += 1
        except Exception as exc:  # noqa: BLE001 - 部分删除后失败要如实报告
            return removed, str(exc)
        return removed, None

    def update_trip(self, trip_id: str, fields: dict[str, Any]) -> bool:
        """更新一条行程的字段；返回是否存在。

        与 save_trip_history / delete_trip 共用同一条 advisory lock：
        「冲突检查 SELECT + UPDATE」必须与并发写入串行，否则两个并发更新
        可能都通过检查，造出 JSON 后端不可能出现的重复行程。

        Raises:
            ValueError: 更新后与另一条既有行程（同路线 + 同起止日期）重复
        """
        self._ensure_trip_uid_column()
        with self._advisory_lock(f"aligo-trip-{self.user_id}"):
            start_conn = getattr(self, "_conn", None)
            row = self._fetchone(
                "SELECT id, origin, destination, start_date, end_date, uid_token "
                "FROM aligo_trips WHERE user_id = %s AND trip_id = %s",
                (self.user_id, trip_id),
            )
            if not row:
                return False

            from utils.trip_import import (
                normalize_identity_date,
                normalize_identity_end,
                normalize_identity_text,
            )
            from utils.trip_export import legacy_uid_inputs

            current = {
                "origin": row[1],
                "destination": row[2],
                "start_date": row[3],
                "end_date": row[4],
            }
            merged = {**current, **fields}
            # 端点侧校验基于锁外快照：分端并发更新（Web / CLI 各持旧
            # 快照）可能各自通过校验、合并后落成「返程早于出发」的倒置
            # 行程。advisory lock 内按合并结果复核（脏日期不参与）
            if "start_date" in fields or "end_date" in fields:
                merged_start = _trip_date_value(merged.get("start_date"))
                merged_end = _trip_date_value(merged.get("end_date"))
                if (
                    merged_start is not None
                    and merged_end is not None
                    and merged_end < merged_start
                ):
                    raise ValueError("结束日期不能早于出发日期")
            # 与 JSON 后端 / 导出旧公式同一投影比较（身份归一会把
            # 2026-1-5 与 2026-01-05 视为相同，但旧公式哈希的是原文）
            uid_inputs_changed = legacy_uid_inputs(merged) != legacy_uid_inputs(current)

            destination = merged.get("destination")
            start_date = str(merged.get("start_date") or "")
            if destination and start_date:
                # 与 save_trip_history / JSON 后端 _find_same_trip 的去重口径
                # 一致：历史行可能是未补零日期（2026-1-5），SQL 等值比较会把
                # 补零后的更新当成不重复；按路线取候选行后在 Python 侧归一比对
                origin_key = normalize_identity_text(
                    str(merged.get("origin") or "")
                )
                dest_key = normalize_identity_text(destination)
                candidates = self._fetchall(
                    "SELECT id, start_date, end_date FROM aligo_trips "
                    "WHERE user_id = %s "
                    f"AND {_trip_route_hash_sql(_TRIP_DESTINATION_KEY)} = md5(%s) "
                    f"AND {_trip_route_key_sql(_TRIP_DESTINATION_KEY)} "
                    "IN (%s, %s, %s, %s, %s) "
                    f"AND {_trip_route_hash_sql(_TRIP_ORIGIN_KEY)} = md5(%s) "
                    f"AND {_trip_route_key_sql(_TRIP_ORIGIN_KEY)} "
                    "IN (%s, %s, %s, %s, %s)",
                    (
                        self.user_id,
                        dest_key,
                        *_trip_route_key_candidates(dest_key),
                        origin_key,
                        *_trip_route_key_candidates(origin_key),
                    ),
                )
                want_start = normalize_identity_date(start_date)
                want_end = normalize_identity_end(
                    str(merged.get("end_date") or start_date), want_start
                )
                duplicate = any(
                    candidate[0] != row[0]
                    and normalize_identity_date(candidate[1]) == want_start
                    and normalize_identity_end(candidate[2], candidate[1])
                    == want_end
                    for candidate in candidates
                )
                if duplicate:
                    raise ValueError("已存在相同行程（同路线 + 同起止日期）")

            # 冲突检查基于上面的读快照；连接重建后快照可能已过期，
            # 空档里其它实例可能已插入同行程或删掉本行，不能再按旧快照写
            self._abort_if_reconnected(start_conn)
            updates: dict[str, Any] = {
                key: fields[key]
                for key in (
                    "origin",
                    "destination",
                    "start_date",
                    "end_date",
                    "purpose",
                )
                if key in fields
            }
            # 历史行程没有 uid_token：只有本次真正改动了 UID 输入（路线 /
            # 日期）才补发——这一刻旧公式本来也会换 UID，属一次性迁移；
            # 只改目的 / 会话的编辑不补发（导出仍走旧公式，字节不变）
            if (
                updates
                and not normalized_uid_token(row[5])
                and uid_inputs_changed
            ):
                updates["uid_token"] = secrets.token_hex(8)
            if updates:
                assignments = ", ".join(f"{key} = %s" for key in updates)
                self._execute(
                    f"UPDATE aligo_trips SET {assignments} WHERE id = %s",
                    (*updates.values(), row[0]),
                    # 去重结论基于读快照：重连后重放会与空档里新插入的
                    # 同身份行程并存
                    replay_safe=False,
                )
            return True

    def get_trip_history(self, limit: int | None = 10) -> list[dict[str, Any]]:
        self._ensure_trip_uid_column()
        base = (
            "SELECT trip_id, origin, destination, start_date, end_date, purpose, "
            "session_id, uid_token, created_at "
            "FROM aligo_trips WHERE user_id = %s"
        )
        if limit:
            rows = self._fetchall(base + " ORDER BY id DESC LIMIT %s", (self.user_id, limit))
            rows = list(reversed(rows))
        else:
            rows = self._fetchall(base + " ORDER BY id", (self.user_id,))

        result: list[dict[str, Any]] = []
        for (
            trip_id,
            origin,
            destination,
            start_date,
            end_date,
            purpose,
            session_id,
            uid_token,
            created_at,
        ) in rows:
            record: dict[str, Any] = {
                "trip_id": trip_id,
                "origin": origin,
                "destination": destination,
                "start_date": start_date,
                "end_date": end_date,
                "purpose": purpose,
                "session_id": session_id,
                "timestamp": created_at.isoformat(),
            }
            # 与 JSON 后端同形：历史行可能没有 token（导出走旧 UID 公式），
            # 有值时随行程 / 备份一起返回
            token = normalized_uid_token(uid_token)
            if token:
                record["uid_token"] = token
            result.append(record)
        return result

    def get_recent_trips_by_date(self, limit: int = 20) -> list[dict[str, Any]]:
        """按出发日期取最近 ``limit`` 条行程。

        存储按插入序保存（``ORDER BY id``），备份恢复会把旧行程追加到表
        尾：直接按插入序取尾部会漏掉/挤掉真实近期行程，因此全量取回后在
        Python 侧用与 JSON 后端同一的归一排序键复排取最近窗口。

        不能在 SQL 侧按 ``start_date`` 前缀 / 字典序预取候选：前缀成立
        但身份日期无效的行（``2026-03-12T10:00:00``、``2026-13-01``）在
        SQL 里参与排序却会被 ``normalized_date_key`` 当成无日期排到最前，
        候选槽被占满时真实近期行程会被挤出窗口，与 JSON 后端集合分叉。
        单账号行程有 ``MAX_TOTAL_TRIPS`` 上限（5000），全量读取可接受。
        """
        if not limit or limit <= 0:
            return self.get_trip_history(limit=None)
        self._ensure_trip_uid_column()
        base = (
            "SELECT id, trip_id, origin, destination, start_date, end_date, "
            "purpose, session_id, uid_token, created_at "
            "FROM aligo_trips WHERE user_id = %s"
        )
        rows = self._fetchall(base + " ORDER BY id", (self.user_id,))

        records: list[dict[str, Any]] = []
        for (
            _row_id,
            trip_id,
            origin,
            destination,
            start_date,
            end_date,
            purpose,
            session_id,
            uid_token,
            created_at,
        ) in rows:
            record: dict[str, Any] = {
                "trip_id": trip_id,
                "origin": origin,
                "destination": destination,
                "start_date": start_date,
                "end_date": end_date,
                "purpose": purpose,
                "session_id": session_id,
                "timestamp": created_at.isoformat(),
            }
            token = normalized_uid_token(uid_token)
            if token:
                record["uid_token"] = token
            records.append(record)
        return sorted(records, key=trip_sort_key)[-limit:]

    def _frequent_destination_counts(self) -> dict[str, int]:
        """常去目的地计数：只统计出发日期可解析的行程。

        与 JSON 后端的口径一致（``save_trip_histories`` / 迁移重建只统计
        ``_trip_date_is_valid`` 的行程）：备份恢复允许保真保留旧格式日期
        （如 ``2026/03/12``），纯 SQL 的 ``destination IS NOT NULL`` 会把
        这些「僵尸行程」也计入，两后端同一数据给出不同结果。
        SQL 无法精确复刻 ``strptime`` 语义（``to_date`` 会把 2026-02-31
        归一成 3 月 3 日），行程数量受写入口径限制（每用户 5000 条），
        在 Python 侧过滤成本可接受。
        """
        rows = self._fetchall(
            "SELECT destination, start_date FROM aligo_trips "
            "WHERE user_id = %s AND destination IS NOT NULL",
            (self.user_id,),
        )
        counts: dict[str, int] = {}
        for destination, start_date in rows:
            if not destination:
                # 空目的地与 JSON 后端的真值判断同口径：不计入、不在面板
                # 渲染空白城市
                continue
            if not _trip_start_is_valid(start_date):
                continue
            # 与 JSON 后端 / 到访城市同口径：按城市展示键（身份归一 +
            # NFKC / 零宽折叠）计数，备份保真的 " 上海"、「浙江省杭州市」
            # 与「杭州」合并成同一目的地，避免面板出现两条同名 chip
            key = normalize_city_display(destination)
            if not key:
                continue
            counts[key] = counts.get(key, 0) + 1
        return counts

    def get_frequent_destinations(self, top_n: int = 5) -> list[tuple]:
        counts = self._frequent_destination_counts()
        ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        return ordered[:top_n]

    # ---------- 统计 ----------

    def increment_query_count(self) -> None:
        # 计数自增非幂等：提交后响应丢失自动重放会重复计数
        self._execute(
            """
            INSERT INTO aligo_user_stats (user_id, total_queries) VALUES (%s, 1)
            ON CONFLICT (user_id)
            DO UPDATE SET total_queries = aligo_user_stats.total_queries + 1
            """,
            (self.user_id,),
            replay_safe=False,
        )

    def get_statistics(self) -> dict[str, Any]:
        trips_row = self._fetchone("SELECT COUNT(*) FROM aligo_trips WHERE user_id = %s", (self.user_id,))
        messages_row = self._fetchone(
            "SELECT COUNT(*) FROM aligo_chat_messages WHERE user_id = %s", (self.user_id,)
        )
        queries_row = self._fetchone(
            "SELECT total_queries FROM aligo_user_stats WHERE user_id = %s", (self.user_id,)
        )
        frequent = self._frequent_destination_counts()
        return {
            "total_trips": int(trips_row[0]) if trips_row else 0,
            "total_messages": int(messages_row[0]) if messages_row else 0,
            "total_queries": int(queries_row[0]) if queries_row else 0,
            "frequent_destinations": frequent,
        }

    def get_trip_number_watermark(self) -> int | None:
        """行程编号水位（``aligo_trip_counters.last_number``，只读）。

        合并体积预演据此按真实起号估算导出体积：``statistics`` 只有
        JSON 后端带 ``last_trip_number``，PG 的计数器不会随行程删除
        回落（曾导入 18 位编号后即使行程删光，新行仍从 19 位编号起）。
        读取失败按未知处理（调用方回退到最坏占位）。
        """
        try:
            row = self._fetchone(
                "SELECT last_number FROM aligo_trip_counters "
                "WHERE user_id = %s",
                (self.user_id,),
            )
        except Exception:  # noqa: BLE001 - 预演读水位失败按未知处理
            return None
        if row is None:
            # 从未保存过行程：计数从 0 起号，是已知水位而非未知
            return 0
        try:
            return int(row[0] or 0)
        except (TypeError, ValueError):
            return None

    def export_snapshot(self) -> dict[str, Any]:
        """一次 REPEATABLE READ 事务内导出（统计与各列表同一快照）。

        逐项查询在自动提交下各自取最新快照：并发写入时备份的 statistics
        与 chat_history / trip_history 可能来自不同版本（总数与条数对不上）。
        查询中途连接闪断时 _run_with_retry 会换连接重放，而事务上下文绑定
        的是旧连接（psycopg 对已关闭连接不抛异常），后续查询会在新连接上
        各取快照——备份变成旧新混合。这里记录连接身份并在每个查询后校验，
        检测到重建就整体重试；两次仍失败才退回逐项读取。
        """
        for attempt in (1, 2):
            try:
                with self._conn_lock:
                    # 连接身份必须在实例锁内采样：锁外采样时另一线程在等锁
                    # 期间的任何一次重连都会让本次快照在读完（含全量历史）
                    # 之后被误判「连接已重建」而整段重来
                    start_conn = self._conn
                    with self._conn.transaction():
                        # 事务内第一条语句：固定快照后再执行各查询
                        self._execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                        )
                        snapshot = self._export_snapshot_queries(start_conn)
                        self._abort_if_reconnected(start_conn)
                        return snapshot
            except MemoryPersistenceError as exc:
                logger.warning(
                    "导出一致性快照连接中断（第 %d 次），整体重试：%s",
                    attempt,
                    _safe_log_text(redact_secret(exc)),
                )
                # _reconnect 会 close/替换共享连接并按持有计数重取 advisory
                # lock，必须在实例锁内执行：锁外调用可能与另一线程正在使用
                # 的连接并发（psycopg 连接非线程安全）。连接已被重试路径
                # 重连过时跳过，healthy 连接不再无谓重建一次
                with self._conn_lock:
                    if self._conn is start_conn:
                        try:
                            self._reconnect()
                        except Exception:  # noqa: BLE001 - 重连失败交给下一轮判定
                            pass
                continue
            except self._retry_errors as exc:
                # 事务上下文进入 / COMMIT 阶段的连接错误是未包装的
                # psycopg 异常（不在 _run_with_retry 内）：同样按连接中断
                # 整体重试，而不是直接退回逐项读取
                logger.warning(
                    "导出一致性快照事务中断（第 %d 次），整体重试：%s",
                    attempt,
                    _safe_log_text(redact_secret(exc)),
                )
                with self._conn_lock:
                    if self._conn is start_conn:
                        try:
                            self._reconnect()
                        except Exception:  # noqa: BLE001 - 重连失败交给下一轮判定
                            pass
                continue
            except Exception as exc:  # noqa: BLE001 - 快照失败退回逐项读取
                logger.warning(
                    "导出一致性快照失败（%s），退回逐项读取",
                    _safe_log_text(redact_secret(exc))
                )
                break
        return self._export_snapshot_queries()

    def _export_snapshot_queries(self, start_conn: Any | None = None) -> dict[str, Any]:
        """导出各项查询；(可选) 每个查询后校验连接未被重建。"""

        def check() -> None:
            if start_conn is not None:
                self._abort_if_reconnected(start_conn)

        result: dict[str, Any] = {}
        for name, getter in (
            ("preferences", self.get_preference),
            ("trip_history", lambda: self.get_trip_history(limit=None)),
            ("chat_history", self.get_chat_history),
            ("session_titles", self.get_session_titles),
            ("pinned_sessions", self.get_pinned_sessions),
            ("archived_sessions", self.get_archived_sessions),
            ("statistics", self.get_statistics),
        ):
            result[name] = getter()
            check()
        return result

    def export_size_lower_bound(self) -> int | None:
        """导出 payload 的严格字节下界（只累计 sanitize 恒等的消息正文）。

        ``/api/export`` 对每条消息做 sanitize：user 角色正文原样保留，
        助手正文只有在以 ``{`` / ``[`` 开头时才会被解析重写；这些行之外的
        正文在清洗与 indent=2 序列化后只会变长，因此本查询是导出体积的
        严格下界。命中 50MB 上限时端点可以在全量快照 / 深拷贝之前 413，
        避免对已超限账号反复付整账号内存与秒级 CPU。查询失败由
        ``_run_with_retry`` 包装为持久化失败，调用方不能把失败当 0。
        """
        row = self._fetchone(
            "SELECT COALESCE(SUM(octet_length(content)), 0) "
            "FROM aligo_chat_messages WHERE user_id = %s "
            "AND (role = 'user' OR left(ltrim(content), 1) NOT IN ('{', '['))",
            (self.user_id,),
        )
        if not row:
            return None
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return None

    # ---------- 清理 ----------

    def _delete_user_rows(self, tables: tuple[str, ...]) -> None:
        """在单事务内清空用户在这些表的行（session_meta → chat_messages → trip 锁序）。

        逐表 autocommit 删除在中途失败 / 与其它实例并发写入交错时会留下
        半清空账号（消息已删、会话元数据还在，或反之）；与 add_chat_turn /
        delete_chat_session 使用同一 advisory 锁序串行化同账号的并发写入，
        整批在同一事务里提交（DELETE 按 user_id 幂等，重连重放安全）。
        """

        def run() -> None:
            with self._conn.transaction(), self._conn.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '30s'")
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:session_meta:{self.user_id}",),
                )
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo:chat_messages:{self.user_id}",),
                )
                # 行程写者持有 aligo-trip-<user> 会话级锁（与事务级锁共享
                # 同一锁空间）：不取这把锁时，清空与「取号后 INSERT」交错
                # 会在删除提交后残留一条 trip_*，与 JSON 后端的全串行语义
                # 不一致。锁序 session_meta → chat_messages → trip 不会
                # ABBA：持 trip 锁的方法不再获取前两把锁。
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (f"aligo-trip-{self.user_id}",),
                )
                for table in tables:
                    cursor.execute(
                        f"DELETE FROM {table} WHERE user_id = %s",
                        (self.user_id,),
                    )

        self._run_with_retry(run, replay_safe=True)

    def clear_history(self) -> None:
        self._delete_user_rows(
            (
                "aligo_chat_messages",
                "aligo_message_counters",
                "aligo_trips",
                "aligo_session_titles",
                "aligo_pinned_sessions",
                "aligo_archived_sessions",
            )
        )

    def delete_all(self) -> None:
        self._delete_user_rows(
            (
                "aligo_chat_messages",
                "aligo_message_counters",
                "aligo_trips",
                "aligo_trip_counters",
                "aligo_preferences",
                "aligo_user_stats",
                "aligo_session_titles",
                "aligo_pinned_sessions",
                "aligo_archived_sessions",
            )
        )
        # 偏好被整表清空：其它实例的快照缓存必须立即失效
        self._bump_shared_preference_version()

    def close(self) -> None:
        # 与所有数据库操作共用同一把实例锁：drain 超时后旧落库线程仍可能
        # 在用连接，drop_session / 会话关闭不能把它从下面关掉
        lock = getattr(self, "_conn_lock", None)
        if lock is None:
            lock = threading.RLock()
            self._conn_lock = lock
        with lock:
            if getattr(self, "_closed", False):
                return
            self._closed = True
            try:
                self._conn.close()
            except Exception:
                pass
