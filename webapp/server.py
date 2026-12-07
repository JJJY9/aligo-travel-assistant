"""
Aligo Web 界面（FastAPI）

启动：
    python -m webapp.server
默认地址 http://127.0.0.1:8000

接口：
    GET    /                    前端页面
    POST   /api/chat            发送消息（一次性返回完整结果）
    POST   /api/chat/stream     发送消息（SSE 流式返回执行进度，最后返回完整结果）
    GET    /api/health          服务 / 模型 / 存储状态
    GET    /api/status          用户数据概览（偏好 / 行程 / 统计）
    GET    /api/sessions        历史会话列表（按最近更新时间倒序）
    GET    /api/sessions/{id}   某个会话的消息（助手消息已渲染为 Markdown）
    DELETE /api/sessions/{id}   删除某个会话
    GET    /api/export          导出用户长期记忆 JSON（附件下载）
"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import inspect
import ipaddress
import json
import reprlib
import logging
import math
import os
import re
import threading
import time
import uuid
import weakref
from urllib.parse import urlsplit
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, NoReturn
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Path as ApiPath, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BeforeValidator, BaseModel, Field, ValidationError, field_validator
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.gzip import (
    DEFAULT_EXCLUDED_CONTENT_TYPES,
    GZipMiddleware,
)
from starlette.requests import ClientDisconnect
from starlette.responses import MalformedRangeHeader
from starlette.routing import Match, Mount
from starlette.staticfiles import NotModifiedResponse

from agents.conversation import ConversationRuntime
from config import (
    LLM_CONFIG,
    RATE_LIMIT_CONFIG,
    RESILIENCE_CONFIG,
    STORAGE_CONFIG,
    _clamp_warn,
    _env_bool,
    _env_int,
)
from config_agentscope import create_chat_model, init_agentscope, wrap_usage_tracking
from context.storage import (
    bump_session_cache_version,
    clear_short_term_session,
    create_long_term_memory,
    create_short_term_memory,
    describe_backends,
    get_cached_redis_client,
    get_shared_redis_client,
    read_session_cache_version,
)
from utils.access_log import (
    MAX_LOG_TEXT,
    JsonLogFormatter,
    RequestIdLogFilter,
    _safe_log_text,
    access_log_format,
    format_access_log,
    reset_request_id,
    set_request_id,
)
from utils.agent_names import canonical_agent_name
from utils.daemon_executor import DaemonThreadPoolExecutor
from utils.errors import (
    AccountCapacityError,
    ImportVolumeError,
    MemoryPersistenceError,
    PartialImportError,
    UserFacingError,
)
from utils.execution_checkpoint import (
    clear_session_checkpoints,
    clear_turn_checkpoint,
)
from utils.circuit_breaker import CircuitBreaker, CircuitOpenError
from utils.console import (
    configure_stdio,
    strip_display_format_controls,
    strip_terminal_controls,
)
from utils.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_WARN,
    CheckResult,
    probe_data_dir,
    run_doctor,
    skill_loadable_count,
)
from utils.identifiers import is_valid_web_id, is_valid_web_session_id
from utils.idempotency import IdempotencyCache, make_key
from utils.invisible_text import has_visible_content
from utils.knowledge_admin import (
    JOINED_MAX_CHARS,
    METADATA_KEY_MAX_CHARS,
    METADATA_VALUE_MAX_CHARS,
    _INTERNAL_META_KEYS,
    DocumentConflictError,
    KnowledgeBusyError,
    add_document,
    cleanup_duplicate_contents,
    delete_document,
    export_documents,
    find_duplicate_contents,
    get_document,
    get_document_group,
    import_documents,
    list_categories,
    list_documents,
    search_documents,
    update_document,
)
from utils.knowledge_stats import knowledge_status
from utils.log_redact import (
    redact_local_paths,
    redact_paths,
    redact_secret,
    redacted_exc_text,
)
from utils.metrics import REQUEST_METRICS
from utils.paths import default_data_root
from utils.preference_values import (
    JSON_SAFE_INT_MAX,
    canonical_preference_value,
    has_preference_value,
    is_manageable_pref_type,
    shadow_preference_types,
    visible_preferences,
)
from utils.rate_limit import CapacityRetry, create_rate_limiter
from utils.session_ids import RESERVED_SESSION_IDS
from utils.session_title import (
    DEFAULT_SESSION_TITLE,
    auto_title_from_messages,
    session_title_from_content,
)
from utils.text_search import ci_find
from utils.text_search import normalize_search_query as _normalize_search_query
from utils.text_search import strip_markdown_for_snippet as _strip_markdown_for_snippet  # noqa: F401 - 测试与内部调用按本模块名访问
from utils.text_search import strip_markdown_links as _strip_markdown_links  # noqa: F401 - 测试与内部调用按本模块名访问
from utils.text_search import title_matches_query as _title_matches_query
from utils.text_search import visible_match_snippet as _match_snippet
from utils.redis_lock import DistributedLock
from utils.stored_message import (
    render_stored_message,
    render_stored_message_with_meta,
)
from utils.session_html import render_all_sessions_html, render_session_html
from utils.session_markdown import (
    render_all_sessions_markdown,
    sanitize_body,
    sanitize_title,
    trim_chronological_memo,
)
from utils.skill_paths import knowledge_init_command, resolve_skills_root, skill_scripts
from utils.trip_conflicts import filter_trips_by_query as _filter_trips_by_query
from utils.trip_conflicts import trip_state_label as _trip_state_label
from utils.trip_conflicts import find_saved_trip as _find_saved_trip
from utils.trip_conflicts import trip_conflicts as _trip_conflicts
from utils.trip_conflicts import trip_interval as _trip_interval
from utils.trip_conflicts import trips_with_conflicts as _trips_with_conflicts
from utils.trip_dedupe import apply_trip_dedupe, plan_trip_dedupe
from utils.trip_export import (
    count_ics_events,
    duplicate_ics_uids,
    render_trip_ics,
    render_trips_csv,
    render_trips_html,
    render_trips_ics,
    trip_ics_end_before_start,
    trip_ics_end_unparsable,
    trip_ics_start_unparsable,
)
from utils.trip_import import (
    import_trips_from_text,
    normalize_identity_date,
    trip_export_import_limit,
    trip_export_roundtrip_problems,
    trip_skip_label,
)
from utils.trip_sort import trip_sort_key
from utils.travel_stats import summarize_travel
from utils.timestamps import (
    FUTURE_SKEW,
    chronological_key,
    future_cutoff_key,
    to_aware,
)
from utils.turn_meta import extract_turn_meta
from utils.usage import add_usage
from utils.version import APP_VERSION
from utils.weather import (
    UpstreamQuotaError,
    WeatherBusyError,
    WeatherError,
    fetch_weather,
    peek_cached_weather,
)

logger = logging.getLogger(__name__)

# SSE 心跳间隔（秒）：LLM 调用可能持续数十秒，定期发送注释行避免代理/浏览器超时
SSE_HEARTBEAT_SEC = 15.0
# 流式回合收尾的 drain 总预算（生成器 finally 与响应包装器共享同一截止时刻）
_STREAM_DRAIN_BUDGET_SEC = 10.0
# 请求体大小上限（JSON 接口都是小请求；防止超大 body 在 Pydantic 校验前耗尽内存）
MAX_REQUEST_BODY_BYTES = 2 * 1024 * 1024
# 实时写入的条数上限：与备份导入的上限同一口径（utils.user_import），
# 否则写接口可以无限追加，把用户记忆撑到永远无法导出的状态
MAX_PREFERENCE_ENTRIES = 200
MAX_TRIP_ENTRIES = 5000
# 会话列表单页上限：刷新时前端按「已加载条数」一次取回整窗，避免为
# 展开过的列表逐页串行重扫全量历史；服务端每页仍只切列表，响应体积
# 由前端实际已加载量决定（仅本仓库前端调用该接口）
SESSION_LIST_MAX_LIMIT = 1000
# /api/knowledge/duplicates 的 limit=0「全部」上限：全量物化 + 序列化整个
# 知识库会让单次请求把几百 MB 拉进内存；脚本需要全量时走 CLI kb-duplicates
MAX_DUPLICATE_GROUPS_FULL = 2000
# 「删除最后一轮」等待用户锁的上限：长回合（单智能体上限 300 秒）期间
# 无限排队会让前端超时后仍被迟到的删除改掉历史
_DELETE_LOCK_TIMEOUT_SEC = 10.0
# 每用户恢复纪元映射的容量上限：用户 ID 来自请求参数，映射必须有界；
# 万级远大于单实例同时在途导出涉及的用户数
_IMPORT_EPOCH_MAX = 10_000

# 对话入口等待同一用户锁的上限：排队期间响应头尚未发出、SSE 心跳也没
# 开始，反向代理读超时（nginx 默认 60s）会把仍在排队的请求变成 504，
# 而服务端随后还会为已断开的客户端构造会话并启动回合。最多等 50 秒，
# 期间短轮询客户端断开；超时返回 503 + Retry-After，客户端可明确重试。
# 不能贴着 60s 设计：限流检查（可能走 Redis）与会话构造（最长数秒）发生
# 在锁等待之前 / 之后，预算之外的时间也要留出余量
_CHAT_LOCK_WAIT_SEC = 50.0
_CHAT_LOCK_POLL_SEC = 0.5

# 备份导入在读取 64MB 请求体前就先占用导入名额：客户端只发请求头、
# 不发 body 时不能让名额被无限期占住（两个连接即可让所有导入 503）。
# 预算要覆盖慢上行：50 MB 备份在 2 Mbps 上需约 200 秒，60 秒会让正常
# 备份在大文件上必然 408；300 秒与前端 10 分钟等待、单导入槽的背压口径
# 相洽（408 发生在解析前，零写入，可安全重试）
IMPORT_BODY_READ_TIMEOUT_SEC = 300.0
# 其它接口读请求体的总时限：uvicorn 在首个响应完成前对连接没有任何定时器，
# 慢速 / 滴灌上传会让一个连接无限期占用内存与任务（Slowloris）。2MB 上限下
# 60 秒足够 34KB/s 的慢上行；/api/import 走上面的 300 秒（大备份慢上行）。
BODY_READ_TIMEOUT_SEC = 60.0
# /api/import 要一次性接收整份备份（面板文件上限 50 MB，JSON 包装 / 转义
# 还有额外开销）；其它路径维持 2 MB
IMPORT_REQUEST_BODY_BYTES = 64 * 1024 * 1024
# /api/import 响应里的 skipped 说明最多返回条数（与行程导入的 _MAX_SKIPPED
# 同口径）：消息预算 20 万条时逐条说明可把 200 响应放大到 10MB，并在事件
# 循环上整份序列化；总数用 skipped_total 给出
_MAX_WEB_IMPORT_SKIPPED = 50
_BODY_LIMIT_OVERRIDES = {"/api/import": IMPORT_REQUEST_BODY_BYTES}


def body_limit_for(path: str, default: int = MAX_REQUEST_BODY_BYTES) -> int:
    """路径级请求体上限。"""
    return _BODY_LIMIT_OVERRIDES.get(str(path or ""), default)


# /api/import 支持 UTF-16/UTF-32 备份（BOM 识别），而请求体上限按原始字节
# 计：CLI 对同一上限按编码折算（UTF-16 2x / UTF-32 4x）。Web 不能把上限
# 抬到 100/200MB（内存 DoS 取舍），但 413 必须说明是编码折算导致的差异，
# 并给出可行路径，否则用户只看到通用的「请求体过大」。
_IMPORT_BOMS = (
    (b"\xff\xfe\x00\x00", "UTF-32"),
    (b"\x00\x00\xfe\xff", "UTF-32"),
    (b"\xff\xfe", "UTF-16"),
    (b"\xfe\xff", "UTF-16"),
)


def _cli_command_prefix() -> str:
    """提示文案里的 CLI 命令前缀（源码 checkout 为 ``python cli.py``，
    wheel 安装为 ``aligo``）。"""
    from utils.skill_paths import cli_command_prefix

    return cli_command_prefix()


def _import_body_too_large_detail(prefix: bytes, limit: int) -> str:
    """413 文案：UTF-16/32 备份给出编码折算提示，其余保持通用文案。

    按 Content-Length 预检时还没有读取请求体（拿不到 BOM），只能给条件式
    提示；读了请求体的分块路径按 BOM 精确说明编码。
    """
    # wheel 安装没有 `python cli.py` 入口，恢复提示必须给当前形态可执行的命令
    from utils.skill_paths import cli_command_prefix

    cli = cli_command_prefix()
    for bom, label in _IMPORT_BOMS:
        if prefix.startswith(bom):
            return (
                f"请求体过大：{label} 备份超出 Web 请求体上限"
                f"（{max(1, limit // (1024 * 1024))} MB），请改用 CLI "
                f"`{cli} user-import` 恢复"
                "（CLI 按编码折算允许 2x/4x）"
            )
    if prefix:
        return f"请求体过大（上限 {limit // (1024 * 1024)} MB）"
    return (
        f"请求体过大（上限 {limit // (1024 * 1024)} MB）："
        "若这是 UTF-16/UTF-32 编码的备份，请改用 CLI "
        f"`{cli} user-import` 恢复（CLI 按编码折算允许 2x/4x）"
    )


def _route_path(scope: dict[str, Any]) -> str:
    """路由视角的请求路径：剥离 root_path（子路径部署）并归一尾斜杠。

    中间件在路由之前执行，看到的 ``scope["path"]`` 在 uvicorn ``--root-path``
    或父级 Mount 部署下带前缀，且 ``/api/import/``（尾斜杠）会在 Starlette
    307 归一之前就到达这里——不归一会让路径级上限 / no-store / 文档 CSP /
    访问日志与请求指标同时失配。
    """
    raw = str(scope.get("path", "") or "/")
    root = str(scope.get("root_path", "") or "")
    # root="/" 与无前缀等价：剥离后必须补回前导斜杠（否则 /api/... 变成
    # api/...，no-store / 限流 / SSE 排除 / 访问日志与指标全部失配）
    if root and root != "/" and raw.startswith(root):
        raw = raw[len(root):] or "/"
        if not raw.startswith("/"):
            raw = "/" + raw
    if raw != "/":
        raw = raw.rstrip("/") or "/"
    return raw


def _is_api_path(route_path: str) -> bool:
    """裸 ``/api`` 与 ``/api/`` 归一后同为 ``/api``，也属于 API 前缀。

    归一化的 rstrip 会把 ``/api/`` 变成 ``/api``，只判 ``startswith("/api/")``
    会让这两个路径绕过访问日志、未匹配 404 指标与 no-store 缓存头。
    """
    return route_path == "/api" or route_path.startswith("/api/")


# 只有环回地址视为「仅本机」；其它地址启动时提示需要反向代理做认证 / HTTPS
def _is_loopback_host(host: str) -> bool:
    value = host.strip().lower()
    if value == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False

# 用户 / 会话 ID 会用于文件名与数据库主键，限制字符集以避免路径穿越等问题
_ID_PATTERN = r"^[\w-]{1,64}$"


# pydantic 的宽松 int 会把查询 / 路径参数里的 "1_0" 读成 10、"5.00" 读成 5、
# "+1" 读成 1：非法写法静默作用到另一个 id 或分页窗口上，与 0 / abc 的
# 422 口径不一致。分页与 doc_id 一律只接受纯十进制字符串。
_STRICT_DECIMAL_INT_RE = re.compile(r"[0-9]+")


def _strict_decimal_int(value: Any) -> Any:
    if isinstance(value, str) and not _STRICT_DECIMAL_INT_RE.fullmatch(value):
        raise ValueError("必须为十进制整数")
    return value


_StrictQueryInt = Annotated[int, BeforeValidator(_strict_decimal_int)]


def _require_positive_path_int(request: Request, name: str) -> None:
    """路径参数必须是规范正整数（"1_0" / "1.0" / "+1" 一律 422）。"""
    raw = request.path_params.get(name)
    if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]*", raw):
        raise HTTPException(status_code=422, detail=f"{name} 必须为正整数")

# 与静态路由冲突的会话 ID（清单与 CLI 共用）：GET /api/sessions/export 永远
# 命中导出接口，这类会话无法查看 / 继续（聊天请求与备份恢复都必须拒绝）
_RESERVED_SESSION_IDS = RESERVED_SESSION_IDS
# 偏好类型可由模型 / 面板自定义（可能含空格等），只限制长度与非空；
# 控制字符（%0A / %00 等）会原样进 INFO 日志，必须拒绝
_PREF_TYPE_PATTERN = r"^[^\x00-\x1F\x7F-\x9F\u2028\u2029/]{1,64}$"
# 会话删除墓碑在 Redis 中的 key 前缀（配置 REDIS_URL 时跨实例共享）
_DELETED_KEY_PREFIX = "aligo:deleted"

# 基础安全响应头：CSP 仅允许同源脚本（主题脚本已拆为 /static/theme.js）；
# 样式允许内联以支持 JS 动态设置 style 属性。
_BASE_SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
]
# HSTS 默认不发送：应用自身不终止 TLS（uvicorn proxy_headers=False），且
# 无条件 HSTS 会把同一主机名下的其它明文端口（本机其它服务）一起锁出
# 浏览器。README / SECURITY.md 要求 TLS 反向代理自行下发 HSTS；应用侧
# 兜底由部署者显式设置 ALIGO_HSTS_MAX_AGE（秒，0 = 关闭）。
# 浏览器只在 HTTPS 响应上采纳该头，回环明文部署不受影响。
# 与 config.py 的数值型环境变量同口径：清洗 K8s / .env 注入的 BOM 与
# 成对引号（``"31536000"`` / ``BOM31536000``），非法值回退 0 并告警——
# 静默归零会让运维误以为 HSTS 已开启
_HSTS_MAX_AGE = _clamp_warn("ALIGO_HSTS_MAX_AGE", _env_int("ALIGO_HSTS_MAX_AGE", 0), 0)
_SECURITY_HEADERS = _BASE_SECURITY_HEADERS + [
    (
        b"content-security-policy",
        b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        b"img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        b"base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    ),
]
# Swagger UI / ReDoc 需要从 CDN 加载脚本并内联初始化，仅在文档页面放宽 CSP；
# 其它页面仍使用上面的严格策略。
_DOCS_SECURITY_HEADERS = _BASE_SECURITY_HEADERS + [
    (
        b"content-security-policy",
        b"default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
        b"style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        b"img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
        b"font-src 'self' data: https://cdn.jsdelivr.net https://fonts.gstatic.com; "
        b"connect-src 'self'; worker-src blob:; "
        b"base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    ),
]


def _security_headers_for(
    path: str,
    *,
    docs_enabled: bool = False,
    docs_paths: frozenset[str] = frozenset(),
) -> list[tuple[bytes, bytes]]:
    """按路径返回安全响应头：仅真实文档路由使用放宽 CSP。

    文档关闭（默认）时 ``/docs`` 等路径是 404：这些 404 必须继续使用严格
    策略，否则「关闭文档」的部署仍会在错误响应上暴露出放宽后的 CSP 面。
    文档开启时也只认 ``docs_paths`` 里的精确路由（``/docs``、``/redoc``、
    OAuth 回调页）：按 ``/docs/`` 前缀放宽会让未命中路由的 404（如
    ``/docs/x``、``/docs/../api/health``）也拿到 ``'unsafe-inline'`` 与
    外部 CDN——路由之前的中间件看不到最终解析结果，只能按精确集合判定。
    """
    if docs_enabled and path in docs_paths:
        headers = _DOCS_SECURITY_HEADERS
    else:
        headers = _SECURITY_HEADERS
    if _HSTS_MAX_AGE > 0:
        # 显式开启时才下发（含 404 / 405 等错误路径）；不加
        # includeSubDomains / preload，避免锁死同主机名的其它明文子域
        headers = headers + [
            (
                b"strict-transport-security",
                f"max-age={_HSTS_MAX_AGE}".encode("latin-1"),
            )
        ]
    return headers

STATIC_DIR = Path(__file__).resolve().parent / "static"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
# wheel 安装后 PROJECT_ROOT 是 site-packages：数据目录按运行形态选择
# （ALIGO_DATA_DIR / 用户数据目录），重建 venv 不会丢用户记忆
MEMORY_DIR = default_data_root() / "memory"
_DEFAULT_MEMORY_DIR = MEMORY_DIR


def memory_dir() -> Path:
    """调用时解析记忆目录（与 ConversationRuntime / CLI 同口径）。

    MEMORY_DIR 在 import 时求值；测试 / 嵌入方 monkeypatch 该常量重定向
    目录时沿用替换值，否则跟随 default_data_root()——避免同进程重新
    create_app、chdir 或运行期改 ALIGO_DATA_DIR 后，面板读旧目录而聊天
    写新目录，用户在面板与导出里「丢数据」。
    """
    if MEMORY_DIR != _DEFAULT_MEMORY_DIR:
        return Path(MEMORY_DIR)
    return default_data_root() / "memory"
# 未匹配路由（404）的指标路径统一取值，避免任意路径撑爆指标基数；
# 方法不符（405）是 partial match，按注册路由模板计标签（端点未执行，
# 只计请求数、不进耗时窗口）
_UNMATCHED_METRIC_PATH = "__unmatched__"
# 路由前即被拒绝的请求（Content-Length 预检 413、尾斜杠 307/308 重定向）
# 没有 route：已知接口按接口名归一标签（与 chunked 超限记录到路由模板的
# 口径一致），未知路径仍归入 __unmatched__——任意路径不能撑爆指标基数
_PRE_ROUTE_METRIC_PATHS = frozenset(
    {
        "/api/chat",
        "/api/chat/stream",
        "/api/import",
        "/api/knowledge/import",
        "/api/knowledge/import/preview",
        "/api/knowledge/documents",
        "/api/trips",
        "/api/trips/import",
        "/api/trips/dedupe",
        "/api/sessions/export",
        "/api/knowledge/duplicates/cleanup",
        # 读接口的尾斜杠 307 同样在路由前拒绝：归入 __unmatched__ 会与
        # 404 口径混在同一桶，误导「未知路径探测」告警
        "/api/status",
        "/api/sessions",
        "/api/export",
        "/api/trips/calendar",
        "/api/trips/export",
        "/api/knowledge",
        "/api/knowledge/search",
        "/api/knowledge/eval",
        "/api/knowledge/export",
        "/api/knowledge/categories",
        "/api/knowledge/duplicates",
        "/api/health",
        "/api/metrics",
        "/api/doctor",
        "/api/weather",
        "/api/preferences",
    }
)
_PRE_ROUTE_METRIC_PATTERNS = (
    (
        re.compile(r"^/api/knowledge/documents/\d+$"),
        "/api/knowledge/documents/{doc_id}",
    ),
    (
        re.compile(r"^/api/sessions/[\w-]+/export$"),
        "/api/sessions/{session_id}/export",
    ),
    (re.compile(r"^/api/trips/trip_\d+$"), "/api/trips/{trip_id}"),
    (
        re.compile(r"^/api/sessions/[\w-]+/last-turn$"),
        "/api/sessions/{session_id}/last-turn",
    ),
    (re.compile(r"^/api/sessions/[\w-]+$"), "/api/sessions/{session_id}"),
    (re.compile(r"^/api/sessions/[\w-]+/title$"), "/api/sessions/{session_id}/title"),
    (re.compile(r"^/api/sessions/[\w-]+/pin$"), "/api/sessions/{session_id}/pin"),
    (
        re.compile(r"^/api/sessions/[\w-]+/archive$"),
        "/api/sessions/{session_id}/archive",
    ),
    (
        re.compile(r"^/api/preferences/[^/]{1,64}$"),
        "/api/preferences/{pref_type}",
    ),
    (
        re.compile(r"^/api/knowledge/documents/\d+/group$"),
        "/api/knowledge/documents/{doc_id}/group",
    ),
    (
        re.compile(r"^/api/trips/trip_\d+/calendar$"),
        "/api/trips/{trip_id}/calendar",
    ),
)


def _metric_path_before_route(route_path: str) -> str:
    """路由前拒绝（413 / 尾斜杠重定向）的指标标签：已知接口归一。"""
    # 尾斜杠重定向的输入带 "/" 后缀：先按去掉尾斜杠的路径查表
    lookup = route_path.rstrip("/") if len(route_path) > 1 else route_path
    if lookup in _PRE_ROUTE_METRIC_PATHS:
        return lookup
    for pattern, label in _PRE_ROUTE_METRIC_PATTERNS:
        if pattern.fullmatch(lookup):
            return label
    return _UNMATCHED_METRIC_PATH


# Host 白名单：默认只接受回环 / IP 字面量（LAN 演示一般用 IP 访问）；
# 通过域名（反向代理 / 内网 DNS）访问时用 ALIGO_ALLOWED_HOSTS 配置，
# 逗号分隔，支持 *.example.com。拒绝未知域名可阻止 DNS rebinding：
# 公网域名重新解析到 127.0.0.1 后，浏览器以同源身份读写本机数据。
_ALLOWED_HOSTS_ENV = "ALIGO_ALLOWED_HOSTS"

# RFC 9110 authority：域名/IPv4（字母数字 . _ -）或方括号 IPv6，端口 1-5 位。
# @ , ; / \ 空白等可能被反向代理 / URL 解析器解释成不同 authority 的字符
# 一律拒绝（Starlette 的 Host 解析同样拒绝 @，白名单判定必须与之一致）。
_AUTHORITY_RE = re.compile(
    r"^(?P<name>[a-z0-9._-]+|\[(?P<ipv6>[0-9a-f:.]+)\])"
    r"(?::(?P<port>[0-9]{1,5}))?$",
    re.IGNORECASE,
)


def _normalized_request_host(host_header: str) -> str:
    """严格归一化请求 Host：小写、剥端口、去尾点；畸形 authority 返回空串。"""
    host = (host_header or "").strip().lower()
    if not host:
        return ""
    match = _AUTHORITY_RE.fullmatch(host)
    if match is None:
        # 兼容不带方括号的 IPv6 字面量（既有行为；浏览器一律带方括号）
        if host.count(":") >= 2:
            try:
                ipaddress.IPv6Address(host)
                return host
            except ValueError:
                return ""
        return ""
    port = match.group("port")
    if port is not None and int(port) > 65535:
        return ""
    if match.group("ipv6") is not None:
        try:
            ipaddress.IPv6Address(match.group("ipv6"))
        except ValueError:
            return ""
        return match.group("ipv6")
    # 先剥端口再去尾点：``Host: example.com.:8000`` 若先 rstrip('.') 是空操作，
    # 去端口后仍带尾点、永远匹配不到白名单
    return match.group("name").rstrip(".")


@functools.lru_cache(maxsize=63)
def _idna_ascii_host(host: str) -> str:
    """非 ASCII 域名 → 浏览器 Host 头携带的 A-label；ASCII 原样返回。

    配置项常按用户直觉写 Unicode 域名（``例子.中``），而浏览器发的是
    punycode，不转换会让合法条目永不命中（全站 400）。ASCII 段不经过
    idna：保持通配符 / 下划线 / IP 字面量的既有语义。不可编码的条目返回
    空串（该条目失效、请求继续 fail-closed）。
    """
    if host.isascii():
        return host
    try:
        import idna

        return idna.encode(host, uts46=True).decode("ascii")
    except Exception:  # noqa: BLE001 - 无效域名 / 依赖缺失一律忽略该条目
        logger.warning(
            "ALIGO_ALLOWED_HOSTS 条目不是有效域名（已忽略）：%r", host[:100]
        )
        return ""


def _normalized_allowed_host(item: str) -> str:
    """归一化白名单配置项（含 ``*.suffix`` 通配形式与 Unicode 域名）。"""
    text = (item or "").strip().lower()
    if not text:
        return ""
    wildcard = text.startswith("*.")
    body = text[2:] if wildcard else text
    if not body.isascii():
        # 请求侧的严格字符集不接受非 ASCII：配置项先转成浏览器实际发送的
        # A-label 再走同一归一化（端口 / 尾点在转换前剥离，Unicode 名不含冒号）
        name, sep, port = body.rpartition(":")
        if sep and port.isdigit() and len(port) <= 5:
            body = name
        body = body.rstrip(".")
        converted = _idna_ascii_host(body)
        if not converted:
            return ""
        body = converted
    pattern = _normalized_request_host(body)
    if not pattern:
        return ""
    return f"*.{pattern}" if wildcard else pattern


def _test_client_host_allowed() -> bool:
    """测试客户端（FastAPI TestClient 默认 ``Host: testserver``）的测试缝。

    生产默认不信任该 Host：无点单标签名可被搜索后缀 / LLMNR-NBNS / hosts
    条目解析到本机，配合 DNS rebinding 绕过 Host 白名单与同源守卫。
    测试文件在导入时设置 ``ALIGO_TEST_CLIENT=1`` 启用。

    走 ``config._env_bool``：去 BOM / 成对引号，接受 true/yes/on，非法值
    告警——与 ALIGO_ENABLE_DOCS / TRUST_PROXY_HEADERS 等开关同口径
    （裸 ``== "1"`` 会让 K8s ConfigMap / docker --env-file 注入的
    ``"1"`` 静默失效，测试缝悄悄关闭且无提示）。
    """
    return _env_bool("ALIGO_TEST_CLIENT", False)


@functools.lru_cache(maxsize=8)
def _allowed_host_patterns(configured: str) -> tuple[str, ...]:
    """解析 ALIGO_ALLOWED_HOSTS（按原始串缓存；无效条目告警一次）。

    逐项剥离成对引号后与请求 Host 同一归一化：操作员按地址栏写
    ``域名:端口`` 时必须能匹配。协议 / 路径 / 裸 ``*`` / 前导点等写法
    归一化后为空或永不命中：此前静默丢弃，运维看到全站 400 却不知道
    白名单条目被判无效。缓存键是原始环境变量串——测试 monkeypatch 改
    env 后仍生效，且不会每个被拒请求都刷一遍告警。
    """
    patterns: list[str] = []
    for item in str(configured or "").split(","):
        item = item.strip().strip("\"'").strip()
        if not item:
            continue
        pattern = _normalized_allowed_host(item)
        if not pattern:
            # 非 ASCII 的 IDN 转换失败已在 _idna_ascii_host 告警，避免重复
            if item.isascii():
                logger.warning(
                    "ALIGO_ALLOWED_HOSTS 条目无效，已忽略：%r（只接受 "
                    "域名[:端口] 或 *.后缀；不要写协议、路径）",
                    item[:100],
                )
            continue
        if pattern.startswith("."):
            # 前导点（cookie 域习惯）保留后只匹配字面 Host，等于永不命中
            logger.warning(
                "ALIGO_ALLOWED_HOSTS 条目无效，已忽略：%r（前导点形式永不"
                "匹配浏览器 Host；请写裸域名或 *.后缀）",
                item[:100],
            )
            continue
        patterns.append(pattern)
    return tuple(patterns)


def _is_allowed_host(host: str) -> bool:
    """判定已归一化的 Host 是否允许（IP 字面量 / localhost / 白名单）。"""
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host in {"localhost"} or host.endswith(".localhost"):
        return True
    if host == "testserver" and _test_client_host_allowed():
        return True
    # 与 config.py 同口径：K8s ConfigMap / docker --env-file 会把成对引号
    # 连引号一起注入（整段或逐项）。此前整条白名单因引号永远不命中，
    # 全站 400 且无告警；Host 本身不可能以引号开头 / 结尾，逐项剥离安全
    configured = (
        os.environ.get(_ALLOWED_HOSTS_ENV, "")
        .replace("\ufeff", "")
        .strip()
    )
    for pattern in _allowed_host_patterns(configured):
        if pattern.startswith("*.") and host.endswith(pattern[1:]):
            return True
        if host == pattern:
            return True
    return False


def _host_allowed(host_header: str) -> bool:
    return _is_allowed_host(_normalized_request_host(host_header))


class RequestContextMiddleware:
    """为每个 HTTP 请求生成 / 透传 X-Request-ID，并记录 /api/ 请求耗时。"""

    def __init__(
        self,
        app: Any,
        docs_enabled: bool = False,
        docs_paths: frozenset[str] = frozenset(),
    ) -> None:
        self.app = app
        # 文档路由是否已注册：只有注册时才给文档页放宽 CSP
        self.docs_enabled = docs_enabled
        # 真实文档路由的精确路径集合（由 create_app 从 FastAPI 实例派生）：
        # 不按 /docs/ 前缀放宽，避免未命中路由的 404 也拿到宽松策略
        self.docs_paths = docs_paths

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers") or []}
        incoming = headers.get(b"x-request-id", b"").decode("latin-1").strip()
        # 只删除控制字符与不可打印字符（保留可见 ASCII）：trace parent
        # （trace-1:span-2）、base64 形态（+/=）与 X-Cloud-Trace-Context 的
        # 斜杠都要原样回声，否则跨系统链路关联被静默破坏。空格一并排除，
        # 文本格式访问日志因此无需额外转义即可分词。
        request_id = (
            re.sub(r"[^\x21-\x7e]", "", incoming)[:64] or uuid.uuid4().hex[:12]
        )
        state = scope.setdefault("state", {})
        state["request_id"] = request_id

        # Host 只允许出现一次（RFC 7230 §5.4）：重复 Host 的 first/last-wins
        # 分歧可被用于让代理与应用看到不同 authority
        host_values = [
            value for key, value in scope.get("headers") or [] if key.lower() == b"host"
        ]
        request_host = (
            _normalized_request_host(host_values[0].decode("latin-1"))
            if len(host_values) == 1
            else ""
        )
        state["request_host"] = request_host
        host_rejected = not _is_allowed_host(request_host)

        started = time.perf_counter()
        status_code = 0
        response_started = False
        path = str(scope.get("path", ""))
        route_path = _route_path(scope)
        response_headers = _security_headers_for(
            route_path,
            docs_enabled=self.docs_enabled,
            docs_paths=self.docs_paths,
        )
        docs_path = self.docs_enabled and (
            route_path in self.docs_paths or route_path == "/openapi.json"
        )

        async def send_wrapper(message: dict[str, Any]) -> None:
            nonlocal status_code, response_started
            if message["type"] == "http.response.start":
                response_started = True
                status_code = int(message.get("status", 0))
                headers_list = list(message.get("headers") or [])
                # 同源重定向改相对 Location：TLS 终止反代下应用看到的是
                # http://，绝对 Location 会把 https 访问降级为明文（仓库内
                # 的 301/307 都是同源路径补斜杠 / 目录跳转）
                if status_code in (301, 302, 303, 307, 308):
                    allowed_authorities = {
                        value.decode("latin-1").strip().lower()
                        for value in host_values
                    }
                    for index, (key, value) in enumerate(headers_list):
                        if key.lower() != b"location":
                            continue
                        try:
                            parsed = urlsplit(value.decode("latin-1"))
                        except ValueError:
                            continue
                        if (
                            parsed.scheme in ("http", "https")
                            and parsed.netloc
                            and parsed.netloc.lower() in allowed_authorities
                        ):
                            relative = parsed.path or "/"
                            if parsed.query:
                                relative += f"?{parsed.query}"
                            if parsed.fragment:
                                relative += f"#{parsed.fragment}"
                            headers_list[index] = (key, relative.encode("latin-1"))
                # 用户数据接口不进入浏览器 / 代理缓存：/api/ 响应一律带
                # no-store；端点自设 Cache-Control（如 SSE 的 no-cache）时
                # 保留原指令并追加禁令，绝不静默覆盖该不变式
                cache_values = [
                    value
                    for key, value in headers_list
                    if key.lower() == b"cache-control"
                ]
                if _is_api_path(route_path):
                    if not cache_values:
                        headers_list.append((b"cache-control", b"no-store"))
                    elif not any(b"no-store" in value.lower() for value in cache_values):
                        headers_list = [
                            (key, value + b", no-store")
                            if key.lower() == b"cache-control"
                            else (key, value)
                            for key, value in headers_list
                        ]
                elif docs_path:
                    # 文档页（Swagger / OpenAPI schema）同样不缓存：schema
                    # 会暴露全部接口与参数，缓存到浏览器 / 代理没有收益
                    if not cache_values:
                        headers_list.append((b"cache-control", b"no-store"))
                elif route_path == "/static" or route_path.startswith("/static/"):
                    # 静态资源每次重新验证：ETag 命中只回 304；避免
                    # 新版 app.js 与旧 index.html 之类的混合缓存。裸 /static
                    # 是尾斜杠被 _route_path 归一后的 307/404，与 /api 同口径
                    # 也要带缓存策略
                    if not cache_values:
                        headers_list.append((b"cache-control", b"no-cache"))
                elif status_code in (404, 405) and not cache_values:
                    # 404/405 可被共享缓存启发式缓存（RFC 9111 §4.2.2）：
                    # docs 开关切换、路由变动后旧错误页会滞留，显式不缓存
                    headers_list.append((b"cache-control", b"no-store"))
                elif status_code in (301, 302, 303, 307, 308) and not cache_values:
                    # 非 API / 文档 / 静态路径的补斜杠重定向（如 /metrics/
                    # -> /metrics）：显式不缓存，避免跳转被代理固化
                    headers_list.append((b"cache-control", b"no-store"))
                elif status_code == 416 and not cache_values:
                    # 越界 Range 的 416 由 Starlette 在 FileResponse 内部重建
                    # （PlainTextResponse），丢掉入口页的 no-cache；/static
                    # 的 416 已由上面的静态分支处理
                    headers_list.append((b"cache-control", b"no-cache"))
                # 受管响应头一律以中间件为准：内层（未来新增的路由 / 应用级
                # 中间件 / 异常处理器）若已设置同名头，先去重再追加，避免
                # X-Frame-Options 出现 SAMEORIGIN + DENY 两个冲突值（浏览器
                # 取值不一）或 X-Request-Id 出现两个值
                managed = {key.lower() for key, _ in response_headers}
                managed.add(b"x-request-id")
                headers_list = [
                    (key, value)
                    for key, value in headers_list
                    if key.lower() not in managed
                ]
                message["headers"] = (
                    headers_list
                    + response_headers
                    + [(b"x-request-id", request_id.encode("latin-1"))]
                )
            await send(message)

        # 请求级日志上下文：普通应用日志经 RequestIdLogFilter 自动带上本
        # 请求的 X-Request-ID；finally 复位，避免长连接任务把 ID 泄漏给
        # 同一任务上下文的后续工作（每个请求任务仍各自持有副本）。
        request_id_token = set_request_id(request_id)
        try:
            if host_rejected:
                # DNS rebinding 探测也要进访问日志与指标（否则被白名单挡下的
                # 扫描流量对监控完全不可见），并带齐安全头 / no-store
                body = json.dumps(
                    {
                        "detail": (
                            "Host 不在允许列表（如需通过域名访问，请设置 "
                            "ALIGO_ALLOWED_HOSTS）"
                        )
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                await send_wrapper(
                    {
                        "type": "http.response.start",
                        "status": 400,
                        "headers": [
                            (b"content-type", b"application/json; charset=utf-8"),
                            (b"cache-control", b"no-store"),
                            # 请求体未读即拒绝：与 413 / 415 同口径关闭连接，
                            # 避免 keep-alive 上剩余 body 被无限读取丢弃
                            (b"connection", b"close"),
                        ],
                    }
                )
                await send_wrapper({"type": "http.response.body", "body": body})
                return
            content_length = headers.get(b"content-length", b"")
            if content_length:
                try:
                    body_size = int(content_length)
                except ValueError:
                    body_size = 0
                limit = body_limit_for(route_path)
                if body_size > limit:
                    # 预检发生在读体之前，拿不到 BOM：/api/import 给条件式
                    # 编码提示（UTF-16/32 备份在 CLI 侧可按 2x/4x 恢复）
                    detail = (
                        _import_body_too_large_detail(b"", limit)
                        if route_path == "/api/import"
                        else f"请求体过大（上限 {limit // (1024 * 1024)} MB）"
                    )
                    await send_wrapper(
                        {
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json; charset=utf-8"),
                                # 413 时没有读取请求体：keep-alive 复用会让
                                # 后续请求被当成剩余 body 吞掉（连接卡死）。
                                # 明确关闭连接，客户端重新建连重试
                                (b"connection", b"close"),
                            ],
                        }
                    )
                    await send_wrapper(
                        {
                            "type": "http.response.body",
                            "body": json.dumps(
                                {"detail": detail}, ensure_ascii=False
                            ).encode("utf-8"),
                        }
                    )
                    return
            await self.app(scope, receive, send_wrapper)
        except asyncio.CancelledError:
            # uvicorn 优雅关闭超时 / 客户端中止会在请求任务里注入取消：
            # 这不是服务端故障，按 499 记账并跳过耗时分位（继续向上传播取消）
            if status_code == 0:
                status_code = 499
            logger.debug(
                "请求被取消 [%s] %s", request_id, _safe_log_text(path)[:200]
            )
            raise
        except ClientDisconnect:
            # 客户端中途断开（上传被取消 / 断网）：服务器没发出任何响应，
            # 不能记为 500（会让错误率与耗时分位失真）
            status_code = 499
            logger.debug(
                "客户端已断开 [%s] %s", request_id, _safe_log_text(path)[:200]
            )
        except Exception as exc:  # noqa: BLE001 - 兜底：未处理异常也要带上安全头与请求 ID
            # 不能 logger.exception：Formatter 会从未脱敏的异常对象重新格式化
            # message + traceback，网关回显的 API Key / DSN 会绕开脱敏
            logger.error(
                "未处理的请求异常 [%s] %s: %s",
                request_id,
                _safe_log_text(path)[:200],
                _redacted_exc_log_text(exc),
            )
            if response_started:
                # 响应已开始（如流式输出中断），无法再补发 500，交由服务器
                # 断开连接。不能裸 raise：Starlette 的 ServerErrorMiddleware
                # 会原样再抛，uvicorn 的 exc_info 会把未脱敏 traceback 再写
                # 一遍（与上面不用 logger.exception 同理）。脱敏后的完整
                # traceback 已在上面记录，这里只保留不含原文的占位异常
                raise RuntimeError(
                    f"响应已开始后发生未处理异常（请求 ID：{request_id}）"
                ) from None
            try:
                await send_wrapper(
                    {
                        "type": "http.response.start",
                        "status": 500,
                        "headers": [(b"content-type", b"application/json; charset=utf-8")],
                    }
                )
                await send_wrapper(
                    {
                        "type": "http.response.body",
                        "body": json.dumps(
                            {"detail": f"服务器内部错误，请稍后重试（请求 ID：{request_id}）"},
                            ensure_ascii=False,
                        ).encode("utf-8"),
                    }
                )
            except Exception:  # noqa: BLE001 - 客户端可能已断开
                raise exc from None
        finally:
            # 流式断连（200 头已发出、任一终态未送达）：线上状态保持 200，
            # 日志 / 指标按 499 记账以便区分「完整送达」与「断连半截流」；
            # 响应体自身抛错（服务端流内异常）按 500 记账——不能把流内 bug
            # 伪装成客户端中止，否则 5xx 错误率与告警看不到真实故障
            state_obj = scope.get("state") or {}
            stream_failed = status_code == 200 and bool(
                state_obj.get("aligo_stream_failed")
            )
            account_status = status_code
            if stream_failed:
                account_status = 500
            elif status_code == 200 and bool(state_obj.get("aligo_stream_aborted")):
                account_status = 499
            # 被 Host 白名单拒绝的请求无论打哪个路径都要可观测（DNS rebinding
            # 扫描常直接探测 /），其余非 /api 路径保持不记访问日志
            if _is_api_path(route_path) or host_rejected:
                elapsed_ms = (time.perf_counter() - started) * 1000
                logger.info(
                    "%s",
                    format_access_log(
                        scope.get("method", ""),
                        path,
                        account_status,
                        elapsed_ms,
                        request_id,
                    ),
                )
                # 指标用路由模板（/api/sessions/{session_id}）而不是原始路径：
                # 会话 ID 等动态段不会撑爆基数，未匹配的 404 统一归入 __unmatched__
                route = scope.get("route")
                metric_path = getattr(route, "path", None) or _UNMATCHED_METRIC_PATH
                if getattr(route, "path", None) is None:
                    if host_rejected:
                        metric_path = "__host_rejected__"
                    elif status_code in (413, 307, 308):
                        # 路由前 413 与尾斜杠 307/308 重定向都没有 route：
                        # 按已知接口归一标签（重定向目标是真实路由）
                        metric_path = _metric_path_before_route(route_path)
                REQUEST_METRICS.record(
                    scope.get("method", ""),
                    metric_path,
                    account_status,
                    elapsed_ms,
                    # SSE 长连接 / 客户端中止（499）的持续时间不能计入延迟分位；
                    # 流式路由上的路由前拒绝（307/308/413/429/503）不是长连接：
                    # 只有 2xx 才算真正进入流式输出（3xx 是尾斜杠重定向）。
                    # 导出流（_ExportLeaseResponse）同理：elapsed 包含客户端
                    # 下载速度，慢链路一次大导出就能把 avg / max 永久抬高。
                    streaming=(
                        account_status == 499
                        or stream_failed
                        or bool(state_obj.get("aligo_export_stream"))
                        or (
                            metric_path == "/api/chat/stream"
                            and account_status < 300
                        )
                    ),
                    # 不受限流、可被扫描无限次触发的协议级响应只计请求数，
                    # 不能替换延迟样本窗口（否则 P95 被亚毫秒探测稀释到
                    # 近 0）：Host 拒绝、未匹配 404、路由前 307/308/413
                    # （route 为 None）以及部分匹配的 405（端点未执行）。
                    # 408 同理：读请求体超时发生在端点执行与鉴权 / 限流之前，
                    # 零写入，客户端声明 Content-Length 后挂起即可注入 60s
                    # （导入 300s）耗时样本并永久钉住 max。
                    count_only=(
                        route is None
                        or account_status == 405
                        or account_status == 408
                        or metric_path == "__host_rejected__"
                        or metric_path == _UNMATCHED_METRIC_PATH
                    ),
                )
            reset_request_id(request_id_token)


class _BodyTooLarge(Exception):
    """请求体超过上限的内部信号（由 BodySizeLimitMiddleware 转换为 413）。"""


class _BodyReadTimeout(Exception):
    """读请求体超时的内部信号（由 BodySizeLimitMiddleware 转换为 408）。"""


class BodySizeLimitMiddleware:
    """按实际读取字节数限制请求体大小。

    ``RequestContextMiddleware`` 只检查 ``Content-Length``；分块传输
    （``Transfer-Encoding: chunked``）或 HTTP/2 请求没有该头，若不在这里
    按实际读取量截断，超大请求体会被完整读入内存，绕过 2 MB 上限。
    HTTP/2 禁止 Transfer-Encoding 且 Content-Length 可选，不能把「缺少
    framing 头」当成「没有 body」：h2 请求一律走逐字节计数分支。
    """

    def __init__(self, app: Any, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        received = 0
        body_prefix = b""
        exceeded = False
        timed_out = False
        sent_rejection = False
        # 响应是否已开始：流式响应（导出 / SSE）开始后 receive() 由框架用于
        # 监听断连，不能再套读体截止，也不能在已发出的响应头上补发 408/413
        response_started = False
        route_path = _route_path(scope)
        limit = body_limit_for(route_path, self.max_bytes)
        # 请求是否声明了 body：没有 body 的请求（GET / HEAD / Content-Length: 0）
        # 不存在读体问题——尤其不能给读体套超时，事件循环在流式响应期间也会
        # 反复调用 receive() 等待 http.disconnect。
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        content_length = headers.get(b"content-length") or b""
        declared_body = (
            # HTTP/2 请求合法地可以没有 Content-Length / Transfer-Encoding，
            # 只以 DATA 帧送 body：按「无 framing 头 = 无 body」放行会让
            # 2MB / 64MB 上限与读体时限整体失效
            str(scope.get("http_version", "")).startswith("2")
            or bool(headers.get(b"transfer-encoding"))
            or content_length.strip() not in (b"", b"0")
        )
        body_complete = not declared_body
        # /api/import 有端点级的 300 秒读体预算（大备份慢上行）；其余接口用
        # 较短的统一时限，避免慢速上传无限期占用连接与任务
        read_timeout = (
            None if route_path == "/api/import" else BODY_READ_TIMEOUT_SEC
        )
        read_deadline = time.monotonic() + (read_timeout or 0.0)

        async def send_rejection(status: int, detail: str) -> None:
            nonlocal sent_rejection, response_started
            if sent_rejection:
                return
            sent_rejection = True
            response_started = True
            body = json.dumps({"detail": detail}, ensure_ascii=False).encode(
                "utf-8"
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": status,
                    "headers": [
                        (b"content-type", b"application/json; charset=utf-8"),
                        # 分块流在中止处停止读取：keep-alive 复用会让剩余的
                        # 请求体被当成后续请求解析（或触发 uvicorn 协议错误），
                        # 关闭连接让客户端重新建连
                        (b"connection", b"close"),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})

        async def limited_receive() -> dict[str, Any]:
            nonlocal received, exceeded, timed_out, body_complete, body_prefix
            if body_complete:
                return await receive()
            if response_started:
                # 已开始响应：receive() 是框架的断连监听，超时异常会取消
                # 正在发送的流且无法撤回已发出的响应头
                return await receive()
            # 读体超时与字节计数必须解耦：/api/import 不套读体超时
            # （端点自带 300 秒预算），但它的 64MB 上限同样只能靠这里的
            # 实际读取量截断——分块传输没有 Content-Length，中间件若在
            # 这一分支早退，任意大小的请求体都会被完整读入。
            if read_timeout is None:
                message = await receive()
            else:
                remaining = read_deadline - time.monotonic()
                if remaining <= 0:
                    if response_started:
                        return await receive()
                    timed_out = True
                    raise _BodyReadTimeout()
                try:
                    message = await asyncio.wait_for(receive(), remaining)
                except asyncio.TimeoutError:
                    if response_started:
                        # 截止触发的同一时刻响应头已经发出：按断连监听透传
                        return await receive()
                    timed_out = True
                    raise _BodyReadTimeout() from None
            if message.get("type") == "http.request":
                chunk = message.get("body") or b""
                if len(body_prefix) < 4:
                    # 只保留前 4 字节用于识别 UTF-16/32 BOM（413 文案）
                    body_prefix = (body_prefix + chunk)[:4]
                received += len(chunk)
                if received > limit:
                    exceeded = True
                    raise _BodyTooLarge()
                if not message.get("more_body"):
                    body_complete = True
            elif message.get("type") == "http.disconnect":
                body_complete = True
            return message

        async def limited_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if exceeded:
                # 应用可能在捕获异常后照常发送 500 / 200，甚至忽略异常继续
                # 输出；统一改写为 413，并丢弃其响应体。响应头已发出时无法
                # 改写（补发第二个 response.start 会触发 ASGI 协议错误）
                if message.get("type") == "http.response.start":
                    if not response_started:
                        detail = (
                            _import_body_too_large_detail(body_prefix, limit)
                            if route_path == "/api/import"
                            else f"请求体过大（上限 {limit // (1024 * 1024)} MB）"
                        )
                        await send_rejection(413, detail)
                elif message.get("type") not in (
                    "http.response.body",
                    "http.response.trailers",
                ):
                    await send(message)
                return
            if timed_out:
                if message.get("type") == "http.response.start":
                    if not response_started:
                        await send_rejection(408, "请求体读取超时，请重试")
                elif message.get("type") not in (
                    "http.response.body",
                    "http.response.trailers",
                ):
                    await send(message)
                return
            if message.get("type") == "http.response.start":
                response_started = True
            if (
                message.get("type") == "http.response.start"
                and not body_complete
            ):
                # 未读尽请求体就响应（Host 拒绝、405/404、尾斜杠 307 等路由前
                # 响应）：keep-alive 连接上剩余 body 会被服务器无限读取丢弃；
                # 与 413 / 415 同口径，明确关闭连接（已带 close 的不重复追加）
                headers = list(message.get("headers") or [])
                if not any(
                    key.lower() == b"connection" for key, _ in headers
                ):
                    headers.append((b"connection", b"close"))
                message = dict(message)
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, limited_receive, limited_send)
        except (_BodyTooLarge, _BodyReadTimeout):
            pass
        # 应用吞掉异常且没有发出任何响应时，在这里补发拒绝响应；响应头
        # 已发出时无法补发（第二个 response.start 是 ASGI 协议错误）
        if exceeded and not response_started:
            detail = (
                _import_body_too_large_detail(body_prefix, limit)
                if route_path == "/api/import"
                else f"请求体过大（上限 {limit // (1024 * 1024)} MB）"
            )
            await send_rejection(413, detail)
        elif timed_out and not response_started:
            await send_rejection(408, "请求体读取超时，请重试")


def _accepts_gzip(accept_encoding: str) -> bool:
    """按 RFC 9110 §12.5.3 解析 Accept-Encoding，判断 gzip 是否可接受。

    Starlette ``GZipMiddleware`` 只做大小写敏感的子串判断：``gzip;q=0``
    （显式拒绝）会被压缩、``GZIP``（合法写法）反而不压缩。这里按语法
    解析：编码名大小写不敏感，``q=0`` 表示不可接受，``*`` 通配未显式
    列出的编码；缺失 / 全无匹配视为只接受 identity。
    """
    explicit: float | None = None
    wildcard: float | None = None
    for part in str(accept_encoding or "").split(","):
        token, _, params = part.strip().partition(";")
        coding = token.strip().lower()
        if not coding:
            continue
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.partition("=")
            if name.strip().lower() != "q":
                continue
            try:
                quality = float(value.strip())
            except ValueError:
                quality = 0.0
            quality = min(max(quality, 0.0), 1.0)
        if coding in ("gzip", "x-gzip"):
            explicit = quality
        elif coding == "*":
            wildcard = quality
    if explicit is not None:
        return explicit > 0
    if wildcard is not None:
        return wildcard > 0
    return False


class SelectiveGZipMiddleware:
    """对除 SSE 流以外的响应启用 gzip。

    SSE 需要逐事件即时送达，压缩会引入缓冲并破坏实时进度，因此按路径排除。
    Accept-Encoding 显式拒绝 gzip（``gzip;q=0``、``identity``、缺失）时
    直接走未压缩路径，但仍经过 ``GZipMiddleware`` 以便保留
    ``Vary: Accept-Encoding``（缓存代理按它区分编码）。

    出口统一补 ``Vary: Accept-Encoding``（含 304 / HEAD / 小响应），并让
    HEAD 不再报与同 Accept-Encoding 的 GET 不一致的 identity
    ``Content-Length``。
    """

    def __init__(self, app: Any, minimum_size: int = 1024) -> None:
        self.app = app
        self.minimum_size = minimum_size
        # Starlette 默认 compresslevel=9，且只有 ≥128KiB 的整块 body 才交给
        # anyio 线程；FileResponse 按 64KiB 分块流式发送，443KB 的 app.js
        # 每次请求都在事件循环里做 7 次 level-9 压缩（实测约 24ms），未鉴权
        # 的 /static/app.js?x=<随机> 请求即可持续占用事件循环。降到 level 6
        # 并把线程阈值降到 32KiB，分块压缩移出事件循环；旧版 Starlette
        # 没有 thread_minimum_size 参数时保持默认，不影响压缩语义。
        gzip_kwargs: dict[str, Any] = {
            "minimum_size": minimum_size,
            "compresslevel": 6,
        }
        if "thread_minimum_size" in inspect.signature(GZipMiddleware).parameters:
            gzip_kwargs["thread_minimum_size"] = 32 * 1024
        self.compressed_app = GZipMiddleware(app, **gzip_kwargs)

    @staticmethod
    def _header_value(headers: list[tuple[bytes, bytes]], name: bytes) -> bytes:
        for key, value in headers:
            if key.lower() == name:
                return value
        return b""

    @staticmethod
    def _weaken_etag(headers: list[tuple[bytes, bytes]]) -> list[tuple[bytes, bytes]]:
        """把强 ETag 改成弱验证器（只改一次，已是 W/ 的保持原样）。"""
        updated: list[tuple[bytes, bytes]] = []
        for key, value in headers:
            if key.lower() == b"etag" and not value.strip().startswith(b"W/"):
                updated.append((key, b"W/" + value))
            else:
                updated.append((key, value))
        return updated

    @classmethod
    def _gzip_variant_headers(
        cls, headers: list[tuple[bytes, bytes]]
    ) -> list[tuple[bytes, bytes]]:
        """gzip 表示的验证器与 Range 元数据。

        gzip 与 identity 是同一资源的两个字节级表示：同一强 ETag 同时命名
        两者违反 RFC 9110 §8.8.1；Accept-Ranges / Last-Modified 又会让
        If-Range 通过校验后拿到 identity 分片（Starlette 对 206 从不压缩），
        按 gzip 偏移拼接会得到静默损坏的文件。弱 ETag 与 If-Range 的强比较
        不匹配，续传安全退化为完整 200；If-None-Match 的弱比较不受影响。
        """
        filtered = [
            (key, value)
            for key, value in headers
            if key.lower() not in (b"accept-ranges", b"last-modified")
        ]
        return cls._weaken_etag(filtered)

    def _would_compress(
        self, headers: list[tuple[bytes, bytes]]
    ) -> bool:
        """与 Starlette GZipResponder 同口径预测 200 响应是否会被压缩。"""
        media_type = (
            self._header_value(headers, b"content-type")
            .split(b";", 1)[0]
            .strip()
            .lower()
            .decode("latin-1")
        )
        media_types = {media_type, media_type.partition("/")[0] + "/*"}
        if not media_types.isdisjoint(DEFAULT_EXCLUDED_CONTENT_TYPES):
            return False
        try:
            length_value = int(
                self._header_value(headers, b"content-length").strip()
            )
        except (TypeError, ValueError):
            return False
        return length_value >= self.minimum_size

    def _encoding_response_start(
        self,
        message: dict[str, Any],
        canonical: bytes,
        method: str,
        paths_end: bool,
    ) -> dict[str, Any]:
        """给 response.start 补 Vary，并修正编码相关的验证器 / 长度元数据。

        Starlette 的 GZipResponder 只在真正压缩 body 时补 ``Vary``；304 /
        HEAD / 小于阈值的响应走未压缩分支，不会带该头（RFC 9110 §15.4.5
        要求 304 生成 200 本会发送的 Vary）。HEAD 与 GET 共用 ETag 时，
        FileResponse 还会报 identity 原始长度；GET 在同样协商下会压缩，
        RFC 9110 §8.6 禁止 HEAD 声称不同的 Content-Length，这里按 GET 口径
        改写：压缩表示改用弱 ETag 并去掉 Range 元数据，HEAD 的
        Content-Length 省略但补上与 GET 一致的 Content-Encoding。
        """
        headers = list(message.get("headers") or [])
        vary_index = None
        for index, (key, value) in enumerate(headers):
            if key.lower() != b"vary":
                continue
            vary_index = index
            if b"accept-encoding" not in value.lower():
                headers[index] = (key, value + b", Accept-Encoding")
        if vary_index is None:
            headers.append((b"vary", b"Accept-Encoding"))
        try:
            status = int(message.get("status") or 200)
        except (TypeError, ValueError):
            status = 200
        has_encoding = bool(self._header_value(headers, b"content-encoding"))
        # HEAD 的 body 为空，GZipResponder 永远走未压缩分支；按 GET 的实际
        # 策略预判。pathsend 扩展下 GET 完全不经过压缩，不能预判。
        head_would_compress = (
            method == "HEAD"
            and canonical == b"gzip"
            and status == 200
            and not has_encoding
            and not paths_end
            and self._would_compress(headers)
        )
        if has_encoding or head_would_compress:
            headers = self._gzip_variant_headers(headers)
        elif status == 304 and canonical == b"gzip":
            # 304 没有 body / content-type，无法判断大小；统一弱化，客户端
            # 拿 W/ 标签重验证时 StaticFiles 会剥掉 W/ 再比较，仍能命中。
            headers = self._weaken_etag(headers)
        if head_would_compress:
            # GET 在同样协商下会压缩（或分块传输）：HEAD 不得报 identity
            # 原始长度，并应带与 GET 相同的 Content-Encoding
            headers = [
                (key, value)
                for key, value in headers
                if key.lower() != b"content-length"
            ]
            headers.append((b"content-encoding", b"gzip"))
        updated = dict(message)
        updated["headers"] = headers
        return updated

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.compressed_app(scope, receive, send)
            return
        if _route_path(scope) == "/api/chat/stream":
            await self.app(scope, receive, send)
            return
        encodings = ",".join(
            value.decode("latin-1")
            for key, value in scope.get("headers") or []
            if key.lower() == b"accept-encoding"
        )
        # 统一改写成规范的小写 gzip / identity：Starlette 的子串判断大小写
        # 敏感（GZIP 不压缩、gzip;q=0 却压缩），语义已在上方按 RFC 解析。
        # 原地改写 scope（不能复制）：外层 RequestContextMiddleware 依赖
        # 路由对同一 scope 写入的 scope["route"] 计算指标路径，复制会让
        # 指标全部退化为 __unmatched__。
        canonical = b"gzip" if _accepts_gzip(encodings) else b"identity"
        scope["headers"] = [
            (key, value)
            for key, value in scope.get("headers") or []
            if key.lower() != b"accept-encoding"
        ] + [(b"accept-encoding", canonical)]
        method = str(scope.get("method") or "").upper()
        # pathsend 扩展下 GZipResponder 直接透传文件发送、不会压缩：
        # HEAD 的压缩预判必须与此一致，否则声称 gzip 而 GET 实际 identity。
        paths_end = "http.response.pathsend" in (scope.get("extensions") or {})

        async def send_with_encoding_headers(message: Any) -> None:
            if message.get("type") == "http.response.start":
                message = self._encoding_response_start(
                    message, canonical, method, paths_end
                )
            await send(message)

        await self.compressed_app(scope, receive, send_with_encoding_headers)


def _http_date(value: str) -> datetime | None:
    """解析 HTTP-date；非法值返回 None（比较条件时按“不知道”处理）。"""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _etag_strong_match(header_value: str, current_etag: str) -> bool:
    """If-Match 的强比较（RFC 9110 §13.1.1）：弱标签永不匹配，* 匹配现存表示。"""
    value = header_value.strip()
    if value == "*":
        return True
    current = current_etag.strip()
    if not current or current.startswith("W/"):
        return False
    return any(
        tag.strip() == current and not tag.strip().startswith("W/")
        for tag in value.split(",")
        if tag.strip()
    )


def _precondition_failed(
    response_headers: Any, request_headers: Any
) -> bool:
    """If-Match / If-Unmodified-Since 是否失败（RFC 9110 §13.1.1 / §13.1.4）。

    StaticFiles 与入口页只评估 If-None-Match / If-Modified-Since；
    If-Match 存在时按 §13.2.2 不再评估 If-Unmodified-Since。
    """
    if_match = request_headers.get("if-match")
    if if_match is not None:
        return not _etag_strong_match(if_match, response_headers.get("etag", ""))
    unmodified_since = request_headers.get("if-unmodified-since")
    if unmodified_since:
        since = _http_date(unmodified_since)
        last = _http_date(response_headers.get("last-modified", ""))
        if since is not None and last is not None and last > since:
            return True
    return False


class _ConditionalFileResponse(FileResponse):
    """入口页 / 静态文件的 FileResponse：收紧 If-Range 与畸形 Range 语义。

    - If-Range 只接受强实体标签：Last-Modified 只有秒级精度（RFC 9110
      §8.8.2.2 视其为弱验证器），同一秒内替换文件后按日期续传会拼出
      旧/新混合文件。
    - 不理解的 range 单位 MUST 忽略（RFC 9110 §14.2），畸形 ranges 也按
      无 Range 处理回完整 200；语法合法但不可满足（越界）仍由基类回 416。
    """

    def _should_use_range(self, http_if_range: str) -> bool:
        etag = self.headers.get("etag", "")
        return bool(etag) and http_if_range == etag and etag.startswith('"')

    @classmethod
    def _parse_range_header(
        cls, http_range: str, file_size: int
    ) -> list[tuple[int, int]]:
        try:
            return super()._parse_range_header(http_range, file_size)
        except MalformedRangeHeader:
            return []


# Web 静态资源的标准 MIME 不交给平台 mimetypes：Windows 的 mimetypes.init()
# 会读取注册表 HKCR\.<ext>\Content Type 并覆盖内置映射，某些编辑器 / SDK 会把
# .js 写成 text/plain；叠加全局 nosniff 后浏览器会拒绝执行整页脚本。显式
# 钉住四种前端资源，未知后缀仍回退 guess_type / octet-stream。
_WEB_MEDIA_TYPES = {
    ".html": "text/html",
    ".css": "text/css",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
}


def _web_media_type(path: Any) -> str | None:
    return _WEB_MEDIA_TYPES.get(Path(path).suffix.lower())


class _ConditionalStaticFiles(StaticFiles):
    """静态文件服务：保留 ETag/304 契约，并评估 If-Match / If-Unmodified-Since。"""

    def file_response(
        self,
        full_path: Any,
        stat_result: os.stat_result,
        scope: Any,
        status_code: int = 200,
    ) -> Response:
        request_headers = Headers(scope=scope)
        response = _ConditionalFileResponse(
            full_path,
            status_code=status_code,
            stat_result=stat_result,
            media_type=_web_media_type(full_path),
        )
        if _precondition_failed(response.headers, request_headers):
            return Response(status_code=412)
        if self.is_not_modified(response.headers, request_headers):
            return NotModifiedResponse(response.headers)
        return response


def _text_write_problem(value: object, depth: int = 0) -> str | None:
    """实时写入路径的文本校验（与备份恢复 utils/user_import 同一口径）。

    PostgreSQL 的 text 列拒绝 NUL（0x00），JSONB 里的 ``\\u0000`` 也会被拒，
    孤立代理项在 UTF-8 写盘时编码失败——两后端行为分叉且都不可恢复，
    在入口按 422 拒绝比写库后永久失败便宜。
    """
    if depth > 16:
        return "嵌套过深"
    if isinstance(value, float):
        # 非有限数写进 JSONB 会被 PostgreSQL 确定性拒绝、JSON 后端写出
        # 非标准文件：与 PUT /api/preferences 的既有护栏保持一致
        if not math.isfinite(value):
            return "包含非有限数（NaN / Infinity）"
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        # 超过 2^53-1 的整数经浏览器 JSON.parse 会舍入（或变成 Infinity）：
        # 面板行内编辑回传的 expect 与库内精确值恒不相等，永久 409
        if abs(value) > JSON_SAFE_INT_MAX:
            return "包含超出安全表示范围的整数（绝对值大于 2^53-1）"
        return None
    if isinstance(value, str):
        if "\x00" in value:
            return "包含 NUL 字符"
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return "包含无法编码的字符（孤立代理项）"
        return None
    if isinstance(value, (list, tuple)):
        for item in value:
            problem = _text_write_problem(item, depth + 1)
            if problem:
                return problem
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            problem = _text_write_problem(str(key), depth + 1) or _text_write_problem(
                item, depth + 1
            )
            if problem:
                return problem
    return None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    # 必须显式给用户：缺省回退固定账号会让省略字段的不同客户端共读写同一
    # 份记忆（偏好 / 历史摘要进对方上下文、幂等键跨客户端回放）。其余数据
    # 接口同样是必填（缺省 422）。
    user_id: str = Field(pattern=_ID_PATTERN)
    session_id: str | None = Field(default=None, pattern=_ID_PATTERN)
    # 客户端生成的回合标识：写入助手消息的 _meta，停止 / 断网后的前端
    # 对账用它精确判断这一轮是否已落库（文本比较会把重复提问误判成已保存）
    client_turn_id: str | None = Field(default=None, pattern=_ID_PATTERN)
    # 幂等键（v2.0）：同一用户 + 同一会话 + 同一键的重复提交直接返回上次
    # 成功响应，不重复执行 Agent / 写记忆。前端网络重试时携带。
    idempotency_key: str | None = Field(default=None, max_length=200)
    # 浏览器时区（IANA 名称）：提示词里的「今天 / 明天」按该时区解释，
    # 否则容器 UTC 部署时东八区用户的相对日期整体早一天。非法 / 未知
    # 时区回退服务器本地（与 /api/status、行程导入同一口径，不 422）。
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("session_id")
    @classmethod
    def _session_id_not_reserved(cls, value: str | None) -> str | None:
        # /api/sessions/export 是静态路由，名为 export 的会话永远打不开
        if value in _RESERVED_SESSION_IDS:
            raise ValueError(f"session_id 不能使用保留字 {value}")
        return value

    @field_validator("user_id")
    @classmethod
    def _user_id_not_reserved(cls, value: str) -> str:
        # 对话入口经 ConversationRuntime 直接创建长期记忆、不走
        # _open_long_term 的守卫：Windows 设备保留名会拼成记忆库文件名
        # （NUL.json 指向设备），在这里按同一口径拒绝
        if not is_valid_web_id(value):
            raise ValueError("user_id 不能使用设备保留名")
        return value

    @field_validator("message")
    @classmethod
    def _message_not_blank(cls, value: str) -> str:
        # min_length 在 strip 之前校验，"   " 会通过并浪费一次 LLM 调用；
        # 仅零宽 / 控制字符的消息同样不可见，一并按空消息拒绝
        if not has_visible_content(value):
            raise ValueError("消息不能为空")
        problem = _text_write_problem(value)
        if problem:
            raise ValueError(f"消息{problem}")
        return value


# 偏好值可以是任意 JSON（与 /api/status 回显、备份恢复落库的形状一致）：
# 历史上导入 / 模型写入过对象、数值列表等，面板未修改直接保存不能 422。
# 具体约束（文本可写、非有限数、序列化大小上限）在 PreferencePayload 的
# 校验器里执行。
_PREFERENCE_VALUE_MAX_JSON = 10000


_KnowledgeMetaKey = Annotated[str, Field(max_length=METADATA_KEY_MAX_CHARS)]
_KnowledgeMetaValue = Annotated[str, Field(max_length=METADATA_VALUE_MAX_CHARS)]
# 更新 / 乐观并发快照只做精确比较与回传，不落库：历史遗留的超长分类 /
# 元数据（旧 CLI / 导入写入）必须能原样提交，否则该片段在面板上永远 422、
# 只能删除重建。是否允许落库由 knowledge_admin 按「库内既有键值」判断
_KnowledgeMetaSnapshotKey = Annotated[str, Field(max_length=8192)]
_KnowledgeMetaSnapshotValue = Annotated[str, Field(max_length=8192)]


class KnowledgeDocumentPayload(BaseModel):
    """新增知识片段（记忆面板维护入口）。"""

    content: str = Field(min_length=1, max_length=2000)
    # 限制键数 / 键值长度：metadata 原样写入向量库并在列表接口返回，
    # 不放任超大对象拖垮后续读取。省略时为 None：更新接口据此沿用库中
    # 现有元数据（与 CLI kb-update 一致），新增接口按「无元数据」处理
    metadata: dict[_KnowledgeMetaKey, _KnowledgeMetaValue] | None = Field(
        default=None, max_length=10
    )

    @field_validator("content")
    @classmethod
    def _content_is_writable(cls, value: str) -> str:
        """NUL / 孤立代理项在写库（JSON 导出剔除 / UTF-8 编码）时才炸。"""
        problem = _text_write_problem(value)
        if problem:
            raise ValueError(f"知识内容{problem}")
        return value

    @field_validator("metadata")
    @classmethod
    def _metadata_is_writable(cls, value: object) -> object:
        problem = _text_write_problem(value)
        if problem:
            raise ValueError(f"元数据{problem}")
        return value


class KnowledgeUpdatePayload(KnowledgeDocumentPayload):
    """更新知识片段：支持整份文档（整组）编辑后按 400 字重新拆分。"""

    # 文档大小上限 20000 字（分片长度之和）；回填的拼接文本含分片间分隔符，
    # 上限略高（JOINED_MAX_CHARS），面板按 size 字段判断是否可编辑
    content: str = Field(min_length=1, max_length=JOINED_MAX_CHARS)
    # 更新不在这里限键数：历史遗留的 >10 用户键记录（#553 之前旧 CLI 可
    # 写出）必须能原样保存 / 编辑，否则面板永久 422。键数由
    # knowledge_admin 按「库内已有键集合」判断：保留旧键放行、新增键超限
    # 仍拒绝；新增接口（POST）保持严格的 10 键上限
    metadata: dict[_KnowledgeMetaSnapshotKey, _KnowledgeMetaSnapshotValue] | None = None
    # 乐观并发：面板进入编辑时载入的正文 / 分片快照。服务端写锁内比对，
    # 不一致返回 409——并发编辑不会静默覆盖对方修改或删掉未见过的分片
    expect: str | None = Field(default=None, max_length=JOINED_MAX_CHARS)
    expect_parts: int | None = Field(default=None, ge=1, le=100000)
    expect_group: str | None = Field(default=None, max_length=200)
    # 元数据轴的乐观并发快照：另一会话只改分类 / 标题时同样返回 409
    expect_metadata: dict[
        _KnowledgeMetaSnapshotKey, _KnowledgeMetaSnapshotValue
    ] | None = None

    @field_validator("metadata", "expect_metadata", mode="before")
    @classmethod
    def _drop_derived_chunk_keys(cls, value: object) -> object:
        """丢弃回传的内部元数据键（part/parts/group、user_edited 等）。

        面板整份编辑会把读到的完整 metadata 原样提交；这些键由服务端维护，
        不占用户的 10 键额度，先丢弃再校验，避免 10 用户键的记录被服务端
        追加 user_edited 后（11 键）面板每次保存都 422。
        """
        if isinstance(value, dict):
            return {
                key: item
                for key, item in value.items()
                if key not in _INTERNAL_META_KEYS
            }
        return value


class KnowledgeImportPayload(BaseModel):
    """批量导入知识片段（单次最多 20000 条）。

    面板按 200 条分批；多分片文档的 group 必须整组落在同一批，因此单批
    上限放宽到 20000（单组可有数百片，例如按 FAQ 小节切分的长文档）。
    请求体仍受 2 MB 上限约束。条目放宽为任意 JSON 值：非对象 / 空内容 /
    超长字段由 import_documents 统一跳过或截断，避免一条不合规就让整个
    备份无法恢复（与 CLI 行为一致）。
    """

    documents: list[Any] = Field(min_length=1, max_length=20000)


class KnowledgeImportPreviewPayload(BaseModel):
    """预览导入（不写库）：可一次提交整个备份文件，条目规则与导入一致。"""

    documents: list[Any] = Field(min_length=1, max_length=20000)


class KnowledgeDedupePayload(BaseModel):
    """重复片段清理请求。

    ``dry_run`` 默认 True（只预览）。必须走 JSON body 而不是 URL 参数：
    跨站表单发不出 application/json（会先触发 CORS 预检并被拒绝），
    破坏性接口不能被第三方页面用无预检的简单 POST 触发。
    """

    dry_run: bool = True


class PreferencePayload(BaseModel):
    user_id: str = Field(pattern=_ID_PATTERN)
    # 任意 JSON：与 /api/status 能回显、备份恢复能落库的形状一致（对象 /
    # 数值列表 / 长文本），面板对存量值「未修改直接保存」不能 422
    value: Any
    # 追加语义（仅列表型偏好使用）：服务端在偏好类型锁内重新读取并合并，
    # 面板不再拿可能陈旧的 /api/status 快照在浏览器侧合并后整值覆盖
    append: bool = False
    # 打开编辑时的值快照（乐观并发）：服务端在写锁内比对当前值，不一致
    # 返回 409。None 表示不校验（存量偏好值不可能是 None，未携带的旧
    # 客户端保持整值替换语义）
    expect: Any = None

    @field_validator("value")
    @classmethod
    def _value_is_writable(cls, value: object) -> object:
        problem = _text_write_problem(value)
        if problem:
            raise ValueError(f"偏好值{problem}")
        try:
            size = len(
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            )
        except (TypeError, ValueError) as exc:
            raise ValueError("偏好值不是可序列化的 JSON") from exc
        if size > _PREFERENCE_VALUE_MAX_JSON:
            raise ValueError(
                f"偏好值过大（序列化后超过 {_PREFERENCE_VALUE_MAX_JSON} 字符）"
            )
        return value


class LastTurnPayload(BaseModel):
    """删除最后一轮的请求体（POST 形式，长提问的 expect 不再受查询串上限）。"""

    user_id: str = Field(pattern=_ID_PATTERN)
    expect: str | None = Field(default=None, max_length=200000)
    # 本轮唯一标识（助手消息 _meta.client_turn_id）：带它时只有「最后一轮
    # 确实是这一轮」才删除，另一标签页 / CLI 并发追加同文提问时不会误删
    turn_id: str | None = Field(default=None, max_length=64)
    # 回退操作幂等令牌（客户端为一次编辑 / 重新生成生成）：响应丢失后的
    # 重试回放首次结果，而不是按同文 expect 再删上一轮（连续同文提问时
    # 会把更早的一对问答一并删掉）
    rollback_id: str | None = Field(default=None, max_length=64)


_DATE_PATTERN = r"^\d{4}-\d{2}-\d{2}$"


def _strict_today(value: str | None) -> date | None:
    """``today`` 查询参数按严格 ISO 日期解析。

    pydantic 的宽松日期解析会把字符串 "0" 当成 1970-01-01 并返回 200，
    状态筛选 / 概览 / 导出按错误日期计算且没有任何提示；这里只接受
    ``YYYY-MM-DD``（日历非法值在 fromisoformat 处同样 422）。
    """
    if value is None:
        return None
    if not re.fullmatch(_DATE_PATTERN, value):
        raise ValueError("today 应为 YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("today 应为有效日期") from exc


_StrictTodayQuery = Annotated[date | None, BeforeValidator(_strict_today)]


class TripPayload(BaseModel):
    """手动添加行程（记忆面板入口）。"""

    user_id: str = Field(pattern=_ID_PATTERN)
    origin: str = Field(default="", max_length=100)
    destination: str = Field(min_length=1, max_length=100)
    start_date: str = Field(pattern=_DATE_PATTERN)
    end_date: str | None = Field(default=None, pattern=_DATE_PATTERN)
    # None = 未显式提供（新行程落默认「出差」，命中既有行程时保留原目的）；
    # 显式空串与省略同义。不能再用「出差」默认值：重复提交同一行程时会把
    # 用户改过的目的重置成模板值（CLI / 对话路径在未提供时不写 purpose）
    purpose: str | None = Field(default=None, max_length=100)

    @field_validator("destination", "origin", "purpose", mode="before")
    @classmethod
    def _strip_before_length(cls, value: Any) -> Any:
        # 与 CLI / 导入同一计量对象：先去首尾空白再按码点判 100 字上限。
        # 否则「空白填充 + 100 字有效内容」会被 max_length 拒绝，而落库
        # 本来也会 strip，校验对象与保存对象不一致
        return value.strip() if isinstance(value, str) else value

    @field_validator("origin", mode="before")
    @classmethod
    def _origin_none_as_empty(cls, value: Any) -> Any:
        # 可选文本字段的显式 null 是「未提供」的常见 JSON 写法（PUT 的
        # origin:null 也按清空接受）：新增接口与省略 / 空串同口径落 ""，
        # 不能因为 origin 声明为 str 就 422——同一模型的 purpose:null 已被
        # 接受，且 GET 回来 origin:null 的记录会无法原样 POST 回去
        return "" if value is None else value

    @field_validator("destination")
    @classmethod
    def _destination_not_blank(cls, value: str) -> str:
        # 纯空白与仅不可见字符都通过 min_length；去重按空目的地跳过，
        # 会不断产生重复记录，统计里还会出现「有行程无城市」
        cleaned = value.strip()
        if not has_visible_content(cleaned):
            raise ValueError("目的地不能为空")
        problem = _text_write_problem(cleaned)
        if problem:
            raise ValueError(f"目的地{problem}")
        return cleaned

    @field_validator("origin", "purpose")
    @classmethod
    def _strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        problem = _text_write_problem(cleaned)
        if problem:
            raise ValueError(f"行程字段{problem}")
        return cleaned


class TripImportPayload(BaseModel):
    """从 CSV / iCalendar 文本导入行程（记忆面板文件选择）。

    必须走 JSON body：跨站表单无法发送 application/json。``content`` 上限
    50 万字符；请求体 2 MB 按原始 UTF-8 字节计算，面板按原文发送时 50 万
    中文字符约 1.5 MB 可通过；转义非 ASCII 的客户端（如 Python ``requests``
    的 ``json=`` 默认 ``ensure_ascii=True``）每个中文字符 6 字节，有效上限
    约 34.9 万字符，需改用 ``ensure_ascii=False`` 或 CLI。
    """

    content: str = Field(min_length=1, max_length=500_000)
    # 浏览器上报的 IANA 时区：定时事件（Z / ±HHMM / TZID）按该时区取日期，
    # 容器以 UTC 部署时也不会与面板 / CLI 记成不同的一天；缺省回退服务器
    # 本地时区（旧客户端行为不变）
    timezone: str | None = Field(default=None, max_length=64)


class TripUpdatePayload(BaseModel):
    """更新行程（仅修改提供的字段）。"""

    user_id: str = Field(pattern=_ID_PATTERN)
    origin: str | None = Field(default=None, max_length=100)
    destination: str | None = Field(default=None, min_length=1, max_length=100)
    start_date: str | None = Field(default=None, pattern=_DATE_PATTERN)
    end_date: str | None = Field(default=None, pattern=_DATE_PATTERN)
    purpose: str | None = Field(default=None, max_length=100)

    @field_validator("destination", "origin", "purpose", mode="before")
    @classmethod
    def _strip_before_length(cls, value: Any) -> Any:
        return value.strip() if isinstance(value, str) else value

    @field_validator("destination")
    @classmethod
    def _destination_not_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not has_visible_content(cleaned):
            raise ValueError("目的地不能为空")
        problem = _text_write_problem(cleaned)
        if problem:
            raise ValueError(f"目的地{problem}")
        return cleaned

    @field_validator("origin", "purpose")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        problem = _text_write_problem(cleaned)
        if problem:
            raise ValueError(f"行程字段{problem}")
        return cleaned


class TripDedupePayload(BaseModel):
    """清理重复行程（破坏性操作必须走 JSON body）。

    跨站表单只能发送 form / text-plain 等简单请求，发不出 application/json；
    把 user_id 放进 body 让浏览器对跨站调用先做 CORS 预检。此前用 query
    参数 + 无 body，任意网页都能静默触发一次全量去重删除。
    """

    user_id: str = Field(pattern=_ID_PATTERN)
    # 破坏性操作的保守默认：省略字段只预览（与 KnowledgeDedupePayload 同
    # 口径），真实删除必须显式传 dry_run=false——按 schema 只填必填字段的
    # 脚本 / 第三方客户端不会跳过预览直接删除历史行程
    dry_run: bool = True


class SessionTitlePayload(BaseModel):
    user_id: str = Field(pattern=_ID_PATTERN)
    title: str = Field(max_length=60)

    @field_validator("title", mode="before")
    @classmethod
    def _strip_before_length(cls, value: Any) -> Any:
        # 与 CLI session-title 同口径：先 strip 再按码点限 60
        return value.strip() if isinstance(value, str) else value

    @field_validator("title")
    @classmethod
    def _title_text_is_writable(cls, value: str) -> str:
        # 空串是「清除自定义标题、恢复自动标题」的合法语义；非空但仅由
        # 空白 / 不可见字符组成的标题会渲染成空白按钮并永久压掉自动标题
        if value and not has_visible_content(value):
            raise ValueError("标题需要包含可见字符")
        problem = _text_write_problem(value)
        if problem:
            raise ValueError(f"标题{problem}")
        return value


class SessionPinPayload(BaseModel):
    user_id: str = Field(pattern=_ID_PATTERN)
    pinned: bool


class SessionArchivePayload(BaseModel):
    user_id: str = Field(pattern=_ID_PATTERN)
    archived: bool


class UserImportPayload(BaseModel):
    """恢复用户备份：``/api/export`` 导出的 JSON 对象原样放在 backup 字段。"""

    backup: dict[str, Any]


class _BackupStructureTooLarge(RuntimeError):
    """备份结构超过解析预算（见 ``utils.user_import.backup_structure_problem``）。"""


def _parse_user_import_payload(text: str) -> UserImportPayload:
    """解析恢复载荷前先做结构预算检查（在导入执行器线程里跑）。

    JSON 解析会把 ``{}`` / ``[]`` 放大约 24 倍：64MB 的退化载荷在完整
    解析时峰值可达 1.5GB 以上，单请求即可让进程 OOM。结构扫描不构建
    对象，超预算的载荷在解析前就被拒绝。
    """
    from utils.user_import import backup_structure_problem

    problem = backup_structure_problem(text)
    if problem:
        raise _BackupStructureTooLarge(problem)
    return UserImportPayload.model_validate_json(text)


class SessionCapacityError(RuntimeError):
    """会话槽位全部在用、无法为新会话腾位（每个会话常驻一条数据库连接）。"""


class _WebSession:
    """一个浏览器会话（对应一个 ConversationRuntime）。"""

    def __init__(
        self,
        user_id: str,
        session_id: str,
        model: Any,
        breaker: CircuitBreaker,
        persist_guard: Callable[[], bool] | None = None,
    ) -> None:
        self.user_id = user_id
        self.session_id = session_id
        self.runtime = ConversationRuntime(
            user_id=user_id,
            session_id=session_id,
            model=model,
            circuit_breaker=breaker,
            persist_guard=persist_guard,
        )
        # 聊天会话不经 _open_long_term：在隔离后的空快照上继续写会重建
        # 主文件、让隔离备份从此不可见（与维护接口同口径拒绝）
        marker = _quarantine_marker_for(
            user_id, _session_long_term(self)
        )
        if marker:
            try:
                self.runtime.close()
            except Exception:  # noqa: BLE001 - 尽力释放
                pass
            if marker == _QUARANTINE_PENDING_MARKER:
                raise MemoryPersistenceError(_QUARANTINE_PENDING_MESSAGE)
            if marker == _QUARANTINE_NO_BACKUP_MARKER:
                raise MemoryPersistenceError(
                    "记忆文件损坏且未找到可用隔离备份，请稍后重试或联系维护"
                )
            raise MemoryPersistenceError(
                "记忆文件损坏并已隔离备份（路径见服务端日志），"
                "请先用备份文件恢复后重试"
            )
        # 正在处理对话的请求数：LRU 淘汰必须跳过在用会话，否则会在
        # runtime 执行中途 close（PostgreSQL 连接被抽走）
        self._turn_lock = threading.Lock()
        self._active_turns = 0
        self._turn_started_at = 0.0
        # 最近一次被取用的时刻：空闲回收据此判断（JSON 后端下每个会话
        # 常驻一份整账号长期记忆快照，只靠 50 条上限会随标签页数线性放大）
        self.last_used_at = time.monotonic()

    def touch(self) -> None:
        """标记最近取用时刻（调用方须持有 ``_sessions_lock``）。"""
        self.last_used_at = time.monotonic()

    def begin_turn(self) -> None:
        with self._turn_lock:
            if self._active_turns == 0:
                self._turn_started_at = time.monotonic()
            self._active_turns += 1

    def end_turn(self) -> None:
        with self._turn_lock:
            self._active_turns = max(0, self._active_turns - 1)
            if self._active_turns == 0:
                self._turn_started_at = 0.0

    def in_use(self) -> bool:
        with self._turn_lock:
            return self._active_turns > 0

    def long_in_use(self, limit_sec: float) -> bool:
        """占用时间是否已超过上限（防止标记泄漏把会话永久钉在缓存里）。"""
        with self._turn_lock:
            return (
                self._active_turns > 0
                and time.monotonic() - self._turn_started_at > limit_sec
            )

    def has_pending_writes(self) -> bool:
        """是否有在后台继续的落库 / 延迟记忆写入（drain 超时后占用已归零）。"""
        pending = getattr(self.runtime, "has_pending_writes", None)
        return bool(pending()) if callable(pending) else False

    def close(self) -> None:
        """释放会话资源（PostgreSQL 连接等）。"""
        self.runtime.close()


class _SessionTurnLease:
    """SSE 响应生命周期内的用户锁 + 会话占用租约（幂等释放）。

    响应体可能在首次迭代前就被取消（客户端在响应开始前断开），此时异步
    生成器的 ``finally`` 不会执行；由 :class:`_LeasedStreamingResponse` 在
    ``__call__`` 的 finally 中兜底释放，避免用户锁与会话占用永久泄漏。
    """

    def __init__(self, lock: asyncio.Lock, session: _WebSession) -> None:
        self._lock = lock
        self._session = session
        self._released = False
        self._turn_task: asyncio.Task[Any] | None = None
        self._after_stop: Any = None
        # drain 总预算的截止时刻：生成器 finally 与响应包装器可能各调一次
        # stop_turn（aclose 先跑生成器收尾），两次必须共享同一预算
        self._drain_deadline: float | None = None
        # 回合任务只显式取消一次：再次 cancel() 会打断回合协程里的收尾
        # 等待。注意它只挡住本类的重复取消——外层任务在 await task 期间被
        # 再次取消时，asyncio 仍会把取消转发给回合任务的等待点；取消收尾
        # 的顺序不变量因此不依赖取消次数：回滚线程自己等暂存写入可见
        # （agents/conversation.py::_wait_stage_visible）
        self._turn_cancelled = False

    def bind_turn(self, task: asyncio.Task[Any]) -> None:
        """登记本回合的协程任务：释放租约前先由 :meth:`stop_turn` 收尾。"""
        self._turn_task = task

    def request_cancel(self) -> None:
        """幂等请求取消回合任务（与 :meth:`stop_turn` 共用单次取消守卫）。

        生成器的 finally 与 stop_turn 都会请求取消；回合任务只显式取消一次
        ——再次 cancel() 会打断回合协程里的收尾等待。两处统一走这里。
        """
        task = self._turn_task
        if task is not None and not task.done() and not self._turn_cancelled:
            self._turn_cancelled = True
            task.cancel()

    async def stop_turn(self) -> None:
        """取消在途回合并等待落库线程结束（幂等）。

        取消只中断协程，``asyncio.to_thread`` 里的记忆写线程会继续执行；
        释放用户锁之前旧回合必须停稳，否则随后的删除 / 新一轮对话会与
        迟到的写入并发（已删除的会话被写回复活）。

        注意：生成器可能处在 Starlette 的 anyio 取消作用域内，作用域取消
        后其中任何 await 都会立即再次抛 CancelledError——真正的等待由
        作用域外的 :class:`_LeasedStreamingResponse` 兜底执行，这里在
        作用域内被取消时直接向上抛，仍由兜底路径完成。
        """
        # 预算先行：取消收尾里的暂存等待 / 回滚等待与 drain 共享同一
        # 截止时刻（此前它们发生在 drain 计时之前，上限约 17 秒）
        if self._drain_deadline is None:
            self._drain_deadline = time.monotonic() + _STREAM_DRAIN_BUDGET_SEC
        runtime = getattr(self._session, "runtime", None)
        if runtime is not None:
            begin = getattr(runtime, "begin_drain_cleanup", None)
            if callable(begin):
                begin(self._drain_deadline)
        task = self._turn_task
        self.request_cancel()
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await task
        remaining = max(0.1, self._drain_deadline - time.monotonic())
        try:
            if runtime is not None:
                await runtime.drain_pending_persist(timeout_sec=remaining)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 落库失败已由回合自身映射
            # 断连收尾是落库失败的最后观测点；不记录 traceback（可能含未
            # 脱敏路径），只写脱敏后的单行摘要
            logger.warning(
                "等待记忆落库失败：%s",
                _safe_log_text(redact_paths(exc))[:MAX_LOG_TEXT],
            )

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._session.end_turn()
        self._lock.release()

    def set_after_stop(self, callback: Any) -> None:
        """登记「drain 之后」的收尾回调（断连未完成标记用）。

        生成器可能在 anyio 取消作用域内被取消，作用域里的 stop_turn 会
        立即抛 CancelledError；真正的 drain 在响应包装器的 finally 完成，
        标记必须在那之后依据最终落库结果写入。
        """
        self._after_stop = callback

    def after_stop(self) -> None:
        callback = self._after_stop
        self._after_stop = None
        if callback is not None:
            callback()


class _LockReplayLease:
    """幂等回放的流式响应租约：只持有用户锁（不创建会话）。"""

    def __init__(self, lock: asyncio.Lock) -> None:
        self._lock = lock
        self._released = False

    async def stop_turn(self) -> None:
        """回放没有在途回合，无需收尾。"""
        return None

    def after_stop(self) -> None:
        return None

    def request_cancel(self) -> None:
        """回放没有在途回合，无需取消。"""
        return None

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._lock.release()


class _LeasedStreamingResponse(StreamingResponse):
    """响应结束（含未开始迭代即被取消）时停稳回合并释放租约。"""

    def __init__(
        self,
        content: Any,
        lease: _SessionTurnLease | _LockReplayLease,
        *,
        stream_state: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._lease = lease
        self._stream_state = stream_state

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        # 记录响应体的退出原因：客户端断连 / 服务取消按 499 记账，流内
        # 服务端异常按 500 记账——只看「终态未送达」会把两者混成客户端
        # 中止，成片的流内 bug 在指标里永远表现为用户断网
        stream_failed = False
        try:
            await super().__call__(scope, receive, send)
        except (asyncio.CancelledError, ClientDisconnect, OSError):
            # spec 2.3 下客户端断连可表现为裸 OSError；spec 2.4 是
            # ClientDisconnect。二者与服务取消都不能记成服务端故障
            raise
        except BaseException:
            stream_failed = True
            raise
        finally:
            # Starlette 不负责关闭 body_iterator：断连取消 / send 抛错时
            # 生成器停在 yield，其 finally（取消心跳、落定 stream_state）
            # 只能等 GC 兜底。这里显式 aclose：正常结束是 no-op，异常路径
            # 让生成器先收尾（含心跳任务），再走租约收尾
            aclose = getattr(self.body_iterator, "aclose", None)
            if callable(aclose):
                try:
                    with contextlib.suppress(asyncio.CancelledError):
                        await aclose()
                except Exception as exc:  # noqa: BLE001 - 关闭失败不影响租约释放
                    logger.warning(
                        "关闭流式响应生成器失败: %s", _redacted_exc_log_text(exc)
                    )
            if self._stream_state is not None:
                # 断连记账：ASGI 2.3（uvicorn 0.54）下 Starlette 会把
                # http.disconnect 的取消吞掉、正常返回，中间件看不到任何
                # 异常。任一终态未送达且响应体自身没有抛错 ⇒ 客户端断连
                # （含幂等回放流与首帧发送前的中断）——在 scope 上打标，
                # 由中间件按 499 记账（线上状态保持 200）；流内异常单独
                # 打 failed 标，按 500 记账并计入错误率
                if not self._stream_state.get("terminal_delivered"):
                    scope_state = scope.setdefault("state", {})
                    if stream_failed:
                        scope_state["aligo_stream_failed"] = True
                    else:
                        scope_state["aligo_stream_aborted"] = True
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await self._lease.stop_turn()
                # 让落库完成回调（turn_state["persisted"]）先于 after_stop 执行：
                # drain 的唤醒回调与它同批调度，顺序不保证时断连标记会被跳过
                await asyncio.sleep(0)
                # drain 完成后才决定断连未完成标记（作用域内的 stop_turn 在
                # 取消时可能没跑到 drain）
                try:
                    self._lease.after_stop()
                except Exception as exc:  # noqa: BLE001 - 标记失败不影响释放
                    logger.warning(
                        "流式回合收尾回调失败: %s", _redacted_exc_log_text(exc)
                    )
            finally:
                # 二次取消（客户端断连后 uvicorn 停机超时再 cancel 在途任务）
                # 可能命中上面的裸 await：释放必须无条件执行，否则用户锁与
                # 会话占用（_active_turns）会一直泄漏到租约上限
                self._lease.release()


_UNMARK_TOMBSTONE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


# 导入 / 天气专用执行器：worker 为 daemon 且不登记 atexit join，停服时
# 不被在途的分钟级导入或上游天气请求拖住（实现见 utils.daemon_executor）。
# 保留类名 _DaemonImportExecutor 以兼容既有引用。
_DaemonImportExecutor = DaemonThreadPoolExecutor


def _session_has_pending_writes(session: Any) -> bool:
    """会话是否有仍在后台的落库 / 延迟提交（测试替身无该属性时视为否）。

    与 close_all 同一口径：``drain_pending_persist`` 超时后占用计数已归零、
    但 ``_pending_persist`` / ``_pending_memory_commit`` 线程仍可能在默认
    线程池里排队或执行。此时 close 会让迟到写入在已关闭连接上失败（整轮
    问答丢失），PG 侧 close 还可能等实例锁冻结请求线程。
    """
    pending = getattr(session, "has_pending_writes", None)
    return bool(pending()) if callable(pending) else False


def _touch_session(session: Any) -> None:
    """刷新会话的空闲计时（测试替身无该方法时跳过）。"""
    touch = getattr(session, "touch", None)
    if callable(touch):
        touch()


class _BorrowableOverflowLock(asyncio.Lock):
    """兜底用户锁：记录「已借出、尚未 acquire」的预约窗口。

    ``lock_for`` 返回到调用方 ``await acquire()`` 之间存在事件循环让出点
    （Python 3.10/3.11 的 ``wait_for`` 会把 acquire 推迟一轮）；此间锁表
    若因弱引用回收腾出空位，同一用户的另一请求会误以为兜底锁空闲而新建
    私有锁，两个回合并行。预约让这段空窗里 ``lock_for`` 继续返回兜底锁；
    ``release`` 在最后一个持有者离开后清除预约。
    """

    def __init__(self) -> None:
        super().__init__()
        self._borrowed_until = 0.0

    def mark_borrowed(self, until: float) -> None:
        self._borrowed_until = until

    def borrowed(self, now: float) -> bool:
        return now < self._borrowed_until

    def release(self) -> None:
        super().release()
        # 没有等待者 = 不存在尚未 acquire 的后续借出者；有等待者时保留
        # 预约，等最后一个等待者释放时一并清除
        if not self._waiters:
            self._borrowed_until = 0.0


# 兜底锁借出预约的兜底 TTL：借出后从未 acquire（取消 / 断连）时防止
# 预约永久生效；正常路径 release 会立即清除
_OVERFLOW_BORROW_TTL_SEC = 60.0


class AligoWebApp:
    """应用状态：共享模型 / 熔断器 / 会话表。"""

    # 进程内缓存的会话上限（超出后按最久未使用淘汰，避免长时间运行内存与连接增长）。
    # 每个会话在 PostgreSQL 后端下持有 1 个连接，保守取 50，避免撞上数据库连接上限。
    max_sessions = 50
    # 空闲会话回收：JSON 后端下每个会话常驻一份整账号长期记忆快照（实测
    # 10MB 账号约 17MB/会话），只靠 50 条上限时同一账号开多个标签页会线性
    # 放大；30 分钟未取用的会话关闭，下次发言按需重建（大账号重建数十到
    # 数百 ms）。<=0 关闭该回收。
    session_idle_ttl_sec = 1800.0
    # 占用标记超过该时长仍未解除（例如 SSE 在响应开始前客户端断开，生成器
    # 从未启动导致 finally 不执行）视为标记泄漏，允许 LRU 回收
    session_turn_leak_sec = 3600.0
    # 用户锁表同样有上限：用户 ID 由请求方提供，未命中时淘汰未持有的锁
    max_locks = 1000
    # 已删除会话的短时墓碑：在途 / 重连的对话不能把刚删除的会话写回（复活）。
    # TTL 必须覆盖「删除发生时仍在途的回合」的最长生命周期：回合在删除前
    # 开始、落库在删除后完成时，persist_guard 靠墓碑否决写入；多智能体 +
    # 重试的回合可能超过 5 分钟，旧值 300s 过期后迟到落库会把已删除会话
    # 写回（多实例下删除发生在别的实例，用户锁不覆盖）。与
    # session_turn_leak_sec 同值：任何在途回合都不会比这个窗更长。
    max_tombstones = 1000
    tombstone_ttl_sec = 3600.0
    # 共享墓碑故障后的重试冷却：期间只用进程内墓碑，避免每个请求都等 Redis 超时
    tombstone_retry_sec = 60.0

    def __init__(self, model: Any = None) -> None:
        init_agentscope()
        self.model = model if model is not None else create_chat_model()
        config = RESILIENCE_CONFIG
        self.breaker = CircuitBreaker(
            failure_threshold=int(config.get("circuit_failure_threshold", 5)),
            recovery_timeout_sec=float(config.get("circuit_recovery_timeout_sec", 60.0)),
            half_open_successes=int(config.get("circuit_half_open_successes", 2)),
        )
        self.sessions: OrderedDict[str, _WebSession] = OrderedDict()
        # 被 LRU 淘汰会话的未结算 token 账目（失败回合没有消息承载
        # _meta.usage）：按用户分桶、每人上限与会话缓存相同，再按会话键
        # 结转给下次新建的同名会话。分桶保证一个用户的流量不会把另一
        # 用户较早结转的账目挤出；外层桶数另有全局上限（进程内、有界；
        # 进程重启后仍会丢失，见 README 用量口径）
        # 外层按「最久未触碰」淘汰，需要 move_to_end 保持顺序
        self._pending_usage: OrderedDict[str, OrderedDict[str, dict[str, Any]]] = (
            OrderedDict()
        )
        # 结转表最多保留的用户桶数：大量一次性用户 ID 各留一笔账目也不
        # 能让进程内表无界增长，超过时淘汰最早建桶的用户
        self.max_pending_usage_users = 1000
        # 用户锁表：弱引用容器——真正空闲（无持有者 / 无等待者 / 无调用方
        # 局部引用）的锁在引用计数归零时自动移除，内存自然有界；不能手工
        # 淘汰「看起来空闲」的锁：调用方从 lock_for 返回到 await acquire
        # 之间有一个事件循环让出点，此间淘汰会让同一用户分裂出两把锁
        self.locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._deleted_sessions: OrderedDict[str, tuple[float, str]] = OrderedDict()
        # mark/unmark/is_recently_deleted 会被 asyncio.to_thread 在线程池里执行，
        # 不同 user_id 的请求互不串行：OrderedDict 的迭代 + 删除必须加锁
        self._tombstone_lock = threading.Lock()
        # 墓碑补写的单飞（非阻塞）：5 秒节流是 check-then-set，恢复期并发
        # 请求可同时穿透；补写循环本身也远长于 5 秒节流（20 条 × 2-3 次
        # 往返），没有这把锁就会重复 SET / 重复 INCR 会话纪元
        self._replay_flight_lock = threading.Lock()
        # 会话缓存同样会被线程池里的 drop_session 与事件循环里的 get_session
        # 并发修改（插入 / move_to_end / popitem），需要独立互斥
        self._sessions_lock = threading.Lock()
        # 停机代际：close_all 清扫缓存时递增。会话构造在锁外进行，构造
        # 跨越一次清扫后不能再插回已清空的缓存（否则该会话及其 PG 连接
        # 在停机后无人回收）；_closing 供取消回调判断是否要关闭迟到会话
        self._sessions_generation = 0
        self._closing = False
        # 构造 _WebSession 会新建 Redis / PostgreSQL 连接：并发构造数量限制
        # 在会话上限以内，否则一批并发新会话会同时打爆数据库连接数
        self._session_build_slots = threading.BoundedSemaphore(
            max(1, int(self.max_sessions))
        )
        # 备份恢复专用执行器：单 worker 串行化导入，且不占用 asyncio 默认
        # 线程池——分钟级的大导入会让所有对话 / SSE / 删除的 to_thread 排队
        self.import_executor = _DaemonImportExecutor(
            max_workers=1, thread_name_prefix="aligo-import"
        )
        # 会话构造要整份解析用户快照 / 建立 PG-Redis 连接（大账号可达数百
        # 毫秒、PG 不可达时连接超时数秒）：突发新会话若占满 asyncio 默认
        # 线程池，在途回合的记忆读写 to_thread 会排队数百毫秒到数秒。
        # 放独立有界守护线程池，默认池只跑短任务
        self.session_build_executor = _DaemonImportExecutor(
            max_workers=6, thread_name_prefix="aligo-session-build"
        )
        # 导入排队上限（1 执行 + 1 等待）：执行器队列无界，并发大备份
        # （各可达 64MB）会在排队期间常驻内存直到 OOM，排队已满时按 503 背压
        self.import_queue_slots = threading.BoundedSemaphore(2)
        # 同一来源 IP 的并发导入（备份恢复 / 行程导入）上限为 1：慢速上传
        # （声明 Content-Length 后几乎不发送请求体）会把仅 2 个的全局导入
        # 槽位占满到 300 秒读体超时，期间所有用户的导入都 503；按来源限制
        # 并发后，单个 IP 最多占 1 槽，无法独占全部槽位
        self._import_inflight: dict[str, int] = {}
        self._import_inflight_lock = threading.Lock()
        # 正在恢复备份的用户：恢复在导入执行器线程里逐条写库，导出若在
        # 写入期间读取会得到半截快照（用户会把它当成完整备份保存）。导出
        # 入口与读完快照时都检查该标记，命中返回 409。执行器线程写标记，
        # 事件循环 / 线程池读，需要独立互斥
        self._importing_users: set[str] = set()
        # 每用户恢复纪元（全局单调、有界 LRU）：导出读取开始时取号、读完
        # 比对。只查「当前是否在恢复」会漏掉「读取期间开始并结束」的恢复
        # ——读到的快照可能定格在写入中途（PG REPEATABLE READ / JSON 打开
        # 时快照），读完时标记已清除，必须靠纪元变化识别。用户 ID 来自
        # 请求参数，映射必须有界：超限逐出最久未恢复的用户；纪元取自全局
        # 计数器，淘汰后重建不会与旧号撞值
        self._import_seq = 0
        self._import_epochs: OrderedDict[str, int] = OrderedDict()
        self._importing_users_lock = threading.Lock()
        # 已准入、正在导入执行器里排队或途中的用户：纯信息性登记，不承担
        # 任何写保护职责。排队期 begin_user_import 尚未执行（它在线程真正
        # 开始跑时才调用），错误文案不能把排队期误报成「同一用户已有对话
        # 正在进行」——用本集合让 503/409 的归因与真实状态一致
        self._pending_imports: set[str] = set()
        # 知识库批量导入同样可能一次编码上万条分片并长时间持有写锁：放专用
        # 单 worker 执行器，避免 40 个并发导入占满 Starlette 共享线程池后把
        # /api/status、/api/sessions 等同步端点全部排队拖死
        self.kb_import_executor = _DaemonImportExecutor(
            max_workers=1, thread_name_prefix="aligo-kb-import"
        )
        # 知识库导入排队上限（1 执行 + 1 等待）：执行器队列无界，并发导入
        # （各 ≤2MB、最多 2 万条分片）排在单 worker 后面会一直持有载荷
        self.kb_import_queue_slots = threading.BoundedSemaphore(2)
        # 锁表占满且全部在用时的兜底锁：让无法入表的新用户串行处理，
        # 保证锁表内存有界（不能为了收录新用户而丢弃正在持有的锁）
        self.overflow_lock = _BorrowableOverflowLock()
        # 请求级幂等缓存（v2.0）：同一用户 + 会话 + 幂等键重复提交时直接
        # 返回上次成功响应，避免重复执行 Agent / 重复写偏好与行程。
        # 进程内 TTL + LRU；多实例部署可替换为 Redis 实现。
        # TTL 至少覆盖限流窗口：429 的 Retry-After 最长可建议等待整个
        # 窗口，客户端按建议等待后带同一键重试时，回放记录不能已过期
        # （否则回合被重新执行、二次落库）。默认窗口 60s 时仍为 600s。
        self.idempotency = IdempotencyCache(
            ttl_sec=max(
                600.0, float(RATE_LIMIT_CONFIG.get("window_sec", 60))
            )
        )
        # 配置 REDIS_URL 且可用时，两个桶都使用 Redis 共享计数，多实例共享额度；
        # 未配置或 Redis 不可用时回退进程内滑动窗口（单个实例内仍然有效）
        redis_client = get_shared_redis_client()
        # 配置了 REDIS_URL 但启动时不可达：保留客户端工厂，Redis 恢复后
        # 限流器自动重新接入共享计数，不会整个生命周期固化为进程内限流
        redis_factory = (
            get_shared_redis_client if STORAGE_CONFIG.get("redis_url") else None
        )
        # 进程内桶的键表上限（Redis 后端不设上限）：小时 / 日窗口或高键基数
        # 部署需要调大，满时对新 key fail-closed
        rate_limit_max_keys = int(RATE_LIMIT_CONFIG.get("max_keys", 10000))
        self.rate_limiter = create_rate_limiter(
            "user",
            RATE_LIMIT_CONFIG.get("chat_requests", 30),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 用户 ID 由请求方提供、可以轮换；再按纯客户端 IP 限流，防止换 ID 绕过
        self.ip_limiter = create_rate_limiter(
            "ip",
            RATE_LIMIT_CONFIG.get("ip_requests", 120),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 知识库写入 / 导入 / 语义检索会触发嵌入模型推理，单独按客户端 IP 限流，
        # 不占用对话额度（Web 批量导入每批 200 条，60 次/分钟足够）
        self.kb_limiter = create_rate_limiter(
            "kb",
            RATE_LIMIT_CONFIG.get("kb_requests", 60),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 备份导入的面板循环按 200 条/批调用导入接口：沿用知识库 60 次/分钟
        # 会让数万条的备份在窗口内必然 429，且重试时前几十批都是快速跳过的
        # 已存在内容、永远卡在同一位置——导入单独用更大的桶（6 批/秒）
        raw_import_limit = RATE_LIMIT_CONFIG.get("kb_import_requests", 1200)
        import_limit = (
            int(raw_import_limit)
            if isinstance(raw_import_limit, (int, float))
            else 1200
        )
        self.import_limiter = create_rate_limiter(
            "kb_import",
            import_limit,
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 天气接口每次未命中通常会上游发两次请求（补查城市名变体时最多三次）；
        # 按客户端 IP 限流，保护 Open-Meteo 免费额度与共用线程池，
        # 不占用对话 / 知识库额度
        self.weather_limiter = create_rate_limiter(
            "weather",
            RATE_LIMIT_CONFIG.get("weather_requests", 30),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 面板数据读接口（会话列表 / 状态 / 导出 / 台账）每次请求都全量读取
        # 用户历史，且走共享线程池；不设额度时几十个并发读就能把线程池占满
        # （额度远高于正常面板刷新频率）
        self.read_limiter = create_rate_limiter(
            "read",
            RATE_LIMIT_CONFIG.get("read_requests", 600),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 用户数据写接口（偏好 / 会话元数据 / 行程 / 删除）：每次写都会全量
        # 重载并重写用户记忆、占用共享文件锁与数据库连接，必须与读接口分开
        # 限额，避免未认证客户端用写请求打满线程池 / 存储
        self.write_limiter = create_rate_limiter(
            "write",
            RATE_LIMIT_CONFIG.get("write_requests", 240),
            RATE_LIMIT_CONFIG.get("window_sec", 60),
            redis_client,
            client_factory=redis_factory,
            max_keys=rate_limit_max_keys,
            probe_factory=_redis_probe_factory,
        )
        # 全量导出会同时持有数份整库拷贝（实测峰值约为逻辑大小的 8 倍）：
        # 只按次数限流挡不住 40 个并发导出同时申请数 GB 内存，这里限制
        # 同一时刻真正执行导出的请求数（超出立即 503，不排队占线程）
        self.export_slots = threading.BoundedSemaphore(2)
        # 环境自检会冷启动打开 Milvus 并探测 Redis / PostgreSQL（数秒级）：
        # 并发自检限制同时执行数，超出立即 503，不排队占专用线程池
        self.doctor_slots = threading.BoundedSemaphore(2)
        # 知识库面板只读接口（列表 / 分类 / 重复组）的全库扫描并发上限：
        # 与导出槽分开，面板刷新（同拍分类 + 列表）不会互相踩踏，导出
        # 下载在途时也不会让知识库面板得到「导出任务过多」这种无关 503
        self.kb_read_slots = threading.BoundedSemaphore(4)
        # 会话详情是全量物化（整段历史渲染 + 安全树复制 + JSON 序列化，
        # 实测峰值约为逻辑内容的 2 倍）：大会话并发打开可把进程推过 GB 级。
        # 与导出槽分开，导出下载在途时打开会话不会收到「导出任务过多」
        self.session_read_slots = threading.BoundedSemaphore(4)
        # 面板列表 / 状态也会整份加载用户历史（JSON 后端整文件 json.loads，
        # PG 后端全表 SELECT）：同步 def 走共享线程池，次数限流挡不住瞬时
        # 并发。与会话详情槽分开：面板刷新同拍请求列表与状态，不该与打开
        # 会话互相踩踏
        self.data_read_slots = threading.BoundedSemaphore(4)
        # 同一时间只允许一个检索评测：配置 Redis 时跨实例共享，故障回退进程内；
        # 工厂让启动时 Redis 不可用的实例在恢复后重新参与共享锁
        self.eval_lock = DistributedLock(
            redis_client,
            "aligo:lock:kb_eval",
            ttl_sec=300,
            client_factory=get_shared_redis_client,
        )
        self._redis_client = redis_client
        self._tombstones_shared = redis_client is not None
        self._tombstone_retry_at = 0.0
        # Redis 故障期删除只写进进程内墓碑：共享墓碑 / 会话纪元写失败时
        # 其它实例看不到这次删除，在途回合可把会话写回。这里记录待补写
        # 条目（会话 → (token, 本地到期时刻)），恢复后由后续删除 / 健康
        # 检查 / 删除检查触发补写；进程重启会丢失，属已知短窗。
        self._pending_shared_tombstones: OrderedDict[
            tuple[str, str], tuple[str, float]
        ] = OrderedDict()
        self._pending_replay_at = 0.0

    @staticmethod
    def _session_key(user_id: str, session_id: str) -> str:
        return f"{user_id}\n{session_id}"

    @staticmethod
    def _evict_user_fair_locked(
        store: "OrderedDict[Any, Any]",
        limit: int,
        user_of: "Callable[[Any], str]",
    ) -> None:
        """容量裁剪按用户公平淘汰（调用方已持有对应锁）。

        全局 FIFO 会让一个用户的大量删除把另一用户仍有效的墓碑挤出：
        墓碑是删除保护的重要来源，被挤出的会话可能被迟到落库 / 导入恢复
        写回。这里只淘汰条目最多的用户自己最旧的一条；同条目数时按全局
        最旧条目的用户决胜，单用户场景仍是 FIFO。
        """
        while len(store) > limit:
            counts: dict[str, int] = {}
            for candidate in store:
                owner = user_of(candidate)
                counts[owner] = counts.get(owner, 0) + 1
            victim_user = max(counts, key=lambda owner: counts[owner])
            for candidate in store:
                if user_of(candidate) == victim_user:
                    del store[candidate]
                    break

    def _evict_over_limit_locked(
        self, keep_key: str, evicted: list["_WebSession"]
    ) -> None:
        """缓存超限时淘汰空闲旧会话（调用方必须持有 _sessions_lock）。

        三条取会话路径（缓存命中 / 并发竞态命中 / 新建插入）都要调用：
        只在新建分支淘汰时，并发首请求或命中路径会把缓存推过上限后永不回收。
        """
        while len(self.sessions) > self.max_sessions:
            # 按用户公平淘汰：纯全局 LRU 下，一个用户轮换自己的会话就能把
            # 其它用户的空闲会话挤出缓存，下一回合被迫重建运行时（重连
            # PostgreSQL 等）。先淘汰会话数最多的用户自己的最旧空闲条目；
            # 同条目数时按全局最旧条目的用户决胜，单用户仍是 FIFO。
            counts: dict[str, int] = {}
            first_index: dict[str, int] = {}
            for position, candidate_key in enumerate(self.sessions):
                owner = str(candidate_key).split("\n", 1)[0]
                counts[owner] = counts.get(owner, 0) + 1
                first_index.setdefault(owner, position)
            order = sorted(
                counts, key=lambda owner: (-counts[owner], first_index[owner])
            )
            victim = None
            for owner in order:
                victim = next(
                    (
                        candidate_key
                        for candidate_key, item in self.sessions.items()
                        if candidate_key != keep_key
                        and str(candidate_key).split("\n", 1)[0] == owner
                        and (
                            not item.in_use()
                            or item.long_in_use(self.session_turn_leak_sec)
                        )
                        # drain 超时后仍在后台落库的会话不能选中关闭：写入
                        # 线程随后会在已关闭连接上失败，整轮持久化丢失。
                        # 会话留在缓存里，写完后的后续请求按原路径回收。
                        and not _session_has_pending_writes(item)
                    ),
                    None,
                )
                if victim is not None:
                    break
            if victim is None:
                break
            evicted.append(self.sessions.pop(victim))

    def _evict_idle_locked(
        self, keep_key: str, evicted: list["_WebSession"]
    ) -> None:
        """回收空闲超过 TTL 的会话（调用方必须持有 ``_sessions_lock``）。

        与容量淘汰同一组守卫：在用（或占用泄漏）会话与仍有后台落库 /
        延迟记忆写入的会话不能关闭——close 会让迟到写入落到已关闭连接上。
        被回收的会话由调用方在锁外结转未结算用量并 close。
        """
        ttl = self.session_idle_ttl_sec
        if ttl <= 0:
            return
        now = time.monotonic()
        for candidate_key, item in list(self.sessions.items()):
            if candidate_key == keep_key:
                continue
            if now - getattr(item, "last_used_at", now) <= ttl:
                continue
            if item.in_use() and not item.long_in_use(self.session_turn_leak_sec):
                continue
            if _session_has_pending_writes(item):
                continue
            evicted.append(self.sessions.pop(candidate_key))

    def _carry_pending_usage(self, session: "_WebSession") -> None:
        """会话被淘汰前结转未结算用量（调用方不得持有 _sessions_lock）。

        失败 / 取消回合的 token 账目只存在于运行体内存，新实例的增量
        快照会把它减掉；按键有界结转，同名会话下次建立时并入。
        """
        runtime = getattr(session, "runtime", None)
        if runtime is None:
            return
        take = getattr(runtime, "take_pending_usage", None)
        if not callable(take):
            return
        pending = take()
        # 全 0 账目（快照未变的取消回合）不占桶位，避免把真实结转挤出上限
        if not pending or not any(pending.values()):
            return
        with self._sessions_lock:
            # 淘汰方在释放 _sessions_lock 后才结转，重建方可能已在锁内新建
            # 同名会话并 _pop_pending_usage_locked 取到空值——此时只写桶，
            # 活着的实例终身不会读它（桶只在下次重建时消费），旧账要等到
            # 该会话再被淘汰、再重建一次才并入。发现同名活实例就直接并入
            live = self.sessions.get(
                self._session_key(session.user_id, session.session_id)
            )
            if live is not None and live is not session:
                seed = getattr(
                    getattr(live, "runtime", None),
                    "seed_unsettled_usage",
                    None,
                )
                if callable(seed):
                    seed(pending)
                    return
            bucket = self._pending_usage.get(session.user_id)
            if bucket is None:
                bucket = self._pending_usage[session.user_id] = OrderedDict()
            # 合并而非覆盖：淘汰方在释放 _sessions_lock 后才结转，而重建方
            # 可能在锁内已先 _pop_pending_usage_locked 取到空值；此时桶里
            # 可能已有同名会话的旧账（上次结转残留），直接赋值会让新账把
            # 旧账覆盖成永久少记
            bucket[session.session_id] = (
                add_usage(bucket.get(session.session_id), pending) or pending
            )
            bucket.move_to_end(session.session_id)
            # 只淘汰本用户自己的最旧条目：全局 FIFO 会让高流量用户把
            # 别人的结转账目挤出，被挤出者的用量永久少记
            while len(bucket) > self.max_sessions:
                bucket.popitem(last=False)
            # 外层用户桶按「最久未触碰」淘汰：只按建桶顺序删会把一次性
            # ID 的流量留在表里、先淘汰仍在活跃写账的用户；触碰后移到
            # 表尾，victim 取表头（仍是另一个用户，本用户桶保留）
            self._pending_usage.move_to_end(session.user_id)
            while len(self._pending_usage) > self.max_pending_usage_users:
                victim = next(
                    (user for user in self._pending_usage if user != session.user_id),
                    None,
                )
                if victim is None:
                    break
                dropped = self._pending_usage.pop(victim)
                logger.warning(
                    "结转用量用户桶超限，丢弃最久未触碰的用户 %s 的 %d 个会话",
                    victim,
                    len(dropped),
                )

    def _pop_pending_usage_locked(
        self, user_id: str, session_id: str
    ) -> dict[str, Any] | None:
        """取出某会话结转的未结算用量（调用方必须持有 _sessions_lock）。"""
        bucket = self._pending_usage.get(user_id)
        if not bucket:
            return None
        carried = bucket.pop(session_id, None)
        if not bucket:
            self._pending_usage.pop(user_id, None)
        return carried

    def get_session(
        self, user_id: str, session_id: str | None, mark_in_use: bool = False
    ) -> _WebSession:
        """获取（或新建）会话；``mark_in_use`` 时先登记占用再返回。

        ``_WebSession`` 构造包含 Redis ping / PostgreSQL 连接等阻塞网络 IO，
        不能持有 ``_sessions_lock``：一次慢构造会把所有用户（包括已有会话）
        的会话查找一起串行阻塞。因此在锁外构造、锁内二次检查插入；并发
        重复构造时后到者关闭自己新建的运行时回收连接。

        ``begin_turn`` 仍在缓存锁内完成：LRU 淘汰不会在「刚取到会话、还没
        开始对话」的间隙把它 close 掉。调用方必须在结束（含异常）后调用
        ``end_turn``。
        """
        if not session_id:
            session_id = uuid.uuid4().hex[:12]
        # 缓存键包含用户：同一 session_id 被不同用户使用时各有独立运行时，
        # 互不覆盖，也不会因为别人关闭同名会话而丢掉自己在进程内的短期记忆
        key = self._session_key(user_id, session_id)
        evicted: list[_WebSession] = []
        quarantine_stale: _WebSession | None = None
        session: _WebSession | None = None
        with self._sessions_lock:
            cached = self.sessions.get(key)
            if cached is not None and mark_in_use:
                # 锁外隔离探测期间先占住缓存：否则探测与重取之间条目会被
                # 容量回收驱逐，原本可命中的请求落入饱和预检 503。
                # in_use 的条目不会被 _evict_over_limit_locked 选中
                cached.begin_turn()
        if cached is not None:
            # 隔离探测含文件系统扫描（同步盘 / 网络盘 stat 可阻塞数秒）：
            # 必须在 _sessions_lock 之外执行——锁内会让所有用户的会话查找
            # 串行排队，默认线程池被等锁调用占满后其它 to_thread 工作一起停摆
            try:
                quarantined = _quarantine_marker_for(
                    user_id, _session_long_term(cached)
                )
            except BaseException:
                # 探测异常不能泄漏占用计数（否则该会话永远不会被回收）
                if mark_in_use:
                    cached.end_turn()
                raise
            if quarantined:
                # 会话缓存期间账号被隔离：驱逐缓存，走下面新建路径由
                # 构造守卫返回带恢复引导的 503（不再先白跑整轮 LLM）。
                # 构造必然抛错，evicted 的延迟关闭不可达——在锁外立即关闭
                with self._sessions_lock:
                    if self.sessions.get(key) is cached:
                        self.sessions.pop(key, None)
                        quarantine_stale = cached
                # 探测前占住的计数归还（关闭前配对；即使已被并发替换也
                # 只归还本线程占用的一次）
                if mark_in_use:
                    cached.end_turn()
            else:
                with self._sessions_lock:
                    if self.sessions.get(key) is cached:
                        session = cached
                        _touch_session(cached)
                        self.sessions.move_to_end(key)
                        self._evict_over_limit_locked(key, evicted)
                        self._evict_idle_locked(key, evicted)
                    else:
                        # 探测期间条目被并发隔离 / 替换驱逐：归还占住
                        # 计数后按未命中处理，走下面的新建路径
                        if mark_in_use:
                            cached.end_turn()
                # 探测与重取锁之间被其它线程驱逐 / 替换：按未命中处理，
                # 走下面的新建路径
        if quarantine_stale is not None:
            # 隔离账号的缓存会话：先关闭再走构造守卫（必然 503）
            quarantine_stale.close()
        if session is None:
            # 构造前预检：_WebSession 构造会打开一条 PostgreSQL 连接并跑建表
            # DDL，全部槽位都在用时不该为注定 503 的请求白付这部分代价。
            # 预检与插入之间仍有竞态，构造后的复检（下方 reject_capacity）
            # 负责把并发下的上界收回到 max_sessions
            with self._sessions_lock:
                generation = self._sessions_generation
                can_admit = len(self.sessions) < self.max_sessions or any(
                    (
                        (not item.in_use())
                        or item.long_in_use(self.session_turn_leak_sec)
                    )
                    and not _session_has_pending_writes(item)
                    for item in self.sessions.values()
                )
            if not can_admit:
                raise SessionCapacityError(
                    f"并发会话过多（上限 {self.max_sessions}），请稍后再试"
                )
            # 每个会话独立的用量跟踪计数，避免并发会话之间的 token 增量互相污染
            self._session_build_slots.acquire()
            reject_capacity = False
            try:
                candidate = _WebSession(
                    user_id,
                    session_id,
                    wrap_usage_tracking(self.model),
                    self.breaker,
                    # 在途落库与删除并发：存储层写入前据此判断会话是否仍可写
                    # （墓碑有效 = 已删除 → 返回 False，整轮不写回）。
                    # 守卫运行在存储写锁 / 事务内：不触发待补写墓碑的补写，
                    # 否则高延迟 Redis 下 40 次往返会让锁持有时间远超预算
                    persist_guard=lambda: not self.is_recently_deleted(
                        user_id,
                        session_id,
                        replay_pending=False,
                        force_shared=True,
                        in_write_lock=True,
                    ),
                )
                with self._sessions_lock:
                    if self._sessions_generation != generation:
                        # 构造期间发生了停机清扫：不再插入（下方按容量
                        # 拒绝路径关闭 candidate 并抛出）
                        found = None
                    else:
                        found = self.sessions.get(key)
                    if found is not None:
                        # 并发首请求：另一线程已抢先插入，使用已有实例
                        session = found
                        _touch_session(found)
                        self.sessions.move_to_end(key)
                        # 命中路径同样要执行容量回收：只在新建分支淘汰时，
                        # sessions 会先被并发首请求推过上限再永远超限
                        self._evict_over_limit_locked(key, evicted)
                        self._evict_idle_locked(key, evicted)
                        if mark_in_use:
                            session.begin_turn()
                    elif self._sessions_generation != generation:
                        reject_capacity = True
                    else:
                        # 容量守卫：缓存上限只淘汰空闲会话；全部会话都在用的
                        # 突发（同一 IP 突发 120 个并发对话即可）此前会无限
                        # 新建会话——每个 _WebSession 常驻一条 PostgreSQL
                        # 连接，超过数据库 max_connections 后新建失败会触发
                        # 进程级 JSON 回退（读写分叉）。没有可淘汰的空闲会话
                        # 时拒绝本次新建（可重试的 503），连接数量因此有界。
                        evictable = any(
                            (
                                (not item.in_use())
                                or item.long_in_use(self.session_turn_leak_sec)
                            )
                            and not _session_has_pending_writes(item)
                            for item in self.sessions.values()
                        )
                        if len(self.sessions) >= self.max_sessions and not evictable:
                            reject_capacity = True
                        else:
                            session = candidate
                            self.sessions[key] = candidate
                            # 淘汰结转的未结算用量并入新实例（仍在 _sessions_lock 内）
                            carried = self._pop_pending_usage_locked(user_id, session_id)
                            if carried:
                                seed = getattr(
                                    getattr(candidate, "runtime", None),
                                    "seed_unsettled_usage",
                                    None,
                                )
                                if callable(seed):
                                    seed(carried)
                            # 只淘汰未在用、且不是本次要返回的会话：正在对话的会话被
                            # close 会让 runtime 中途失去存储连接；本次刚取到的会话被
                            # 淘汰则会把 close 掉的实例交给调用方。全部在用则暂时超限，
                            # 等后续请求再回收
                            self._evict_over_limit_locked(key, evicted)
                            self._evict_idle_locked(key, evicted)
                            if mark_in_use:
                                session.begin_turn()
                if reject_capacity:
                    session = None
                if session is not candidate:
                    # 竞争失败：自己新建的运行时从未暴露给调用方，关闭回收
                    # PostgreSQL 连接等资源
                    candidate.close()
            finally:
                self._session_build_slots.release()
            if reject_capacity:
                raise SessionCapacityError(
                    f"并发会话过多（上限 {self.max_sessions}），请稍后再试"
                )
        # 关闭被淘汰的会话（可能做收尾 IO）放在锁外，避免拖慢其它请求。
        # 未结算用量在 close 丢弃之前结转给下次新建的同名会话
        for stale in evicted:
            self._carry_pending_usage(stale)
            stale.close()
        assert session is not None  # 容量拒绝已在上面抛出
        return session

    def drop_session(self, user_id: str, session_id: str) -> None:
        """移除并关闭某用户的一个会话（其它用户的同名会话不受影响）。"""
        key = self._session_key(user_id, session_id)
        with self._sessions_lock:
            session = self.sessions.pop(key, None)
            # 删除语义下用量随会话消失：淘汰结转的账目不能再种回同名新会话
            self._pop_pending_usage_locked(user_id, session_id)
        if session is not None:
            session.close()

    @staticmethod
    def _deleted_key(user_id: str, session_id: str) -> str:
        return f"{_DELETED_KEY_PREFIX}:{user_id}:{session_id}"

    def _shared_tombstones(
        self, force: bool = False, allow_create: bool = True
    ) -> Any | None:
        """共享墓碑可用时返回 Redis 客户端；故障冷却期内只用进程内墓碑。

        启动时 Redis 不可用（``_redis_client`` 为 None）也允许通过
        ``get_shared_redis_client``（自带 60 秒冷却）在恢复后重新接入。
        ``force=True``（删除会话这类低频关键路径）跳过两处失败冷却真实
        尝试一次：冷却期内静默跳过会让其它实例看不到这次删除。
        ``allow_create=False``（存储写锁 / 事务内的落库守卫）只读已缓存
        客户端：锁内不允许 from_url+ping，也不跟随最长 5 秒的创建波次，
        否则健康数据写入会被拖成锁等待超时的 503；缓存为空时按「共享
        通道不可用 → 回退进程内墓碑」处理，由锁外入口补写 / 建连。
        """
        if self._redis_client is None:
            if allow_create:
                self._redis_client = get_shared_redis_client(force=force)
            else:
                self._redis_client = get_cached_redis_client()
            if self._redis_client is None:
                return None
        if (
            not force
            and not self._tombstones_shared
            and time.monotonic() < self._tombstone_retry_at
        ):
            return None
        return self._redis_client

    def _tombstone_failed(self, exc: Exception, action: str) -> None:
        self._tombstones_shared = False
        self._tombstone_retry_at = time.monotonic() + self.tombstone_retry_sec
        logger.warning(
            "会话删除墓碑%s失败（%s），本实例回退进程内墓碑，%.0f 秒后重试共享墓碑",
            action,
            exc,
            self.tombstone_retry_sec,
        )

    def _remember_pending_tombstone(
        self, user_id: str, session_id: str, token: str
    ) -> None:
        """记录故障期删除，等 Redis 恢复后补写共享墓碑 / 纪元。"""
        key = (user_id, session_id)
        now = time.monotonic()
        with self._tombstone_lock:
            self._pending_shared_tombstones[key] = (
                token,
                now + self.tombstone_ttl_sec,
            )
            self._pending_shared_tombstones.move_to_end(key)
            self._evict_user_fair_locked(
                self._pending_shared_tombstones,
                self.max_tombstones,
                lambda candidate: candidate[0],
            )

    def replay_pending_tombstones(self, limit: int = 20, budget_sec: float = 2.0) -> int:
        """Redis 恢复后补写故障期的共享墓碑与会话纪元（幂等）。

        返回本次成功补写条数；失败时保留剩余条目并重新进入冷却，等待
        下一次触发。已过期的条目直接丢弃（墓碑窗口已过，补写没有意义）。
        ``budget_sec`` 是本次补写的总预算：每条要 SET + INCR 两次同步
        Redis 往返，跨区 / 过载的高延迟下 20 条可阻塞调用线程数十秒，
        超预算即停，剩余条目留待下一次触发（这是尽力而为的后台补偿）。
        """
        with self._tombstone_lock:
            pending = list(self._pending_shared_tombstones.items())[:limit]
        if not pending:
            return 0
        client = self._shared_tombstones(force=True)
        if client is None:
            return 0
        from utils.tombstones import EPOCH_TTL_SEC, bump_epoch

        deadline = time.monotonic() + max(0.0, budget_sec)
        now = time.monotonic()
        replayed = 0
        for (user_id, session_id), (token, expires) in pending:
            if time.monotonic() >= deadline:
                break
            remaining = expires - now
            key = (user_id, session_id)
            # 快照之后删除可能已被回滚（unmark 撤销了待补写条目）或同键又有
            # 新的删除：写前复查，补写一条已撤销的墓碑会把回滚固化成真实删除
            with self._tombstone_lock:
                current = self._pending_shared_tombstones.get(key)
            if current is None or current[0] != token:
                continue
            if remaining < 1:
                with self._tombstone_lock:
                    current = self._pending_shared_tombstones.get(key)
                    if current is not None and current[0] == token:
                        self._pending_shared_tombstones.pop(key, None)
                continue
            try:
                client.set(
                    self._deleted_key(user_id, session_id),
                    token,
                    nx=True,
                    ex=max(1, int(remaining)),
                )
                # 写后复查：unmark 已把条目撤销（它的 Redis 删除可能发生在本
                # 次 SET 之前）时必须补偿删除刚补写的墓碑，否则已回滚的删除
                # 被固化；token 匹配保证不会误删其它请求的墓碑
                with self._tombstone_lock:
                    current = self._pending_shared_tombstones.get(key)
                    kept = current is not None and current[0] == token
                if not kept:
                    client.eval(
                        _UNMARK_TOMBSTONE_LUA,
                        1,
                        self._deleted_key(user_id, session_id),
                        token,
                    )
                    continue
                bump_epoch(client, user_id, session_id, EPOCH_TTL_SEC)
            except Exception as exc:  # noqa: BLE001 - 保留剩余条目下次再试
                self._tombstone_failed(exc, "补写")
                break
            with self._tombstone_lock:
                current = self._pending_shared_tombstones.get(key)
                if current is not None and current[0] == token:
                    self._pending_shared_tombstones.pop(key, None)
            replayed += 1
        if replayed:
            self._tombstones_shared = True
            self._tombstone_retry_at = 0.0
            logger.info("已补写 %d 条故障期的共享删除墓碑", replayed)
        return replayed

    def _maybe_replay_pending(self) -> None:
        """有界触发补写（最多每 5 秒一次），避免每个请求都尝试 Redis。

        节流判定与补写循环在同一把非阻塞单飞锁内：并发请求不会同时穿透
        check-then-set，也不会在一轮补写（最长 20 条 × 数秒）还没结束时
        再起一轮——重复 SET 虽幂等，重复 INCR 会话纪元与写放大没有意义。
        请求线程拿不到锁直接跳过（补写本来就是尽力而为的后台补偿）。
        """
        if not self._pending_shared_tombstones:
            return
        if not self._replay_flight_lock.acquire(blocking=False):
            return
        try:
            now = time.monotonic()
            if now < self._pending_replay_at:
                return
            try:
                self.replay_pending_tombstones()
            finally:
                # 冷却从完成时刻起算：一轮补写耗时超过 5 秒时，按开始时刻
                # 设置的窗口已经过期，积压未清会背靠背阻塞下一个调用线程
                self._pending_replay_at = time.monotonic() + 5.0
        finally:
            self._replay_flight_lock.release()

    def mark_deleted(self, user_id: str, session_id: str) -> str:
        """记录短时墓碑，阻止在途对话把刚删除的会话写回，返回本请求的 token。

        配置 Redis 时同时写入共享墓碑（TTL 与本地一致；``SET NX`` 不覆盖
        其它实例已有的墓碑），其它实例的新请求也能看到该会话已删除。
        删除失败回滚时用 token 只撤销本请求写入的墓碑。
        """
        token = uuid.uuid4().hex
        key = self._session_key(user_id, session_id)
        now = time.monotonic()
        with self._tombstone_lock:
            self._deleted_sessions[key] = (now, token)
            self._deleted_sessions.move_to_end(key)
            # 先清掉已过期的墓碑，避免仍有效的墓碑被容量上限淘汰
            expired = [
                candidate
                for candidate, at in self._deleted_sessions.items()
                if now - at[0] > self.tombstone_ttl_sec
            ]
            for candidate in expired:
                del self._deleted_sessions[candidate]
            self._evict_user_fair_locked(
                self._deleted_sessions,
                self.max_tombstones,
                lambda candidate: candidate.split("\n", 1)[0],
            )
        # 删除是低频关键路径：跳过失败冷却真实写入一次，冷却期静默跳过
        # 会让其它实例看不到这次删除（在途回合可把会话写回）
        client = self._shared_tombstones(force=True)
        if client is None:
            self._remember_pending_tombstone(user_id, session_id, token)
        if client is not None:
            try:
                # NX：不覆盖其它实例已有的墓碑（否则回滚时会误删对方的保护）
                client.set(
                    self._deleted_key(user_id, session_id),
                    token,
                    nx=True,
                    ex=int(self.tombstone_ttl_sec),
                )
            except Exception as exc:  # noqa: BLE001 - 墓碑失败不影响删除本身
                self._tombstone_failed(exc, "写入")
                self._remember_pending_tombstone(user_id, session_id, token)
            else:
                self._tombstones_shared = True
                self._tombstone_retry_at = 0.0
            # 会话纪元：与 utils.tombstones 共用键约定，单调递增且不随墓碑
            # 撤销回退。删除前启动的在途回合在落库守卫处按纪元变化被否决，
            # 「从未存在 / 并发删除后撤销墓碑」的路径不再留下幽灵写回窗口
            from utils.tombstones import EPOCH_TTL_SEC, bump_epoch

            try:
                bump_epoch(client, user_id, session_id, EPOCH_TTL_SEC)
            except Exception as exc:  # noqa: BLE001 - 纪元失败由墓碑兜底
                logger.warning("写入会话纪元失败：%s", redact_secret(exc))
                # 重试一次：redis-py 会丢弃坏连接，主从切换 / 瞬断后的
                # 重试通常经新连接成功。仍失败时登记待补写，Redis 恢复后
                # 由 replay_pending_tombstones 补 INCR（SET NX 对已写入的
                # 墓碑是幂等空操作）；回滚删除时 unmark 按 token 撤销待补写
                # 条目，不会给已回滚的删除补纪元
                try:
                    bump_epoch(client, user_id, session_id, EPOCH_TTL_SEC)
                except Exception as retry_exc:  # noqa: BLE001 - 同上
                    logger.warning(
                        "重试写入会话纪元失败：%s", redact_secret(retry_exc)
                    )
                    self._remember_pending_tombstone(
                        user_id, session_id, token
                    )
        self._maybe_replay_pending()
        return token

    def reassert_deleted(self, user_id: str, session_id: str, token: str) -> None:
        """删除已成功执行：以本请求的 token 重新主张共享墓碑（覆盖旧值）。

        并发删除同一会话时，后到者的 ``SET NX`` 落败、先到者（墓碑所有者）
        可能因「会话已不存在」回滚并用 token 匹配删掉唯一的共享墓碑：
        成功删除方在删除后覆盖为自己的 token，原所有者的回滚按旧 token
        匹配不再命中，已删除会话在其它实例上保留删除保护。
        覆盖只发生在删除成功之后，不会抢占真正需要回滚的墓碑。
        """
        key = self._session_key(user_id, session_id)
        now = time.monotonic()
        with self._tombstone_lock:
            self._deleted_sessions[key] = (now, token)
            self._deleted_sessions.move_to_end(key)
            # 与 mark_deleted 同口径维护容量不变量：重新主张走覆盖写入，
            # 不裁剪的话表可短暂超过 max_tombstones，破坏淘汰前提
            expired = [
                candidate
                for candidate, at in self._deleted_sessions.items()
                if now - at[0] > self.tombstone_ttl_sec
            ]
            for candidate in expired:
                del self._deleted_sessions[candidate]
            self._evict_user_fair_locked(
                self._deleted_sessions,
                self.max_tombstones,
                lambda candidate: candidate.split("\n", 1)[0],
            )
        client = self._shared_tombstones(force=True)
        if client is None:
            self._remember_pending_tombstone(user_id, session_id, token)
            return
        try:
            client.set(
                self._deleted_key(user_id, session_id),
                token,
                ex=int(self.tombstone_ttl_sec),
            )
        except Exception as exc:  # noqa: BLE001 - 墓碑失败不影响删除本身
            self._tombstone_failed(exc, "重写")
            self._remember_pending_tombstone(user_id, session_id, token)
        else:
            self._tombstones_shared = True
            self._tombstone_retry_at = 0.0

    def unmark_deleted(
        self, user_id: str, session_id: str, token: str | None = None
    ) -> None:
        """撤销墓碑（删除失败时使用）。

        传入 token 时只撤销本请求写入的那条（本地条目 token 匹配、共享
        墓碑值等于 token 才删除）；不传时保持旧的整条撤销语义。
        """
        key = self._session_key(user_id, session_id)
        with self._tombstone_lock:
            if token is None:
                self._deleted_sessions.pop(key, None)
            else:
                current = self._deleted_sessions.get(key)
                if current is not None and current[1] == token:
                    self._deleted_sessions.pop(key, None)
            # 删除被回滚：待补写条目一并撤销，恢复后不能补出「已撤销」的墓碑
            pending_key = (user_id, session_id)
            pending = self._pending_shared_tombstones.get(pending_key)
            if pending is not None and (token is None or pending[0] == token):
                self._pending_shared_tombstones.pop(pending_key, None)
        # 回滚是低频关键路径：与 CLI 的 unmark_session_deleted 同一口径跳过
        # 失败冷却真实触达一次——冷却期静默跳过会让「删除失败但墓碑残留」
        # 的会话在其它实例上一直不可写
        client = self._shared_tombstones(force=True)
        if client is None:
            return
        try:
            if token is None:
                client.delete(self._deleted_key(user_id, session_id))
            else:
                client.eval(
                    _UNMARK_TOMBSTONE_LUA,
                    1,
                    self._deleted_key(user_id, session_id),
                    token,
                )
        except Exception as exc:  # noqa: BLE001 - 留着墓碑由 TTL 过期更安全
            self._tombstone_failed(exc, "撤销")

    def shared_tombstones_active(self) -> bool:
        """共享墓碑是否在用（配置了 Redis 且最近一次写入成功）。"""
        self._maybe_replay_pending()
        return self._tombstones_shared

    def has_local_tombstone(self, user_id: str, session_id: str) -> bool:
        """本进程此刻是否已有该会话的有效墓碑（不含共享 Redis）。

        删除入口用它区分「already_marked 来自本进程早先的删除」与「只因
        其它实例写了共享墓碑」：只有后者在本次删除失败 / 回滚时才应撤销
        本请求刚写的本地条目（token 匹配），不能把本进程既有的合法墓碑
        一起撤掉（重复删除的删除保护）。
        """
        key = self._session_key(user_id, session_id)
        now = time.monotonic()
        with self._tombstone_lock:
            entry = self._deleted_sessions.get(key)
            if entry is None:
                return False
            created, _token = entry
            if now - created <= self.tombstone_ttl_sec:
                return True
            self._deleted_sessions.pop(key, None)
            return False

    def is_recently_deleted(
        self,
        user_id: str,
        session_id: str | None,
        *,
        replay_pending: bool = True,
        force_shared: bool = False,
        in_write_lock: bool = False,
    ) -> bool:
        if not session_id:
            return False
        if replay_pending:
            # 存储层落库守卫在写锁 / 事务内调用本方法：补写 N 条待同步
            # 墓碑（每条两次 Redis 往返）会把临界区拖过文件锁的 6 秒预算，
            # 由请求入口 / 删除流程 / 健康检查负责补写即可
            self._maybe_replay_pending()
        key = self._session_key(user_id, session_id)
        remaining: float | None = None
        token = ""
        with self._tombstone_lock:
            entry = self._deleted_sessions.get(key)
            if entry is not None:
                created, token = entry
                elapsed = time.monotonic() - created
                if elapsed <= self.tombstone_ttl_sec:
                    remaining = self.tombstone_ttl_sec - elapsed
                else:
                    self._deleted_sessions.pop(key, None)
        # 落库守卫传 force_shared：冷却窗口内也要真实读一次共享墓碑，否则
        # Redis 恢复后 60 秒内提交的在途回合看不到其它实例的删除。已有
        # 客户端时才跳过重试窗口；客户端尚未创建时不做现场 from_url+ping
        # （写锁内 1.5 秒级 socket 超时），交给工厂冷却/后台补写
        client = self._shared_tombstones(
            force=force_shared and self._redis_client is not None,
            allow_create=not in_write_lock,
        )
        if client is not None:
            try:
                if remaining is not None:
                    # 本地墓碑仍有效：顺带补写共享墓碑（首次写入失败后的
                    # 自愈）。TTL 用剩余时长，不延长删除窗口；NX 不覆盖
                    # 其它实例已有的墓碑
                    client.set(
                        self._deleted_key(user_id, session_id),
                        token,
                        nx=True,
                        ex=max(1, int(remaining)),
                    )
                    # 写后复查：并发回滚可能已在本次 SET 之前按 token 撤销
                    # 本地条目（并删掉共享墓碑），迟到的补写会把回滚固化成
                    # 真实删除。token 匹配保证不会误删其它请求新写的墓碑
                    with self._tombstone_lock:
                        current = self._deleted_sessions.get(key)
                        kept = current is not None and current[1] == token
                    if not kept:
                        client.eval(
                            _UNMARK_TOMBSTONE_LUA,
                            1,
                            self._deleted_key(user_id, session_id),
                            token,
                        )
                    self._tombstones_shared = True
                    self._tombstone_retry_at = 0.0
                    return True
                exists = bool(
                    client.exists(self._deleted_key(user_id, session_id))
                )
            except Exception as exc:  # noqa: BLE001 - 读失败时回退进程内墓碑
                self._tombstone_failed(exc, "读取")
            else:
                self._tombstones_shared = True
                self._tombstone_retry_at = 0.0
                return exists
        return remaining is not None

    def recently_deleted_many(
        self,
        user_id: str,
        session_ids: Any,
        *,
        status_out: dict[str, Any] | None = None,
    ) -> set[str]:
        """批量版 :meth:`is_recently_deleted`：一次流水线代替逐键 EXISTS。

        备份恢复按会话整批查询墓碑（备份可含数十万个互不相同的会话 ID）；
        逐键 EXISTS 意味着同等数量的串行网络往返，单个请求即可占用全局
        导入槽数分钟。本地墓碑语义与单键一致（命中即返回 True，并尽力
        补写共享墓碑）；其余 ID 按 500 个一批 ``pipeline().exists``，
        后端故障时按 ``_tombstone_failed`` 降级并回退进程内结论。

        ``status_out`` 传入 dict 时回填 ``shared_checked``：本次是否真的
        查过共享墓碑通道。共享通道不可用 / 读取失败时为 False——调用方
        （备份恢复）据此提示「刚删除的会话可能被写回」，不能把 fail-open
        结论静默当成「没有会话被删」。
        """
        ids = list(dict.fromkeys(sid for sid in session_ids if sid))
        if not ids:
            return set()
        # 测试替身 / 子类覆盖了单键实现时按逐键语义执行（批量是纯优化，
        # 不能绕过被替换的行为）
        single = self.is_recently_deleted
        if getattr(single, "__func__", None) is not AligoWebApp.is_recently_deleted:
            if status_out is not None:
                status_out["shared_checked"] = False
            return {sid for sid in ids if single(user_id, sid)}
        self._maybe_replay_pending()
        now = time.monotonic()
        deleted: set[str] = set()
        shared_heal: list[tuple[str, str, float]] = []
        pending: list[str] = []
        with self._tombstone_lock:
            for session_id in ids:
                key = self._session_key(user_id, session_id)
                entry = self._deleted_sessions.get(key)
                if entry is None:
                    pending.append(session_id)
                    continue
                created, token = entry
                elapsed = now - created
                if elapsed <= self.tombstone_ttl_sec:
                    deleted.add(session_id)
                    shared_heal.append(
                        (session_id, token, self.tombstone_ttl_sec - elapsed)
                    )
                else:
                    self._deleted_sessions.pop(key, None)
                    pending.append(session_id)
        client = self._shared_tombstones()
        if client is None:
            if status_out is not None:
                status_out["shared_checked"] = False
            return deleted
        if status_out is not None:
            status_out["shared_checked"] = True
        try:
            for session_id, token, remaining in shared_heal:
                # 与单键路径同一自愈语义：本地墓碑仍有效时顺带补写共享
                # 墓碑（首次写入失败后），NX 不覆盖其它实例已有的墓碑
                client.set(
                    self._deleted_key(user_id, session_id),
                    token,
                    nx=True,
                    ex=max(1, int(remaining)),
                )
                # 写后复查（同单键路径）：并发回滚撤销本地条目后，迟到的
                # 补写必须按 token CAS 撤回，否则已回滚的删除被固化
                with self._tombstone_lock:
                    current = self._deleted_sessions.get(
                        self._session_key(user_id, session_id)
                    )
                    kept = current is not None and current[1] == token
                if not kept:
                    client.eval(
                        _UNMARK_TOMBSTONE_LUA,
                        1,
                        self._deleted_key(user_id, session_id),
                        token,
                    )
            if pending:
                pipeline_factory = getattr(client, "pipeline", None)
                if callable(pipeline_factory):
                    chunk_size = 500
                    for start in range(0, len(pending), chunk_size):
                        chunk = pending[start : start + chunk_size]
                        pipe = pipeline_factory(transaction=False)
                        for session_id in chunk:
                            pipe.exists(self._deleted_key(user_id, session_id))
                        for session_id, found in zip(chunk, pipe.execute()):
                            if found:
                                deleted.add(session_id)
                else:
                    # 测试桩 / 精简客户端没有 pipeline：退回逐键 EXISTS
                    # （仍在同一异常语义内，失败整体降级）
                    for session_id in pending:
                        if client.exists(self._deleted_key(user_id, session_id)):
                            deleted.add(session_id)
        except Exception as exc:  # noqa: BLE001 - 读失败时回退进程内墓碑
            self._tombstone_failed(exc, "批量读取")
            if status_out is not None:
                status_out["shared_checked"] = False
            return deleted
        self._tombstones_shared = True
        self._tombstone_retry_at = 0.0
        return deleted

    def close_all(self) -> None:
        """关闭所有会话（进程退出时调用）。

        仍在收尾的会话（在途回合 / drain）不在这里关闭：停机时 uvicorn
        只取消请求任务、不等待其结束就调用本方法，关闭正在使用的 runtime
        会让随后的落库线程失去存储连接，而 PG 侧 close 还可能卡在等
        advisory 锁（最长 30 秒）。drain 超时后占用计数已归零、但写入
        线程仍在后台的会话同样跳过。这些连接随进程退出由操作系统回收。
        """
        with self._sessions_lock:
            # 停机清扫之后不再接受新构造完成的结果：close_all 已快速失败
            # 未来请求，构造线程把 candidate 插回已清空的缓存会导致该会话
            # （含 PG 连接 / 整账号快照）在停机后无人关闭
            self._closing = True
            self._sessions_generation += 1
            sessions = list(self.sessions.values())
            self.sessions.clear()
        for session in sessions:
            if session.in_use():
                continue
            # drain 超时后占用计数已归零，但写入线程仍在后台继续：此时
            # close 会让迟到写入在已关闭连接上重连，且 PG close 会等
            # 实例锁（写线程持锁期间最长 30 秒）冻结停机
            if _session_has_pending_writes(session):
                continue
            session.close()

    def drop_session_if_closing(self, session: _WebSession) -> None:
        """停机期间关闭取消回调里迟到的会话。

        ``_get_session_marked`` 被取消时构造线程仍会完成并 ``begin_turn``，
        回调只补 ``end_turn``。若停机清扫此时已跑过（会话被跳过未关闭 /
        构造跨越代际未插入），该会话及其 PG 连接无人回收——仅在 _closing
        时关闭，正常断连仍保留缓存会话。
        """
        if not self._closing:
            return
        with self._sessions_lock:
            for key, item in list(self.sessions.items()):
                if item is session:
                    del self.sessions[key]
                    break
        if session.in_use() or _session_has_pending_writes(session):
            return
        session.close()

    def lock_for(self, user_id: str) -> asyncio.Lock:
        """同一用户的请求串行处理，避免长期记忆并发写覆盖。

        锁表是弱引用容器：锁只在「被某处强引用」（请求协程 / 等待者）时
        留在表中，空闲后自动回收，因此不需要（也不能）手工淘汰——调用方
        从本方法返回到真正 ``await lock.acquire()`` 之间有一个事件循环
        让出点，此刻手工淘汰会让同一用户的两个请求各拿一把锁并行执行。
        表满（并发度超过上限）时新用户共享兜底锁，内存仍有界。
        """
        now = time.monotonic()
        lock = self.locks.get(user_id)
        overflow_busy = self.overflow_lock.locked() or bool(
            getattr(self.overflow_lock, "_waiters", None)
        )
        if isinstance(self.overflow_lock, _BorrowableOverflowLock):
            overflow_busy = overflow_busy or self.overflow_lock.borrowed(now)
        if lock is None and overflow_busy:
            # 兜底锁仍被占用（锁表曾满，或已借出但调用方还没 acquire）：
            # 新请求继续共用兜底锁。否则锁表腾出空位后，同一用户的上一个
            # 请求还持着兜底锁，这里会新建私有锁与之并行，按用户串行失效
            self._mark_overflow_borrowed(now)
            return self.overflow_lock
        if lock is None:
            if len(self.locks) >= self.max_locks:
                # 所有锁都在使用中：共享兜底锁（并发高峰下新用户串行，但内存有界）
                self._mark_overflow_borrowed(now)
                return self.overflow_lock
            lock = asyncio.Lock()
            self.locks[user_id] = lock
        return lock

    def _mark_overflow_borrowed(self, now: float) -> None:
        if isinstance(self.overflow_lock, _BorrowableOverflowLock):
            self.overflow_lock.mark_borrowed(now + _OVERFLOW_BORROW_TTL_SEC)

    def try_begin_import(self, client: str) -> bool:
        """登记一个占导入槽的请求；同一来源已有导入在途时返回 False。

        同 IP 并发导入上限为 1（见 ``__init__`` 中的槽位说明）：慢速上传
        无法用两个连接独占全部全局槽位。登记必须在读请求体之前完成，
        释放放在占用全局槽位的同一 ``finally`` 里。
        """
        key = client or "unknown"
        with self._import_inflight_lock:
            if self._import_inflight.get(key):
                return False
            self._import_inflight[key] = 1
            return True

    def end_import(self, client: str) -> None:
        with self._import_inflight_lock:
            self._import_inflight.pop(client or "unknown", None)

    def begin_user_import(self, user_id: str) -> None:
        """标记该用户开始恢复备份并推进恢复纪元（写入前调用）。"""
        with self._importing_users_lock:
            self._importing_users.add(user_id)
            # 纪元由全局单调计数器分配（不是按用户自增）：淘汰后重建的
            # 条目不会与旧纪元撞值，导出端「取号 ≠ 复核」仍能可靠识别
            self._import_seq += 1
            self._import_epochs[user_id] = self._import_seq
            self._import_epochs.move_to_end(user_id)
            while len(self._import_epochs) > _IMPORT_EPOCH_MAX:
                self._import_epochs.popitem(last=False)

    def end_user_import(self, user_id: str) -> None:
        """恢复结束（成功 / 失败）后解除标记；纪元保持不变。"""
        with self._importing_users_lock:
            self._importing_users.discard(user_id)

    def is_user_import_active(self, user_id: str) -> bool:
        with self._importing_users_lock:
            return user_id in self._importing_users

    def begin_pending_import(self, user_id: str) -> None:
        """登记用户的导入已准入（排队 / 执行中）；只影响错误文案。"""
        with self._importing_users_lock:
            self._pending_imports.add(user_id)

    def end_pending_import(self, user_id: str) -> None:
        """导入执行器返回 / 取消后解除排队登记。"""
        with self._importing_users_lock:
            self._pending_imports.discard(user_id)

    def is_import_pending(self, user_id: str) -> bool:
        with self._importing_users_lock:
            return user_id in self._pending_imports

    def export_start_epoch(self, user_id: str) -> int | None:
        """导出读取起点：返回当前纪元；正在恢复时返回 ``None``。

        「是否在恢复」与纪元读取在同一把锁内完成，恢复开始要么发生在
        取号之前（返回 None，直接拒绝），要么让纪元在读完时不一致。
        """
        with self._importing_users_lock:
            if user_id in self._importing_users:
                return None
            return self._import_epochs.get(user_id, 0)

    def import_generation(self, user_id: str) -> tuple[bool, int]:
        """原子读取（是否正在恢复, 当前纪元），供导出读完后的复核。"""
        with self._importing_users_lock:
            return (
                user_id in self._importing_users,
                self._import_epochs.get(user_id, 0),
            )


def _remember_idempotent(
    idempotency: Any,
    idem_key: Any,
    *,
    user_id: str,
    request_session_id: str | None,
    resolved_session_id: str,
    key: str,
    endpoint: str,
    message: str,
    payload: dict[str, Any],
    client_turn_id: str = "",
) -> None:
    """写入幂等缓存，并在「解析后的会话 id」下再索引一份。

    新会话首条消息的请求不带 session_id（键用空串），客户端在处理 SSE
    session 帧后才知道服务端生成的会话 id，同键重试会带上它；只写请求
    session 的键会让这类重试永远 miss、重新执行一遍。两处都写入，重试
    无论用哪个 id 都能回放（成功响应或未完成标记）。

    ``client_turn_id`` 作为轮次标签随条目保存：删除最后一轮时按轮次精确
    清理（``IdempotencyCache.discard_turn``），不会连带作废同会话其它
    轮次的回放与防重标记。
    """
    idempotency.put(idem_key, payload, turn_id=client_turn_id or "")
    request_session = request_session_id or ""
    if resolved_session_id and resolved_session_id != request_session:
        idempotency.put(
            make_key(
                user_id,
                resolved_session_id,
                key,
                endpoint=endpoint,
                message=message,
            ),
            payload,
            turn_id=client_turn_id or "",
        )


def _request_id(request: Request) -> str:
    return str(getattr(request.state, "request_id", "") or "")


@functools.lru_cache(maxsize=8)
def _trusted_proxy_networks(raw: str) -> tuple[Any, ...]:
    """解析 TRUSTED_PROXY_CIDRS（逗号分隔 CIDR）；非法项告警并忽略。"""
    networks: list[Any] = []
    for item in str(raw or "").split(","):
        # 与 _is_allowed_host 同口径：K8s / docker --env-file 会把逗号列表
        # 逐项连引号注入（"a","b"），只 strip 会让每个 CIDR 都解析失败、
        # 可信网段集合为空，XFF 被整体忽略后全部客户端共用一个限流桶
        item = item.strip().strip("\"'").strip()
        if not item:
            continue
        try:
            network = ipaddress.ip_network(item, strict=False)
        except ValueError:
            logger.warning("TRUSTED_PROXY_CIDRS 项 %r 非法，已忽略", item)
            continue
        # 映射形式（::ffff:a.b.c.d/N，N>=96）规范化为等价 IPv4 网段：
        # 否则只有映射形式对端能命中，普通 IPv4 对端（反代以 IPv4 连入）
        # 永远判为不可信，XFF 被静默忽略
        if network.version == 6 and network.prefixlen >= 96:
            mapped = getattr(network.network_address, "ipv4_mapped", None)
            if mapped is not None:
                network = ipaddress.ip_network(
                    f"{mapped}/{network.prefixlen - 96}", strict=False
                )
        networks.append(network)
    return tuple(networks)


def _is_trusted_proxy_peer(peer: str) -> bool:
    """对端地址是否在可信代理网段内（非 IP 对端一律不可信）。

    双栈监听时对端可能以 IPv4 映射形式出现（``::ffff:172.18.0.1``）。运维
    常把日志里看到的映射形式直接写进 ``TRUSTED_PROXY_CIDRS``：原始地址与
    映射后的 IPv4 地址都要参与匹配，否则这类配置永远不命中（XFF 被整体
    忽略、所有客户端共用代理 IP 的限流桶）。
    """
    try:
        address = ipaddress.ip_address(str(peer or ""))
    except ValueError:
        # "testclient" / "unknown" / UNIX socket 等非 IP 对端
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    candidates = (address,) if mapped is None else (address, mapped)
    for network in _trusted_proxy_networks(
        str(RATE_LIMIT_CONFIG.get("trusted_proxy_cidrs", ""))
    ):
        for candidate in candidates:
            if network.version == candidate.version and candidate in network:
                return True
    return False


def _last_hop_address(value: str) -> str:
    """解析 X-Forwarded-For 末跳：裸 IP、``[IPv6]``/``[IPv6]:port``、``IP:port``。

    返回规范化后的地址（端口被剥离）；无法解析返回空串。只接受上述三种
    形式，任意字符串不能各自成为限流桶（防伪造绕过）。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        return text
    if text.startswith("[") and "]" in text:
        host, sep, rest = text[1:].partition("]")
        if sep and (not rest or _valid_port(rest[1:]) and rest.startswith(":")):
            try:
                if ipaddress.ip_address(host).version == 6:
                    return host
            except ValueError:
                return ""
        return ""
    if text.count(":") == 1:
        host, _, port = text.rpartition(":")
        if _valid_port(port):
            try:
                if ipaddress.ip_address(host).version == 4:
                    return host
            except ValueError:
                return ""
    return ""


def _valid_port(text: str) -> bool:
    # isascii 先挡住 '²' 等 isdigit() 为真但 int() 抛 ValueError 的字符：
    # 头值按 latin-1 解码后 obs-text 字节（0x80-0xFF）会变成这类字符。
    # 端口最多 5 位：更长的数字串会触发 CPython int(str) 的 4300 位转换
    # 上限（ValueError），把无法解析的头值变成接口 500 且不计限流
    return (
        text.isascii()
        and text.isdigit()
        and len(text) <= 5
        and 1 <= int(text) <= 65535
    )


_xff_warn_lock = threading.Lock()
_xff_warn_last = 0.0
_XFF_WARN_INTERVAL_SEC = 60.0


def _warn_unparsable_forwarded_hop(request: Request, candidate: str) -> None:
    """XFF 第 N 跳不是合法 IP 时告警（进程内 ≤1 条/分钟，经日志脱敏截断）。"""
    global _xff_warn_last
    now = time.monotonic()
    with _xff_warn_lock:
        if now - _xff_warn_last < _XFF_WARN_INTERVAL_SEC:
            return
        _xff_warn_last = now
    logger.warning(
        "TRUST_PROXY_HEADERS=1 但 X-Forwarded-For 第 N 跳不是合法 IP（%r），"
        "已回退 TCP 对端 %s；请让最近一跳代理写入裸 IP 或 [IPv6]/IP:port"
        "（层数由 TRUST_PROXY_HOPS 配置）",
        _safe_log_text(candidate)[:64],
        request.client.host if request.client else "unknown",
    )


def _warn_short_forwarded_chain(request: Request, length: int, hops: int) -> None:
    """XFF 链长不足 TRUST_PROXY_HOPS 时告警（进程内 ≤1 条/分钟）。"""
    global _xff_warn_last
    now = time.monotonic()
    with _xff_warn_lock:
        if now - _xff_warn_last < _XFF_WARN_INTERVAL_SEC:
            return
        _xff_warn_last = now
    logger.warning(
        "TRUST_PROXY_HOPS=%d 但 X-Forwarded-For 只有 %d 跳，"
        "已回退 TCP 对端 %s；请让每一层代理都按标准追加 XFF，"
        "或把 TRUST_PROXY_HOPS 调回实际的代理层数",
        hops,
        length,
        request.client.host if request.client else "unknown",
    )


def _trust_proxy_hops() -> int:
    """可信代理层数（TRUST_PROXY_HOPS，默认 1）：XFF 取倒数第 N 跳。

    CDN → nginx → 应用这类多层部署里，nginx 以
    ``$proxy_add_x_forwarded_for`` 追加的是 CDN 出口地址，恒定「取末跳」
    会让所有客户端共用同一个限流桶（一个客户端即可打满全站额度）。
    1..8 之外的配置按 1 处理（只取末跳，与旧行为一致）。
    """
    try:
        hops = int(RATE_LIMIT_CONFIG.get("trust_proxy_hops", 1))
    except (TypeError, ValueError):
        return 1
    if not 1 <= hops <= 8:
        return 1
    return hops


def _client_host(request: Request) -> str:
    """限流使用的客户端地址。

    默认取 TCP 对端地址。部署在反向代理后面时设置 ``TRUST_PROXY_HEADERS=1``，
    改为取 ``X-Forwarded-For`` 的倒数第 ``TRUST_PROXY_HOPS`` 跳地址（默认
    1 = 直接对端代理追加的真实客户端，如 nginx
    ``$proxy_add_x_forwarded_for``）；且只信任来自 ``TRUSTED_PROXY_CIDRS``
    （默认仅回环）的对端写入的 XFF——否则任意可达对端可自选限流身份。
    末跳接受裸 IP、``[IPv6]`` / ``[IPv6]:port`` 与 ``IP:port``（端口剥离）；
    无法解析或链长不足时回退 TCP 对端并告警。取倒数第几跳而不是第一个：
    客户端自带的伪造值只会出现在更前面，轮换它不能获得新桶。
    """
    peer = request.client.host if request.client else ""
    if RATE_LIMIT_CONFIG.get("trust_proxy_headers"):
        # 代理可能以多条独立头行追加（RFC 7230：多个同名头行等价于按
        # 顺序逗号拼接），只读第一行会把客户端自带的 XFF 当成实际值——
        # 逐请求更换即可获得新桶 / 污染他人桶。合并全部头行后按层数取跳。
        getlist = getattr(request.headers, "getlist", None)
        if callable(getlist):
            values = getlist("x-forwarded-for")
        else:
            values = [request.headers.get("x-forwarded-for") or ""]
        forwarded = ",".join(str(value) for value in values if value)
        if forwarded:
            # Unix socket 监听时 uvicorn 把 scope["client"] 置为 None，
            # 对端无法用 CIDR 表达：由 TRUST_PROXY_UNIX_SOCKET 显式开启
            # （socket 文件权限负责限制谁可连接）
            trusted_peer = (
                not peer
                and bool(RATE_LIMIT_CONFIG.get("trust_proxy_unix_socket"))
            ) or _is_trusted_proxy_peer(peer)
            if not trusted_peer:
                # 非可信对端的 XFF 一律忽略：任意可达客户端不能自选身份
                _warn_untrusted_forwarded(request, peer)
            else:
                hops = _trust_proxy_hops()
                parts = [part.strip() for part in forwarded.split(",")]
                if len(parts) < hops:
                    # 链长不足：配置的代理层数与实际不符，不能拿更早的
                    # 一跳冒充客户端（那可能是客户端自带的伪造值）
                    _warn_short_forwarded_chain(request, len(parts), hops)
                    return peer or "unknown"
                candidate = parts[-hops]
                host = _last_hop_address(candidate)
                if host:
                    return host[:64]
                _warn_unparsable_forwarded_hop(request, candidate)
    return peer or "unknown"


_xff_peer_warn_lock = threading.Lock()
_xff_peer_warn_last = 0.0


def _warn_untrusted_forwarded(request: Request, peer: str) -> None:
    """非可信对端携带 XFF 时告警（进程内 ≤1 条/分钟）。"""
    global _xff_peer_warn_last
    now = time.monotonic()
    with _xff_peer_warn_lock:
        if now - _xff_peer_warn_last < _XFF_WARN_INTERVAL_SEC:
            return
        _xff_peer_warn_last = now
    if not peer:
        # Unix socket 对端的 scope["client"] 为 None，无法用 CIDR 表达；
        # 继续提示「在 TRUSTED_PROXY_CIDRS 中声明」会把运维引向永不命中
        # 的配置
        logger.warning(
            "TRUST_PROXY_HEADERS=1 但对端是 Unix socket（无法用 "
            "TRUSTED_PROXY_CIDRS 表达），已忽略其 X-Forwarded-For；"
            "UDS 反代请设置 TRUST_PROXY_UNIX_SOCKET=1，并用 socket 文件"
            "权限限制为仅反向代理可连接"
        )
        return
    logger.warning(
        "TRUST_PROXY_HEADERS=1 但对端 %s 不在 TRUSTED_PROXY_CIDRS 内，"
        "已忽略其 X-Forwarded-For；如确为代理请在 TRUSTED_PROXY_CIDRS 中声明",
        peer or "unknown",
    )


def _rate_identity(host: str) -> str:
    """限流桶的客户端标识：IPv6 按前缀聚合（默认 /64，可配 32..64）。

    同一前缀内可以随意轮换源地址；按完整地址做 key 时每次轮换都是
    新桶，IP 维度限流被直接绕过。
    """
    text = str(host or "").strip()
    try:
        import ipaddress

        address = ipaddress.ip_address(text)
    except ValueError:
        return text
    if address.version == 6:
        mapped = getattr(address, "ipv4_mapped", None)
        if mapped is not None:
            # IPv4 映射地址（::ffff:1.2.3.4）：按真实 IPv4 聚合，否则所有
            # IPv4 客户端都会落进 ::/64 同一个桶
            return str(mapped)
        try:
            prefix = int(RATE_LIMIT_CONFIG.get("ipv6_prefix_len", 64))
        except (TypeError, ValueError):
            prefix = 64
        if not 32 <= prefix <= 64:
            prefix = 64
        try:
            return str(ipaddress.ip_network(f"{address}/{prefix}", strict=False))
        except ValueError:
            # 带 zone id（%eth0）等异常输入：退回原文，不引入 500
            return text
    return text


def _filter_trips_by_status(
    trips: list[dict[str, Any]],
    status: str | None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """按面板状态徽标过滤行程（列表与导出同一口径）。

    ``today`` 是面板上报的浏览器本地日期：服务端（容器常为 UTC）与浏览器
    时区不一致时，徽标（浏览器 local）与筛选（服务器本地）会给出互相矛盾
    的结论；缺省保持服务器本地日期（CLI / API 兼容）。
    """
    if status is None:
        return trips
    label = {
        "active": "进行中",
        "upcoming": "即将出行",
        "past": "已结束",
    }[status]
    return [trip for trip in trips if _trip_state_label(trip, today) == label]


def _limiter_degraded(limiter: Any) -> bool:
    """限流桶当前是否降级（降级且冷却已过时主动探测一次 Redis）。

    桶的 ``degraded`` 标记只会在同一桶的成功 Redis 调用后清除；低频桶
    （weather / import / kb_import）在 Redis 恢复后可能长期没有请求，
    健康检查不能因此永远报降级（README 承诺恢复共享后自动变回 false）。
    """
    probe = getattr(limiter, "probe", None)
    if callable(probe):
        return not probe()
    return bool(getattr(limiter, "degraded", False))


def _redis_probe_factory() -> Any:
    """限流恢复探测专用的 Redis 取客户端：不等别人的创建波次。

    健康 / 指标探测有 2 秒总预算，wait=True 的工厂在并发创建波次中会跟随
    等待最多 5 秒；权威记账（check / refund）仍用 wait=True 的工厂。
    """
    return get_shared_redis_client(wait=False)


# 健康 / 指标接口对限流桶做恢复探测的总预算（秒）：7 个桶串行 EVAL 在
# 慢 Redis 恢复时最坏叠加 7×socket 超时（约 10s），健康检查 / 抓取会被
# 拖超时。单次探测上界对齐共享客户端的 socket_timeout（约 1.5s）。
RATE_LIMIT_PROBE_BUDGET_SEC = 2.0
RATE_LIMIT_PROBE_MAX_LATENCY_SEC = 1.5


_SKILLS_STATUS_TTL_SEC = 60.0
_skills_status_cache: dict[
    str, tuple[tuple[Any, ...], float, tuple[bool, int, bool, int]]
] = {}
_skills_status_cache_lock = threading.Lock()

# 数据目录可写探测：health 会被监控高频轮询，按 60 秒 TTL 复用结果，
# 避免每个探活请求都在数据目录写一次临时文件
_DATA_DIR_PROBE_TTL_SEC = 60.0
# 慢盘 / 挂起挂载上探测会阻塞调用线程：同一目录只放行一个探测者，其余
# 请求有界等待后沿用上一轮结论，不再各自写盘、不再钉住共享线程池
_DATA_DIR_PROBE_WAIT_SEC = 1.5
# 按目录分键：memory_dir() 支持运行期切换（monkeypatch MEMORY_DIR /
# ALIGO_DATA_DIR），旧目录的结论不能回答新目录的可写性
_data_dir_probe_cache: dict[str, tuple[float, str | None]] | None = {}
_data_dir_probe_lock = threading.Lock()
_data_dir_probe_events: dict[str, threading.Event] = {}


def _data_dir_status() -> str | None:
    """数据目录可写性（按目录键控的 60 秒 TTL 缓存 + 单飞探测）。"""
    global _data_dir_probe_cache
    target_path = memory_dir()
    target = str(target_path)
    now = time.monotonic()
    with _data_dir_probe_lock:
        cache = _data_dir_probe_cache
        if cache is not None:
            cached = cache.get(target)
            if cached is not None and cached[0] > now:
                return cached[1]
        event = _data_dir_probe_events.get(target)
        if event is None:
            event = threading.Event()
            _data_dir_probe_events[target] = event
            leader = True
        else:
            leader = False
    if not leader:
        # 跟随者：有界等待探测者；拿不到本轮结果就沿用同目录上一轮结论
        # （从未探测过按可写处理，健康检查自身的超时/告警兜底）
        event.wait(_DATA_DIR_PROBE_WAIT_SEC)
        with _data_dir_probe_lock:
            cache = _data_dir_probe_cache
            cached = cache.get(target) if cache is not None else None
        return cached[1] if cached is not None else None
    try:
        problem = probe_data_dir(target_path)
    except BaseException:
        with _data_dir_probe_lock:
            if _data_dir_probe_events.get(target) is event:
                _data_dir_probe_events.pop(target, None)
        event.set()
        raise
    with _data_dir_probe_lock:
        if _data_dir_probe_events.get(target) is event:
            _data_dir_probe_events.pop(target, None)
        cache = _data_dir_probe_cache
        if cache is None:
            cache = {}
            _data_dir_probe_cache = cache
        # 截止时间按探测完成时刻计：探测本身超过 TTL 时条目不会立即过期
        # （此前用探测开始前的时刻，慢盘上缓存永远命中不了）
        if len(cache) >= 8 and target not in cache:
            cache.pop(next(iter(cache)), None)
        cache[target] = (time.monotonic() + _DATA_DIR_PROBE_TTL_SEC, problem)
    event.set()
    return problem


def _skills_signature(scripts: dict[str, Path]) -> tuple[Any, ...]:
    """技能目录内容指纹：脚本 / SKILL.md 的 mtime 与大小变化即失效。"""
    items: list[tuple[Any, ...]] = []
    for name in sorted(scripts):
        script = scripts[name]
        try:
            script_stat_value = script.stat()
            script_stat: Any = (
                script_stat_value.st_mtime_ns,
                script_stat_value.st_size,
            )
        except OSError:
            script_stat = None
        skill_md = script.parent.parent / "SKILL.md"
        try:
            md_stat = skill_md.stat()
            skill_md_stat: Any = (md_stat.st_mtime_ns, md_stat.st_size)
        except OSError:
            skill_md_stat = None
        items.append((name, script_stat, skill_md_stat))
    return tuple(items)


def _skills_status() -> tuple[bool, int, bool, int]:
    """技能目录健康口径（/api/health 与 Prometheus 指标共用）。

    除「目录存在且有 agent.py」外还要有至少一个可调度技能：脚本存在但
    语法错误 / 缺 SKILL.md / 无 AgentBase 子类时，doctor 判为全部损坏，
    健康与指标不能继续报绿。静态校验（AST + frontmatter）按目录内容
    指纹做 60 秒 TTL 缓存，抓取频率高的指标接口不会每次重复解析。
    """
    root = resolve_skills_root()
    scripts = skill_scripts(root)
    found = root.is_dir()
    count = len(scripts)
    if not (found and scripts):
        return (found and bool(scripts), count, found, 0)
    signature = _skills_signature(scripts)
    cache_key = str(root)
    now = time.monotonic()
    with _skills_status_cache_lock:
        cached = _skills_status_cache.get(cache_key)
        if (
            cached is not None
            and cached[0] == signature
            and cached[1] > now
        ):
            return cached[2]
    try:
        loadable = skill_loadable_count(scripts)
    except Exception as exc:  # noqa: BLE001 - 校验失败不能把健康检查打成 500
        logger.warning("技能静态校验失败，按旧口径计为可调度：%s", exc)
        loadable = count
    result = (loadable > 0, count, found, loadable)
    with _skills_status_cache_lock:
        if len(_skills_status_cache) >= 32:
            _skills_status_cache.pop(next(iter(_skills_status_cache)), None)
        # 截止时间按校验完成时刻计：技能多 / 慢盘上校验本身接近或超过
        # TTL 时，用开始前的 now 会让条目写回即过期、高频轮询反复全量
        # 校验（与数据目录探测同口径）
        _skills_status_cache[cache_key] = (
            signature,
            time.monotonic() + _SKILLS_STATUS_TTL_SEC,
            result,
        )
    return result


def _rate_limit_info(state: AligoWebApp) -> dict[str, Any]:
    """限流后端与状态（健康检查与指标接口共用）。

    配置了 ``REDIS_URL`` 但限流器仍是进程内实现（启动时 Redis 不可用），
    同样视为降级；否则运维无法区分「未配置」与「配置了但回退了」。
    """
    backend = getattr(state.rate_limiter, "backend", "memory")
    configured = bool(STORAGE_CONFIG.get("redis_url"))
    # 各桶独立回退：任一桶处于降级都上报，不能只看用户桶；写桶也只由写
    # 接口触发，遗漏它会让 Redis 故障期间的写限流退化完全不可见
    limiters = (
        state.rate_limiter,
        state.ip_limiter,
        state.kb_limiter,
        state.weather_limiter,
        state.import_limiter,
        state.read_limiter,
        state.write_limiter,
    )
    # 探测总预算：只剩不到一次完整往返的时间时，沿用桶当前的降级标记
    # （下次健康 / 指标请求再探测），避免慢 Redis 下逐个桶叠加超时
    probe_deadline = (
        time.monotonic()
        + RATE_LIMIT_PROBE_BUDGET_SEC
        - RATE_LIMIT_PROBE_MAX_LATENCY_SEC
    )

    def _bucket_degraded(limiter: Any) -> bool:
        if time.monotonic() >= probe_deadline:
            return bool(getattr(limiter, "degraded", False))
        return _limiter_degraded(limiter)

    degraded = any(_bucket_degraded(limiter) for limiter in limiters) or (
        backend == "memory" and configured
    )
    # 键级损坏（WRONGTYPE）只影响单个键（该键回退进程内计数），不并入
    # 桶级 degraded：单独暴露数量，健康检查 / 指标才发现得了。完整键
    # （含客户端 IP 与 user_id）不随 /api/metrics 回显——该端点无鉴权，
    # 与 /api/health 只暴露计数的口径保持一致；原文留在服务端告警日志。
    corrupt_keys = sorted(
        {
            name
            for limiter in limiters
            for name in getattr(limiter, "corrupt_keys", ())
        }
    )
    return {
        "backend": backend,
        "configured": configured,
        "degraded": degraded,
        "corrupt_keys": len(corrupt_keys),
        "user_limit": state.rate_limiter.limit,
        "ip_limit": state.ip_limiter.limit,
        "kb_limit": state.kb_limiter.limit,
        "kb_import_limit": state.import_limiter.limit,
        "weather_limit": state.weather_limiter.limit,
        "read_limit": state.read_limiter.limit,
        "write_limit": state.write_limiter.limit,
        "window_sec": state.rate_limiter.window_sec,
    }


def _remember_rate_ticket(
    request: Request, bucket: str, ticket: Any
) -> None:
    """记录本次请求在某个限流桶的记账票据（供后续精确退款）。"""
    if ticket is None:
        return
    tickets = getattr(request.state, "aligo_rate_tickets", None)
    if tickets is None:
        tickets = {}
        request.state.aligo_rate_tickets = tickets
    tickets[bucket] = ticket


def _take_rate_ticket(request: Request, bucket: str) -> Any:
    """取出并移除本次请求在某个限流桶的票据（没有则 None）。"""
    tickets = getattr(request.state, "aligo_rate_tickets", None)
    if not tickets:
        return None
    return tickets.pop(bucket, None)


def _check_rate_with_ticket(
    limiter: Any, key: str
) -> tuple[float | None, Any]:
    """记录一次限流并返回（Retry-After, 票据）；老实现无票据时退化为 None。"""
    check_ticket = getattr(limiter, "check_ticket", None)
    if callable(check_ticket):
        return check_ticket(key)
    return limiter.check(key), None


def _enforce_rate_limit(
    state: AligoWebApp, user_id: str, request: Request
) -> dict[str, str]:
    """对对话接口做滑动窗口限流（按 客户端 + 用户，以及客户端 IP 两个维度）。

    Returns:
        供响应附带的额度头（X-RateLimit-Limit / Remaining / Reset）。
    """
    client = _rate_identity(_client_host(request))
    user_key = f"{client}:{user_id}"

    def _over_limit(
        limit: int, retry_after: float, *, capacity: bool = False
    ) -> HTTPException:
        """429 响应：Retry-After 取整数秒（向上取整、至少 1 秒）。

        ``capacity=True`` 表示键表容量暂满（不是该客户端额度耗尽）：
        文案单独标注，避免用户误以为被判定为高频请求。
        """
        wait_seconds = max(1, math.ceil(retry_after))
        if capacity:
            message = "限流容量暂满"
        else:
            message = "请求过于频繁"
        return HTTPException(
            status_code=429,
            detail=f"{message}，请约 {wait_seconds} 秒后重试（请求 ID：{_request_id(request)}）",
            headers={
                "Retry-After": str(wait_seconds),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(wait_seconds),
            },
        )

    # 先用 peek 检查两个桶，都有额度才记录：否则被 429 的请求会消耗
    # 另一个桶的配额，一个客户端的重试循环会把同 IP 的其它客户端一起锁死
    retry_after = state.rate_limiter.peek(user_key)
    ip_retry_after = state.ip_limiter.peek(client)
    if retry_after is not None or ip_retry_after is not None:
        # 429 的额度头描述真正触发限制的桶（等待更久的那个）
        if (retry_after or 0.0) >= (ip_retry_after or 0.0):
            limit = state.rate_limiter.limit
        else:
            limit = state.ip_limiter.limit
        capacity = isinstance(retry_after, CapacityRetry) or isinstance(
            ip_retry_after, CapacityRetry
        )
        raise _over_limit(
            limit,
            max(retry_after or 0.0, ip_retry_after or 0.0),
            capacity=capacity,
        )
    # peek 与 check 之间额度可能被并发请求抢走：check 返回非 None 时请求已
    # 超额，必须按它的结果拒绝，否则会放行超出额度的请求。先记 IP 桶再记
    # 用户桶：IP 桶拒绝时不消耗用户额度（并发下也不会）；反过来用户桶迟到
    # 拒绝只会浪费共享 IP 桶的一个名额，影响面更小
    ip_retry, ip_ticket = _check_rate_with_ticket(state.ip_limiter, client)
    if ip_retry is not None:
        raise _over_limit(
            state.ip_limiter.limit,
            ip_retry,
            capacity=isinstance(ip_retry, CapacityRetry),
        )
    _remember_rate_ticket(request, "ip", ip_ticket)
    user_retry, user_ticket = _check_rate_with_ticket(
        state.rate_limiter, user_key
    )
    if user_retry is not None:
        # 并发下多个请求都能通过 peek、逐个记录 IP 桶后才在用户桶被拒：
        # 归还刚记的 IP 名额（按本次 check 的票据精确归还），避免被 429
        # 的请求连坐同 IP 的其它用户
        try:
            state.ip_limiter.refund(client, _take_rate_ticket(request, "ip"))
        except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
            logger.warning(
                "归还 IP 限流额度失败: %s", _redacted_exc_log_text(exc)
            )
        raise _over_limit(
            state.rate_limiter.limit,
            user_retry,
            capacity=isinstance(user_retry, CapacityRetry),
        )
    _remember_rate_ticket(request, "user", user_ticket)
    remaining_user, reset_user = state.rate_limiter.status(user_key)
    remaining_ip, reset_ip = state.ip_limiter.status(client)
    # 额度头取自当前更紧的桶（剩余更少；剩余相同时取重置更晚的），
    # 避免 Limit 来自用户桶而 Remaining 来自 IP 桶导致三个值自相矛盾
    if (remaining_ip, -reset_ip) < (remaining_user, -reset_user):
        limit, remaining, reset = state.ip_limiter.limit, remaining_ip, reset_ip
    else:
        limit, remaining, reset = state.rate_limiter.limit, remaining_user, reset_user
    return {
        "X-RateLimit-Limit": str(limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(max(1, math.ceil(reset))),
    }


def _refund_rate_limit(
    state: AligoWebApp, user_id: str, request: Request
) -> None:
    """归还一次对话限流额度（锁内二次熔断拒绝时使用）。

    ``_enforce_rate_limit`` 在两个桶里各记录一次；熔断在入口预检之后、
    锁内复核之前打开时，本请求没有发生任何 LLM 调用，额度不能留在滑动
    窗口里——否则连续重试会耗尽默认额度，服务恢复后仍被 429。
    """
    client = _rate_identity(_client_host(request))
    try:
        state.rate_limiter.refund(
            f"{client}:{user_id}", _take_rate_ticket(request, "user")
        )
        state.ip_limiter.refund(client, _take_rate_ticket(request, "ip"))
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还对话限流额度失败: %s", _redacted_exc_log_text(exc)
        )


async def _refund_rate_limit_async(
    state: AligoWebApp, user_id: str, request: Request
) -> None:
    """``_refund_rate_limit`` 的异步包装（取锁失败回调里归还额度）。"""
    await asyncio.to_thread(_refund_rate_limit, state, user_id, request)


def _refund_kb_rate_limit(state: AligoWebApp, request: Request) -> None:
    """归还一次知识库限流额度（零成本拒绝时使用）。

    备份恢复先记账再做并发准入：准入失败（同来源已有导入 / 全局槽位已满）
    时没有发生任何恢复工作，额度不能留在滑动窗口里——否则按「请稍后再试」
    重试会耗尽共享的知识库桶，连隔离账号唯一的恢复入口都被 429。
    """
    client = _rate_identity(_client_host(request))
    try:
        state.kb_limiter.refund(client, _take_rate_ticket(request, "kb"))
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还知识库限流额度失败: %s", _redacted_exc_log_text(exc)
        )


def _refund_import_rate_limit(state: AligoWebApp, request: Request) -> None:
    """归还一次导入限流额度（导入槽位繁忙等零成本拒绝时使用）。

    知识库导入 / 预览与行程导入都先记账再抢导入槽位：槽位被占时返回
    503「请稍后再试」，请求没有做任何导入工作，额度不能留在滑动窗口里
    ——与 /api/import 的 ``_refund_kb_rate_limit`` 同口径。
    """
    client = _rate_identity(_client_host(request))
    try:
        state.import_limiter.refund(
            client, _take_rate_ticket(request, "import")
        )
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还导入限流额度失败: %s", _redacted_exc_log_text(exc)
        )


def _refund_read_rate_limit(state: AligoWebApp, request: Request) -> None:
    """归还一次读限流额度（写接口取锁失败等零成本拒绝时使用）。"""
    client = _rate_identity(_client_host(request))
    try:
        state.read_limiter.refund(client, _take_rate_ticket(request, "read"))
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还读取限流额度失败: %s", _redacted_exc_log_text(exc)
        )


def _refund_write_rate_limit(state: AligoWebApp, request: Request) -> None:
    """归还一次写限流额度（写接口取锁失败等零成本拒绝时使用）。"""
    client = _rate_identity(_client_host(request))
    try:
        state.write_limiter.refund(
            client, _take_rate_ticket(request, "write")
        )
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还写入限流额度失败: %s", _redacted_exc_log_text(exc)
        )


def _refund_weather_rate_limit(state: AligoWebApp, request: Request) -> None:
    """归还一次天气限流额度（全进程上游额度用尽时使用）。

    该拒绝没有发出任何上游请求：与其它 _refund_* 同口径归还原额，否则
    客户端把 429 当上游故障重试，会继续消耗 IP 天气桶。
    """
    client = _rate_identity(_client_host(request))
    try:
        state.weather_limiter.refund(
            client, _take_rate_ticket(request, "weather")
        )
    except Exception as exc:  # noqa: BLE001 - 归还是尽力而为
        logger.warning(
            "归还天气限流额度失败: %s", _redacted_exc_log_text(exc)
        )


def _rate_limited_exception(
    request: Request,
    message: str,
    limit: int,
    retry_after: float,
) -> HTTPException:
    """单桶 429：配额路径保留各桶原文案；容量拒绝统一标注「限流容量暂满」。"""
    wait_seconds = max(1, math.ceil(retry_after))
    if isinstance(retry_after, CapacityRetry):
        message = "限流容量暂满"
    return HTTPException(
        status_code=429,
        detail=(
            f"{message}，请约 {wait_seconds} 秒后重试"
            f"（请求 ID：{_request_id(request)}）"
        ),
        headers={
            "Retry-After": str(wait_seconds),
            "X-RateLimit-Limit": str(limit),
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": str(wait_seconds),
        },
    )


def _tighter_rate_headers(
    first: dict[str, str], second: dict[str, str]
) -> dict[str, str]:
    """两个桶的额度头取更紧的那个（剩余更少；相同时取重置更晚的）。"""
    try:
        key_first = (
            int(first.get("X-RateLimit-Remaining", "0")),
            -int(first.get("X-RateLimit-Reset", "0")),
        )
        key_second = (
            int(second.get("X-RateLimit-Remaining", "0")),
            -int(second.get("X-RateLimit-Reset", "0")),
        )
    except (TypeError, ValueError):
        return first
    return first if key_first <= key_second else second


def _precheck_rate_limit(
    state: AligoWebApp,
    request: Request | None,
    limiter: Any,
    operation: str,
) -> None:
    """只读预检：已超限的请求在建槽 / 占锁之前直接 429（peek 不记账）。

    权威记账仍在端点体内的 ``_enforce_*``（唯一的额度头来源）；这里只提前
    拒绝「已确定超限」的请求，避免它们先占走稀缺的导出 / 知识库读槽位或
    跨实例评测锁。Redis 故障时 peek 自动走进程内回退。
    """
    if request is None:
        return
    client = _rate_identity(_client_host(request))
    retry_after = limiter.peek(client)
    if retry_after is not None:
        raise _rate_limited_exception(
            request, f"{operation}过于频繁", limiter.limit, retry_after
        )


def _enforce_import_rate_limit(state: AligoWebApp, request: Request) -> dict[str, str]:
    """导入类接口的独立限流（比知识库维护接口更宽松，按客户端 IP）。

    服务知识库导入 / 导入预览与行程导入（批量写需要远高于普通操作的
    额度）；备份恢复 ``/api/import`` 占用的是知识库桶（见
    :func:`_enforce_kb_rate_limit` 的「备份恢复操作」调用点）。
    """
    client = _rate_identity(_client_host(request))
    retry_after, ticket = _check_rate_with_ticket(
        state.import_limiter, client
    )
    if retry_after is not None:
        raise _rate_limited_exception(
            request, "导入过于频繁", state.import_limiter.limit, retry_after
        )
    _remember_rate_ticket(request, "import", ticket)
    remaining, reset = state.import_limiter.status(client)
    return {
        "X-RateLimit-Limit": str(state.import_limiter.limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(max(1, math.ceil(reset))),
    }


def _reject_cross_site_side_effect(request: Request) -> None:
    """带高开销副作用（真实 LLM 调用 / 嵌入推理 / DB 探测 / 上游请求 /
    全量导出）的伪 GET 接口拒绝浏览器跨站简单请求。

    现代浏览器对 <img>/<link>/<script> 发起的请求会带 ``Sec-Fetch-Site``
    （同源页面为 same-origin）。但 Fetch Metadata 规范只对 potentially
    trustworthy URL 附加该头：内网 ``http://192.168.x.x:8000`` 与旧版
    Safari（<16.4）根本不发，把「缺失」当「非浏览器客户端」会把 #588 的
    防护在内网演示 / 旧浏览器上重新打开。这里要求浏览器侧必须能证明同源：

    - 面板请求显式携带 ``X-Aligo-Client: web``（跨站简单请求无法自定义头，
      跨源 JS 带自定义头会触发预检而被拒）；
    - 或 ``Sec-Fetch-Site`` 为 same-origin。

    ``Sec-Fetch-Site: none``（地址栏 / 书签 / 外部应用链接、经 302 掩码的
    链接）不构成同源证据：外部链接一次点击即可触发全量导出 / 真实 LLM
    调用，因此不再放行；直连这些接口请带 ``X-Aligo-Client: web``。
    CLI / 脚本可直接带 ``X-Aligo-Client: web`` 调用这些接口。

    Referer 不作为同源证据：应用对所有响应（含面板页）下发
    ``Referrer-Policy: no-referrer``，面板导航 / 下载根本不带 Referer；
    且 TLS 终止反代下 uvicorn 以 ``proxy_headers=False`` 启动，
    ``request.url.scheme`` 恒为 http，无法与浏览器实际来源 scheme 比较
    （https 同源被误杀、http 同主机跨 scheme 被误放行）。
    """
    site = (request.headers.get("sec-fetch-site") or "").lower()
    if site in {"cross-site", "same-site"}:
        raise HTTPException(status_code=403, detail="跨站请求被拒绝")
    validated_host = (request.scope.get("state") or {}).get("request_host")
    if _test_client_host_allowed() and validated_host == "testserver":
        # 测试客户端没有浏览器头：仅在测试环境启用测试缝（显式跨站头在
        # 上方已拒绝，测试仍能覆盖守卫本身）。读中间件校验过的规范化 Host，
        # 避免与 Host 白名单的解析口径再次分叉
        return
    if request.headers.get("x-aligo-client") == "web":
        return
    if site == "same-origin":
        return
    raise HTTPException(
        status_code=403,
        detail=(
            "缺少同源客户端标记（X-Aligo-Client）：请使用面板，"
            "或在请求头携带 X-Aligo-Client: web"
        ),
    )


def _enforce_kb_rate_limit(
    state: AligoWebApp, request: Request, operation: str = "知识库操作"
) -> dict[str, str]:
    """知识库高开销接口的独立限流（按客户端 IP，与对话额度互不影响）。

    ``operation`` 用于 429 文案：复用同一额度桶的自检 / 备份恢复端点
    需要如实说明被限的操作（固定「知识库操作过于频繁」会误导排查方向）。

    Returns:
        供响应附带的额度头（X-RateLimit-Limit / Remaining / Reset）。
    """
    client = _rate_identity(_client_host(request))
    # 单桶直接 check：内存实现内部加锁、Redis 实现 Lua 原子，避免 peek/check
    # 之间被并发请求插队导致超发；check 超限时本身不会记录事件
    retry_after, ticket = _check_rate_with_ticket(state.kb_limiter, client)
    if retry_after is not None:
        raise _rate_limited_exception(
            request,
            f"{operation}过于频繁",
            state.kb_limiter.limit,
            retry_after,
        )
    _remember_rate_ticket(request, "kb", ticket)
    remaining, reset = state.kb_limiter.status(client)
    return {
        "X-RateLimit-Limit": str(state.kb_limiter.limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(max(1, math.ceil(reset))),
    }


def _weather_rate_headers(
    state: AligoWebApp, request: Request
) -> dict[str, str]:
    """天气接口的额度头（只读状态，不消费额度、不拦截）。"""
    client = _rate_identity(_client_host(request))
    remaining, reset = state.weather_limiter.status(client)
    return {
        "X-RateLimit-Limit": str(state.weather_limiter.limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(max(1, math.ceil(reset))),
    }


def _enforce_weather_rate_limit(
    state: AligoWebApp, request: Request
) -> dict[str, str]:
    """天气接口的独立限流（按客户端 IP，与对话 / 知识库额度互不影响）。

    Returns:
        供响应附带的额度头（X-RateLimit-Limit / Remaining / Reset）。
    """
    client = _rate_identity(_client_host(request))
    retry_after, ticket = _check_rate_with_ticket(
        state.weather_limiter, client
    )
    if retry_after is not None:
        raise _rate_limited_exception(
            request, "天气查询过于频繁", state.weather_limiter.limit, retry_after
        )
    _remember_rate_ticket(request, "weather", ticket)
    return _weather_rate_headers(state, request)


def _enforce_read_rate_limit(
    state: AligoWebApp, request: Request
) -> dict[str, str]:
    """面板数据读接口的独立限流（按客户端 IP）。

    会话列表 / 状态 / 导出 / 台账每次请求都全量读取该用户历史；额度必须
    远高于正常面板刷新频率，只用于挡住并发拉满线程池的脚本行为。
    """
    client = _rate_identity(_client_host(request))
    retry_after, ticket = _check_rate_with_ticket(state.read_limiter, client)
    if retry_after is not None:
        raise _rate_limited_exception(
            request, "数据读取过于频繁", state.read_limiter.limit, retry_after
        )
    _remember_rate_ticket(request, "read", ticket)
    remaining, reset = state.read_limiter.status(client)
    return {
        "X-RateLimit-Limit": str(state.read_limiter.limit),
        "X-RateLimit-Remaining": str(remaining),
        "X-RateLimit-Reset": str(max(1, math.ceil(reset))),
    }


def _enforce_write_rate_limit(state: AligoWebApp, request: Request) -> None:
    """用户数据写接口的独立限流（按客户端 IP）。

    偏好 / 会话标题 / 置顶 / 归档 / 行程增删改 / 删除会话等每次都会全量
    重载并重写该用户记忆，并与对话落库共用文件锁或数据库连接：不设额度时
    几十个并发写就能把 anyio 共享线程池与存储打满。

    写端点没有 ``response`` 参数、成功响应也不附额度头（全部调用方丢弃
    返回值）：这里只做 ``check``（超限 429 自带额度头），不再额外计算
    ``status()``——那会在 Redis 部署下为每个写请求多付一次网络往返。
    """
    client = _rate_identity(_client_host(request))
    retry_after, ticket = _check_rate_with_ticket(state.write_limiter, client)
    if retry_after is not None:
        raise _rate_limited_exception(
            request, "写入过于频繁", state.write_limiter.limit, retry_after
        )
    _remember_rate_ticket(request, "write", ticket)


_WEATHER_EXECUTOR_MAX_WORKERS = 8
# 队列等待上限：8 个 worker 可能被同一城市的单飞 leader / 跟随者占满
# （最坏各数十秒），后续请求在无界工作队列里无限等待，客户端早已断开
# 也照样消耗上游额度。超时但尚未开始的提交直接取消
_WEATHER_EXECUTOR_QUEUE_TIMEOUT_SEC = 20.0
_weather_executor: ThreadPoolExecutor | None = None
_weather_executor_lock = threading.Lock()


def _get_weather_executor() -> ThreadPoolExecutor:
    """天气查询专用线程池。

    上游（Open-Meteo）变慢时，天气请求只占满自己的线程，不会把 FastAPI
    执行同步端点的共享线程池一起拖住；超出的请求在事件循环里排队。
    """
    global _weather_executor
    with _weather_executor_lock:
        if _weather_executor is None:
            # 守护线程：停服时不被在途上游天气请求（最坏约一分钟）拖住
            _weather_executor = _DaemonImportExecutor(
                max_workers=_WEATHER_EXECUTOR_MAX_WORKERS,
                thread_name_prefix="aligo-weather",
            )
        return _weather_executor


_DOCTOR_EXECUTOR_MAX_WORKERS = 2
_doctor_executor: ThreadPoolExecutor | None = None
_doctor_executor_lock = threading.Lock()


def _get_doctor_executor() -> ThreadPoolExecutor:
    """环境自检专用线程池。

    doctor 会做冷启动打开 Milvus、Redis / PostgreSQL 连通性探测等秒级
    同步 I/O：放进 asyncio 默认执行器会和对话入口等 to_thread 调用抢
    线程。独立守护小池让并发自检只影响自检本身（配合 doctor_slots）。
    """
    global _doctor_executor
    with _doctor_executor_lock:
        if _doctor_executor is None:
            _doctor_executor = _DaemonImportExecutor(
                max_workers=_DOCTOR_EXECUTOR_MAX_WORKERS,
                thread_name_prefix="aligo-doctor",
            )
        return _doctor_executor


# ---------- 长期记忆读取 ----------


def _session_long_term(session: Any) -> Any:
    return getattr(getattr(session.runtime, "memory", None), "long_term", None)


# pending（隔离改名尚未完成，尚无备份文件）的哨兵标记
_QUARANTINE_PENDING_MARKER = "__quarantine_pending__"
# 与 context/long_term_memory._QUARANTINE_NO_BACKUP_MARKER 同值：隔离标记
# 存在但没有任何可用备份（标记损坏 / 备份被清理）
_QUARANTINE_NO_BACKUP_MARKER = "__quarantine_no_backup__"
_QUARANTINE_PENDING_MESSAGE = (
    "记忆文件损坏且隔离备份尚未完成（文件可能被占用），"
    "请稍后重试或联系维护"
)


def _quarantine_marker_for(user_id: str, long_term: Any) -> str | None:
    """会话构造 / 打开 / 缓存命中三处共用的隔离标记探测。

    分两类：
    - 本实例当场检测到损坏 / 待复核（fresh / pending）：任何后端配置下
      都拦截——PG 故障回退 JSON 时同样需要 503，而不是先按空账号返回；
    - 载入时发现的历史遗留 .corrupt-*：只在「JSON 后端且未配置
      PostgreSQL」时拦截（PG 恢复后切回 PG，遗留文件是孤儿）。
    """
    try:
        fresh_getter = getattr(long_term, "get_fresh_quarantine_backup", None)
        if callable(fresh_getter):
            fresh = fresh_getter()
            if fresh:
                return str(fresh)
        pending_getter = getattr(
            long_term, "has_pending_corrupt_quarantine", None
        )
        if callable(pending_getter) and pending_getter():
            return _QUARANTINE_PENDING_MARKER
        marker_getter = getattr(
            long_term, "get_active_quarantine_backup", None
        )
        if callable(marker_getter):
            active = marker_getter()
            if active:
                # 落盘隔离标记（其它实例 / 进程写入）：即使配置了
                # PostgreSQL（故障回退期）也要拦截——缓存会话不能等到
                # 落库时才发现隔离、白跑整轮 LLM；无标记的遗留 .corrupt-*
                # 才按 DSN 豁免当孤儿
                return str(active)
        from config import STORAGE_CONFIG

        if STORAGE_CONFIG.get("postgres_dsn"):
            return None
        getter = getattr(long_term, "get_recovered_corrupt_backup", None)
        if callable(getter):
            marker = getter()
            if marker:
                return str(marker)
        db_path = getattr(long_term, "db_path", None)
        if db_path:
            # 以实例真实存储目录为准：自定义 / 测试路径不与全局
            # MEMORY_DIR 一致时，残留备份的扫描不能扫错目录
            return _quarantined_memory_backup(
                user_id, Path(db_path).parent
            )
    except Exception:  # noqa: BLE001 - 探测失败不阻断会话
        return None
    return None


def _quarantined_memory_backup(
    user_id: str, base_dir: Path | None = None
) -> str | None:
    """JSON 记忆主文件不存在但存在 .corrupt-* 隔离备份时返回备份路径。

    存储层只在触发隔离的那个实例上保留标记；后续请求打开时主文件已被
    移走，只能按备份文件判断——否则「数据被隔离」会被当成「用户没有
    数据」，/api/export 返回 200 空备份、会话导出返回 404。
    主文件存在（用户已用备份恢复）时不拦截。
    """
    directory = base_dir if base_dir is not None else memory_dir()
    base = directory / f"{user_id}.json"
    if base.exists():
        return None
    backups = sorted(directory.glob(f"{user_id}.json.corrupt-*"))
    deleted_marker = Path(f"{base}.deleted")
    if deleted_marker.exists():
        # 账号数据已删除：遗留的隔离备份是孤儿，不应再让所有请求 503；
        # 但晚于墓碑的新隔离备份说明删除后又发生了损坏，仍按隔离处理。
        # mtime 相等（同一时钟片）或无法 stat 时按隔离 fail-closed
        try:
            marker_mtime = deleted_marker.stat().st_mtime
        except OSError:
            marker_mtime = 0.0
        newest = 0.0
        stat_failed = False
        for backup in backups:
            try:
                newest = max(newest, backup.stat().st_mtime)
            except OSError:
                stat_failed = True
        if not stat_failed and newest < marker_mtime:
            return None
    return str(backups[-1]) if backups else None


class _SessionExistenceCheckError(RuntimeError):
    """delete_session 的存在性检查阶段失败（与删除失败区分归类与回滚口径）。"""


def _require_valid_web_user_id(user_id: str) -> None:
    """Web 入口的 user_id 强校验（字符集之外的设备保留名 / 字节上限）。

    读体 / 排队 / 解析成本高的入口（备份恢复、导入）应在这些前置工作之前
    调用：pydantic 的 ``_ID_PATTERN`` 只约束字符集，``is_valid_web_id`` 还
    拒绝 Windows 设备保留名与超长 ID，放到 ``_open_long_term`` 里意味着
    读完 64MB 请求体、占用全局导入槽之后才 422。
    """
    if not is_valid_web_id(user_id):
        # Web 的 pydantic 模式（Rust 正则，无 lookaround）只能校验字符集；
        # Windows 设备保留名（NUL / COM1 …）会拼成记忆库文件名并指向设备，
        # 为 JSON 后端在这里统一拒绝，避免写入静默丢失。
        raise HTTPException(status_code=422, detail="user_id 非法")


def _open_long_term(
    user_id: str, strict: bool = False, allow_quarantined: bool = False
) -> Any:
    """按当前配置打开长期记忆（JSON 或 PostgreSQL）。

    ``strict=True`` 用于删除等破坏性操作：配置了 PostgreSQL 但当前不可用
    （连接失败 / 失败冷却期）时工厂抛 ``MemoryPersistenceError``（不回退
    JSON），这里映射为可重试的 503——在回退库上「删除成功」会留下
    PostgreSQL 里的数据，恢复后会话 / 消息重新出现。

    非 strict 时 PostgreSQL 连接失败按既有降级策略回退本地 JSON，不会走到
    这里的异常分支；这里兜住的是其余打开失败（文件损坏 / 依赖缺失等），
    统一映射为可重试的 503，避免所有调用点都抛裸 500。调用点仍负责关闭
    返回的 store。
    """
    _require_valid_web_user_id(user_id)
    try:
        store = create_long_term_memory(
            user_id,
            str(memory_dir()),
            strict=strict,
            allow_quarantined=allow_quarantined,
        )
        marker = _quarantine_marker_for(user_id, store)
        # 恢复备份是被隔离账号唯一的产品内恢复路径：/api/import 显式豁免
        if marker and not allow_quarantined:
            close = getattr(store, "close", None)
            if callable(close):
                with contextlib.suppress(Exception):
                    close()
            if marker == _QUARANTINE_PENDING_MARKER:
                logger.warning("记忆隔离未完成（%s）", user_id)
                raise HTTPException(
                    status_code=503, detail=_QUARANTINE_PENDING_MESSAGE
                )
            if marker == _QUARANTINE_NO_BACKUP_MARKER:
                logger.warning(
                    "记忆隔离标记损坏且无可用备份（%s）", user_id
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "记忆数据损坏且未能隔离备份，请稍后再试或联系维护"
                    ),
                )
            logger.warning("记忆文件损坏并已隔离（%s）：%s", user_id, marker)
            raise HTTPException(
                status_code=503,
                detail=(
                    "记忆文件损坏并已隔离备份（路径见服务端日志），"
                    "请使用备份文件恢复后重试"
                ),
            )
        return store
    except HTTPException:
        raise
    except MemoryPersistenceError as exc:
        logger.warning(
            "打开长期记忆失败（%s，strict）：%s",
            user_id,
            _safe_log_text(redact_paths(exc))[:MAX_LOG_TEXT],
        )
        raise HTTPException(
            status_code=_persistence_failure_status(exc),
            detail=_persistence_failure_detail(exc, None),
            # 503（冷却 / 瞬时占用）文案自称「稍后再试」，与聊天 / 导入路径
            # 同口径给出退避提示；409（永久可修正状态）不带
            headers=(
                {"Retry-After": "5"}
                if _persistence_failure_status(exc) == 503
                else None
            ),
        ) from exc
    except OSError as exc:
        # 数据根不可建 / 只读（错误盘符、父路径是普通文件、权限不足）：
        # 部署配置问题，重试不会自愈。与聊天路径（_get_session_marked）
        # 同一文案，给出 ALIGO_DATA_DIR / doctor 排查指引；ConnectionError /
        # TimeoutError 等瞬时 OSError 仍走下方的通用可重试 503
        logger.warning(
            "打开长期记忆失败（%s，OSError）：%s",
            user_id,
            _safe_log_text(redact_paths(exc))[:MAX_LOG_TEXT],
        )
        if isinstance(
            exc,
            (
                FileExistsError,
                NotADirectoryError,
                PermissionError,
                FileNotFoundError,
            ),
        ) or getattr(exc, "errno", None) == errno.EROFS:
            raise HTTPException(
                status_code=503,
                detail=_persistence_failure_detail(
                    _data_dir_persistence_error(exc), None
                ),
            ) from exc
        raise _storage_failure("存储暂不可用", exc) from exc
    except Exception as exc:  # noqa: BLE001 - 存储故障统一可重试的 503
        logger.warning(
            "打开长期记忆失败（%s）：%s",
            user_id,
            _safe_log_text(redact_paths(exc))[:MAX_LOG_TEXT],
        )
        raise _storage_failure("存储暂不可用", exc) from exc


def _redact_doctor_detail(text: str) -> str:
    """诊断输出脱敏：项目根替换为 <项目>，其余本机绝对路径遮蔽为 <路径>，
    URL / DSN 去掉凭据与查询串（保留协议与主机便于排查问题）。

    与 CLI doctor 表格同口径剥除终端控制 / 双向格式符：诊断详情来自
    上游错误体，病理输入不应把 ANSI / bidi 原样回显给面板与日志。
    """
    cleaned = redact_secret(str(text).replace(str(PROJECT_ROOT), "<项目>"))
    return strip_display_format_controls(redact_local_paths(cleaned))


def _redacted_exc_log_text(exc: BaseException) -> str:
    """异常 + traceback 的日志文本（先脱敏再压成单行）。

    上游网关 / SDK 常在错误体里回显 API Key 与内部地址；直接交给 logger 并
    传 ``exc_info=True`` 时，Formatter 还会从未脱敏的异常对象重新格式化
    traceback。这里委托 :func:`utils.log_redact.redacted_exc_text`，调用方
    不要再传 exc_info。
    """
    return redacted_exc_text(exc)


_QUARANTINE_MESSAGE_PREFIXES = (
    "记忆文件损坏并已隔离",
    "记忆主文件缺失且存在损坏隔离备份",
)
_DAMAGE_MESSAGE_PREFIXES = (
    "记忆文件损坏且未找到可用隔离备份",
    "长期记忆重载失败",
    "记忆文件损坏且无法备份",
    # 隔离标记最终写不进去（损坏文件已还原原位）：同样属于「损坏且未能
    # 隔离备份」，不能降级成可重试的通用「存储暂时不可用」
    "记忆文件损坏且无法记录隔离标记",
    "记忆文件损坏且隔离备份尚未完成",
)


# 大小写 / Unicode 规范化不敏感文件系统上「用户 ID 与已有账号仅大小写
# 或规范形式不同」：永久且用户可修正，不能报成可重试的存储故障
# （PostgreSQL 故障回退期的冲突是瞬时状态，文案以「PostgreSQL 暂不可用」
# 开头，故意不匹配本前缀、按可重试的 503 处理）
_CASE_CONFLICT_PREFIXES = (
    "用户 ID 与已有记忆文件仅大小写或 Unicode 规范化形式不同",
)

# 聊天消息条数硬上限：永久且用户可修正（删除历史消息），不能报成
# 「存储暂时不可用，请稍后再试」——重试永远不会成功
_CHAT_CAP_PREFIXES = ("聊天消息总数已达上限",)

# 导入互斥锁冲突：可重试，但「另一个导入正在进行」是用户能行动的原因，
# 不能吞成通用「存储暂时不可用」
_IMPORT_BUSY_PREFIXES = ("另一个导入正在进行",)

# 会话构造期 OSError（数据目录不可建 / 会话存储初始化失败）：属于部署
# 配置问题，重试不会自愈，必须给出可执行指引而不是通用「存储暂时不可用」
_DATA_DIR_PREFIXES = ("数据目录或会话存储不可用",)

# JSON 长期记忆写盘遇到 ENOSPC/EROFS 等永久本地 I/O 失败：同上属部署
# 问题，重试不会自愈，需要可执行的排查指引
_DATA_WRITE_PREFIXES = ("长期记忆写盘失败",)


def _data_dir_persistence_error(exc: Exception) -> MemoryPersistenceError:
    """数据根不可建 / 不可写：聊天路径与 _open_long_term 共用的同一条目。"""
    return MemoryPersistenceError(
        "数据目录或会话存储不可用（请检查 ALIGO_DATA_DIR 是否可写）："
        f"{exc}"
    )


def _persistence_failure_detail(
    exc: Exception, request_id: str | None = None
) -> str:
    """隔离 / 损坏 / 大小写冲突类持久化失败保留可执行提示，其余用通用文案。

    按消息前缀判定而不是「含『隔离』」子串：路径里的「隔离」目录等
    普通错误不能被误报成记忆损坏；「重载失败 / 无法备份」并没有隔离
    备份可供恢复，不能引导用户去找不存在的备份文件。``request_id`` 为
    None 时（如 _open_long_term 无请求上下文）不拼请求 ID。"""
    suffix = f"（请求 ID：{request_id}）" if request_id else ""
    text = str(exc)
    if text.startswith(_QUARANTINE_MESSAGE_PREFIXES):
        return (
            "记忆文件损坏并已隔离备份（路径见服务端日志），"
            f"请使用备份文件恢复后重试{suffix}"
        )
    if text.startswith(_DAMAGE_MESSAGE_PREFIXES):
        return f"记忆数据损坏且未能隔离备份，请稍后再试或联系维护{suffix}"
    if text.startswith(_CASE_CONFLICT_PREFIXES):
        # 不回显已有账号的 owner ID：避免向任意请求方暴露账号存在性
        return (
            "用户 ID 与已有账号仅大小写或 Unicode 规范化形式不同，请改用"
            f"与已有账号完全一致的大小写与字符形式{suffix}"
        )
    if text.startswith(_CHAT_CAP_PREFIXES):
        # 上限是永久状态：给出唯一可行动作，而不是引导无限重试
        return (
            "聊天消息总数已达上限（20 万条），请先清理历史消息"
            f"（删除不再需要的会话）后再试{suffix}"
        )
    if text.startswith(_IMPORT_BUSY_PREFIXES):
        # 可重试，但保留可行动的原因（另一个导入正在进行）
        return f"另一个导入正在进行，请稍后重试{suffix}"
    if text.startswith(_DATA_DIR_PREFIXES):
        # 不回显原始 OSError（含本机路径）：只给可执行的排查方向
        return (
            "数据目录不可写或会话存储初始化失败（请检查 ALIGO_DATA_DIR "
            f"是否指向可写目录，或运行 doctor 排查）{suffix}"
        )
    if text.startswith(_DATA_WRITE_PREFIXES):
        # 磁盘满 / 只读文件系统等永久 I/O 失败：重试不会成功，给出
        # 可执行指引（不回显 errno 原文与本机路径）
        return (
            "数据目录不可写（磁盘空间不足或目录只读），请清理磁盘空间或"
            f"检查 ALIGO_DATA_DIR 与数据目录权限后重试{suffix}"
        )
    return f"存储暂时不可用，请稍后再试{suffix}"


def _persistence_failure_status(exc: Exception) -> int:
    """持久化异常对应的 HTTP 状态：大小写冲突与聊天条数上限是永久、
    用户可修正的状态（409），其余（隔离 / 瞬时占用 / 未知）按可重试
    503。所有把 MemoryPersistenceError 映射到响应的入口统一走这里，
    避免「永久可修正」的文案以 503（稍后重试）状态返回。
    """
    text = str(exc)
    if text.startswith(_CASE_CONFLICT_PREFIXES + _CHAT_CAP_PREFIXES):
        return 409
    return 503


def _storage_failure(action: str, exc: Exception) -> HTTPException:
    """存储 / 依赖类失败的统一 503：细节只进日志，响应不回显内部路径 / SQL。

    调用方已用更具体的上下文（user_id / session_id 等）记录过同一异常，
    本函数只构造 503，不再重复写日志（此前每次故障产生两条 WARNING，
    且「%s失败」会拼出「保存失败失败」这类文案）。
    """
    return HTTPException(
        status_code=503,
        detail=f"{action}，请稍后再试",
        # 可重试 503 按 README 约定带退避提示（与聊天 / 导入路径同口径）；
        # 数据目录只读 / 磁盘满等永久类 503 走 _persistence_failure_detail
        # 的专门构造点，不经过这里
        headers={"Retry-After": "5"},
    )


def _capacity_conflict(exc: Exception) -> HTTPException:
    """账号 / 全局容量已达上限：409（删除数据后可重试）。

    与实时写入路径（POST /api/trips、PUT /api/preferences）同口径；
    400 只保留给请求内容非法（解析失败、字段非法）。
    """
    logger.warning("容量上限拒绝: %s", redact_paths(exc))
    return HTTPException(
        status_code=409,
        detail=str(exc),
        # 机器可读错误码：容量上限与乐观并发冲突同为 409，前端据此区分
        # 「先删除数据」与「刷新后重新编辑」
        headers={"X-Aligo-Error-Code": "capacity"},
    )


def _partial_headers(
    created: int | None = None,
    updated: int | None = None,
    removed: int | None = None,
) -> dict[str, str]:
    """批量操作部分成功的机器可读信号（detail 保持原中文文案）。

    客户端不应解析自然语言 detail 判断「已写入一部分」：任何文案调整
    都会让它们把半份状态当成完全失败（可能丢弃备份或错误处置半份数据）。
    """
    headers = {"X-Aligo-Partial": "1"}
    if created is not None:
        headers["X-Aligo-Created"] = str(created)
    if updated is not None:
        headers["X-Aligo-Updated"] = str(updated)
    if removed is not None:
        headers["X-Aligo-Removed"] = str(removed)
    return headers


_COLLECTION_MISSING_MARKERS = (
    "collection not found",
    "can't find collection",
    "collection doesn't exist",
    "collection not exist",
    # Milvus Lite 3.x：collection '<name>' does not exist（集合名插在中间，
    # 上面的完整短语匹配不到）
    "does not exist",
    # 集合存在但加载失败（索引 sidecar 由旧版写入 / 文件损坏，3.x 的
    # numpy load 会抛 "is in state 'released'" / pickled data 等）
    "is in state 'released'",
    # RAG 智能体在半初始化时抛的是中文文案，此前只匹配英文 Milvus 文本，
    # /api/knowledge/search 会退化成通用「检索失败，请稍后再试」
    "知识库缺少集合",
)


def _knowledge_unavailable(action: str, exc: Exception) -> HTTPException:
    """知识库失败的 503：半初始化（库文件在但集合缺失）给出可操作提示。

    Milvus Lite 在「库文件存在、集合尚未建出」时抛的异常文本各不相同
    （不同版本为 collection not found / can't find collection 等）：
    管理接口此前统一吞成「知识库暂不可用」，与 /api/knowledge、doctor
    的「集合不存在 / 请重新初始化」口径矛盾。这里按关键词识别并返回
    与其它入口一致的结论，其余异常仍走统一 503（细节只进日志）。
    """
    lowered = str(exc).lower()
    if any(marker in lowered for marker in _COLLECTION_MISSING_MARKERS):
        logger.warning("%s失败（集合缺失）: %s", action, redact_paths(exc))
        return HTTPException(
            status_code=503,
            detail=(
                "知识库集合不存在或无法加载（库文件存在但集合缺失 / 索引不可读），"
                "请重新运行初始化脚本："
                f"{knowledge_init_command()}"
            ),
        )
    # 可操作的临时状态：导入占用写锁 / 嵌入模型正在加载，给与
    # /api/knowledge、doctor 一致的提示与 Retry-After，而不是通用 503
    if (
        "导入进行中" in lowered
        or "正在写入" in lowered
        or "正在加载（首次使用需加载嵌入模型）" in lowered
    ):
        return HTTPException(
            status_code=503,
            detail=redact_paths(str(exc)) or "知识库正在忙，请稍后再试",
            headers={"Retry-After": "5"},
        )
    if "知识库向量维度" in lowered:
        return HTTPException(
            status_code=503,
            detail=(
                "知识库向量维度与当前嵌入模型不一致，请重新运行初始化脚本重建："
                f"{knowledge_init_command()}"
            ),
        )
    if (
        "嵌入模型不可用" in lowered
        or "配置的本地嵌入模型路径不存在" in lowered
    ):
        # 嵌入模型缺失 / 文件不完整 / 配置路径错误：永久配置问题，
        # 不能混进通用「稍后再试」；原始消息可能含本机路径，先脱敏
        logger.warning("%s失败（嵌入模型不可用）: %s", action, redact_paths(exc))
        return HTTPException(
            status_code=503,
            detail=(
                redact_paths(str(exc))
                or "知识库嵌入模型不可用，请检查 RAG_CONFIG['embedding_model']"
            ),
        )
    return _storage_failure(action, exc)


def _close_long_term(store: Any) -> None:
    close = getattr(store, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _invalidate_preference_caches(user_id: str) -> None:
    """面板 / 导入直写偏好后清空该用户会话的偏好快照缓存（失败不影响写入）。"""
    try:
        from context.memory_manager import MemoryManager

        MemoryManager.invalidate_all_preference_caches(user_id)
    except Exception:  # noqa: BLE001 - 缓存清理失败由 5 秒 TTL 兜底
        logger.debug("清理偏好快照缓存失败", exc_info=True)


def _invalidate_summary_caches(
    user_id: str,
    session_id: str | None = None,
    *,
    include_recent: bool = True,
) -> None:
    """删除会话 / 末轮 / 导入恢复后清空该用户的摘要缓存（失败不阻断操作）。

    摘要失败冷却期内会原样返回旧摘要、不校验窗口：不清理的话，已删除
    会话的内容仍会进入其它会话的意图上下文与记忆查询。只清本用户的
    实例：Web 请求只影响自己的数据，全进程清空会让高并发用户相互拖慢。

    ``session_id`` 给定时只有该会话实例的滚动摘要需要清，同用户其它
    会话只清长期总结（它们的滚动摘要不含被删会话内容）；导入恢复不
    写短期窗口，``include_recent=False`` 保住各会话的摘要累积。
    """
    try:
        from context.memory_manager import MemoryManager

        MemoryManager.invalidate_all_summary_caches(
            user_id, session_id, include_recent=include_recent
        )
    except Exception:  # noqa: BLE001 - 缓存清理失败由下次重算兜底
        logger.debug("清理摘要缓存失败", exc_info=True)


def _invalidate_trip_summaries(user_id: str) -> None:
    """行程新增 / 编辑 / 删除 / 导入后失效长期总结缓存。

    长期总结的输入包含行程历史，正常路径靠窗口指纹发现变化；但摘要
    LLM 失败进入 60 秒冷却时只比对共享会话版本，而行程写路径从不推进
    该版本——已删 / 已编辑的行程会继续作为历史事实进入意图上下文与
    记忆查询。``include_recent=False``：行程不写短期窗口，各会话的滚动
    摘要累积应保留。跨进程版本失败由 TTL 兜底，不影响已提交的写入。
    """
    _invalidate_summary_caches(user_id, include_recent=False)
    try:
        from context.storage import bump_session_cache_version

        bump_session_cache_version(user_id, force=True)
    except Exception:  # noqa: BLE001 - 版本推进失败由 TTL 兜底
        logger.warning("推进行程摘要版本失败（%s）", user_id)


def _safe_filename(value: str, fallback: str = "aligo") -> str:
    """把用户 / 会话 ID 转为只含 ASCII 的安全下载文件名。

    与 CLI 导出共用同一实现（``utils.exporter.safe_export_component``）：
    清洗后与原始值不同（中文 / 超长 ID）、大小写变体（``Alice`` /
    ``alice`` 在大小写不敏感文件系统上撞同一目录项）或清洗名本身形如
    ``<名>_<6 位 hex>``（与短哈希空间重叠）时追加短哈希——不同账号
    不能得到同一文件名（脚本批量下载会在同一目录静默覆盖）。
    """
    from utils.exporter import safe_export_component

    return safe_export_component(value, fallback)


def _json_safe_value(value: Any) -> Any:
    """把历史遗留的 NaN / Infinity 归一为 None，避免 JSON 响应序列化失败。"""
    from utils.json_safe import sanitize_json

    return sanitize_json(value)


def _estimated_export_bytes(
    documents: list[dict[str, Any]], *, indent: int | None = None
) -> int:
    """逐条估算文档序列化后的 UTF-8 字节量（不物化整份大对象）。

    ``len(json.dumps(...))`` 是字符数，中文内容按 UTF-8 会放大 2-3 倍：
    与字节上限比较时必须先 ``encode("utf-8")``（知识导出曾据此放行面板
    拒绝回导的超限文件）。``indent`` 给定时按该缩进逐条序列化，并补上
    外层列表 / 对象带来的逐行缩进偏移，避免低估导出格式的膨胀。
    """
    total = 0
    for document in documents:
        serialized = json.dumps(document, ensure_ascii=False, indent=indent)
        total += len(serialized.encode("utf-8"))
        if indent:
            # 外层 payload 缩进 2、列表项缩进 4：每行再多 4 个空格
            total += 4 * (serialized.count("\n") + 1)
    if len(documents) > 1:
        # 列表项之间的分隔符：indent=2 时为逗号 + 换行，compact 时为
        # ", "（json.dumps 默认 item 分隔符）。漏掉会让恰好卡在 50MB
        # 边界的导出被放行，下载后无法经面板回导。
        total += 2 * (len(documents) - 1)
    if indent is None:
        # compact 估算单独使用时补列表方括号（空列表 json.dumps([]) 为 "[]"）；
        # indent=2 的外层 payload（含 "documents": []）由知识导出侧的
        # wrapper 估算负责。
        total += 2
    return total


def _aware_timestamp_text(value: Any) -> Any:
    """把存储时间戳归一为带偏移的 ISO 文本。

    JSON 后端存的是 naive 服务器本地时间、PostgreSQL 返回带时区的 ISO：
    前端用 ``new Date()`` 解析，naive 串按浏览器本地解释——服务器与浏览器
    时区不同（容器 TZ=UTC + 东八区浏览器）时会话日期分组与时钟整体偏移。
    这里给 naive 值补上该时刻的服务器本地偏移，两种后端输出同一绝对时刻；
    非法值原样返回（渲染层另有兜底）。
    """
    from utils.timestamps import to_aware

    if not isinstance(value, str) or not value:
        return value
    aware = to_aware(value)
    return aware.isoformat() if aware is not None else value


def _aware_trip_view(trip: Any) -> Any:
    """行程视图的 timestamp 归一为带偏移 ISO（与消息 / updated_at 同口径）。

    JSON 后端的实时行程存 naive 服务器本地时间、PG 与恢复后的行程带偏移：
    原样返回会让同一字段在不同后端 / 恢复前后出现两种形状。``conflicts``
    子项是 ``{**trip}`` 副本，同样归一（只复制、不改存储行）。
    """
    if not isinstance(trip, dict):
        return trip
    view = dict(trip)
    if "timestamp" in view:
        view["timestamp"] = _aware_timestamp_text(view["timestamp"])
    conflicts = view.get("conflicts")
    if isinstance(conflicts, list):
        view["conflicts"] = [
            _aware_trip_view(item) if isinstance(item, dict) else item
            for item in conflicts
        ]
    return view


def _aware_trip_views(trips: Any) -> Any:
    """把行程视图列表逐个归一（非列表原样返回）。"""
    if not isinstance(trips, list):
        return trips
    return [_aware_trip_view(trip) for trip in trips]


def _trim_validation_item(item: dict[str, Any]) -> dict[str, Any]:
    """422 错误条目：input 截断为 200 字符并转义无法编码的字符。

    /api/import 的 64MB 上限下，完整回显 input 会把 422 响应放大到同尺寸
    （内存 / 响应体积双放大）；孤立代理项会让响应自身编码失败（500）。
    全局 RequestValidationError 处理器与 /api/import 的手工解析错误都走它。
    loc 的字符串段同样截断：dict 型字段可为任意多个键，每条错误都带完整
    键名，十几万条错误会把响应再放大一轮。
    """
    trimmed = dict(item)
    raw = trimmed.get("input")
    if raw is not None:
        # 先按原始值截断再看 repr：对大请求体（64MB 备份）做完整
        # repr 会在事件循环上把整份 input 物化成字符串
        if isinstance(raw, str):
            text = raw
        else:
            text = reprlib.repr(raw)
        text = text if len(text) <= 200 else text[:200] + "…"
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            text = text.encode("utf-8", "backslashreplace").decode("utf-8")
        trimmed["input"] = text
    loc = trimmed.get("loc")
    if isinstance(loc, (list, tuple)):
        trimmed["loc"] = [
            part[:64] if isinstance(part, str) else part for part in loc
        ]
    return trimmed


# 422 错误条目上限：无上限时，2MB 请求体内可构造十几万条校验错误，逐条
# 深拷贝 + 序列化会在事件循环上独占数秒并返回数十 MB 响应
_MAX_VALIDATION_ERRORS = 50


def _bounded_validation_errors(
    exc: Any,
) -> tuple[list[dict[str, Any]], int]:
    """返回（截断后的错误条目, 总条数）。

    必须在 trim / jsonable_encoder 之前切片：对全部错误逐条深拷贝正是
    响应放大与事件循环阻塞的来源。
    """
    raw = exc.errors()
    total = len(raw)
    errors = [
        _trim_validation_item(dict(item))
        for item in raw[:_MAX_VALIDATION_ERRORS]
    ]
    return errors, total


def _ambiguous_trip_id(trips: list[dict[str, Any]], trip_id: str) -> bool:
    """历史数据里同一 trip_id 可能对应多条不同行程，这类 id 不能按 id 操作。"""
    return sum(1 for trip in trips if str(trip.get("trip_id")) == trip_id) > 1


def _oversized_storage_size(user_id: str) -> int | None:
    """JSON 后端存储文件超过导入上限时返回字节数；PG 后端 / 无法 stat 返回 None。

    调用前 user_id 已经过路由正则校验，拼出的路径不会越出数据目录。
    """
    from config import STORAGE_CONFIG
    from utils.user_import import MAX_BACKUP_BYTES

    if STORAGE_CONFIG.get("postgres_dsn"):
        return None
    base = memory_dir()
    expected = f"{user_id}.json"
    try:
        # 先要求目录里有与请求 user_id 完全同拼写的条目：Windows / macOS
        # 默认卷大小写不敏感，直接 stat 会把 ``alice`` 命中的 ``Alice.json``
        # 当成本账号的体积——在归属校验之前就以对方尺寸回 413，既误导又
        # 泄露对方数据量；精名不命中时交回 _open_long_term 的既有
        # 「仅大小写/规范化不同」冲突提示。POSIX 下精名判定恒等于 stat 成功
        if not any(entry.name == expected for entry in os.scandir(base)):
            return None
        size = (base / expected).stat().st_size
    except OSError:
        return None
    return size if size > MAX_BACKUP_BYTES else None


def _reject_oversized_json_export(user_id: str) -> None:
    """账号存储文件已超导入上限时，导出在读取前直接 413。

    存储文件超过导入上限时整份备份必然超限——提前拒绝，避免对数百 MB 的
    账号先做全量读取与多次深拷贝（导出槽 2 并发时按 4–5 倍体积放大，小
    内存容器可被 OOM）。新版写入用紧凑 JSON（小于导出用的 indent=2），
    该预检对逼近上限的账号只覆盖「存储本身已超限」的一半情形，另一半由
    导出路径按真实导出字节的硬上限兜底（结论相同，只是拒绝得更晚）。
    PostgreSQL 后端没有等价的廉价体积探针，仍走完整导出后自检。
    """
    from utils.user_import import MAX_BACKUP_BYTES

    size = _oversized_storage_size(user_id)
    if size is None:
        return
    raise HTTPException(
        status_code=413,
        detail=(
            f"备份超过导入上限：账号数据约 {size / (1024 * 1024):.1f} MB"
            f"（上限 {MAX_BACKUP_BYTES // (1024 * 1024)} MB）。"
            "该文件无法再导入恢复，请先删除部分旧会话 / 行程后重试"
        ),
    )


# 会话导出按「消息正文 UTF-8 字节 + 每消息固定开销」做下界估算：键名 /
# 缩进 / role / timestamp 等固定部分按保守常量计入，只用于在 sanitize 深
# 拷贝与整份渲染字符串之前拒绝明显超限的账号（200k 条消息可渲染出数百 MB）。
_SESSION_EXPORT_MESSAGE_OVERHEAD = 128


def _session_export_too_large_detail(size: int) -> str:
    from utils.user_import import MAX_BACKUP_BYTES

    return (
        f"会话导出约 {size / (1024 * 1024):.1f} MB，超过 "
        f"{MAX_BACKUP_BYTES // (1024 * 1024)} MB 上限；会话导出需要整份"
        "驻留内存，请删除部分旧会话、改用单会话导出，或使用「导出全部数据」"
        "JSON 备份"
    )


def _session_export_size_problem(
    messages: list[dict[str, Any]], titles: dict[str, Any] | None = None
) -> str | None:
    """会话导出的正文下界估算；超过 50MB 上限时返回 413 文案。

    下界只依赖正文与固定开销，不做整份序列化（避免预检本身就复制大对象），
    也不对孤立代理项报错（``backslashreplace`` 与 sanitize 的清洗方向一致）。
    略超上限的边界账号可能漏报，由渲染后的字节复核兜底；估算前提是正文
    字节与渲染字节同量级（转义膨胀由渲染后复核覆盖）。
    """
    from utils.user_import import MAX_BACKUP_BYTES

    total = 0
    for message in messages:
        content = message.get("content", "") if isinstance(message, dict) else message
        total += len(str(content).encode("utf-8", "backslashreplace"))
        total += _SESSION_EXPORT_MESSAGE_OVERHEAD
    if titles:
        total += len(str(titles).encode("utf-8", "backslashreplace"))
    if total <= MAX_BACKUP_BYTES:
        return None
    return _session_export_too_large_detail(total)


def _reject_oversized_rendered_export(text: str) -> None:
    """渲染结果（Markdown/HTML）超过 50MB 时 413。

    正文下界估算漏报边界账号、或转义膨胀（HTML 实体）把结果推过上限时，
    这里按真实渲染字节兜底；调用点在返回前，渲染峰值已物化但不会成为
    可无限放大的响应体。
    """
    from utils.user_import import MAX_BACKUP_BYTES

    size = len(text.encode("utf-8", "backslashreplace"))
    if size > MAX_BACKUP_BYTES:
        raise HTTPException(
            status_code=413, detail=_session_export_too_large_detail(size)
        )


def _load_user_data(
    user_id: str, strict: bool = False, *, oversized_export_guard: bool = False
) -> dict[str, Any]:
    """读取导出数据；``strict=True`` 用于备份导出——PG 故障期不能把回退
    JSON（空或陈旧）当成功备份写出（恢复时才发现没有数据）。

    ``oversized_export_guard=True``（仅 JSON 备份导出）在物化快照前先取
    PG 后端的导出字节下界：已超 50MB 的账号直接 413，不再付全量快照 +
    清洗深拷贝 + indent=2 序列化的内存与 CPU。探针失败只记 debug 并回退
    现有全量路径（PG 瞬时故障语义不变）。
    """
    try:
        store = _open_long_term(user_id, strict=strict)
        try:
            if oversized_export_guard:
                probe = getattr(store, "export_size_lower_bound", None)
                if callable(probe):
                    try:
                        size = probe()
                    except Exception as exc:  # noqa: BLE001 - 回退全量路径
                        logger.debug(
                            "导出体积探针失败（%s）：%s",
                            user_id,
                            _safe_log_text(redact_paths(exc))[:MAX_LOG_TEXT],
                        )
                    else:
                        from utils.user_import import MAX_BACKUP_BYTES

                        if size is not None and size > MAX_BACKUP_BYTES:
                            raise HTTPException(
                                status_code=413,
                                detail=(
                                    f"账号聊天内容约 "
                                    f"{size / (1024 * 1024):.1f} MB，已超过"
                                    f" {MAX_BACKUP_BYTES // (1024 * 1024)} MB"
                                    " 导出上限；请先删除部分旧会话后重试"
                                ),
                            )
            snapshot = getattr(store, "export_snapshot", None)
            if callable(snapshot):
                # 一致快照：统计与列表来自同一版本（并发写入时不会出现
                # 备份里的总数与消息条数对不上）
                data = snapshot()
            else:
                data = {
                    "preferences": store.get_preference(),
                    "trip_history": store.get_trip_history(limit=None),
                    "chat_history": store.get_chat_history(),
                    "session_titles": store.get_session_titles(),
                    "pinned_sessions": store.get_pinned_sessions(),
                    "archived_sessions": store.get_archived_sessions(),
                    "statistics": store.get_statistics(),
                }
            data["preferences"] = {
                key: _json_safe_value(value)
                for key, value in (data.get("preferences") or {}).items()
            }
            return data
        finally:
            _close_long_term(store)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 存储故障统一可重试的 503
        logger.warning(
            "读取用户数据失败（%s）：%s", user_id, redact_paths(exc)
        )
        raise HTTPException(status_code=503, detail="读取用户数据失败，请稍后重试") from exc


# 会话 ID 校验去重的单请求键上限：正常账号的会话数远低于此；导入的空
# 会话 ID 空间（每条消息一个唯一 ID）也不让一次请求复制整份键集
_SESSION_ID_VALIDATION_CACHE_LIMIT = 1 << 16


def _addressable_session_id_cached(
    value: object, cache: dict[str, str | None]
) -> str | None:
    """``_addressable_session_id`` 的请求内去重。

    聚合循环对每条消息都整串逐字符校验会话 ID（``is_valid_web_session_id``
    的 ``all(...)`` 逐字符缓存查找）：12 万条 / 2000 个会话实测 515ms 里
    433ms 是同一 ID 被重复校验数十次。按 ``str()`` 归一作键（None 与
    dict / list 等不可哈希的脏值先行安全跳过），命中路径不再进 pydantic。
    """
    if value is None:
        return None
    key = str(value)
    if key in cache:
        return cache[key]
    result = _addressable_session_id(value)
    if len(cache) < _SESSION_ID_VALIDATION_CACHE_LIMIT:
        cache[key] = result
    return result


def _addressable_session_id(value: object) -> str | None:
    """会话列表 / 统计可见的会话 ID；不可寻址（面板打不开也删不掉）返回 None。

    所有会话端点都用 ``_ID_PATTERN`` 校验路径参数，旧版本导入可能写入
    含空格 / 超长 / 上标类字符的会话 ID：它们能出现在列表里，却打不开、
    删不掉（CLI session-delete 也按同一字符集校验），形成面板坏行与虚高
    的 total / archived_count。列表与统计统一按端点可寻址口径过滤；完整
    备份导出走 ``session_markdown.group_sessions`` 保留全部会话，不丢数据。

    整数 0 是合法会话 ID：必须先 ``str()`` 再交给
    ``is_valid_web_session_id``（其内部 ``str(value or "")`` 会把 0 折成
    空串）。
    """
    if value is None:
        return None
    text = str(value)
    if not text.strip() or text in RESERVED_SESSION_IDS:
        return None
    if not is_valid_web_session_id(text):
        return None
    return text


def _visible_session_ids(history: list[dict[str, Any]]) -> set[str]:
    """列表里可见的会话 ID 集合（与 ``_group_sessions`` 的归组谓词一致）。

    跳过无归属（None）与纯空白字符串、跳过保留字会话与端点不可寻址的
    ID，其余按字符串归一（整数 0 是合法会话，``"0"`` 必须计入）；与归档 /
    置顶标记同口径。
    """
    result: set[str] = set()
    addressable_by_id: dict[str, str | None] = {}
    for message in history:
        session_id = _addressable_session_id_cached(
            message.get("session_id"), addressable_by_id
        )
        if session_id is not None:
            result.add(session_id)
    return result


def _archived_count(
    data: dict[str, Any], live_session_ids: set[str] | None = None
) -> int:
    """实际仍存在于历史中的归档会话数（消息被删光的归档标记不计入）。

    ``live_session_ids`` 可由调用方传入（会话列表在聚合后直接复用其会话
    集合）；无归档账号直接返回 0。归档列表按集合语义去重后与存活会话
    求交：与归档视图（``_group_sessions``）逐项一致——重复条目只计一次、
    保留字 / 空白会话不计、整数 0 的正常计入。
    """
    archived = _id_set(data.get("archived_sessions"))
    if not archived:
        return 0
    live = (
        live_session_ids
        if live_session_ids is not None
        else _visible_session_ids(data.get("chat_history") or [])
    )
    return len(archived & live)


def _render_stored_message(message: dict[str, Any]) -> str:
    """把历史消息转换为可展示文本（与 CLI 导出共用同一渲染逻辑）。"""
    return render_stored_message(message)


def _message_search_text(message: dict[str, Any]) -> str:
    """用于全文搜索的文本：助手消息按渲染后的 Markdown 搜索，避免命中的是 JSON 字段名。"""
    if message.get("role") == "assistant":
        return _render_stored_message(message)
    return str(message.get("content", ""))


# Markdown 清洗与片段匹配已下沉到 utils.text_search（CLI sessions --query 共用
# 同一命中 / 片段口径）；保留模块级别名供既有测试与内部调用访问。


def _ci_find(haystack: str, needle: str) -> int:
    """大小写不敏感查找，返回原文下标（实现见 utils.text_search，CLI 共用）。"""
    return ci_find(haystack, needle)


def _session_title_from_content(content: object) -> str:
    """会话标题：折叠空白后取前 40 字符（实现见 utils/session_title）。

    保留本模块别名：既有测试与内部调用按 ``server._session_title_from_content``
    访问；实现下沉到 utils 供 CLI / 会话导出共用同一惰性扫描。
    """
    return session_title_from_content(content)


def _id_set(values: list[str] | None) -> set[str]:
    """会话 ID 集合：整数 ID 转字符串；不可哈希的脏条目跳过。

    手写 / 损坏的备份里 ``archived_sessions`` 可能是 dict / list，
    直接 ``set(...)`` 会抛 TypeError，把列表接口或会话详情变成永久 503。
    """
    result: set[str] = set()
    for item in values or []:
        if isinstance(item, (dict, list, set, tuple)):
            continue
        text = str(item if item is not None else "").strip()
        if text:
            result.add(text)
    return result


# 会话列表每次请求都为全部消息调用 chronological_key（纯函数：入参字符串 +
# 进程本地时区）。120k 条消息实测该循环约 350-400ms；进程内记忆化后同一
# 历史的热请求降到 ~20ms。缓存键必须带时区世代：进程内 tzset 切换时区后
# 旧结果一律不命中（生产进程 TZ 启动后固定，世代恒定）。maxsize 与导入
# 消息上限同量级，导入携带的任意多不同时间戳串也不会让缓存无界增长。
def _tz_epoch() -> tuple[int, int, int, tuple[str, str]]:
    return (time.timezone, time.altzone, time.daylight, time.tzname)


@functools.lru_cache(maxsize=1 << 18)
def _cached_chronological_key(
    tz_epoch: tuple[int, int, int, tuple[str, str]], timestamp: str
) -> str:
    return chronological_key(timestamp)


# 会话列表输出前的「补偏移 ISO」对每条会话的最新时间戳做一次 fromisoformat：
# 大账号一次刷新数万次解析，而同一会话在翻页 / 重命名后的每次刷新都会命中
# 同一批时间戳串。与 chronological_key 同口径按 (时区世代, 时间戳) 记忆化
@functools.lru_cache(maxsize=1 << 16)
def _cached_aware_timestamp_text(
    tz_epoch: tuple[int, int, int, tuple[str, str]], value: str
) -> str:
    return _aware_timestamp_text(value)


def _group_sessions(
    history: list[dict[str, Any]],
    limit: int,
    query: str = "",
    titles: dict[str, str] | None = None,
    pinned: list[str] | None = None,
    archived: list[str] | None = None,
    archived_mode: str = "exclude",
    live_session_ids: set[str] | None = None,
    future_boundary: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按会话聚合消息；提供 query 时只返回命中该关键字的会话，并附带命中片段。

    ``archived_mode``：``exclude`` 只返回未归档会话，``only`` 只返回归档会话。
    ``live_session_ids``：可选出参，回填聚合后列表可见的会话 ID 集合
    （与 ``_archived_count`` 的存活会话口径一致），供列表端点省掉第二次
    全量扫描。
    ``future_boundary``：可选出参，回填本次被「now + 1h」上界排除的最早
    未来时间戳排序键（没有则为空）。聚合缓存据此在时钟跨过该边界时
    重算，而不是等到 TTL 过期。
    """
    # 片段 / 标题匹配都用原文查询：_ci_find 自己处理大小写（lower() 改变
    # 长度时改在原文上用正则定位）。先把查询 lower 会让含 İ 的关键字在
    # 原文里完全匹配不到——仅助手消息命中「İstanbul」的会话被整条过滤，
    # 仅标题命中的会话也拿不到 snippet / match_index。
    # 查询内部空白折叠为单空格：双空格 / Tab 与正文单空格不应造成 0 结果
    raw_query = " ".join(query.split())
    tz_epoch = _tz_epoch()
    # 归档集合提前到消息循环前：搜索时「当前视图下必被过滤」的会话不必
    # 渲染助手消息（_message_search_text 要做 json.loads + Markdown 渲染，
    # 大账号 / archived=1 子请求会因此把全部非归档消息各渲染一遍）
    archived_ids = _id_set(archived)
    grouped: dict[str, dict[str, Any]] = {}
    # 每条消息的行内时间戳只解析一次：/api/sessions 每次请求都重新聚合全量
    # 历史，原实现对同一个最新时间戳反复 fromisoformat，几十万条消息时 CPU
    # 直接翻倍
    updated_keys: dict[str, Any] = {}
    # 全部消息都晚于 future_cutoff 的会话：updated_at 保持空串（既有契约，
    # 排最后），另记标记供前端归入「未来」分组
    future_seen: set[str] = set()
    # 未来时间戳（导入 / 备份恢复允许超前，年份上限 2100）不参与「最近
    # 更新」：与存储层「最近 N 条」窗口（now + 1h 上界）同一口径。否则
    # 一条 2030 年的导入消息会让会话永久置顶，且此后真实消息永远无法把
    # 它降下去；消息本身仍计入数量 / 标题 / 搜索片段，数据不丢。
    future_cutoff = future_cutoff_key()
    # 同一会话 ID 在成千上万条消息上重复出现：请求内去重校验，聚合
    # 输出逐项不变（session_id 空间由 _SESSION_ID_VALIDATION_CACHE_LIMIT 封顶）
    addressable_by_id: dict[str, str | None] = {}
    for message in history:
        session_id = message.get("session_id")
        # 旧数据里会话 ID 可能是整数（0 也是合法值）：只跳过 None / 空白串；
        # 保留字会话被静态导出路由遮蔽、永远打不开，与端点不可寻址的 ID
        # （含空格 / 超长 / 上标类字符）一起从列表里过滤
        addressable = _addressable_session_id_cached(session_id, addressable_by_id)
        if addressable is None:
            continue
        entry = grouped.setdefault(
            str(session_id),
            {"session_id": str(session_id), "title": "", "message_count": 0, "updated_at": ""},
        )
        entry["message_count"] += 1
        timestamp = str(message.get("timestamp") or "")
        if timestamp:
            parsed_key = _cached_chronological_key(tz_epoch, timestamp)
            # 未来异常时间戳不参与最近更新（非法 / 空键仍按原行为参与）
            if parsed_key and parsed_key > future_cutoff:
                future_seen.add(str(session_id))
                # 记录最早被排除的时间戳：时钟推进到 future_cutoff 达到
                # 它时聚合结果会变，缓存必须在那之前失效
                if future_boundary is not None and (
                    not future_boundary
                    or parsed_key < future_boundary[0]
                ):
                    future_boundary[:] = [parsed_key]
            else:
                current_key = updated_keys.get(str(session_id))
                if current_key is None or parsed_key > current_key:
                    # 取会话内最大时间戳：恢复早于现有会话的备份后，消息按导出
                    # 顺序（时间升序）追加，直接覆盖会让 updated_at 回拨、排序错位
                    updated_keys[str(session_id)] = parsed_key
                    entry["updated_at"] = timestamp
        if not entry["title"] and message.get("role") == "user":
            title = _session_title_from_content(message.get("content"))
            if title:
                entry["title"] = title
        if raw_query and "snippet" not in entry:
            # 与输出阶段的 archived 过滤同口径：当前视图下必被过滤掉的
            # 会话不参与搜索渲染，响应逐字段不变
            if (str(session_id) in archived_ids) == (archived_mode == "only"):
                snippet = _match_snippet(
                    _message_search_text(message), raw_query
                )
                if snippet:
                    entry["snippet"] = snippet
                    # 会话内消息序号（0 起），供前端打开会话时定位到命中消息
                    entry["match_index"] = entry["message_count"] - 1

    # 只有未来消息的会话：updated_at 保持空串（既有排序契约），
    # 标记 future 让前端归入「未来」分组——此前空串被前端当成「更早」，
    # README 承诺的「未来」分组永不出现
    for future_session_id in future_seen:
        future_entry = grouped.get(future_session_id)
        if future_entry is not None and not future_entry["updated_at"]:
            future_entry["future"] = True

    if live_session_ids is not None:
        # 聚合后的会话集合即列表可见集合（已按 None / 空白串 / 保留字过滤），
        # 与 _archived_count 的「存活会话」口径逐项一致
        live_session_ids.update(grouped)

    # 输出前把 updated_at 归一为带偏移的 ISO（JSON 后端的 naive 本地时间
    # 需要补时间戳时刻的偏移；PG 本来就是 aware），否则前端按浏览器时区
    # 解释 naive 串，服务器与浏览器时区不同时日期分组整体偏移
    for entry in grouped.values():
        if entry["updated_at"]:
            entry["updated_at"] = _cached_aware_timestamp_text(
                tz_epoch, entry["updated_at"]
            )

    sessions = sorted(
        grouped.values(),
        key=lambda item: _cached_chronological_key(tz_epoch, item["updated_at"]),
        reverse=True,
    )
    custom_titles = titles or {}
    for entry in sessions:
        custom = custom_titles.get(entry["session_id"])
        if custom:
            # 与详情 / 导出 / CLI 的 str(...) 口径一致：手写或损坏文件里
            # 的非字符串标题不能让列表返回对象（前端渲染 [object Object]）
            entry["title"] = str(custom)

    pinned_ids = _id_set(pinned)
    for entry in sessions:
        entry["pinned"] = entry["session_id"] in pinned_ids
        entry["archived"] = entry["session_id"] in archived_ids
    if archived_mode == "only":
        sessions = [entry for entry in sessions if entry["archived"]]
        # 归档视图不按置顶排序，但如实报告存储态的 pinned（CLI
        # sessions --archived --json / session-show 与 PUT pin 读回都按
        # true 报告；面板不画归档行的图钉由前端按 archived 过滤）
    else:
        sessions = [entry for entry in sessions if not entry["archived"]]
        # 稳定排序：置顶会话在前，其余保持最近更新时间倒序
        sessions.sort(key=lambda entry: not entry["pinned"])

    if raw_query:
        sessions = [
            entry
            for entry in sessions
            if entry.get("snippet")
            or _title_matches_query(entry.get("title", ""), raw_query)
        ]
    for entry in sessions:
        if not entry["title"]:
            entry["title"] = DEFAULT_SESSION_TITLE
    _trim_timestamp_memos()
    return sessions[:limit]


def _safe_usage_int(value: Any) -> int:
    """_meta.usage 数字的防御性转换。

    备份恢复可能带入 NaN / Infinity（Python json.loads 接受它们）或历史脏
    数据：int(NaN) 会 ValueError、int(Infinity) 会 OverflowError，而
    /api/status 依赖本函数汇总——一次坏数据不能让面板概览永久 500。
    负数同样按坏数据归零：备份文件里的 -1 会让「累计 tokens」被扣减，
    甚至把总量算成负数展示给用户。
    """
    try:
        number = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        # 超大整数（10**400）转 float 会 OverflowError：同样按坏数据归零
        return 0
    if not math.isfinite(number) or number <= 0:
        return 0
    return int(number)


def _visible_preferences(preferences: dict[str, Any]) -> dict[str, Any]:
    """面板 / 导出的偏好可见口径（实现见 utils.preference_values，CLI 共用）。"""
    return visible_preferences(preferences)


def _usage_message_total(usage: dict[str, Any]) -> int:
    """单条消息的 token 总数：优先 input+output，缺失时回退 total_tokens。

    备份导入（utils/user_import）允许只带 total_tokens 的部分 usage；汇总
    与按天统计必须走同一口径，否则同一份历史在「总 tokens」与近 7 天趋势
    里给出两个不同数字。
    """
    parts = _safe_usage_int(usage.get("input_tokens")) + _safe_usage_int(
        usage.get("output_tokens")
    )
    if parts:
        return parts
    return _safe_usage_int(usage.get("total_tokens"))


def _display_usage(usage: dict[str, Any]) -> dict[str, Any]:
    """会话详情 / 消息页脚的 usage 口径归一（与 /api/status 汇总一致）。

    备份恢复可能带入负数、NaN 或 total_tokens 与 input+output 冲突的
    _meta.usage：面板汇总按 _safe_usage_int + _usage_message_total 归零 /
    重算，而会话详情此前原样返回，同一份历史在两处显示两个数字。
    """
    normalized = dict(usage)
    for key in ("calls", "input_tokens", "output_tokens", "total_tokens"):
        if key in normalized:
            normalized[key] = _safe_usage_int(normalized[key])
    if "input_tokens" in normalized or "output_tokens" in normalized:
        normalized["total_tokens"] = _usage_message_total(normalized)
    return normalized


def _usage_zone(tz: str | None) -> ZoneInfo | None:
    """面板传入的浏览器时区；非法 / 未知时区退回服务器本地（不 500）。"""
    if not tz:
        return None
    try:
        return ZoneInfo(tz)
    except (ValueError, KeyError, OSError):
        return None


def _display_elapsed(value: Any) -> Any:
    """会话详情 _meta 耗时归一（elapsed 与 agents[].duration 共用）。

    备份恢复可能带入负数或超出 float 范围的耗时：面板汇总只接受有限且
    >=0 的值，而消息页脚 / 执行路线此前原样渲染（-5s / Infinitys）。
    合法值保持原类型，坏值归 None（前端自然不渲染）。
    """
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return value


@functools.lru_cache(maxsize=1 << 18)
def _cached_usage_day(
    tz_epoch: tuple[int, int, int, tuple[str, str]], zone_key: str, timestamp: str
) -> str:
    """时间戳 → 浏览器时区日期（用量按天分桶）。

    ``/api/status`` 每轮对话结束都要全量重放历史：12 万条实测 732ms 里
    约 286ms 是同批时间戳的 ``to_aware`` + ``astimezone`` 换算。纯函数
    按 (进程时区世代, 浏览器时区, 时间戳) 记忆化，与内联口径逐字段一致
    （解析失败返回空串，同样被缓存）。键沿用 ``_cached_chronological_key``
    的时区世代的先例：进程 tzset 切换后旧结果整体不命中。
    """
    zone: ZoneInfo | None = None
    if zone_key:
        try:
            zone = ZoneInfo(zone_key)
        except (ValueError, KeyError, OSError):
            zone = None
    try:
        aware = to_aware(timestamp)
        if aware is None:
            return ""
        localized = aware.astimezone(zone) if zone is not None else aware.astimezone()
        return localized.date().isoformat()
    except (ValueError, OSError, OverflowError):
        # Windows 上 astimezone() 对越界年份还会抛 OSError/OverflowError
        return ""


# 三个时间戳记忆化缓存按条目数封顶（maxsize 与导入消息上限同量级），但
# 键值随时间戳串长度占内存：单进程先后服务多个大账号时可常驻上百 MB，
# 且纯函数缓存没有按数据失效的入口。按估算字节预算整体回收——cache_clear
# 线程安全，只影响下一轮命中率，不改变任何输出。预算 64MB：单个导入
# 上限（20 万条 × 约 320B ≈ 62MB）仍可完整驻留，不会每次刷新都清空重算
_TIMESTAMP_MEMO_BUDGET_BYTES = 64 * 1024 * 1024
_TIMESTAMP_MEMO_BYTES_PER_ENTRY = 320


def _trim_timestamp_memos() -> None:
    """时间戳记忆化缓存超过字节预算时整体清空。"""
    for cache in (
        _cached_chronological_key,
        _cached_aware_timestamp_text,
        _cached_usage_day,
    ):
        if (
            cache.cache_info().currsize * _TIMESTAMP_MEMO_BYTES_PER_ENTRY
            > _TIMESTAMP_MEMO_BUDGET_BYTES
        ):
            cache.cache_clear()


def _usage_summary(
    history: list[dict[str, Any]], tz: str | None = None
) -> dict[str, Any]:
    """从历史消息的执行元数据汇总模型用量（旧消息没有 _meta，自动忽略）。

    ``tz`` 由 /api/status 传浏览器时区：容器常以 UTC 部署，按服务器本地
    日期分桶会让东八区用户 0–8 点的调用计入前一天，「今天」高亮与近 7 天
    窗口整体偏移。缺省（CLI / 导出 / 旧客户端）仍是服务器本地日期。
    """
    zone = _usage_zone(tz)
    zone_key = zone.key if zone is not None else ""
    calls = input_tokens = output_tokens = total_tokens = 0
    elapsed_total = 0.0
    elapsed_count = 0
    agent_counts: Counter[str] = Counter()
    by_day: dict[str, dict[str, int]] = {}

    for message in history:
        if message.get("role") != "assistant":
            continue
        meta = extract_turn_meta(str(message.get("content", "")))
        if not meta:
            continue
        usage = meta.get("usage")
        if isinstance(usage, dict):
            message_calls = _safe_usage_int(usage.get("calls"))
            calls += message_calls
            input_tokens += _safe_usage_int(usage.get("input_tokens"))
            output_tokens += _safe_usage_int(usage.get("output_tokens"))
            message_tokens = _usage_message_total(usage)
            total_tokens += message_tokens

            timestamp = str(message.get("timestamp") or "")
            # JSON 后端写的是 naive 服务器本地墙钟、PostgreSQL 回读的是
            # aware 时间戳：_cached_usage_day 统一先按本机时区本地化（同时
            # 兼容 3.10 的 Z 后缀），再转到浏览器（缺省本地）时区取日期。
            # 只对 aware 值转换会让容器 UTC + 东八区浏览器的 0–8 点调用记到前一天
            message_day = _cached_usage_day(_tz_epoch(), zone_key, timestamp)
            if message_day:
                bucket = by_day.setdefault(message_day, {"calls": 0, "tokens": 0})
                bucket["calls"] += message_calls
                bucket["tokens"] += message_tokens

        elapsed = meta.get("elapsed")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            try:
                value = float(elapsed)
            except OverflowError:
                value = float("nan")
            # 历史数据可能含 NaN / Infinity（旧版本导入），或两条超大的
            # 有限值相加溢出为 inf：非有限值会让 avg_elapsed 变成 inf，
            # 状态接口的 JSON 序列化（allow_nan=False）每次 500。
            # 负数耗时同样是坏数据（备份文件可以随便写）：不准入平均值
            if math.isfinite(value) and value >= 0:
                elapsed_total += value
                elapsed_count += 1
        agents = meta.get("agents")
        # 备份导入可能带入非列表 agents（如 5 / true）：直接迭代会 TypeError，
        # 让状态接口 / Markdown 导出对这条坏数据永久 500
        if isinstance(agents, list):
            for agent in agents:
                if isinstance(agent, dict) and agent.get("name"):
                    # 同一技能的大小写 / 目录名变体合并为一个桶（历史 _meta
                    # 可能保存 Trip-Budget 等混合大小写），未知名称原样
                    agent_counts[
                        canonical_agent_name(str(agent["name"]).strip())
                    ] += 1

    today = datetime.now(zone).date() if zone is not None else datetime.now().date()
    recent_days = []
    for offset in range(6, -1, -1):
        day = (today - timedelta(days=offset)).isoformat()
        bucket = by_day.get(day, {"calls": 0, "tokens": 0})
        recent_days.append({"date": day, "calls": bucket["calls"], "tokens": bucket["tokens"]})

    _trim_timestamp_memos()
    return {
        "calls": calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "avg_elapsed": (
            round(elapsed_total / elapsed_count, 2)
            if elapsed_count and math.isfinite(elapsed_total)
            else 0
        ),
        "top_agents": [
            {"name": name, "count": count} for name, count in agent_counts.most_common(5)
        ],
        "by_day": recent_days,
    }


# /api/status 每次请求都全量重放用户历史（每条 assistant 消息一次 json.loads）
# 来汇总用量：长期用户上万条消息时单次刷新要解析数十 MB JSON，面板的每次
# 操作（保存行程 / 偏好 / 切换用户）都会触发。按用户缓存，指纹只取 O(1)
# 的首尾消息信息——任何追加、删除、编辑末条或导入都会改变长度 / 时间戳 /
# 内容长度，命中即直接复用上次的汇总结果。
# 每个用户在缓存里按 tz 分槽（有界）：同一账号在两个时区的浏览器交替刷新
# 时，单槽位会让两条指纹互相顶掉、每次都全量重放历史。
_USAGE_SUMMARY_CACHE: OrderedDict[
    str, OrderedDict[str, tuple[tuple[Any, ...], dict[str, Any], float]]
] = OrderedDict()
_USAGE_SUMMARY_CACHE_MAX = 64
_USAGE_SUMMARY_TZ_PER_USER = 4
# 指纹（条数 + 首尾）不足以识别所有变化：导入净零 / 中部编辑 / PG 未来行
# 钉住尾部时历史内容变了而指纹原样，且缓存本身没有其它失效入口。与
# _SESSIONS_BASE_CACHE_TTL_SEC 同量级的时间兜底，让此类陈旧最多停留半小时
_USAGE_SUMMARY_CACHE_TTL_SEC = 30 * 60.0
_usage_summary_cache_lock = threading.Lock()
# 失效代数：汇总在缓存锁外全量重放历史，期间可能发生导入失效；回锁写回
# 时必须确认代数未变，否则会用旧快照复活刚被失效的条目（与会话聚合缓存
# _sessions_base_cache_generation 同一模式）。导入净零场景下指纹不变，
# 没有代数兜底时旧汇总会一直命中到 TTL 过期
_usage_summary_cache_generation = 0

# 两个缓存指纹共用的尾部窗口：条数与首尾可能逐字段恢复原值（删末轮后
# 重发、净零导入），必须把最近 K 条消息的身份纳入指纹才能看见中部变化。
# 字段与 MemoryManager 摘要缓存窗口签名一致：(session_id, timestamp,
# role, 内容长度)
_CACHE_FINGERPRINT_WINDOW = 16


def _history_window_signature(
    history: list[dict[str, Any]],
) -> tuple[tuple[str, str, str, int], ...]:
    return tuple(
        (
            str(message.get("session_id") or ""),
            str(message.get("timestamp") or ""),
            str(message.get("role") or ""),
            len(str(message.get("content") or "")),
        )
        for message in history[-_CACHE_FINGERPRINT_WINDOW:]
    )


def _usage_history_fingerprint(
    history: list[dict[str, Any]],
    tz: str | None = None,
    session_version: str | None = None,
) -> tuple[Any, ...]:
    # 指纹包含当天日期：进程跨过午夜后「近 7 天」窗口要向前滚动，
    # 历史没变也必须重新汇总（否则会把第 8 天的 bucket 继续算进 7 天合计）
    # 日期按请求时区取：同一用户换时区（面板时区参数变化）不能命中旧窗口
    zone = _usage_zone(tz)
    # 槽位键用解析后的时区：非法 / 未知 tz 与缺省结果完全相同（都退回
    # 服务器本地），原始字符串作键会让客户端轮换非法 tz 无限造槽、顶穿
    # 用户级缓存，每次 /api/status 都重新全量重放历史
    zone_key = zone.key if zone is not None else ""
    today = (
        datetime.now(zone).date().isoformat()
        if zone is not None
        else datetime.now().date().isoformat()
    )
    # naive 时间戳按进程本地时区分桶：进程时区世代变化后旧桶必须失效
    # （与会话列表缓存 _sessions_base_fingerprint 同口径）
    if not history:
        return (today, zone_key, 0, _tz_epoch(), (), session_version)
    first = history[0]
    last = history[-1]
    return (
        today,
        zone_key,
        len(history),
        str(first.get("timestamp") or ""),
        len(str(first.get("content") or "")),
        str(last.get("timestamp") or ""),
        len(str(last.get("content") or "")),
        _tz_epoch(),
        _history_window_signature(history),
        session_version,
    )


def _usage_summary_for_user(
    user_id: str,
    history: list[dict[str, Any]],
    tz: str | None = None,
    session_version: str | None = None,
    *,
    generation_at_read: int | None = None,
) -> dict[str, Any]:
    """带缓存的用量汇总（/api/status 专用；导出路径仍走实时计算）。

    ``generation_at_read``：调用方在读取数据快照**之前**采样的失效代数
    （须在 ``_usage_summary_cache_lock`` 内取）。函数入口再采样会把
    「快照读取 → 函数入口」之间的导入失效漏掉：基于旧快照的汇总会以
    新代数通过回写校验，在净零指纹下复活刚被失效的条目。缺省 None
    保持直接调用方（测试 / 内部复用）的旧行为。
    """
    fingerprint = _usage_history_fingerprint(history, tz, session_version)
    zone = _usage_zone(tz)
    tz_key = zone.key if zone is not None else ""
    now = time.monotonic()
    with _usage_summary_cache_lock:
        per_user = _USAGE_SUMMARY_CACHE.get(user_id)
        if per_user is not None:
            cached = per_user.get(tz_key)
            if (
                cached is not None
                and cached[0] == fingerprint
                and now - cached[2] <= _USAGE_SUMMARY_CACHE_TTL_SEC
            ):
                # 最近使用移到表尾：只来一次的新用户不能把最热的用户挤出
                _USAGE_SUMMARY_CACHE.move_to_end(user_id)
                per_user.move_to_end(tz_key)
                return cached[1]
        generation = (
            _usage_summary_cache_generation
            if generation_at_read is None
            else generation_at_read
        )
    summary = _usage_summary(history, tz)
    with _usage_summary_cache_lock:
        if _usage_summary_cache_generation != generation:
            # 计算期间发生过显式失效（导入 + 迟到回滚的净零场景）：这份
            # 基于旧快照的汇总不能写回，否则会复活刚被失效的旧条目
            return summary
        per_user = _USAGE_SUMMARY_CACHE.get(user_id)
        if per_user is None:
            if len(_USAGE_SUMMARY_CACHE) >= _USAGE_SUMMARY_CACHE_MAX:
                # 用户 ID 来自请求参数：缓存必须封顶，不能随访问过的用户增长
                _USAGE_SUMMARY_CACHE.popitem(last=False)
            per_user = OrderedDict()
            _USAGE_SUMMARY_CACHE[user_id] = per_user
        else:
            _USAGE_SUMMARY_CACHE.move_to_end(user_id)
        if tz_key not in per_user and len(per_user) >= _USAGE_SUMMARY_TZ_PER_USER:
            # 时区别名切换 / 多设备使用：每个用户只保留最近几个时区槽位
            per_user.popitem(last=False)
        per_user[tz_key] = (fingerprint, summary, time.monotonic())
        per_user.move_to_end(tz_key)
    return summary


def _invalidate_usage_summary_cache(user_id: str) -> None:
    """丢弃用户的用量汇总缓存（导入 + 迟到删除回滚的净零场景）。

    与 ``_invalidate_sessions_base_cache`` 同因：条数与首尾可能回到原值，
    指纹判等会让 /api/status 继续返回导入前的汇总（多算已删会话、
    漏算恢复消息），而 chat_count 是实时值，同响应自相矛盾。
    """
    with _usage_summary_cache_lock:
        global _usage_summary_cache_generation
        _usage_summary_cache_generation += 1
        _USAGE_SUMMARY_CACHE.pop(str(user_id), None)


# /api/sessions 每次请求都对整段历史重新聚合（q 为空时是 O(消息数) 的
# 计数 / 标题 / 排序），而前端每回合结束、每次重命名 / 置顶 / 删除后都会
# 刷新，翻页时每页还要再聚合一遍。按用户缓存无查询词的聚合结果，指纹取
# O(1) 的首尾消息与元数据——会话标题 / 置顶 / 归档 / 历史条数或末条变化
# 都会自然失效（编辑与删除只发生在末轮或改变条数）。缓存值为纯数据，
# 出参仍经 sanitize_json 深拷贝，不会被下游改写。
# 条目值：(指纹, 会话列表, 归档计数, 写入时刻 monotonic, 估算字节,
# 未来时间戳边界 deadline)。deadline 为 None 表示没有「now + 1h 上界」
# 之外的未来时间戳；否则到达墙钟边界后聚合输出会变（会话的 updated_at
# / 排序切换），命中必须提前失效——指纹只含数据，看不到时间推进。
# 键为 (user_id, archived_mode)：普通视图与归档视图各占一条，来回切换不再互相
# 顶掉（此前 archived_mode 在指纹里、单槽位按键删除，切一次视图就全量重算
# 两次）。按总字节预算 + 写入后最长 30 分钟的时间兜底（防指纹盲区）+ LRU
# 逐出：只按用户数封顶时，32 个大型账号的聚合结果可常驻 GB 级内存（单个
# 4 万会话账号约 16-60MB），长期闲置账号也永不回收
_SESSIONS_BASE_CACHE: "OrderedDict[tuple[str, str], tuple[tuple[Any, ...], list[dict[str, Any]], int, float, int, float | None]]" = (
    OrderedDict()
)
_SESSIONS_BASE_CACHE_MAX = 32
_SESSIONS_BASE_CACHE_BUDGET_BYTES = 128 * 1024 * 1024
_SESSIONS_BASE_CACHE_TTL_SEC = 30 * 60.0
# 查询词槽位的每 (用户, 视图) 配额：q 来自请求参数，单用户连续搜索即可把
# 其他用户的 (user, exclude/only) 基础聚合挤出全局 32 槽。基础槽重算一次
# 60k/120k 消息约 0.5-1s，q 槽只服务同一用户的回退输入，先牺牲 q 槽复用
_SESSIONS_QUERY_SLOTS_PER_USER = 4
_sessions_base_cache_lock = threading.Lock()
# 失效代数：重算在缓存锁外进行，期间可能发生导入失效；回锁写回时必须
# 确认代数未变，否则会以旧快照覆盖「失效后应当重算」的结果（与
# MemoryManager 偏好缓存的 generation 模式一致）
_sessions_base_cache_generation = 0


def _sessions_base_entry_bytes(sessions: list[dict[str, Any]]) -> int:
    """缓存条目内存粗估：每会话 dict 约 400B（无需精确 sys.getsizeof）。

    查询词结果还带命中片段（snippet），按 4 字节/字符保守计入——否则
    大量长片段命中时 128MB 预算会被显著低估。
    """
    total = 256 + len(sessions) * 400
    for session in sessions:
        snippet = session.get("snippet")
        if snippet:
            total += len(str(snippet)) * 4
    return total


def _sessions_cache_key(
    user_id: str, archived_mode: str, query: str
) -> tuple[str, str]:
    """会话聚合缓存键：无查询词用 ``archived_mode``；有查询词附加 NUL
    分隔的 q（q 不可能含 NUL，不会与两种视图的基础槽位相撞）。

    失效按 ``key[0]``（用户）前缀清理，因此搜索槽位与基础槽位一起失效。
    """
    if not query:
        return (str(user_id), archived_mode)
    return (str(user_id), f"{archived_mode}\x00{query}")


def _sessions_base_fingerprint(
    data: dict[str, Any],
    archived_mode: str,
    session_version: str | None = None,
) -> tuple[Any, ...]:
    history = data.get("chat_history") or []
    first = history[0] if history else {}
    last = history[-1] if history else {}
    titles = data.get("session_titles") or {}
    return (
        len(history),
        str(first.get("timestamp") or ""),
        len(str(first.get("content") or "")),
        str(last.get("timestamp") or ""),
        len(str(last.get("content") or "")),
        tuple(sorted((str(key), str(value)) for key, value in titles.items())),
        tuple(str(item) for item in data.get("pinned_sessions") or []),
        tuple(str(item) for item in data.get("archived_sessions") or []),
        _history_window_signature(history),
        _tz_epoch(),
        archived_mode,
        session_version,
    )


def _sessions_base_for_user(
    user_id: str,
    data: dict[str, Any],
    archived_mode: str,
    session_version: str | None = None,
    query: str = "",
    *,
    generation_at_read: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """带缓存的会话聚合（/api/sessions 列表专用）。

    ``query`` 为空时按键 ``(user_id, archived_mode)`` 缓存；带查询词时
    按键 ``(user_id, archived_mode + NUL + q)`` 另存一槽——前端每次键入
    停顿 / 翻页 / 归档探针都以同一 q 重发，此前每次都全量重扫历史并逐条
    做可见文本匹配（60k 消息实测命中约 0.6s、未命中约 1.8s）。

    ``generation_at_read``：调用方在读取数据快照之前采样的失效代数
    （须在 ``_sessions_base_cache_lock`` 内取）；缺省 None 时在函数入口
    采样（直接调用方的旧行为）。前移采样的原因同
    :func:`_usage_summary_for_user`：避免旧快照以新代数回写复活缓存。
    """
    cache_key = _sessions_cache_key(user_id, archived_mode, query)
    fingerprint = _sessions_base_fingerprint(data, archived_mode, session_version)
    now = time.monotonic()
    with _sessions_base_cache_lock:
        cached = _SESSIONS_BASE_CACHE.get(cache_key)
        if (
            cached is not None
            and cached[0] == fingerprint
            and now - cached[3] <= _SESSIONS_BASE_CACHE_TTL_SEC
            and (cached[5] is None or now <= cached[5])
        ):
            _SESSIONS_BASE_CACHE.move_to_end(cache_key)
            return cached[1], cached[2]
        if cached is not None:
            # 指纹不符 / 超过时间兜底：旧条目随本次重算替换
            del _SESSIONS_BASE_CACHE[cache_key]
        generation = (
            _sessions_base_cache_generation
            if generation_at_read is None
            else generation_at_read
        )
    live_ids: set[str] = set()
    future_boundary: list[str] = []
    sessions = _group_sessions(
        data["chat_history"],
        1_000_000,
        query,
        data.get("session_titles") or {},
        data.get("pinned_sessions") or [],
        data.get("archived_sessions") or [],
        archived_mode,
        live_session_ids=live_ids,
        future_boundary=future_boundary,
    )
    # 「now + 1h」上界越过最早被排除的时间戳时，同一份数据的聚合输出会
    # 改变（updated_at 与排序）。把这一刻换算成 monotonic deadline，与
    # TTL 一起决定命中；解析失败 / 极远未来退回纯 TTL
    boundary_deadline: float | None = None
    if future_boundary:
        try:
            boundary_time = datetime.fromisoformat(future_boundary[0])
            boundary_deadline = time.monotonic() + max(
                0.0,
                (
                    boundary_time
                    - FUTURE_SKEW
                    - datetime.now(timezone.utc)
                ).total_seconds(),
            )
        except (ValueError, OverflowError):
            boundary_deadline = None
    archived_count = _archived_count(data, live_ids)
    entry_bytes = _sessions_base_entry_bytes(sessions)
    with _sessions_base_cache_lock:
        if _sessions_base_cache_generation != generation:
            # 计算期间发生过显式失效（导入 + 迟到回滚的净零场景）：这份
            # 基于旧快照的聚合不能写回，否则会复活刚被失效的旧列表
            return sessions, archived_count
        _SESSIONS_BASE_CACHE.pop(cache_key, None)
        _SESSIONS_BASE_CACHE[cache_key] = (
            fingerprint,
            sessions,
            archived_count,
            time.monotonic(),
            entry_bytes,
            boundary_deadline,
        )
        # 查询词槽位的每用户配额：超过上限时先淘汰本用户最旧的 q 槽，单个
        # 用户的搜索键击流不能把其他用户的基础聚合挤出全局 32 槽
        query_prefix = f"{archived_mode}\x00"
        own_query_keys = [
            key
            for key in _SESSIONS_BASE_CACHE
            if key[0] == str(user_id)
            and key[1].startswith(query_prefix)
            and key != cache_key
        ]
        while len(own_query_keys) >= _SESSIONS_QUERY_SLOTS_PER_USER:
            _SESSIONS_BASE_CACHE.pop(own_query_keys.pop(0), None)
        # 总预算 / 用户数封顶，从最久未访问（LRU 头）逐出；至少保留刚写入
        # 的条目（单条超过总预算时宁可短暂超预算，也避免每次请求都重算
        # 数十秒的聚合）。全局逐出优先牺牲查询槽：基础聚合更贵且被 /api/status
        # 复用。条目数 ≤ 32，逐出时现算总字节即可
        while len(_SESSIONS_BASE_CACHE) > 1 and (
            len(_SESSIONS_BASE_CACHE) > _SESSIONS_BASE_CACHE_MAX
            or sum(entry[4] for entry in _SESSIONS_BASE_CACHE.values())
            > _SESSIONS_BASE_CACHE_BUDGET_BYTES
        ):
            victim = next(
                (
                    key
                    for key in _SESSIONS_BASE_CACHE
                    if "\x00" in key[1] and key != cache_key
                ),
                None,
            )
            if victim is None:
                # 刚写入的条目在 OrderedDict 末尾；len>1 时 LRU 头不是它
                victim = next(iter(_SESSIONS_BASE_CACHE))
            _SESSIONS_BASE_CACHE.pop(victim, None)
    return sessions, archived_count


def _invalidate_sessions_base_cache(user_id: str) -> None:
    """丢弃用户的 /api/sessions 无查询词聚合缓存（两种视图槽位一起清）。

    导入 + 迟到删除回滚的净条数可能抵消（N==M），指纹首尾 / 条数不变，
    缓存会继续返回导入前的列表；导入路径没有任何自然的失效入口，必须
    在写库与回滚结束后显式失效。
    """
    with _sessions_base_cache_lock:
        global _sessions_base_cache_generation
        _sessions_base_cache_generation += 1
        prefix = str(user_id)
        for key in [key for key in _SESSIONS_BASE_CACHE if key[0] == prefix]:
            _SESSIONS_BASE_CACHE.pop(key, None)


def _cached_archived_count(
    user_id: str, data: dict[str, Any], session_version: str | None = None
) -> int:
    """status 的归档会话计数：会话聚合缓存命中时复用其已算结果。

    只读 ``(user_id, "exclude")`` 槽位（归档视图槽位驻留时也能命中）；命中
    条件与 ``_sessions_base_for_user`` 完全同口径（指纹 + 写入后最长 30 分钟
    的时间兜底 + LRU 提升）。未命中（或指纹不符 / 过期）回退原来的全量
    扫描——只有存在归档标记时才会扫描，输出整数与 ``_archived_count(data)``
    逐项一致。
    """
    fingerprint = _sessions_base_fingerprint(data, "exclude", session_version)
    now = time.monotonic()
    with _sessions_base_cache_lock:
        cache_key = (str(user_id), "exclude")
        cached = _SESSIONS_BASE_CACHE.get(cache_key)
        if (
            cached is not None
            and cached[0] == fingerprint
            and now - cached[3] <= _SESSIONS_BASE_CACHE_TTL_SEC
        ):
            _SESSIONS_BASE_CACHE.move_to_end(cache_key)
            return cached[2]
    return _archived_count(data)


def _md_inline(value: object) -> str:
    """导出 Markdown 的单行内联文本：折叠空白 + ``&`` / 尖括号 / 右方括号转义。

    终端控制序列（ESC / OSC / BEL）先剥离：存进记忆的恶意内容此前会原样
    写进下载的 .md，在终端 cat 时执行（CLI user-export 同一数据会剥离）。
    孤立 CR 在剥离前先换成空格：否则会被当控制字符删掉，「北京\\r上海」
    粘连成「北京上海」。右方括号同样转义，``[点我](https://phish)`` 的
    ``]`` 不能闭合，链接 / 图片语法无法成形（GFM autolink 对裸 URL 仍可能
    成链，属已知限制）；``&`` 必须先于尖括号转义，否则实体形态的原文
    （``&lt;b&gt;``）会被预览器解码。
    """
    raw = str(value if value is not None else "").replace("\r", " ")
    text = strip_terminal_controls(raw)
    cleaned = " ".join(text.split())
    # 反斜杠必须先转义：用户可控值里的 ``\]`` 若只把 ] 换成 ``\]``，会
    # 变成 ``\\]``——CommonMark 解析为「转义反斜杠 + 未转义右括号」，
    # 链接 / 图片语法重新闭合（导出文件可渲染成钓鱼链接 / 自动加载图片）
    return (
        cleaned.replace("\\", "\\\\")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("]", "\\]")
    )


def _user_data_markdown(user_id: str, data: dict[str, Any]) -> str:
    """把用户长期记忆整理为便于阅读的 Markdown（偏好 / 行程 / 统计 / 最近会话）。"""
    lines = [
        "# Aligo 用户数据导出",
        "",
        f"- 用户：{_md_inline(user_id)}",
        f"- 导出时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
    ]

    preferences = _visible_preferences(data.get("preferences") or {})
    lines.extend(["## 用户偏好", ""])
    if preferences:
        for key, value in preferences.items():
            text = (
                "、".join(str(item) for item in value)
                if isinstance(value, list)
                else str(value)
            )
            lines.append(f"- {_md_inline(key)}：{_md_inline(text)}")
    else:
        lines.append("- （暂无）")

    lines.extend(["", "## 最近行程", ""])
    trips = data.get("trip_history") or []
    # 按出发日期取窗口：恢复旧备份会把旧行程追加在表尾，按插入序取尾部
    # 会把最旧的恢复行程当成「最近行程」（与 /api/status 的 trip_sort_key
    # 口径一致）；过滤非 dict 脏行，避免 trip.get 崩溃
    recent_trips = sorted(
        (trip for trip in trips if isinstance(trip, dict)), key=trip_sort_key
    )[-10:]
    if recent_trips:
        # 与「最近会话」及 CLI user-export / CSV / HTML / ICS 同为新→旧；
        # 窗口选择保持升序取尾部，输出时反转
        for trip in reversed(recent_trips):
            route = (
                f"{_md_inline(trip.get('origin') or '—')} → "
                f"{_md_inline(trip.get('destination') or '—')}"
            )
            dates = " ~ ".join(
                str(part)
                for part in (trip.get("start_date"), trip.get("end_date"))
                if part
            ) or "日期未记录"
            lines.append(
                f"- {route}（{_md_inline(dates)}，"
                f"{_md_inline(trip.get('purpose') or '出行')}）"
            )
    else:
        lines.append("- （暂无）")

    history = data.get("chat_history") or []
    stats = data.get("statistics") or {}
    usage = _usage_summary(history)
    raw_archived = data.get("archived_sessions")
    # 与列表 / _archived_count 同口径：整数条目转字符串、首尾空白 strip、
    # 跳过不可哈希脏条目；容器形状守卫保留（dict 等旧脏数据容错）
    archived_ids = _id_set(raw_archived if isinstance(raw_archived, list) else None)
    lines.extend(
        [
            "",
            "## 统计",
            "",
            f"- 历史行程：{stats.get('total_trips', len(trips))}",
            f"- 对话消息：{stats.get('total_messages', len(history))}",
            f"- 归档会话：{_archived_count(data)}",
            f"- 模型调用：{usage['calls']} 次，tokens {usage['total_tokens']}",
            "",
        ]
    )

    sessions = _group_sessions(
        history, 10, "", data.get("session_titles") or {}
    )
    lines.extend(["## 最近会话", ""])
    if sessions:
        for session in sessions:
            suffix = "（已归档）" if session["session_id"] in archived_ids else ""
            lines.append(
                f"- {_md_inline(session['title'])}"
                f"（{session['message_count']} 条消息）{suffix}"
            )
    else:
        lines.append("- （暂无）")
    lines.append("")
    return "\n".join(lines)


async def _get_session_marked(
    state: AligoWebApp, user_id: str, session_id: str | None
) -> _WebSession:
    """在线程池打开会话并标记占用；等待期间被取消时由完成回调补 end_turn。

    ``asyncio.to_thread`` 里的会话构造不受协程取消影响：客户端断开 / 进程
    停机时线程仍会 ``begin_turn``，而被取消的调用方拿不到会话对象、无法
    ``end_turn``——占用标记会一直钉住会话（1h 租约兜底才回收），累计到
    并发上限后新会话全部 503。这里 shield 内层任务，取消时挂完成回调。
    """
    future = asyncio.ensure_future(
        asyncio.get_running_loop().run_in_executor(
            getattr(state, "session_build_executor", None),
            state.get_session,
            user_id,
            session_id,
            True,
        )
    )
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:

        def _release_late(task: asyncio.Future) -> None:
            if task.cancelled():
                return
            try:
                late_session = task.result()
            except Exception:  # noqa: BLE001 - 构造失败没有占用可释放
                return
            late_session.end_turn()
            # 停机清扫已跑过时，迟到的会话没有其它人关闭（close_all 跳过了
            # 在用会话且执行器 shutdown 停不下运行中的构造线程）
            drop = getattr(state, "drop_session_if_closing", None)
            if callable(drop):
                drop(late_session)

        future.add_done_callback(_release_late)
        raise
    except OSError as exc:
        # 数据根不可建（错误盘符 / 只读父目录 / 普通文件）时，
        # LongTermMemory 构造期的 mkdir 抛原始 OSError：转成统一的持久化
        # 失败，让两个聊天端点按 503 + 归还限流额度 + 可执行提示处理
        # （此前落到中间件兜底变成通用 500，重试还会耗尽限流额度）
        raise _data_dir_persistence_error(exc) from exc


async def _cancel_turn_with_budget(runtime: Any, task: "asyncio.Task[Any]") -> None:
    """建立共享预算后取消回合并等它停稳（断连与端点取消共用）。

    只 ``task.cancel()`` 不等待时，端点 finally 的 drain 在回合的收尾任务
    （暂存等待 / 回滚线程）建立之前就返回，用户锁先于旧回合释放——
    ``begin_drain_cleanup`` 让收尾等待落在同一截止时刻内，``await task``
    保证释放用户锁前旧回合已停稳。
    """
    if runtime is not None:
        begin = getattr(runtime, "begin_drain_cleanup", None)
        if callable(begin):
            begin()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:  # noqa: BLE001 - 回合已自行失败，不得顶替断连口径
        # 回合恰在探测与 cancel 之间以非取消异常结束：cancel() 是 no-op，
        # await task 会把它重新抛出。该异常不能顶替端点自身的断连 / 取消
        # 口径（会让已断开的请求按 4xx/5xx 记账并漏写 __incomplete__ 标记）
        logger.warning("断连收尾时回合异常结束: %s", _redacted_exc_log_text(exc))


async def _terminal_frame_delivered(request: Request) -> bool:
    """SSE 终态帧 yield 恢复后确认客户端仍在线（非阻塞探测）。

    生成器在 ``yield`` 处恢复只说明底层 ``send`` 返回，不代表帧已送达：
    uvicorn==0.54 的 h11 实现在连接已断时 ``send`` 直接静默 return（不
    抛错、不写字节），Starlette 随后继续拉取生成器。``Request.is_disconnected``
    用已取消的 anyio 作用域调 ``receive``：未断连时立即返回 False，断连
    后 uvicorn 立即返回 ``http.disconnect``，不会阻塞流收尾。

    探测本身失败（非取消异常）按旧口径视为已送达——记账探测不能改变
    流行为；``CancelledError`` 继续向上传播，由收尾路径统一处理。
    """
    try:
        return not await request.is_disconnected()
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001 - 探测失败按已送达，不改变流行为
        return True


async def _ask_cancellable_on_disconnect(
    coro: Any,
    request: Request,
    poll_interval: float = 0.2,
    runtime: Any = None,
) -> tuple[Any, bool]:
    """等待对话回合完成；客户端断开时取消它，返回 ``(结果, 是否断开)``。

    非流式端点在 ASGI 栈上不会自动收到 ``http.disconnect``（uvicorn 只把
    连接标记为已断开，不会取消 ASGI 任务；Starlette 的断连监听只存在于
    流式响应体阶段）。不主动探测的话，客户端超时 / 关闭后整轮 LLM 调用
    仍会跑完并写入长期记忆：额度被浪费，客户端重试还会产生重复问答。
    """
    task = asyncio.ensure_future(coro)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=poll_interval)
            if task.done():
                break
            try:
                disconnected_now = await request.is_disconnected()
            except BaseException:
                # 探测自身异常（被取消 / Receive 异常）：先取消并等待回合
                # 停稳再向外抛，否则在途 ask 任务无人取消也无人等待，
                # 端点 finally 会先释放用户锁，任务继续在后台执行并迟到落库
                await _cancel_turn_with_budget(runtime, task)
                raise
            if disconnected_now:
                # 取消前建立共享截止时刻：回合协程的暂存等待 / 回滚等待
                # 与随后的 drain 用同一预算（约 10 秒口径）
                await _cancel_turn_with_budget(runtime, task)
                return None, True
        return await task, False
    except asyncio.CancelledError:
        # 端点自身被取消（服务关闭 / 上层取消）：回合不能留在后台继续跑。
        # 与断连分支同一收尾——只 cancel 不等待时，端点 finally 的 drain
        # 会在回合收尾任务建立前返回，用户锁先于旧回合释放
        await _cancel_turn_with_budget(runtime, task)
        raise


async def _acquire_chat_lock(
    request: Request,
    lock: asyncio.Lock,
    request_id: str,
    timeout: float = _CHAT_LOCK_WAIT_SEC,
    user_id: str | None = None,
) -> None:
    """等待同一用户的对话锁：期间检查客户端是否已断开，超时给出明确 503。

    排队期间没有响应头与心跳，代理读超时（60s）会让客户端拿到 504；
    服务端不应在锁释放后继续为已断开的请求构造会话、启动回合。

    ``user_id`` 提供时用于超时文案归因：持锁者可能是备份恢复而不是对话，
    「同一用户已有对话正在进行」会误导用户。
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_CHAT_LOCK_POLL_SEC)
        except asyncio.TimeoutError:
            if await request.is_disconnected():
                # 499（客户端中止）：响应无人接收，不能记成 5xx 抬升错误率
                raise HTTPException(
                    status_code=499,
                    detail=f"客户端已断开（请求 ID：{request_id}）",
                ) from None
            if time.monotonic() >= deadline:
                busy = "同一用户已有对话正在进行"
                if user_id is not None:
                    try:
                        _aligo = request.app.state.aligo
                        if _aligo.is_user_import_active(
                            user_id
                        ) or _aligo.is_import_pending(user_id):
                            # 持锁者是备份恢复（含还在导入执行器排队）：
                            # 如实说明，避免让用户以为自己的对话卡住了
                            busy = "该账号正在恢复备份"
                    except Exception:  # noqa: BLE001 - 归因失败保持原文案
                        pass
                raise HTTPException(
                    status_code=503,
                    detail=f"{busy}，请稍后再试（请求 ID：{request_id}）",
                    headers={"Retry-After": "5"},
                ) from None
            continue
        # 拿到锁后再确认一次断连：锁无竞争 / 恰在两次轮询之间释放时上面的
        # 探测从未执行，接着构造会话并启动回合只是为已断开的客户端白干。
        # 探测本身抛异常 / 被取消时同样要归还锁：调用方拿不到 token、
        # 不会再走 release，否则该用户的用户锁会永久处于 locked 状态
        try:
            if await request.is_disconnected():
                raise HTTPException(
                    status_code=499,
                    detail=f"客户端已断开（请求 ID：{request_id}）",
                )
        except BaseException:
            lock.release()
            raise
        return


@contextlib.asynccontextmanager
async def _bounded_user_lock(
    request: Request,
    lock: asyncio.Lock,
    request_id: str,
    timeout: float = _CHAT_LOCK_WAIT_SEC,
    on_acquire_failure: Any = None,
    user_id: str | None = None,
):
    """有界等待并自动释放的用户锁（对话 / 导入共用）。

    ``on_acquire_failure`` 在取锁失败（超时 503 / 断连 499）时调用：此时
    调用方已扣的限流额度要退还（请求没有发生任何 LLM / 存储工作），否则
    重试风暴会让额度留在滑动窗口里，服务恢复后同样被 429。回调异常只
    记录日志，不能掩盖原始的取锁异常。
    """
    try:
        await _acquire_chat_lock(request, lock, request_id, timeout, user_id)
    except BaseException:
        if on_acquire_failure is not None:
            try:
                await on_acquire_failure()
            except Exception as exc:  # noqa: BLE001 - 归还失败不影响原始异常
                logger.warning(
                    "取锁失败后的额度归还回调出错: %s",
                    _redacted_exc_log_text(exc),
                )
        raise
    try:
        yield
    finally:
        lock.release()


def create_app(model: Any = None) -> FastAPI:
    """创建 FastAPI 应用（测试时可注入自定义模型）。"""
    # 同进程重建应用（测试 / 嵌入）时清除上次停机留下的进程级标志：应用
    # 构造即重新开始服务。裸 TestClient 不进入 lifespan，只在 lifespan
    # 启动时复位不够——上次停机（带 with 的测试、嵌入调用）残留会让落库
    # 全部按「停机」拒绝导入锁重试而 503
    from context.postgres_long_term_memory import reset_shutdown

    reset_shutdown()
    state = AligoWebApp(model=model)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        # 同一应用重复进入 lifespan（多次 with TestClient）时同样需要复位
        from context.postgres_long_term_memory import reset_shutdown

        reset_shutdown()
        # 启动期数据目录探测：ALIGO_DATA_DIR 不可用时 Web 仍能启动，但
        # 所有读写长期记忆的接口会 503——启动日志给出一条可排查的告警
        # （不阻断启动，避免把「降级可服务」变成「起不来」）
        try:
            problem = await asyncio.to_thread(probe_data_dir, memory_dir())
        except Exception as exc:  # noqa: BLE001 - 探测失败不影响启动
            logger.debug("数据目录启动探测失败: %s", exc)
        else:
            if problem is not None:
                logger.warning(
                    "数据目录不可写，长期记忆接口将不可用：%s", problem
                )
        yield
        # 先关掉 PG 落库的「等导入锁 300s 重试」放大器：落库线程跑在
        # 事件循环默认执行器，优雅停机窗口只取消 asyncio 任务，写线程
        # 会被 Runner.close/atexit join，继续重试会把进程退出拖到分钟级
        from context.postgres_long_term_memory import begin_shutdown

        begin_shutdown()
        # close 会取长期记忆实例锁（迟到写入持锁期间可等数十秒）：放进线程
        # 池避免停机期间冻结事件循环（总退出时长不变，连接由进程退出回收）
        await asyncio.to_thread(state.close_all)
        # 取消排队未执行的导入；正在执行的线程是 daemon，不阻塞进程退出
        state.import_executor.shutdown(wait=False, cancel_futures=True)
        state.kb_import_executor.shutdown(wait=False, cancel_futures=True)
        state.session_build_executor.shutdown(wait=False, cancel_futures=True)

    # 交互式 API 文档默认关闭：/docs 加载 CDN 资源、/openapi.json 暴露完整
    # 端点与参数结构，是内网服务最常见的信息泄露面。需要时显式设置
    # ALIGO_ENABLE_DOCS=1（README 的部署说明同口径）。走 config._env_bool：
    # 去 BOM / 成对引号，接受 1/true/yes/on，非法值告警——与 TRUST_PROXY_HEADERS
    # 等安全开关同口径（裸 == "1" 会让 K8s ConfigMap 注入的 "1" 静默失效）
    docs_enabled = _env_bool("ALIGO_ENABLE_DOCS", False)
    app = FastAPI(
        title="Aligo 智能旅行助手",
        version=APP_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi.json" if docs_enabled else None,
    )
    app.state.aligo = state
    # 文档页的精确路由集合（FastAPI 的 Swagger / ReDoc / OAuth 回调）：
    # 中间件在路由之前执行，只能按精确路径集合判定「真实文档页」，
    # 前缀匹配会把未命中的 /docs/* 404 也放宽成 CDN + 'unsafe-inline'
    docs_paths = frozenset(
        path
        for path in (
            app.docs_url,
            app.redoc_url,
            app.swagger_ui_oauth2_redirect_url,
        )
        if path
    )
    # Starlette 后注册的中间件在最外层：压缩放在内层，保证 RequestContextMiddleware
    # 能给压缩后的响应补安全头 / 请求 ID，并在异常时可靠地兜底 500。
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=1024)
    # 分块传输没有 Content-Length，需在读取时按实际字节数兜底限制
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)
    app.add_middleware(
        RequestContextMiddleware,
        docs_enabled=docs_enabled,
        docs_paths=docs_paths,
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # 校验错误的 input 可能包含 NaN（JSON 解析允许），直接返回会序列化失败；
        # /api/import 的 64MB 上限下还会把整份备份回显进 422 响应（内存与
        # 响应体积都被放大）——input 统一截断为 200 字符（见
        # _trim_validation_item，/api/import 的手工解析错误共用同一实现）；
        # 错误条数上限 50：超大 dict 字段可产出十几万条错误，逐条深拷贝 +
        # 序列化会独占事件循环数秒并返回数十 MB 响应
        errors, total = _bounded_validation_errors(exc)
        content: dict[str, Any] = {
            "detail": _json_safe_value(jsonable_encoder(errors))
        }
        if total > len(errors):
            content["total"] = total
            content["truncated"] = True
        return JSONResponse(status_code=422, content=content)

    def _allowed_methods_for(request: Request) -> str:
        """405 响应的 Allow：按完整路由表重算目标资源支持的方法。

        FastAPI 的 APIRoute 只登记显式方法，路由层 405 的 Allow 来自第一个
        路径部分匹配的路由：参数化路由（PUT /api/trips/{trip_id}）注册在前
        时 /api/trips/export 的 HEAD/OPTIONS 会错误地报 ``Allow: PUT``；
        StaticFiles 对非 GET/HEAD 直接抛 405 且完全不带 Allow。RFC 9110
        §15.5.6 要求 405 MUST 生成 Allow 列出当前支持的方法。
        """
        methods: set[str] = set()
        scope = dict(request.scope)
        # 静态 Mount 会改写 root_path：按顶层 root 还原后再做全路径匹配
        scope["root_path"] = request.scope.get(
            "app_root_path", request.scope.get("root_path", "")
        )
        for route in request.app.router.routes:
            match, _ = route.matches(scope)
            if match is Match.NONE:
                continue
            route_methods = getattr(route, "methods", None)
            if route_methods:
                methods.update(route_methods)
            elif isinstance(route, Mount) and getattr(route, "path", "") == "/static":
                methods.update({"GET", "HEAD"})
        return ", ".join(sorted(methods)) or "GET"

    @app.exception_handler(StarletteHTTPException)
    async def _method_allow_handler(
        request: Request, exc: StarletteHTTPException
    ) -> Response:
        # 非 405 原样委托 FastAPI 默认处理器，保持既有 detail / headers 形状
        if exc.status_code != 405:
            return await http_exception_handler(request, exc)
        return JSONResponse(
            status_code=405,
            content={"detail": exc.detail},
            headers={"Allow": _allowed_methods_for(request)},
        )

    static_files: StaticFiles | None = None
    if STATIC_DIR.is_dir():
        static_files = _ConditionalStaticFiles(directory=STATIC_DIR)
        app.mount("/static", static_files, name="static")
    if not (STATIC_DIR / "index.html").is_file():
        # 不回滚启动（API 仍可用），但部署漏拷静态外壳时必须留下可查的
        # 启动日志：/api/health 与 doctor 的版本一致性都不覆盖这一项
        logger.warning(
            "Web 前端静态外壳缺失：%s（/ 与 /index.html 将返回 503）",
            STATIC_DIR / "index.html",
        )

    def _cross_site_side_effect(request: Request) -> None:
        _reject_cross_site_side_effect(request)
    class _ExportLeaseResponse(StreamingResponse):
        """导出响应：把并发槽位持有到响应体发送结束。

        Starlette 在端点函数返回之后才逐条发送 body：若在函数内释放槽位，
        慢读客户端可同时让任意多份完整导出驻留内存（每份可达 50MB）。
        响应体未开始迭代就被取消时同样在 finally 释放。
        """

        def __init__(
            self,
            content: Any,
            release: Any,
            *,
            stream_state: dict[str, Any] | None = None,
            **kwargs: Any,
        ) -> None:
            super().__init__(content, **kwargs)
            self._release_slot = release
            self._slot_released = False
            self._stream_state = stream_state

        def _release_once(self) -> None:
            if self._slot_released:
                return
            self._slot_released = True
            self._release_slot()

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            try:
                await super().__call__(scope, receive, send)
            finally:
                # 与聊天流同口径：响应体未送达即客户端中断——打标让中间件按
                # 499 记账，而不是 200 成功、长耗时混入延迟分位
                if self._stream_state is not None and not self._stream_state.get(
                    "terminal_delivered"
                ):
                    scope.setdefault("state", {})["aligo_stream_aborted"] = True
                self._release_once()

    def _raise_restore_conflict(
        request: Request | None, *, active: bool
    ) -> NoReturn:
        """409：恢复进行中，或本次导出读取期间发生过恢复。"""
        if active:
            detail = "该账号正在恢复备份，请恢复完成后再导出"
            headers = {"Retry-After": "5"}
        else:
            # 恢复已结束：立刻重试即可得到完整快照，无需等待
            detail = "该账号在本次导出期间发生过备份恢复，快照可能不完整，请重新导出"
            headers = None
        raise HTTPException(
            status_code=409,
            detail=(
                f"{detail}"
                f"（请求 ID：{_request_id(request) if request else ''}）"
            ),
            headers=headers,
        )

    def _export_start_epoch(request: Request | None, user_id: Any) -> int:
        """导出读取前取恢复纪元：与「是否在恢复」原子判断，命中直接 409。"""
        if not isinstance(user_id, str):
            return 0
        epoch = state.export_start_epoch(user_id)
        if epoch is None:
            _raise_restore_conflict(request, active=True)
        return epoch

    def _reject_export_during_restore(
        request: Request | None,
        user_id: Any,
        since_epoch: int | None = None,
    ) -> None:
        """导出读完快照后复核：恢复仍在进行，或读取期间发生过恢复。

        只查「当前是否在恢复」会漏掉读取期间开始并结束的恢复——PG 的
        REPEATABLE READ / JSON 打开时的内存快照都可能定格在写入中途，
        读完时标记已清除，但恢复纪元已变化，本次快照必须丢弃。
        """
        if not isinstance(user_id, str):
            return
        active, epoch = state.import_generation(user_id)
        if active:
            _raise_restore_conflict(request, active=True)
        if since_epoch is not None and epoch != since_epoch:
            _raise_restore_conflict(request, active=False)

    def _export_guard(bucket: str = "read"):
        """限制同时执行的全量导出数量：内存峰值约为备份大小的 8 倍。

        槽位持有到响应发送结束（见 :class:`_ExportLeaseResponse`），
        慢读连接也会占用名额。占槽前先按 ``bucket`` 对应的限流桶做只读
        预检：已超限的请求不再短暂占住导出槽（否则槽满时合法请求收到
        503 而不是 429）。权威记账仍由端点体内的 _enforce_* 完成。
        """

        def decorator(func):
            @functools.wraps(func)
            def wrapper(*args, **kwargs):
                # 恢复进行中的导出直接拒绝，且不占用导出槽位
                _reject_export_during_restore(
                    kwargs.get("request"), kwargs.get("user_id")
                )
                if bucket == "kb":
                    _precheck_rate_limit(
                        state,
                        kwargs.get("request"),
                        state.kb_limiter,
                        "知识库操作",
                    )
                else:
                    _precheck_rate_limit(
                        state,
                        kwargs.get("request"),
                        state.read_limiter,
                        "数据读取",
                    )
                if not state.export_slots.acquire(blocking=False):
                    raise HTTPException(
                        status_code=503,
                        detail="导出任务过多，请稍后再试",
                        headers={"Retry-After": "5"},
                    )
                try:
                    response = func(*args, **kwargs)
                except BaseException:
                    state.export_slots.release()
                    raise
                body = getattr(response, "body", None)
                if not isinstance(response, Response) or body is None:
                    # 非字节响应（受保护端点不应出现）：无法延后释放，按原样返回
                    state.export_slots.release()
                    return response

                stream_state = {"terminal_delivered": False}

                async def _content():
                    yield body
                    # 消费方取下一条才执行：走到这里说明 body 已发送成功
                    stream_state["terminal_delivered"] = True

                headers = {
                    key: value
                    for key, value in response.headers.items()
                    if key.lower() not in {"content-length", "content-type"}
                }
                # 打标让中间件把导出流的传输时长排除在延迟分位之外（与 SSE
                # 同口径）：中间件 await 到响应体发送完，elapsed 包含客户端
                # 下载速度，慢链路一次大导出就会污染 avg / max。
                request = kwargs.get("request")
                if request is not None:
                    request.scope.setdefault("state", {})[
                        "aligo_export_stream"
                    ] = True
                return _ExportLeaseResponse(
                    _content(),
                    state.export_slots.release,
                    stream_state=stream_state,
                    status_code=response.status_code,
                    headers=headers,
                    media_type=response.media_type,
                )

            return wrapper

        return decorator

    def _kb_read_guard(func):
        """知识库面板只读接口的并发上限（与导出槽分离）。

        列表 / 分类 / 重复组都是全库扫描端点：此前复用导出槽（只有 2
        个），面板一次刷新就并发占满两个——重叠刷新或导出下载在途时
        必有一个 503「导出任务过多，请稍后再试」，与知识库毫不相关。
        独立槽位（4 个）既保住全库扫描的内存界限，又不会让面板自己的
        两个请求互相踩踏。
        """

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # 已超限的请求不占全库扫描槽位：槽满时应回 429（限流）而不是
            # 503（知识库读取任务过多），且 429 请求不消耗并发名额
            _precheck_rate_limit(
                state, kwargs.get("request"), state.kb_limiter, "知识库操作"
            )
            if not state.kb_read_slots.acquire(blocking=False):
                raise HTTPException(
                    status_code=503,
                    detail="知识库读取任务过多，请稍后再试",
                    headers={"Retry-After": "5"},
                )
            try:
                return func(*args, **kwargs)
            finally:
                state.kb_read_slots.release()

        return wrapper

    def _data_read_guard(func):
        """面板列表 / 状态的全量读取并发上限（与会话详情槽分离）。

        两个端点每个请求都整份加载用户历史（导入允许约 50MB）：只按次数
        限流时一轮瞬时并发就能同时物化数十份快照。与会话详情槽分开——
        面板一次刷新会并发请求列表与状态，共用槽位会让自己的两个请求
        互相踩踏（与 _kb_read_guard 的论证一致）。
        """

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # 已超限的请求不占读取槽位：先回 429（限流）而不是 503
            _precheck_rate_limit(
                state, kwargs.get("request"), state.read_limiter, "数据读取"
            )
            if not state.data_read_slots.acquire(blocking=False):
                raise HTTPException(
                    status_code=503,
                    detail="数据读取任务过多，请稍后再试",
                    headers={"Retry-After": "5"},
                )
            try:
                return func(*args, **kwargs)
            finally:
                state.data_read_slots.release()

        return wrapper

    def _session_read_guard(func):
        """会话详情读取的并发上限（与导出槽分离）。

        详情端点没有 limit / 游标，整段历史一次物化；备份导入允许单会话
        接近 50MB，默认线程池可同时跑几十个这样的 GET。只按次数限流挡
        不住瞬时并发（与导出槽同一个论证），这里限制同时物化的请求数。
        独立的槽位语义：导出下载在途时打开会话不应收到「导出任务过多」。
        """

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            # 已超限的请求不占物化槽位：先回 429（限流）而不是 503
            _precheck_rate_limit(
                state, kwargs.get("request"), state.read_limiter, "数据读取"
            )
            if not state.session_read_slots.acquire(blocking=False):
                raise HTTPException(
                    status_code=503,
                    detail="会话读取任务过多，请稍后再试",
                    headers={"Retry-After": "5"},
                )
            try:
                response = func(*args, **kwargs)
            except BaseException:
                state.session_read_slots.release()
                raise
            body = getattr(response, "body", None)
            if not isinstance(response, Response) or body is None:
                # 非字节响应无法延后释放，按原样返回（不应出现在本端点）
                state.session_read_slots.release()
                return response

            async def _content():
                yield body

            # 槽位持有到响应体发送结束：物化 + JSON 序列化之后的发送阶段
            # 仍驻留整份响应体，慢读客户端不占槽会随并发数线性放大内存
            # （与导出槽 _ExportLeaseResponse 同一论证）
            headers = {
                key: value
                for key, value in response.headers.items()
                if key.lower() not in {"content-length", "content-type"}
            }
            return _ExportLeaseResponse(
                _content(),
                state.session_read_slots.release,
                status_code=response.status_code,
                headers=headers,
                media_type=response.media_type,
            )

        return wrapper

    @app.get("/")
    @app.get("/index.html")
    def index(request: Request) -> Response:
        # 入口页必须每次重新验证：缓存的旧 index.html 搭配新 app.js（新增
        # DOM id）会让 bindEvents 找不到元素、整页脚本中止；带 ETag /
        # Last-Modified 的重验证回 304，不再重复传输整份文档。
        # stat_result 必须显式传入：FileResponse 只有这样才会在本次构造时
        # 就按与实际发送一致的 mtime-size 口径设置验证器
        path = STATIC_DIR / "index.html"
        if not path.is_file():
            # 打包 / 部署漏拷 webapp/static 时 stat() 会抛 FileNotFoundError
            # 变成 500 堆栈；给出可诊断的 503（与 /api/health 的就绪语义
            # 分开，不把静态外壳缺失混进服务健康状态）
            return Response(
                status_code=503,
                content="Web 前端资源缺失（webapp/static/index.html）",
                media_type="text/plain",
                headers={"Cache-Control": "no-store"},
            )
        response = _ConditionalFileResponse(
            path,
            headers={"Cache-Control": "no-cache"},
            stat_result=path.stat(),
            media_type="text/html",
        )
        if _precondition_failed(response.headers, request.headers):
            return Response(status_code=412, headers={"Cache-Control": "no-cache"})
        if static_files is not None and static_files.is_not_modified(
            response.headers, request.headers
        ):
            return NotModifiedResponse(response.headers)
        return response

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        rate = _rate_limit_info(state)
        breaker_state = state.breaker.get_status()["state"]
        # 技能缺失时对话链路只剩空结果（doctor 的「技能目录」同为 fail）：
        # 健康检查不能继续报 ok，否则监控全绿而线上无法对话
        skills_ok, skills_count, skills_found, skills_loadable = _skills_status()
        storage = describe_backends(wait_for_create=False)
        # 数据目录不可写：JSON 长期后端的所有数据写读都会 503（README 的
        # ALIGO_DATA_DIR 契约），健康检查不能继续报 ok。PostgreSQL 后端
        # 不依赖本地数据目录读写用户数据，只暴露 data_dir_ok 供诊断。
        # 失败原因不进响应体（不回显本机路径），细节在启动日志与 doctor。
        data_dir_ok = _data_dir_status() is None
        data_dir_blocks = not data_dir_ok and storage.get("long_term") == "json"
        return {
            # 熔断打开 / 半开说明服务已无法正常对话（半开期只有单个试探
            # 回合放行、其余对话请求 503）：健康检查不能继续报 ok
            "status": (
                "degraded"
                if breaker_state in ("open", "half_open")
                or not skills_ok
                or data_dir_blocks
                else "ok"
            ),
            "circuit_breaker": breaker_state,
            "version": APP_VERSION,
            "model": LLM_CONFIG.get("model_name", ""),
            "has_api_key": bool(LLM_CONFIG.get("api_key")),
            "storage": storage,
            "data_dir_ok": data_dir_ok,
            "data_dir_error": (
                None
                if data_dir_ok
                else "数据目录不可写（请检查 ALIGO_DATA_DIR 或运行 doctor 排查）"
            ),
            "rate_limit": rate["backend"],
            "rate_limit_configured": rate["configured"],
            "rate_limit_degraded": rate["degraded"],
            # 键级损坏（WRONGTYPE）回退：不并入 degraded，单独可见
            "rate_limit_corrupt_keys": rate["corrupt_keys"],
            # 并发会话容量：全部会话在用时的超额对话会收到 503（见
            # SessionCapacityError），运维需要能看到当前占用与上限
            "sessions": {
                "cached": len(state.sessions),
                "max": state.max_sessions,
            },
            "skills": {
                "count": skills_count,
                "loadable": skills_loadable,
                "dir_found": skills_found,
                "ok": skills_ok,
            },
            # 带偏移的服务器本地 ISO：naive 串会被监控 / 诊断脚本按客户端
            # 本地时区解释（UTC 容器 + 东八区客户端差 8 小时），与导出时间
            # 等对外时间戳的「带偏移」口径也不一致
            "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        }

    @app.get("/api/weather")
    async def weather(
        request: Request,
        # 与行程目的地（TripPayload.destination / 导入 / 前端 maxlength）同为
        # 100 字：写成行程的目的地必须能查天气，50 字上限会让 51-100 字的
        # 目的地固定 422、面板静默不显示天气
        city: str = Query(..., min_length=1, max_length=100, pattern=r"^[^\x00-\x1F\x7F]*$"),
    ) -> JSONResponse:
        """目的地天气（Open-Meteo，无 API Key；专用线程池，进程内缓存 10 分钟）。"""
        _reject_cross_site_side_effect(request)
        name = city.strip()
        if not name:
            raise HTTPException(status_code=422, detail="城市不能为空")
        # 10 分钟缓存命中不产生上游请求，不应占用保护 Open-Meteo 额度的
        # IP 桶；只有真正可能访问上游时才计费（侧栏每轮刷新都会调这里）。
        # 共享缓存（配置 REDIS_URL 时）可能读 Redis：同步 I/O 不能放在事件
        # 循环线程上，否则一次网络等待会阻塞同进程的所有请求
        cached = await asyncio.to_thread(peek_cached_weather, name)
        if cached is not None:
            # 缓存命中不消耗额度，但同一端点的 200 应保持同一形状：附带
            # 当前剩余额度的只读头（status() 在 Redis 后端是同步 EVAL，
            # 同样不能放在事件循环线程上）
            headers = await asyncio.to_thread(
                _weather_rate_headers, state, request
            )
            return JSONResponse(
                content=jsonable_encoder(cached), headers=headers
            )
        headers = await asyncio.to_thread(
            _enforce_weather_rate_limit, state, request
        )
        loop = asyncio.get_running_loop()
        started = threading.Event()

        def _fetch() -> Any:
            started.set()
            return fetch_weather(name)

        future = loop.run_in_executor(_get_weather_executor(), _fetch)
        try:
            try:
                data = await asyncio.wait_for(
                    asyncio.shield(future),
                    _WEATHER_EXECUTOR_QUEUE_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                if started.is_set():
                    # 已在执行：内部自带上游截止，等它完成（结果可能已写缓存）
                    data = await future
                else:
                    # 仍在队列：取消未开始的提交，与 WeatherBusyError 同口径
                    # 退还 IP 天气桶并回 503（没有发出任何上游请求）
                    future.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await future
                    await asyncio.to_thread(
                        _refund_weather_rate_limit, state, request
                    )
                    logger.warning("天气查询失败：%s", "本地繁忙")
                    raise HTTPException(
                        status_code=503,
                        detail="天气服务繁忙，请稍后再试",
                        headers={"Retry-After": "5"},
                    )
        except UpstreamQuotaError as exc:
            # 全进程上游额度用尽：没有发出任何上游请求，属本地限流而非
            # 上游故障——归还原额并按 429 + Retry-After 返回，客户端不会
            # 把 503 当服务故障继续重试（重试只会继续累积 IP 天气桶）
            await asyncio.to_thread(_refund_weather_rate_limit, state, request)
            logger.warning("天气查询失败：%s", "上游额度已用尽")
            raise _rate_limited_exception(
                request,
                "天气查询过于频繁",
                state.weather_limiter.limit,
                exc.retry_after,
            ) from exc
        except WeatherBusyError as exc:
            # 本地排队繁忙（单飞等待耗尽 / 并发闸门超时 / 上游 429）：均未
            # 完成可复用结果，天然限流应归还刚才占用的 IP 天气桶；响应仍按
            # 既定重载语义返回 503 + Retry-After，客户端稍后重试
            await asyncio.to_thread(_refund_weather_rate_limit, state, request)
            logger.warning("天气查询失败：%s", "本地繁忙")
            raise HTTPException(
                status_code=503,
                detail="天气服务繁忙，请稍后再试",
                headers={"Retry-After": "5"},
            ) from exc
        except WeatherError as exc:
            message = str(exc)
            not_found = message.startswith("未找到城市")
            status_code = 404 if not_found else 503
            # 城市属用户出行信息、上游异常文本含完整 URL 与查询参数：
            # 日志只记错误类别，503 详情用固定文案，都不回显原文
            logger.warning(
                "天气查询失败：%s",
                "未找到城市" if not_found else "气象服务暂时不可用",
            )
            detail = message if not_found else "天气服务暂时不可用，请稍后再试"
            raise HTTPException(
                status_code=status_code,
                detail=detail,
                headers=None if not_found else {"Retry-After": "5"},
            ) from exc
        if getattr(data, "zero_upstream", False):
            # 零上游的 stale 200 与缓存命中 / 429 / 503 退款同口径：本次没有
            # 访问上游，不应消耗 IP 天气桶。退款后重算额度头，保持 200 形状一致
            await asyncio.to_thread(_refund_weather_rate_limit, state, request)
            headers = await asyncio.to_thread(
                _weather_rate_headers, state, request
            )
        return JSONResponse(content=jsonable_encoder(data), headers=headers)

    @app.get("/api/metrics")
    def metrics() -> dict[str, Any]:
        """进程内请求指标与限流后端信息。

        多进程 / 多实例部署时请求指标各进程独立统计；限流在配置 Redis 后共享。
        """
        return {
            "requests": REQUEST_METRICS.snapshot(),
            "circuit_breaker": state.breaker.get_status(),
            "sessions_cached": len(state.sessions),
            "sessions_max": state.max_sessions,
            "rate_limit": _rate_limit_info(state),
        }

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        """Prometheus 文本指标（进程内统计，多实例需分别采集）。"""
        breaker = state.breaker.get_status()
        breaker_state = {"closed": 0, "half_open": 1, "open": 2}.get(
            str(breaker.get("state")), 3
        )
        body = REQUEST_METRICS.render_prometheus()
        rate = _rate_limit_info(state)
        body += (
            "# HELP aligo_rate_limit_degraded 1 if any rate limiter is in fallback.\n"
            "# TYPE aligo_rate_limit_degraded gauge\n"
            f"aligo_rate_limit_degraded {1 if rate['degraded'] else 0}\n"
            "# HELP aligo_rate_limit_corrupt_keys Rate limit keys falling back "
            "to in-process counting because of type corruption.\n"
            "# TYPE aligo_rate_limit_corrupt_keys gauge\n"
            f"aligo_rate_limit_corrupt_keys {rate['corrupt_keys']}\n"
            "# HELP aligo_rate_limit_backend Current rate limit backend (one-hot).\n"
            "# TYPE aligo_rate_limit_backend gauge\n"
            f'aligo_rate_limit_backend{{backend="{rate["backend"]}"}} 1\n'
        )
        body += (
            "# HELP aligo_circuit_breaker_state Circuit breaker state "
            "(0 closed, 1 half_open, 2 open, 3 unknown).\n"
            "# TYPE aligo_circuit_breaker_state gauge\n"
            f"aligo_circuit_breaker_state {breaker_state}\n"
            "# HELP aligo_circuit_breaker_failures Circuit breaker failure count "
            "(frozen at the trip threshold while open / half_open).\n"
            "# TYPE aligo_circuit_breaker_failures gauge\n"
            f"aligo_circuit_breaker_failures {int(breaker.get('failure_count') or 0)}\n"
            "# HELP aligo_sessions_cached Cached sessions in this process.\n"
            "# TYPE aligo_sessions_cached gauge\n"
            f"aligo_sessions_cached {len(state.sessions)}\n"
            "# HELP aligo_sessions_max Concurrent session capacity "
            "(excess chats get 503 while all sessions are in use).\n"
            "# TYPE aligo_sessions_max gauge\n"
            f"aligo_sessions_max {state.max_sessions}\n"
        )
        skills_ok, skills_count, _skills_found, skills_loadable = _skills_status()
        body += (
            "# HELP aligo_skills_ok 1 if at least one skill is loadable "
            "(SKILL.md and agent.py both pass the doctor checks).\n"
            "# TYPE aligo_skills_ok gauge\n"
            f"aligo_skills_ok {1 if skills_ok else 0}\n"
            "# HELP aligo_skills_count Number of skill agent scripts discovered.\n"
            "# TYPE aligo_skills_count gauge\n"
            f"aligo_skills_count {skills_count}\n"
            "# HELP aligo_skills_loadable Number of skills passing the static "
            "doctor checks (schedulable; broken scripts do not count).\n"
            "# TYPE aligo_skills_loadable gauge\n"
            f"aligo_skills_loadable {skills_loadable}\n"
        )
        backends = describe_backends(wait_for_create=False)
        body += (
            "# HELP aligo_storage_backend Current storage backend (one-hot).\n"
            "# TYPE aligo_storage_backend gauge\n"
            f'aligo_storage_backend{{short_term="{backends["short_term"]}",'
            f'long_term="{backends["long_term"]}"}} 1\n'
            "# HELP aligo_short_term_degraded 1 if short-term backend fell back.\n"
            "# TYPE aligo_short_term_degraded gauge\n"
            f"aligo_short_term_degraded {1 if backends.get('short_term_degraded') else 0}\n"
            "# HELP aligo_long_term_degraded 1 if long-term backend fell back.\n"
            "# TYPE aligo_long_term_degraded gauge\n"
            f"aligo_long_term_degraded {1 if backends.get('long_term_degraded') else 0}\n"
            "# HELP aligo_tombstones_shared 1 if shared deletion tombstones are active.\n"
            "# TYPE aligo_tombstones_shared gauge\n"
            f"aligo_tombstones_shared {1 if state.shared_tombstones_active() else 0}\n"
        )
        return Response(
            content=body,
            media_type="text/plain; version=0.0.4; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/doctor")
    async def doctor(
        request: Request,
        response: Response,
        network: bool = Query(default=False),
    ) -> dict[str, Any]:
        """环境自检（默认跳过 LLM 连通性检查；配置了 Redis / PostgreSQL
        时仍会做短超时存储连通性探测）。"""
        # network=true 每次都会真实调用一次 LLM（离线检查也会探测数据库）：
        # 未鉴权的自检接口同样需要限流，并拒绝浏览器跨站简单 GET
        _reject_cross_site_side_effect(request)
        response.headers.update(
            await asyncio.to_thread(
                _enforce_kb_rate_limit, state, request, "自检操作"
            )
        )
        if not state.doctor_slots.acquire(blocking=False):
            # 槽位被占是零成本拒绝：归还刚扣的知识库额度，重试不会耗尽
            # 共享桶（与导入槽 / 备份恢复同一口径）
            await asyncio.to_thread(_refund_kb_rate_limit, state, request)
            raise HTTPException(
                status_code=503,
                detail="自检任务过多，请稍后再试",
                headers={"Retry-After": "5"},
            )
        try:
            results = await run_doctor(
                include_network=network, executor=_get_doctor_executor()
            )
        finally:
            state.doctor_slots.release()
        # 熔断器状态是本进程的对话可用性：全绿的自检而所有对话 503
        # 会让面板与监控误判。只读快照，不改动既有检查项
        breaker_state = str(state.breaker.get_status().get("state") or "")
        if breaker_state == "open":
            results = [
                *results,
                CheckResult(
                    "熔断器",
                    STATUS_FAIL,
                    "熔断中：对话将返回 503，恢复期后自动半开试探",
                ),
            ]
        elif breaker_state == "half_open":
            results = [
                *results,
                CheckResult(
                    "熔断器",
                    STATUS_WARN,
                    "半开单飞试探中：试探名额被占用时其余对话返回 503",
                ),
            ]
        else:
            results = [*results, CheckResult("熔断器", STATUS_OK, breaker_state or "closed")]
        return {
            "status": "fail" if any(item.status == "fail" for item in results) else "ok",
            # /api/health 在熔断 open / half_open 时都判 degraded；doctor 的
            # status 只有 ok/fail 且 warn 不计入，这里补一个同口径布尔，
            # 供只看 status 的门禁 / 告警识别半开（多数对话仍 503）
            "degraded": breaker_state in ("open", "half_open"),
            "checks": [
                {
                    "name": item.name,
                    "status": item.status,
                    # 脱敏：项目绝对路径 / 上游 URL 的凭据与查询串不回显给客户端
                    "detail": _redact_doctor_detail(item.detail),
                }
                for item in results
            ],
        }

    @app.get("/api/knowledge", dependencies=[Depends(_cross_site_side_effect)])
    def knowledge(request: Request, response: Response) -> dict[str, Any]:
        """知识库状态（集合 / 片段数 / 是否可用）。

        接入知识库限流桶；不返回本机绝对路径、错误细节只进日志；导入持写
        锁期间快速返回「正在写入」，不把请求线程堆在写锁上（防止用未限流
        的只读接口打满线程池）。
        """
        response.headers.update(_enforce_kb_rate_limit(state, request))
        status = knowledge_status(
            include_path=False,
            detail_errors=False,
            lock_timeout=0.5,
            # 冷进程（重启后尚未做任何检索）也要按模型目录配置发现维度不一致
            check_configured_dim=True,
        )
        if status.get("dimension_mismatch"):
            # 集合能读但维度与当前嵌入模型不一致：所有检索 / 问答入口都会
            # 503「向量维度不一致」。芯片只按 available 渲染，不能显示健康
            # 徽标——降级并把原因换成可直接执行的修复指引
            status = {
                **status,
                "available": False,
                "reason": (
                    "知识库向量维度与当前嵌入模型不一致，请重新运行初始化"
                    f"脚本重建：{knowledge_init_command()}"
                ),
            }
        if status.get("available") and int(status.get("documents") or 0) <= 0:
            # 空集合能 load、检索却必然全空：芯片与 CLI kb / doctor 同口径
            # 按不可用展示，避免「健康徽标 + 问答全空」；面板仍可写入第一条
            status = {
                **status,
                "available": False,
                "reason": (
                    "知识集合为空，请运行初始化脚本写入内置知识："
                    f"{knowledge_init_command()}"
                ),
                "empty": True,
            }
        return status

    @app.get("/api/knowledge/documents", dependencies=[Depends(_cross_site_side_effect)])
    @_kb_read_guard
    def knowledge_documents(
        request: Request,
        response: Response,
        limit: Annotated[_StrictQueryInt, Query(ge=1, le=100)] = 20,
        offset: Annotated[_StrictQueryInt, Query(ge=0)] = 0,
        q: str = Query(default="", max_length=100),
        # 200 字只约束新写入；读侧必须能承载库内历史超长分类（旧版本写入），
        # 否则选中该分类必得 422、分类筛选不可用。仅用于精确串比较，给传输
        # 层量级上限即可
        category: str = Query(default="", max_length=8192),
    ) -> dict[str, Any]:
        """列出知识片段（记忆面板的知识库维护）。

        每页都在写锁内全量扫描整个集合，按 IP 走知识库限流桶，避免单个
        客户端循环调用把 CPU / 写锁占满。
        """
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            # 历史脏数据里的孤立代理项 / 非有限数在序列化阶段会 500：
            # 与导出同口径清洗后再返回
            return _json_safe_value(
                list_documents(limit=limit, offset=offset, query=q, category=category)
            )
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"{exc}（先运行 {knowledge_init_command()}）",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 统一转为 503，避免泄露内部堆栈
            logger.warning("列出知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("知识库暂不可用", exc) from exc

    @app.get("/api/knowledge/categories", dependencies=[Depends(_cross_site_side_effect)])
    @_kb_read_guard
    def knowledge_categories(request: Request, response: Response) -> dict[str, Any]:
        """知识片段分类统计（维护面板筛选下拉框）。

        统计会全量读取整库，同样按 IP 走知识库限流桶。
        """
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            return _json_safe_value({"categories": list_categories()})
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=f"{exc}（先运行初始化脚本）") from exc
        except Exception as exc:  # noqa: BLE001 - 统一转为 503
            logger.warning("统计知识分类失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("知识库暂不可用", exc) from exc

    @app.get("/api/knowledge/search")
    def knowledge_search(
        request: Request,
        response: Response,
        q: str = Query(..., min_length=1, max_length=100),
        top_k: Annotated[_StrictQueryInt, Query(ge=1, le=10)] = 5,
    ) -> dict[str, Any]:
        """语义检索知识片段（向量相似度排序；首次调用会加载嵌入模型）。"""
        _reject_cross_site_side_effect(request)
        query = q.strip()
        if not has_visible_content(query):
            # 纯空白 / 仅不可见字符是客户端输入错误，不能被后面的「查询内容
            # 为空」映射成 503 服务端故障；校验放在限流之前，避免无效请求
            # 消耗知识库额度并触发嵌入检索
            raise HTTPException(status_code=422, detail="查询内容不能为空")
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            results = search_documents(query, top_k=top_k)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503, detail=f"{exc}（先运行初始化脚本）"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 检索失败统一提示
            logger.warning("语义检索知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("检索失败", exc) from exc
        return _json_safe_value({"query": query, "results": results})

    @app.get("/api/knowledge/eval")
    def knowledge_eval(request: Request, response: Response) -> dict[str, Any]:
        """离线检索评测：30 个差旅问题（覆盖全部随仓库知识文档）计算
        hit@1/3/5 与 MRR（不调用大模型）。"""
        _reject_cross_site_side_effect(request)
        # 已超限的请求不触碰跨实例评测锁（否则每次超限调用都要做一次
        # Redis 锁写，并让锁被占用时的合法评测收到误导性的「评测运行中」
        # 429）；权威记账仍在锁内执行，额度头来源不变
        _precheck_rate_limit(state, request, state.kb_limiter, "知识库操作")
        token = state.eval_lock.acquire()
        if token is None:
            raise HTTPException(
                status_code=429,
                detail="已有检索评测在运行，请稍后再试",
                headers={"Retry-After": "5"},
            )
        try:
            # 先拿评测锁再计额度：已有评测时的 429 不应消耗知识库配额
            response.headers.update(_enforce_kb_rate_limit(state, request))
            # 与 /api/knowledge 同口径：不泄露本机路径 / 原始异常（备份导入
            # 可能来自第三方），写锁有界等待（导入持锁时快速 503，而不是
            # 把共享线程池的一个 worker 钉在导入全程并一直占着评测锁）
            status = knowledge_status(
                include_path=False,
                detail_errors=False,
                lock_timeout=0.5,
                check_configured_dim=True,
            )
            if not status.get("available"):
                reason = str(status.get("reason", "未知原因"))
                # 导入持写锁时的忙态是瞬时的：与搜索 / 评测途中同一忙态
                # （_knowledge_unavailable）口径一致，附 Retry-After；
                # 空集合 / 维度不一致等永久 503 保持无头
                busy = "正在写入" in reason or "导入进行中" in reason
                raise HTTPException(
                    status_code=503,
                    detail=f"知识库不可用：{reason}",
                    headers={"Retry-After": "5"} if busy else None,
                )
            if int(status.get("documents") or 0) <= 0:
                # 空集合跑 30 题必然 0%：白加载嵌入模型还会给出误导性的
                # 「评测结果」，直接按状态不可用拒绝
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "知识集合为空，无法评测；请运行初始化脚本写入内置"
                        f"知识：{knowledge_init_command()}"
                    ),
                )
            if status.get("dimension_mismatch"):
                # 维度不一致时构造 Agent 必然失败：直接给出可执行的 503，
                # 而不是让评测初始化抛底层异常后再映射
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "知识库向量维度与当前嵌入模型不一致，请重新运行"
                        f"初始化脚本重建：{knowledge_init_command()}"
                    ),
                )

            try:
                from agents.rag_knowledge_agent import RAGKnowledgeAgent
                from utils.rag_eval import evaluate_retrieval
            except ImportError as exc:
                logger.warning("检索评测依赖不可用: %s", redact_paths(exc))
                raise _knowledge_unavailable("评测依赖不可用", exc) from exc

            try:
                agent = RAGKnowledgeAgent(collection_name=status["collection"])
            except Exception as exc:  # noqa: BLE001 - 嵌入模型缺失 / 离线下载失败等
                logger.warning("检索评测初始化失败: %s", redact_paths(exc))
                raise _knowledge_unavailable("评测初始化失败", exc) from exc
            if not agent.initialized:
                # 未初始化原因可能是缺依赖，也可能是缺库 / 维度不一致：
                # agent 给出的专用提示（init_error）更准确，不能一律报「依赖未安装」
                raise HTTPException(
                    status_code=503,
                    detail=getattr(agent, "init_error", "") or "RAG 依赖未安装",
                )
            try:
                # 全部评测问题逐个检索，首次会加载嵌入模型；接口为 sync，
                # FastAPI 在线程池执行
                from config import RAG_CONFIG
                # 评测与知识写入不互斥（写端点不碰评测锁）：记录写入版本，
                # 中途发生新增 / 编辑 / 删除 / 导入时结果会混合新旧内容
                from utils.hybrid_retrieval import bm25_cache_epoch

                epoch_before = bm25_cache_epoch()
                result = evaluate_retrieval(
                    lambda query, top_k: agent.search_knowledge(
                        query, top_k=top_k, strict=True
                    ),
                    # 与问答链路同一相似度阈值：低于阈值的命中不计入
                    min_score=float(RAG_CONFIG.get("min_score", 0.5)),
                )
                # 心跳每 TTL/3 才续期一次，短评测可能在第一个续期间隔内就
                # 发现不了锁已失效（主从切换丢键等）：收尾前用只读脚本复核
                # 一次归属（不刷新 TTL），失败不影响结果、只影响并发标记
                verify = getattr(state.eval_lock, "verify_owned", None)
                if callable(verify):
                    try:
                        verify(token)
                    except Exception as exc:  # noqa: BLE001 - 复核失败不改变结论
                        logger.warning(
                            "检索评测锁归属复核失败: %s", _redacted_exc_log_text(exc)
                        )
                # 心跳续期发现共享锁已失效（过期后被其它实例拿走），或配置了
                # Redis 但加锁时回退到进程内（共享锁实际不存在）：本次评测
                # 可能与之并发，结果需要打标而不能当作独占评测
                lock_lost = bool(getattr(state.eval_lock, "lost", False))
                lock_degraded = bool(getattr(state.eval_lock, "degraded", False))
                lock_expected = bool(STORAGE_CONFIG.get("redis_url"))
                kb_changed = bm25_cache_epoch() != epoch_before
                lock_warning = lock_lost or (lock_degraded and lock_expected)
                if (lock_warning or kb_changed) and isinstance(result, dict):
                    warning_parts = [str(result.get("warning") or "").strip()]
                    if lock_warning:
                        logger.warning(
                            "检索评测期间共享锁不可用（lost=%s, degraded=%s），"
                            "结果可能受并发评测影响",
                            lock_lost,
                            lock_degraded,
                        )
                        warning_parts.append(
                            "评测期间共享锁不可用（可能存在并发评测），结果仅供参考"
                        )
                    if kb_changed:
                        logger.warning(
                            "检索评测期间知识库发生写入，结果可能混合新旧内容"
                        )
                        warning_parts.append(
                            "评测期间知识库发生了写入（新增/编辑/删除/导入），"
                            "结果可能混合新旧内容，仅供参考"
                        )
                    result["warning"] = "；".join(
                        part for part in warning_parts if part
                    )
                return result
            except Exception as exc:  # noqa: BLE001 - 检索失败统一提示
                logger.warning("检索评测失败: %s", redact_paths(exc))
                raise _knowledge_unavailable("评测失败", exc) from exc
        finally:
            state.eval_lock.release(token)

    @app.get("/api/knowledge/duplicates", dependencies=[Depends(_cross_site_side_effect)])
    @_kb_read_guard
    def knowledge_duplicates(
        request: Request,
        response: Response,
        limit: Annotated[_StrictQueryInt, Query(ge=0, le=200)] = 20,
    ) -> dict[str, Any]:
        """列出内容完全相同的独立知识片段组（与 CLI ``kb-duplicates`` 同一实现）。

        ``limit=0`` 表示「全部」，但 Web 侧最多返回
        ``MAX_DUPLICATE_GROUPS_FULL``（2000）组并以 ``truncated`` 标记；
        无上限的全量审计请用 CLI ``kb-duplicates 0``。只统计可单删的独立
        片段：带 ``group`` 或旧版 ``parts > 1`` 的多分片记录内部重复属于
        同一篇文档，不算重复。
        """
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            groups = find_duplicate_contents()
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503, detail=f"{exc}（先运行初始化脚本）"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("读取重复知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("读取失败", exc) from exc
        shown = (
            groups[:MAX_DUPLICATE_GROUPS_FULL] if limit <= 0 else groups[:limit]
        )
        return _json_safe_value(
            {
                "total_groups": len(groups),
                "total_fragments": sum(len(ids) for _, ids in groups),
                "shown": len(shown),
                "truncated": len(shown) < len(groups),
                "groups": [
                    {
                        "content": content,
                        "preview": " ".join(content.split())[:60],
                        "ids": list(ids),
                    }
                    for content, ids in shown
                ],
            }
        )

    @app.post("/api/knowledge/duplicates/cleanup")
    @_kb_read_guard
    def knowledge_duplicates_cleanup(
        payload: KnowledgeDedupePayload,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        """清理内容完全相同的独立片段（每组保留最小 id；默认只预览）。

        与 CLI ``kb-dedupe`` 同一语义：``dry_run=false`` 才真正删除。扫描
        与删除在同一把写锁内完成、逐条复核内容未变化（并发编辑 / 删除不会
        被按过期 id 误删），已消失 / 已变化的条目记入 ``skipped``。

        2xx 响应恒带 ``plan_total``（完整计划组数）与 ``truncated``（``plan``
        视图是否被截断）：``plan`` 最多 ``MAX_DUPLICATE_GROUPS_FULL`` 组
        （与重复组读接口同一上限，避免单次响应拉进几百 MB），截断只影响
        返回视图——``dry_run=false`` 的删除始终按全量计划执行。删除开始后
        的存储故障逐条记入 ``failed`` 并照常返回（已删部分不可逆，不能
        变成 503 丢失计划）；503 只出现在尚未开始删除的失败（扫描 / 加载）。
        """
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            result = cleanup_duplicate_contents(dry_run=payload.dry_run)
        except KnowledgeBusyError as exc:
            # 写锁忙 = 零删除：与导入路径同口径归还额度后再 503
            _refund_kb_rate_limit(state, request)
            raise _knowledge_unavailable("清理失败", exc) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503, detail=f"{exc}（先运行初始化脚本）"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 读取 / 删除失败统一提示
            logger.warning("清理重复知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("清理失败", exc) from exc
        # 单条删除失败的 error 是原始存储异常文本（可能含本机绝对路径）：
        # 与其它知识库接口同一脱敏口径
        plan = result.get("plan")
        if isinstance(plan, list):
            # 计数字段恒定出现：消费者无需区分「未截断」与旧服务端。
            # 截断只作用于视图：清理本身已按全量执行
            result["plan_total"] = len(plan)
            result["truncated"] = len(plan) > MAX_DUPLICATE_GROUPS_FULL
            if result["truncated"]:
                result["plan"] = plan[:MAX_DUPLICATE_GROUPS_FULL]
        if "planned" in result and "would_remove" not in result:
            # 与 CLI kb-dedupe --json 字段口径对齐：CLI 用 would_remove 表达
            # 「将删除条数」，Web 历史字段是 planned。只追加兼容别名，不重命名
            result["would_remove"] = result["planned"]
        for item in result.get("failed") or []:
            if isinstance(item, dict) and "error" in item:
                item["error"] = redact_paths(item["error"])
        # plan 里的 content / preview 来自库内原始内容：与重复组读接口同口径
        # 清洗（孤立代理项不能让清理结果 500——dry_run=false 时会先删后报错）
        return _json_safe_value(result)

    @app.post("/api/knowledge/documents", status_code=201)
    def knowledge_add(
        payload: KnowledgeDocumentPayload, request: Request, response: Response
    ) -> dict[str, Any]:
        """新增知识片段（首次调用会加载嵌入模型，可能需要数秒）。"""
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            return add_document(payload.content, payload.metadata)
        except KnowledgeBusyError as exc:
            _refund_kb_rate_limit(state, request)
            raise _knowledge_unavailable("添加失败", exc) from exc
        except AccountCapacityError as exc:
            raise _capacity_conflict(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"{exc}（先运行 {knowledge_init_command()}）",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 嵌入 / 写入失败统一提示
            logger.warning("添加知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("添加失败", exc) from exc

    @app.put("/api/knowledge/documents/{doc_id}")
    def knowledge_update(
        payload: KnowledgeUpdatePayload,
        request: Request,
        response: Response,
        doc_id: int = ApiPath(..., ge=1, le=2**63 - 1),
    ) -> dict[str, Any]:
        """更新知识片段（内容重新向量化；片段不存在返回 404）。"""
        _require_positive_path_int(request, "doc_id")
        # 显式 null 与字段缺省在 payload.metadata 上都是 None，语义却相反：
        # 省略 = 沿用库内现有元数据，显式 null 按同 API 的「null 清空」
        # 直觉被调用方误用时会 200 静默保留旧元数据。明确拒绝并指引 {}，
        # 不能落进下面的「沿用现有值」分支
        if payload.metadata is None and "metadata" in payload.model_fields_set:
            raise HTTPException(
                status_code=422,
                detail=(
                    "metadata 不能为 null：省略该字段会沿用现有元数据，"
                    "清空请提交空对象 {}"
                ),
            )
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            metadata = payload.metadata
            expect_metadata = payload.expect_metadata
            if metadata is None:
                # 请求省略 metadata：沿用库中现有元数据（与 CLI kb-update
                # 一致），否则只改正文就会把 category / title / source
                # 等一并清空
                existing = get_document(doc_id)
                if existing is None:
                    raise LookupError("知识片段不存在")
                metadata = dict(existing.get("metadata") or {})
                if expect_metadata is None:
                    # 「沿用现有元数据」依据的是写锁外的旧快照：并发会话
                    # 改过元数据时应返回 409，而不是把旧值静默写回
                    expect_metadata = dict(metadata)
            return update_document(
                doc_id,
                payload.content,
                metadata,
                expect_content=payload.expect,
                expect_parts=payload.expect_parts,
                expect_group=payload.expect_group,
                expect_metadata=expect_metadata,
            )
        except KnowledgeBusyError as exc:
            _refund_kb_rate_limit(state, request)
            raise _knowledge_unavailable("更新失败", exc) from exc
        except DocumentConflictError as exc:
            # 并发修改冲突可刷新后重试：不能混进 400 的「内容不合法」口径
            raise HTTPException(
                status_code=409,
                detail=str(exc),
                headers={
                    "Retry-After": "1",
                    "X-Aligo-Error-Code": "document_conflict",
                },
            ) from exc
        except AccountCapacityError as exc:
            raise _capacity_conflict(exc) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503,
                detail=f"{exc}（先运行 {knowledge_init_command()}）",
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 嵌入 / 写入失败统一提示
            logger.warning("更新知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("更新失败", exc) from exc

    @app.get("/api/knowledge/documents/{doc_id}/group", dependencies=[Depends(_cross_site_side_effect)])
    @_kb_read_guard
    def knowledge_document_group(
        request: Request, response: Response, doc_id: int = ApiPath(..., ge=1, le=2**63 - 1)
    ) -> dict[str, Any]:
        """返回片段所属的整篇文档（多分片按 part 拼接），供整份编辑回填。"""
        _require_positive_path_int(request, "doc_id")
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            result = get_document_group(doc_id)
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503, detail=f"{exc}（先运行初始化脚本）"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("读取整组知识文档失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("读取失败", exc) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="知识片段不存在")
        return _json_safe_value(result)

    @app.delete("/api/knowledge/documents/{doc_id}")
    def knowledge_delete(
        request: Request,
        response: Response,
        doc_id: int = ApiPath(..., ge=1, le=2**63 - 1),
        group: bool = Query(default=False),
    ) -> dict[str, Any]:
        """按 id 删除知识片段；``group=1`` 时连同同组分片一起删除。"""
        _require_positive_path_int(request, "doc_id")
        response.headers.update(_enforce_kb_rate_limit(state, request))
        try:
            removed = delete_document(doc_id, whole_group=group)
        except KnowledgeBusyError as exc:
            _refund_kb_rate_limit(state, request)
            raise _knowledge_unavailable("删除失败", exc) from exc
        except ValueError as exc:
            # 多分片记录不允许单条删除（须整组删除），属于客户端用法错误
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=503, detail=f"{exc}（先运行初始化脚本）") from exc
        except Exception as exc:  # noqa: BLE001 - 删除失败统一提示
            logger.warning("删除知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("删除失败", exc) from exc
        if not removed:
            raise HTTPException(status_code=404, detail="知识片段不存在")
        return {
            "id": doc_id,
            "deleted": True,
            "group": bool(group),
            "count": int(removed),
        }

    @app.get("/api/knowledge/export", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard("kb")
    def knowledge_export(request: Request) -> Response:
        """导出全部知识片段为 JSON 文件（备份 / 迁移）。"""
        rate_headers = _enforce_kb_rate_limit(state, request)
        try:
            documents = export_documents()
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=503, detail=f"{exc}（先运行初始化脚本）"
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 导出失败统一提示
            logger.warning("导出知识片段失败: %s", redact_paths(exc))
            raise _knowledge_unavailable("导出失败", exc) from exc
        from utils.json_safe import sanitize_json

        # 元数据里的 NaN / Infinity 会让产物不是合法 JSON（标准解析器
        # 无法回读，kb-import 也拒绝）：与用户备份同口径清洗后再写出。
        # sanitize_json 不处理 NUL，而导入端把含 NUL 的条目标为无效：
        # 专用导出是「备份 / 换机」用途，必须与用户备份的 knowledge 段
        # 一样剥离 NUL，否则导出→导入会静默丢片段。单遍清洗（strip_nuls）
        # 与「先 sanitize 再整树 strip_nul」逐字节等价，省一份全量深拷贝
        documents = sanitize_json(documents, strip_nuls=True)
        if not documents:
            # 空集合导出会产出 documents:[] 的「成功」备份，而 CLI kb-import
            # 与 POST /api/knowledge/import 都拒绝空数组：导出→导入自检必然
            # 失败。与 cli kb 的空集合健康门禁同口径，按不可用处理
            raise HTTPException(
                status_code=503,
                detail=(
                    "知识集合为空，请运行初始化脚本写入内置知识："
                    f"{knowledge_init_command()}"
                ),
            )
        # 知识库合法上限约 5 万行 ×（400 字正文 + 10×200 字元数据）：整库
        # indent=2 序列化会在内存里同时驻留整串 str 与完整 bytes（实测
        # 5000 行峰值 ~66MB，线性外推单请求 ~0.9GB），两个导出槽并发即可
        # 把 1-2GB 进程 OOM。先按逐条序列化（indent=2）估算下界（只产生单条小
        # 字符串，不物化整份大对象）：超过面板导入上限（50MB，导出后本来
        # 也无法经 /api/knowledge/import 或备份恢复导回）直接 413。
        from utils.user_import import MAX_BACKUP_BYTES

        exported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        estimated_bytes = _estimated_export_bytes(documents, indent=2)
        # 外层 payload（version / exported_at / documents 键）不计入逐条
        # 估算；空列表的 "[]" 变成带内容的 "[\n…\n  ]" 还要多 4 字节。
        # 不补这一段会让恰好卡边界的导出被放行、下载后无法回导。
        wrapper_bytes = (
            len(
                json.dumps(
                    {"version": 1, "exported_at": exported_at, "documents": []},
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
            )
            + 4
        )
        if estimated_bytes + wrapper_bytes > MAX_BACKUP_BYTES:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"知识库导出超过 {MAX_BACKUP_BYTES // (1024 * 1024)} MB"
                    " 的面板导入上限，导出后无法再导回；请先删除部分知识"
                    "片段，或改用 CLI kb-export 迁移"
                ),
            )
        payload = {
            "version": 1,
            "exported_at": exported_at,
            "documents": documents,
        }
        return Response(
            content=json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="aligo-knowledge.json"',
                **rate_headers,
            },
        )

    @app.post("/api/knowledge/import")
    async def knowledge_import(
        payload: KnowledgeImportPayload,
        request: Request,
        response: Response,
        dry_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        """批量导入知识片段（来自导出的 JSON；单次最多 200 条）。

        ``dry_run=1`` 时只校验 / 去重并返回 ``would_import``，不写库。

        导入在知识库专用单 worker 执行器里执行：整批嵌入会在进程写锁内
        串行跑分钟级，占用 Starlette 共享线程池会让面板数据接口一起排队。
        """
        response.headers.update(
            await asyncio.to_thread(_enforce_import_rate_limit, state, request)
        )
        if not state.kb_import_queue_slots.acquire(blocking=False):
            # 槽位被占是零成本拒绝：归还刚扣的导入额度，重试不会耗尽共享桶
            await asyncio.to_thread(_refund_import_rate_limit, state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "已有知识库导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Retry-After": "5"},
            )
        try:
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(
                    state.kb_import_executor,
                    lambda: import_documents(payload.documents, dry_run=dry_run),
                )
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=503, detail=f"{exc}（先运行初始化脚本）"
                ) from exc
            except AccountCapacityError as exc:
                raise _capacity_conflict(exc) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except KnowledgeBusyError as exc:
                # 写锁 / 读锁忙是零成本拒绝（未写入任何片段）：退还刚扣的
                # 导入额度，与槽位忙路径同口径，重试不会耗尽共享桶
                await asyncio.to_thread(
                    _refund_import_rate_limit, state, request
                )
                raise _knowledge_unavailable("导入失败", exc) from exc
            except PartialImportError as exc:
                # 此前批次已真实入库：如实报告已导入条数（重复导入按内容
                # 去重，重试会跳过已导入部分）。已提交真实工作，不退还额度
                logger.warning(
                    "导入知识片段部分完成: 已提交 %s 条", exc.created
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        f"导入部分失败：已提交 {exc.created} 条知识片段；"
                        "重试会跳过已导入内容"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                    headers=_partial_headers(created=exc.created),
                ) from exc
            except Exception as exc:  # noqa: BLE001 - 导入失败统一提示
                logger.warning("导入知识片段失败: %s", redact_paths(exc))
                raise _knowledge_unavailable("导入失败", exc) from exc
        finally:
            state.kb_import_queue_slots.release()

    @app.post("/api/knowledge/import/preview")
    async def knowledge_import_preview(
        payload: KnowledgeImportPreviewPayload, request: Request, response: Response
    ) -> dict[str, Any]:
        """预览导入（不写库）：整个备份一次校验 / 去重，返回将导入 / 跳过的数量。"""
        response.headers.update(
            await asyncio.to_thread(_enforce_import_rate_limit, state, request)
        )
        if not state.kb_import_queue_slots.acquire(blocking=False):
            # 槽位被占是零成本拒绝：归还刚扣的导入额度，重试不会耗尽共享桶
            await asyncio.to_thread(_refund_import_rate_limit, state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "已有知识库导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Retry-After": "5"},
            )
        try:
            loop = asyncio.get_running_loop()
            try:
                return await loop.run_in_executor(
                    state.kb_import_executor,
                    lambda: import_documents(payload.documents, dry_run=True),
                )
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=503, detail=f"{exc}（先运行初始化脚本）"
                ) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except KnowledgeBusyError as exc:
                # 同导入端点：锁忙是零成本拒绝，退还导入额度
                await asyncio.to_thread(
                    _refund_import_rate_limit, state, request
                )
                raise _knowledge_unavailable("预览失败", exc) from exc
            except Exception as exc:  # noqa: BLE001 - 预览失败统一提示
                logger.warning("预览导入知识片段失败: %s", redact_paths(exc))
                raise _knowledge_unavailable("预览失败", exc) from exc
        finally:
            state.kb_import_queue_slots.release()

    @app.get("/api/status", dependencies=[Depends(_cross_site_side_effect)])
    @_data_read_guard
    def status(
        request: Request,
        response: Response,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        today: Annotated[_StrictTodayQuery, Query()] = None,
        tz: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        response.headers.update(_enforce_read_rate_limit(state, request))
        # 跨进程版本必须先于数据读取：先读数据后读版本会把「导入前数据 +
        # 导入后版本」的回填进缓存（与偏好快照的读序一致）。无 Redis /
        # 读取失败返回 None，退回进程内指纹语义
        session_version = read_session_cache_version(user_id)
        # 失效代数必须在数据快照之前采样（与版本同序）：快照读取到缓存
        # 函数入口之间若发生导入失效，函数入口再采样会拿到新代数，让基于
        # 旧快照的汇总通过回写校验并在净零指纹下复活
        with _usage_summary_cache_lock:
            usage_generation = _usage_summary_cache_generation
        # strict：配置 PostgreSQL 但当前不可用时返回可重试 503，不能把
        # 回退 JSON（陈旧甚至为空）当账号现状展示——详情、元数据写接口与
        # CLI 已是 strict 口径，列表 / 概览曾静默展示降级数据、口径分叉
        data = _load_user_data(user_id, strict=True)
        preferences = _visible_preferences(data["preferences"])
        # today 由面板传浏览器本地日期：next_trip / 概览与徽标同口径，
        # 缺省（CLI / 旧客户端）按 tz 推断——只传文档化的 tz 时，行程状态
        # 与用量窗口必须用同一个「今天」，否则同一响应里两套日期口径
        if today is None:
            zone = _usage_zone(tz)
            today = (
                datetime.now(zone).date()
                if zone is not None
                else datetime.now().date()
            )
        # 每条行程的日期区间在本请求内被统计 / 状态判断 / 冲突视图各用一遍
        # （上限 5000 条时重复解析是可观开销）：先算一次，各处复用
        trip_intervals: dict[int, tuple[datetime, datetime] | None] = {
            id(trip): _trip_interval(trip)
            for trip in data["trip_history"]
            if isinstance(trip, dict)
        }
        travel_summary = summarize_travel(
            data["trip_history"], today=today, intervals=trip_intervals
        )
        active_trips: list[tuple[datetime, dict[str, Any]]] = []
        upcoming_trips: list[tuple[datetime, dict[str, Any]]] = []
        for trip in data["trip_history"]:
            interval = (
                trip_intervals.get(id(trip)) if isinstance(trip, dict) else None
            )
            if interval is None:
                continue
            start_dt, end_dt = interval
            if start_dt.date() <= today <= end_dt.date():
                active_trips.append((end_dt, trip))
            elif start_dt.date() > today:
                upcoming_trips.append((start_dt, trip))
        # 进行中的行程优先展示（多条时取结束最晚的）
        active_trips.sort(key=lambda item: item[0])
        upcoming_trips.sort(
            key=lambda item: (item[0], 0 if item[1].get("session_id") else 1)
        )
        if active_trips:
            featured_trip = active_trips[-1][1]
        elif upcoming_trips:
            featured_trip = upcoming_trips[0][1]
        else:
            featured_trip = None
        # 最近 5 条行程附带与其它行程的日期重叠信息（列表用徽标提示）。
        # 两个后端的 get_trip_history 都按插入序返回，备份恢复会把旧行程
        # 追加到表尾：直接取尾部会把真实近期行程挤出「最近行程」窗口，
        # 与跨会话总结 / memory-query 同一陷阱（见 utils.trip_sort）
        recent_trips = sorted(
            (trip for trip in data["trip_history"] if isinstance(trip, dict)),
            key=trip_sort_key,
        )[-5:]
        trips_view = _trips_with_conflicts(
            recent_trips, data["trip_history"], intervals=trip_intervals
        )        # 历史 / 手写数据可能含孤立代理项：不清洗会让响应 UTF-8 编码
        # 失败（该接口对用户永久 500），与会话接口统一出口清洗
        return _json_safe_value(
            {
                "user_id": user_id,
                "preferences": preferences,
                "trip_count": len(data["trip_history"]),
                "travel_summary": travel_summary,
                "trips": _aware_trip_views(trips_view),
                "next_trip": _aware_trip_view(featured_trip),
                "chat_count": len(data["chat_history"]),
                "archived_count": _cached_archived_count(
                    user_id, data, session_version
                ),
                "statistics": data["statistics"],
                "storage": describe_backends(wait_for_create=False),
                "usage": _usage_summary_for_user(
                    user_id,
                    data["chat_history"],
                    tz,
                    session_version,
                    generation_at_read=usage_generation,
                ),
            }
        )

    @app.put("/api/preferences/{pref_type}")
    def update_preference(
        request: Request,
        payload: PreferencePayload,
        pref_type: str = ApiPath(..., pattern=_PREF_TYPE_PATTERN),
    ) -> dict[str, Any]:
        """新增或覆盖一条用户偏好（记忆面板的手动维护入口）。"""
        _enforce_write_rate_limit(state, request)
        # 规范化类型：` home_location` / `home_location ` 会落库成与规范键
        # 并存的「影子偏好」——精确键查找（如推断出发地）读不到它，面板却
        # 单独成行并占用类型上限。与对话侧 strip 后落库的口径一致
        pref_type = pref_type.strip()
        if not pref_type:
            raise HTTPException(status_code=422, detail="偏好类型不能为空白")
        # 路由 pattern 拦不住的两个特例：PATH 里的 %2E / %2E%2E 解码后就是
        # "." / ".."——JSON 后端下次加载会把这类键当不可管理丢弃（返回 200
        # 后偏好「凭空消失」，并生成迁移备份），PG 后端则会留下面板改不掉
        # 也删不掉的脏键。与 CLI pref-set 同口径直接拒绝
        if not is_manageable_pref_type(pref_type):
            raise HTTPException(
                status_code=422,
                detail="偏好类型不合法（不能为 . / ..，不能含 / 或控制字符，最长 64 字符）",
            )
        if pref_type == "preferences":
            # 存储层把该类型视为旧版嵌套偏好容器并在下次加载时展开 / 丢弃：
            # 写入会「保存成功」后立即消失，删除恒为 false
            raise HTTPException(
                status_code=422,
                detail="preferences 是保留的偏好类型，请使用具体类型名",
            )
        # 与 CLI pref-set / 面板显示口径一致：空值 = 未设置，不能回显 200
        # 却让偏好从 /api/status 消失（清空请用 DELETE）
        if not has_preference_value(payload.value):
            raise HTTPException(
                status_code=422, detail="偏好值不能为空（清空请使用 DELETE 接口）"
            )
        # strict：PG 故障期间不能把偏好静默写进回退 JSON（恢复后读 PG，
        # 偏好「凭空消失」；与删除 / 行程写入 / CLI 的严格语义一致）
        store = _open_long_term(payload.user_id, strict=True)
        read_warning = ""
        try:
            existing = store.get_preference()
            # 编辑影子行时原键会在写入后释放：本次等于替换而非新增，不占新名额
            shadow_keys = shadow_preference_types(existing, pref_type)
            shadow_type = shadow_keys[0] if shadow_keys else None
            # 面板永远看不到的空值 / 不可寻址条目（旧备份导入 / 旧版本写入 /
            # PG 存量脏键）不渲染、也无法从面板删除，却占用类型上限名额：
            # 写入偏好时顺带释放，409 只在真实可见条目达到上限时出现。
            # 批量删除：JSON 后端逐键删除会让每个键整份重写记忆文件（上限
            # 200 个隐形键即 200 次全量落盘），PG 每键一条 DELETE
            hidden_keys = [
                key
                for key, value in existing.items()
                if not is_manageable_pref_type(key)
                or not has_preference_value(value)
            ]
            if hidden_keys:
                delete_many = getattr(store, "delete_preferences", None)
                try:
                    if callable(delete_many):
                        removed_hidden = delete_many(hidden_keys)
                    else:
                        # 兼容没有批量接口的存储实现（测试替身等）
                        removed_hidden = {
                            key
                            for key in hidden_keys
                            if store.delete_preference(key)
                        }
                except Exception:  # noqa: BLE001 - 清理失败不阻断本次写入
                    logger.warning(
                        "清理空值偏好失败（%d 条）", len(hidden_keys)
                    )
                    removed_hidden = set()
                for hidden in sorted(removed_hidden, key=str):
                    existing.pop(hidden, None)
                    # %r：PG 存量脏键可含换行 / ESC，转义后再进日志
                    logger.info("清理空值偏好条目: %r", hidden)
            # 只拦「恰好在上限、本次新增类型」：已越限的历史账号（上限
            # 上线前的存量）继续可用，与存储写层 / 导入基线豁免同口径
            if (
                pref_type not in existing
                and len(existing) == MAX_PREFERENCE_ENTRIES
                and shadow_type is None
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"偏好条目已达上限（{MAX_PREFERENCE_ENTRIES}），"
                        "请先删除不用的偏好"
                    ),
                    headers={"X-Aligo-Error-Code": "capacity"},
                )
            append_value = None
            save_kwargs: dict[str, Any] = {}
            if payload.expect is not None:
                save_kwargs["expected_value"] = payload.expect
            if payload.append:
                append_fn = getattr(store, "append_preference", None)
                if callable(append_fn):
                    # 只存在影子行（首尾空白的存量键）而规范键缺失：先
                    # 把影子值写入规范键，追加后现有的影子清理才不会把
                    # 旧值一并删掉
                    if (
                        pref_type not in existing
                        and shadow_type is not None
                        and has_preference_value(existing.get(shadow_type))
                    ):
                        store.save_preference(
                            pref_type, existing[shadow_type]
                        )
                    # expect 是打开编辑时的值快照：条件追加在存储写锁内
                    # 比对（append 与 expect 同时给出时不能静默忽略 expect）
                    append_value = append_fn(
                        pref_type, payload.value, **save_kwargs
                    )
                else:
                    # 测试替身 / 旧存储实现没有原子追加：保持整值替换，
                    # 同时兑现 expect 的并发校验
                    store.save_preference(
                        pref_type, payload.value, **save_kwargs
                    )
            else:
                # expect 是打开编辑时的值快照：在存储写锁内比对当前值，
                # 期间被其它标签页 / 对话侧修改时抛 ValueError（映射 409），
                # 绝不静默整值覆盖并发追加。未携带时不传该关键字参数，
                # 兼容没有乐观并发接口的旧存储实现 / 测试替身
                # 只存在影子行（首尾空白的存量键）而规范键缺失、且编辑基线
                # 正是影子行的值：先把影子值种入规范键再带 expect 整值替换。
                # 否则存储层按规范键查不到当前值，把合法的影子行编辑判成
                # 永久 409（append 分支已有同样的基线种子）
                if (
                    pref_type not in existing
                    and shadow_type is not None
                    and payload.expect is not None
                    and canonical_preference_value(existing.get(shadow_type))
                    == canonical_preference_value(payload.expect)
                ):
                    store.save_preference(pref_type, existing[shadow_type])
                store.save_preference(pref_type, payload.value, **save_kwargs)
            # 写入已提交：立即失效本进程各会话的偏好快照，读回失败也不能
            # 让旧偏好继续服务（此前失效在异常路径被整体跳过）
            _invalidate_preference_caches(payload.user_id)
            try:
                value = store.get_preference(pref_type)
                if value is None and append_value is not None:
                    value = append_value
            except Exception as exc:  # noqa: BLE001 - 写后读回失败≠保存失败
                # 与 CLI pref-set / 行程 PUT 同一口径：UPSERT 已提交，读回
                # 失败只降级为警告并回显提交值，不能报 503「保存失败」
                logger.warning(
                    "保存偏好后读取失败（%s，%s）: %s",
                    payload.user_id,
                    _request_id(request),
                    redact_paths(exc),
                )
                value = append_value if payload.append else payload.value
                read_warning = "偏好已保存，但暂时无法读取，请稍后刷新"
            # 编辑影子行（" home_location" 等首尾空格存量键）时把原键一并
            # 清掉：否则规范键拿到新值、被编辑行仍回显旧值，同一偏好并存
            # 两份并继续占用名额。best-effort，失败不阻断本次写入；
            # 写规范键时同样清理其它入口留下的影子行（不只被编辑的那条）
            for shadow in shadow_keys:
                try:
                    if store.delete_preference(shadow):
                        logger.info("清理影子偏好条目: %r", shadow)
                except Exception:  # noqa: BLE001 - 清理失败不阻断本次写入
                    logger.warning("清理影子偏好失败: %r", shadow)
        except HTTPException:
            raise
        except ValueError as exc:
            # 存储写锁内的类型上限复核（并发新增可越过锁外预检）
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 写盘失败统一提示
            logger.warning(
                "保存偏好失败（%s，%s）: %s",
                payload.user_id,
                _request_id(request),
                redact_paths(exc),
            )
            raise _storage_failure("保存失败", exc) from exc
        finally:
            _close_long_term(store)
        _invalidate_preference_caches(payload.user_id)
        result: dict[str, Any] = {"type": pref_type, "value": value}
        if read_warning:
            result["warning"] = read_warning
        return result

    @app.delete("/api/preferences/{pref_type}")
    async def delete_preference(
        request: Request,
        pref_type: str = ApiPath(..., pattern=_PREF_TYPE_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """删除一条用户偏好（记忆面板的手动维护入口）。

        与删除会话 / 末轮同口径持每用户锁：回合结束时的延迟偏好提交也在
        该锁内执行，删除不能再与它交错——否则已删偏好会被晚到的 upsert
        写回，面板却已收到 deleted=true。
        """
        await asyncio.to_thread(_enforce_write_rate_limit, state, request)
        if state.is_user_import_active(user_id) or state.is_import_pending(
            user_id
        ):
            # 恢复写入 / 排队期间删除会被恢复结果覆盖，且等待整份恢复
            # 没有意义：与 delete_session 的导入中语义一致直接拒绝
            await asyncio.to_thread(_refund_write_rate_limit, state, request)
            raise HTTPException(
                status_code=409, detail="该账号正在恢复备份，请稍后再试"
            )

        def _run_delete() -> tuple[str, bool]:
            # ``preferences`` 是旧版嵌套偏好容器：PUT 拒绝（写入会被下次
            # 加载展开 / 丢弃），但 DELETE 必须放行——历史脏数据里保留的
            # 该类型行是唯一一条无法经面板 / 导入自愈的偏好，不给删除入口
            # 就永远清不掉。删除是破坏性操作：PostgreSQL 不可用时不能静默
            # 作用在回退 JSON 上（恢复后偏好会「复活」），strict 打开会
            # 返回 503
            store = _open_long_term(user_id, strict=True)
            try:
                try:
                    existing = store.get_preference()
                except Exception:  # noqa: BLE001 - 读不到就只删精确键
                    existing = None
                removed = store.delete_preference(pref_type)
                target_type = pref_type
                # 精确键未命中时不再隐式删除 strip 后的规范键：PUT 会清理
                # 影子行，另一标签页编辑规范键后，陈旧的影子行 URL 仍会
                # 打到这里——跨键回退会把刚写入的规范偏好静默删掉。返回
                # deleted=false，由面板按最新状态提示「已不存在」（与 CLI
                # pref-delete 的精确删除同口径）。删除规范键后同时清理
                # 首尾空白的影子行：否则被删偏好仍以「 home_location」形态
                # 回显并占用类型名额（best-effort）
                if removed and isinstance(existing, dict):
                    shadows = shadow_preference_types(existing, target_type)
                    if shadows:
                        delete_many = getattr(
                            store, "delete_preferences", None
                        )
                        try:
                            if callable(delete_many):
                                delete_many(shadows)
                            else:
                                for shadow in shadows:
                                    store.delete_preference(shadow)
                        except Exception:  # noqa: BLE001 - 清理失败不阻断
                            logger.warning(
                                "清理影子偏好失败（%d 条）", len(shadows)
                            )
            except Exception as exc:  # noqa: BLE001 - 写盘失败统一提示
                logger.warning("删除偏好失败: %s", redact_paths(exc))
                raise _storage_failure("删除失败", exc) from exc
            finally:
                _close_long_term(store)
            return target_type, removed

        lock = state.lock_for(user_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_DELETE_LOCK_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError):
            # 取锁失败前没有任何删除 / 存储写入：归还刚扣的写额度
            await asyncio.to_thread(_refund_write_rate_limit, state, request)
            raise HTTPException(
                status_code=409,
                detail=(
                    "该账号正在恢复备份，请稍后再试"
                    if state.is_user_import_active(user_id)
                    or state.is_import_pending(user_id)
                    else "回答正在生成，请稍后再试"
                ),
            ) from None
        try:
            try:
                target_type, removed = await asyncio.to_thread(_run_delete)
            finally:
                # 结果未知（PG 提交后断连 → 503）时删除也可能已生效：
                # 不失效快照会让面板继续回显已删偏好，直到 5 秒 TTL
                _invalidate_preference_caches(user_id)
        finally:
            lock.release()
        return {"type": target_type, "deleted": removed}

    @app.get("/api/sessions", dependencies=[Depends(_cross_site_side_effect)])
    @_data_read_guard
    def list_sessions(
        request: Request,
        response: Response,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        limit: Annotated[
            _StrictQueryInt, Query(ge=1, le=SESSION_LIST_MAX_LIMIT)
        ] = 50,
        offset: Annotated[_StrictQueryInt, Query(ge=0)] = 0,
        q: str = Query(default="", max_length=100),
        archived: bool = Query(default=False),
    ) -> dict[str, Any]:
        response.headers.update(_enforce_read_rate_limit(state, request))
        # 先用与 _group_sessions 同口径折叠空白再分支：纯空白 q 此前进入
        # 搜索分支但内部 raw_query 为空，结果等同无查询却绕过聚合缓存
        # （每次请求都做 O(消息数) 聚合）。折叠后为空按「无查询词」处理，
        # 与前端 trim 后不发送 q 的语义一致。
        q = _normalize_search_query(q)
        # 跨进程版本先于数据读取（同 /api/status）：净零导入后其它 worker
        # 的旧聚合缓存因版本变化立即失效
        session_version = read_session_cache_version(user_id)
        # 失效代数先于数据快照采样（同 /api/status）：否则快照读取到缓存
        # 函数入口之间的导入失效会被漏掉，旧聚合以新代数写回复活
        with _sessions_base_cache_lock:
            sessions_generation = _sessions_base_cache_generation
        # strict：与详情 / 写接口 / CLI 同口径——PG 故障期不能把回退 JSON
        # 的会话列表当「当前数据」展示（列表可点开的会话在详情却 503）
        data = _load_user_data(user_id, strict=True)
        archived_mode = "only" if archived else "exclude"
        # 查询词与无查询词走同一条带缓存路径：同一 q 的键入停顿 / 翻页 /
        # 归档探针直接复用上次聚合，不再每次全量重扫并逐条匹配
        sessions, archived_count = _sessions_base_for_user(
            user_id,
            data,
            archived_mode,
            session_version,
            query=q,
            generation_at_read=sessions_generation,
        )
        total = len(sessions)
        # 旧记忆 / 手写文件里的标题与首条消息可能含孤立代理项：列表响应
        # 序列化失败会让侧栏整个打不开，出口统一转义
        return _json_safe_value(
            {
                "sessions": sessions[offset : offset + limit],
                "total": total,
                "offset": offset,
                "limit": limit,
                "archived": archived,
                "archived_count": archived_count,
            }
        )

    @app.get("/api/sessions/export", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard()
    def export_sessions(
        request: Request,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        format: Literal["md", "html"] = Query(default="md"),
        tz: str | None = Query(default=None, max_length=64),
    ) -> Response:
        """导出全部会话为单个文件（按最近更新排序，含归档会话）。

        ``format=html`` 与 CLI ``sessions-export --html`` 同一渲染口径
        （单文件内嵌样式、全部内容单次转义）。

        ``tz`` 为浏览器上报的 IANA 时区（与对话 / 用量面板同口径）：Markdown
        的「最近更新」按该时区换算；缺省 / 非法时回退进程本地时区（旧客户端
        与 CLI 行为不变）。容器 TZ=UTC 部署下缺省会把东八区用户的时间早 8
        小时输出、可落到前一天。

        必须声明在 ``/api/sessions/{session_id}`` 之前，否则会被动态路由捕获。
        """
        rate_headers = _enforce_read_rate_limit(state, request)
        entry_epoch = _export_start_epoch(request, user_id)
        # 上轮导出（尤其超大账号）可能留下大量时间戳记忆化条目：本轮
        # 开始前按阈值回收，避免 Web worker 长期持有数十 MB
        trim_chronological_memo()
        # 存储文件本身已超导入上限（JSON 后端）：整份读取 + 渲染只会放大
        # 内存，与 /api/export 的读取前 413 同口径（PG 后端返回 None）。
        oversized = _oversized_storage_size(user_id)
        if oversized is not None:
            raise HTTPException(
                status_code=413,
                detail=_session_export_too_large_detail(oversized),
            )
        # strict：PG 故障期不能把回退 JSON 当「没有可导出的会话」/空备份
        store = _open_long_term(user_id, strict=True)
        try:
            snapshot = getattr(store, "export_snapshot", None)
            if callable(snapshot):
                # 消息与标题必须来自同一快照：分两条自动提交查询时，
                # 导出期间的重命名 / 删除会让标题与消息来自不同版本
                # （PG 后端），同一文件里的会话清单自相矛盾
                data = snapshot()
                messages = data.get("chat_history") or []
                titles = data.get("session_titles") or {}
            else:
                messages = store.get_chat_history()
                titles = store.get_session_titles()
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("导出全部会话失败: %s", redact_paths(exc))
            raise _storage_failure("读取会话失败", exc) from exc
        finally:
            _close_long_term(store)
        # 读完再确认：读取期间才开始（或已结束）的恢复同样让本次导出作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        if problem := _session_export_size_problem(messages, titles):
            raise HTTPException(status_code=413, detail=problem)
        from utils.json_safe import sanitize_json

        messages = sanitize_json(messages)
        titles = sanitize_json(titles)
        if not messages:
            raise HTTPException(status_code=404, detail="没有可导出的会话")
        from utils.session_markdown import group_sessions

        grouped = group_sessions(messages)
        if not grouped:
            # 全部历史消息都没有 session_id（旧版本写入 / 手工备份）：
            # 只报「没有可导出的会话」会让人以为数据不存在，而数据都在、
            # 唯一完整备份入口是「导出全部数据」（与 CLI 同口径）
            raise HTTPException(
                status_code=404,
                detail=(
                    f"没有可导出的会话；另有 {len(messages)} 条无会话归属的"
                    "历史消息未包含，可用「导出全部数据」完整备份"
                ),
                headers={
                    "X-Aligo-Export-Skipped-Unassigned": str(len(messages))
                },
            )
        # 无会话归属的历史消息（旧版本写入 / 手工备份）不进会话导出：
        # 用响应头明示被排除的条数（与 CLI 提示同口径），避免调用方把
        # 「全部会话」当成包含所有消息的完整归档
        unassigned = max(
            0, len(messages) - sum(len(items) for _, items in grouped)
        )
        unassigned_headers = (
            {"X-Aligo-Export-Skipped-Unassigned": str(unassigned)}
            if unassigned
            else {}
        )
        safe_user = _safe_filename(user_id, "user")
        if format == "html":
            html, count = render_all_sessions_html(
                user_id, messages, titles, sessions=grouped
            )
            if not count:
                # 只有旧版无 session_id 的消息时渲染结果是空台账：备份脚本
                # 会把 200 空文件当作导出成功（CLI 已按渲染条数返回失败）
                raise HTTPException(status_code=404, detail="没有可导出的会话")
            _reject_oversized_rendered_export(html)
            filename = f"aligo_sessions_{safe_user}.html"
            logger.info("Exported %s sessions (html) for %s", count, user_id)
            trim_chronological_memo()
            return Response(
                content=html,
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    **rate_headers,
                    **unassigned_headers,
                },
            )
        markdown, count = render_all_sessions_markdown(
            user_id,
            messages,
            titles,
            sessions=grouped,
            tz=_usage_zone(tz),
        )
        if not count:
            raise HTTPException(status_code=404, detail="没有可导出的会话")
        _reject_oversized_rendered_export(markdown)
        filename = f"aligo_sessions_{safe_user}.md"
        logger.info("Exported %s sessions for %s", count, user_id)
        trim_chronological_memo()
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                **rate_headers,
                **unassigned_headers,
            },
        )

    @app.get("/api/sessions/{session_id}", dependencies=[Depends(_cross_site_side_effect)])
    @_session_read_guard
    def get_session_messages(
        request: Request,
        response: Response,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> Response:
        response.headers.update(_enforce_read_rate_limit(state, request))
        # strict：配置了 PostgreSQL 但当前不可用 / 冷却期时不能静默回退
        # JSON 库——那里没有该会话，会返回 200 + 空消息，前端把「空」当成
        # 「会话已删除」。读不到就如实 503
        try:
            store = _open_long_term(user_id, strict=True)
        except MemoryPersistenceError as exc:
            raise HTTPException(
                status_code=503,
                detail=_persistence_failure_detail(exc, _request_id(request)),
                headers={"Retry-After": "5"},
            ) from exc
        try:
            messages = store.get_chat_history(session_id=session_id)
            # 单会话详情只关心自己的标题 / 归档状态：全量读取两张表再查找
            # 在会话多的账号上是白读整表，主键点查即可
            title = store.get_session_title(session_id)
            archived = store.is_session_archived(session_id)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("读取会话失败（%s）：%s", session_id, redact_paths(exc))
            raise _storage_failure("读取会话失败", exc) from exc
        finally:
            _close_long_term(store)
        if not title:
            # 与列表 / 合集导出同口径：首条用户消息为空白时继续找后续提问
            title = auto_title_from_messages(messages)
        rendered_messages = []
        for message in messages:
            rendered, meta = render_stored_message_with_meta(message)
            if isinstance(meta, dict):
                if isinstance(meta.get("usage"), dict):
                    # 与 /api/status 汇总同口径：负数 / NaN 归零、缺 total 或
                    # total 与 input+output 冲突时按 input+output
                    meta = {**meta, "usage": _display_usage(meta["usage"])}
                if "elapsed" in meta:
                    meta = {**meta, "elapsed": _display_elapsed(meta["elapsed"])}
                # 执行路线里每个子智能体的 duration 与 elapsed 同口径：
                # 备份恢复可能带入负数，前端 Number(duration).toFixed(1)
                # 会渲染成「-5.0s」，与汇总（负值不显示）矛盾
                agents = meta.get("agents")
                if isinstance(agents, list):
                    meta = {
                        **meta,
                        "agents": [
                            {
                                **agent,
                                "duration": _display_elapsed(agent["duration"]),
                            }
                            if isinstance(agent, dict) and "duration" in agent
                            else agent
                            for agent in agents
                        ],
                    }
            rendered_messages.append(
                {
                    "role": _json_safe_value(
                        message.get("role", "assistant")
                    ),
                    "content": rendered,
                    # 旧数据 / 手写记忆文件里的 _meta 可能含 NaN：原样放进
                    # 响应会让 JSON 序列化（allow_nan=False）失败、该会话
                    # 每次打开都 500，这里统一归一为 None
                    "meta": _json_safe_value(meta),
                    "timestamp": _json_safe_value(
                        _aware_timestamp_text(message.get("timestamp", ""))
                    ),
                }
            )
        # content 在渲染时已清洗（缓存的也是清洗后文本）、meta 逐条清洗、
        # title / role / timestamp 也已清洗：不再对包含全部消息的 payload
        # 整包 _json_safe_value——那是 O(整段历史) 的递归重建（60k 消息
        # 实测约 0.34s 与一份约 34MB 的容器副本），而对已清洗内容零增益
        payload = {
            "session_id": session_id,
            "title": _json_safe_value(title or DEFAULT_SESSION_TITLE),
            "archived": archived,
            "messages": rendered_messages,
        }
        # 显式返回 Response：FastAPI 对 Response 分支不会再合并注入 Response
        # 上的限流头，必须在这里复制（槽位持有到发送结束由装饰器包装）
        return JSONResponse(
            content=payload,
            headers={
                key: value
                for key, value in response.headers.items()
                if key.lower() not in {"content-length", "content-type"}
            },
        )

    @app.put("/api/sessions/{session_id}/title")
    def rename_session(
        request: Request,
        payload: SessionTitlePayload,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """设置或清除会话自定义标题（空标题恢复自动标题）。"""
        _enforce_write_rate_limit(state, request)
        # strict：回退 JSON 里没有该会话时会误报 404；元数据也不能写错库
        store = _open_long_term(payload.user_id, strict=True)
        read_warning: str | None = None
        try:
            # 存在性检查与写入在存储层的同一把写锁内完成：
            # 并发 DELETE 落在两者之间时不会写入幽灵标题
            try:
                if not store.set_session_title(session_id, payload.title):
                    raise LookupError("会话不存在")
            except LookupError as exc:
                raise HTTPException(status_code=404, detail="会话不存在") from exc
            except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
                logger.warning("设置会话标题失败: %s", redact_paths(exc))
                raise _storage_failure("保存失败", exc) from exc
            # 写后读回失败≠保存失败（与偏好 / 行程 PUT 同口径）：UPSERT 已
            # 提交，读回只用于回显存储态；PG 断连时不能把已生效的写入报成
            # 「保存失败」让客户端进入结果未知态
            try:
                saved = store.get_session_title(session_id)
            except Exception as exc:  # noqa: BLE001 - 写后读回失败
                logger.warning("设置会话标题后读取失败: %s", redact_paths(exc))
                saved = payload.title
                read_warning = "标题已保存，但暂时无法读取，请稍后刷新"
        finally:
            _close_long_term(store)
        result: dict[str, Any] = {"session_id": session_id, "title": saved}
        if read_warning:
            result["warning"] = read_warning
        return result

    @app.put("/api/sessions/{session_id}/pin")
    def pin_session(
        request: Request,
        payload: SessionPinPayload,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """置顶 / 取消置顶会话。"""
        _enforce_write_rate_limit(state, request)
        # strict：同标题接口，PG 故障期不能作用在回退 JSON 上
        store = _open_long_term(payload.user_id, strict=True)
        # 读回失败时回显提交值
        pinned_value = payload.pinned
        read_warning: str | None = None
        try:
            try:
                if not store.set_session_pinned(session_id, payload.pinned):
                    raise LookupError("会话不存在")
            except LookupError as exc:
                raise HTTPException(status_code=404, detail="会话不存在") from exc
            except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
                logger.warning("设置会话置顶失败: %s", redact_paths(exc))
                raise _storage_failure("保存失败", exc) from exc
            # 写后读回失败≠保存失败：读回失败降级为回显提交值 + warning
            try:
                # 单会话主键点查（与 _id_set 的 strip 口径一致，历史整数 /
                # 空白条目由存储层归一）
                pinned_value = store.is_session_pinned(session_id)
            except Exception as exc:  # noqa: BLE001 - 写后读回失败
                logger.warning("设置会话置顶后读取失败: %s", redact_paths(exc))
                read_warning = "置顶状态已保存，但暂时无法读取，请稍后刷新"
        finally:
            _close_long_term(store)
        result: dict[str, Any] = {"session_id": session_id, "pinned": pinned_value}
        if read_warning:
            result["warning"] = read_warning
        return result

    @app.put("/api/sessions/{session_id}/archive")
    def archive_session(
        request: Request,
        payload: SessionArchivePayload,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """归档 / 恢复会话（归档只从列表隐藏，不删除消息）。"""
        _enforce_write_rate_limit(state, request)
        # strict：同标题接口，PG 故障期不能作用在回退 JSON 上
        store = _open_long_term(payload.user_id, strict=True)
        read_warning: str | None = None
        try:
            try:
                if not store.set_session_archived(session_id, payload.archived):
                    raise HTTPException(
                        status_code=404, detail="会话不存在或没有消息"
                    )
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
                logger.warning("归档会话失败: %s", redact_paths(exc))
                raise _storage_failure("操作失败", exc) from exc
            # 写后读回失败≠保存失败：只影响回显权威值，降级为提交值 + warning
            try:
                # 读回存储态再回显：历史脏条目（整数 / 首尾空白）下写入结果
                # 可能与入参不同，直接回显会把失败报成成功（与 pin 端点同口径；
                # 点查在存储层按同一字符串口径归一）
                archived = store.is_session_archived(session_id)
            except Exception as exc:  # noqa: BLE001 - 写后读回失败
                logger.warning("归档会话后读取失败: %s", redact_paths(exc))
                archived = payload.archived
                read_warning = "归档状态已保存，但暂时无法读取，请稍后刷新"
        finally:
            _close_long_term(store)
        result: dict[str, Any] = {"session_id": session_id, "archived": archived}
        if read_warning:
            result["warning"] = read_warning
        return result

    @app.get("/api/sessions/{session_id}/export", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard()
    def export_session(
        request: Request,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
        format: Literal["md", "html"] = Query(default="md"),
    ) -> Response:
        """把一个会话导出为 Markdown 或独立 HTML（便于保存或分享行程）。

        ``format=html`` 与 CLI ``session-export --html`` 同一渲染口径
        （单文件内嵌样式、全部动态文本单次转义，可分享 / 打印）。
        """
        rate_headers = _enforce_read_rate_limit(state, request)
        entry_epoch = _export_start_epoch(request, user_id)
        # 与合集导出一致：存储本身已超上限时读取前拒绝（PG 后端返回 None）
        oversized = _oversized_storage_size(user_id)
        if oversized is not None:
            raise HTTPException(
                status_code=413,
                detail=_session_export_too_large_detail(oversized),
            )
        # strict：同合集导出，PG 故障期不能误报「会话不存在」
        store = _open_long_term(user_id, strict=True)
        try:
            # 单会话导出不复用 export_snapshot（它会读取全部会话历史，
            # 单会话成本会回退）：PG 后端这两次读取之间仍有重命名窗口，
            # 标题与消息可能来自不同版本；合集导出已改走一致快照
            messages = store.get_chat_history(session_id=session_id)
            raw_title = store.get_session_title(session_id)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("导出会话失败（%s）：%s", session_id, redact_paths(exc))
            raise _storage_failure("读取会话失败", exc) from exc
        finally:
            _close_long_term(store)
        # 读完再确认：读取期间才开始（或已结束）的恢复同样让本次导出作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        if problem := _session_export_size_problem(messages):
            raise HTTPException(status_code=413, detail=problem)
        from utils.json_safe import sanitize_json

        messages = sanitize_json(messages)
        if not messages:
            raise HTTPException(status_code=404, detail="会话不存在或没有消息")

        raw_title = str(raw_title or "")
        if not raw_title:
            # 与列表 / 合集导出同口径：首条用户消息为空白时继续找后续提问
            raw_title = auto_title_from_messages(messages) or DEFAULT_SESSION_TITLE
        filename_base = _safe_filename(session_id, "conversation")
        # 文件名带用户维度（与 CLI session-export 的 aligo_<用户>_<会话> 对齐）：
        # 单会话导出不含用户时，同名会话在不同账号间互相覆盖
        safe_user = _safe_filename(user_id, "user")
        if format == "html":
            # 标题传原文：render_session_html 在出口统一转义（预转义会变成
            # 字面量 &lt;b&gt;，与 CLI session-export --html 同一口径）
            rendered_html = render_session_html(
                user_id, session_id, raw_title, messages
            )
            _reject_oversized_rendered_export(rendered_html)
            return Response(
                content=rendered_html,
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="aligo_{safe_user}_{filename_base}.html"'
                    ),
                    **rate_headers,
                },
            )
        # 自定义标题允许含换行与尖括号：不折叠会伪造导出的段落结构，
        # 不转义则 <script> 原样落盘（与合集导出、CLI 单会话导出同一口径）
        title = sanitize_title(raw_title)

        lines = [
            f"# {title}",
            "",
            f"- 用户：{user_id}",
            f"- 会话：{session_id}",
            f"- 导出时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
            "",
        ]
        for message in messages:
            is_user = message.get("role") == "user"
            role = "用户" if is_user else "Aligo"
            content = (
                str(message.get("content", ""))
                if is_user
                else _render_stored_message(message)
            )
            lines.extend(
                [f"## {role}", "", sanitize_body(content.strip()), ""]
            )

        rendered_md = "\n".join(lines)
        _reject_oversized_rendered_export(rendered_md)
        filename = f"aligo_{safe_user}_{filename_base}.md"
        return Response(
            content=rendered_md,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                **rate_headers,
            },
        )

    @app.delete("/api/sessions/{session_id}")
    async def delete_session(
        request: Request,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """删除会话的全部消息与元数据；等待进行中的对话结束后再删除，避免写回。"""
        await asyncio.to_thread(_enforce_write_rate_limit, state, request)
        # 用户锁有界等待（与「删除最后一轮」同一语义）：长回合（单智能体
        # 上限 300 秒）期间排队的删除会在前端 120 秒超时提示失败后又真正
        # 执行（uvicorn 断连不取消 ASGI 任务），界面与服务端不一致
        lock = state.lock_for(user_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_DELETE_LOCK_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError):
            # 取锁失败前没有任何删除 / 存储写入：归还刚扣的写额度，
            # 否则长回合期间的重试会在服务恢复后仍被 429
            await asyncio.to_thread(_refund_write_rate_limit, state, request)
            raise HTTPException(
                status_code=409,
                detail=(
                    "该账号正在恢复备份，请稍后再试"
                    if state.is_user_import_active(user_id)
                    or state.is_import_pending(user_id)
                    else "会话正在生成回复，请稍后再试"
                ),
            ) from None
        try:
            def _exists() -> bool:
                # 破坏性操作：PostgreSQL 不可用时 strict 打开返回 503，
                # 不能在回退 JSON 上判断「不存在」并撤销墓碑
                store = _open_long_term(user_id, strict=True)
                try:
                    return bool(store.get_chat_history(session_id=session_id))
                finally:
                    _close_long_term(store)

            # 先落墓碑再查存在性：从请求开始其它在途对话就会被拒绝，
            # 不会在存在性检查期间把已删除的会话写回。重复删除（之前已有
            # 墓碑）也要重新写一次：上一次的共享墓碑可能因 Redis 故障没写
            # 成功，这里顺带修复；从未存在的 id 在确认后撤销本地墓碑。
            # token 标记本请求写入的墓碑，回滚时只撤销自己写的那条
            # （共享墓碑可能属于其它实例，不能代为删除）。
            already_marked = await asyncio.to_thread(
                state.is_recently_deleted, user_id, session_id
            )
            # 区分「本进程早先已删除」（例如重复删除：本地墓碑是真实删除
            # 留下的保护）与「只因其它实例写了共享墓碑」：后者在本次删除
            # 失败 / 回滚时必须撤销本请求刚写的本地副本，否则对方回滚后
            # 本实例会把它重新补写回共享键，仍存在的会话被全集群 404 到
            # TTL。本进程既有墓碑不能撤（会破坏重复删除的保护）
            locally_marked_before = await asyncio.to_thread(
                state.has_local_tombstone, user_id, session_id
            )
            token = await asyncio.to_thread(
                state.mark_deleted, user_id, session_id
            )

            outcome: dict[str, bool] = {}

            def _exists_then_delete() -> tuple[bool, int]:
                # 同一请求只打开一次 store：JSON 后端每次打开都要整份解析
                # 记忆文件，此前存在性检查与删除各解析一遍。检查阶段的失败
                # 用独立异常归类（回滚口径与日志文案保持原样）
                store = _open_long_term(user_id, strict=True)
                try:
                    try:
                        existed_now = bool(
                            store.get_chat_history(session_id=session_id)
                        )
                    except Exception as exc:  # noqa: BLE001 - 归类为检查失败
                        raise _SessionExistenceCheckError(exc) from exc
                    outcome["existed"] = existed_now
                    return existed_now, store.delete_chat_session(session_id)
                finally:
                    _close_long_term(store)

            try:
                # PostgreSQL / JSON 的打开、存在性检查与删除都是阻塞 IO，
                # 放到线程池，慢库不能让整个事件循环（其它会话的 SSE 心跳）
                # 停住
                existed, removed = await asyncio.to_thread(_exists_then_delete)
            except HTTPException:
                # 422（user_id 非法）/ 记忆损坏的 503 恢复指引不能被重包成
                # 通用「删除失败」：语义与操作指引都会丢失
                if not already_marked or not locally_marked_before:
                    await asyncio.to_thread(
                        state.unmark_deleted, user_id, session_id, token
                    )
                raise
            except _SessionExistenceCheckError as exc:
                if not already_marked or not locally_marked_before:
                    # 没读到存在性：撤销本请求的墓碑（允许该 id 继续使用），
                    # 若共享墓碑属于其它实例，token 不匹配会保留对方的保护
                    await asyncio.to_thread(
                        state.unmark_deleted, user_id, session_id, token
                    )
                logger.warning(
                    "检查会话是否存在失败（%s/%s）: %s",
                    user_id,
                    session_id,
                    redact_paths(exc),
                )
                raise _storage_failure("删除失败", exc) from exc
            except Exception as exc:  # noqa: BLE001 - 删除失败统一提示
                # 本进程早先的墓碑（locally_marked_before）保留；只有本次
                # 刚写入的本地副本才回滚（见 locally_marked_before 注释）
                if not already_marked or not locally_marked_before:
                    try:
                        still_exists = await asyncio.to_thread(_exists)
                    except Exception:  # noqa: BLE001 - 查询失败：保守保留墓碑
                        still_exists = None
                    if still_exists:
                        # 删除失败但会话仍存在：撤销本请求落的墓碑，恢复正常对话
                        await asyncio.to_thread(
                            state.unmark_deleted, user_id, session_id, token
                        )
                    elif still_exists is False and outcome.get("existed") is False:
                        # 读到了「确实不存在」且删除前也不存在（从未存在的 id）：
                        # 撤销本请求的墓碑，允许该 id 新开对话；属于其它实例
                        # 的共享墓碑因 token 不匹配而保留
                        await asyncio.to_thread(
                            state.unmark_deleted, user_id, session_id, token
                        )
                logger.warning(
                    "删除会话失败（%s/%s）: %s",
                    user_id,
                    session_id,
                    redact_paths(exc),
                )
                raise _storage_failure("删除失败", exc) from exc
            if existed or removed:
                # 删除成功（含并发中已被其它请求删掉、本次删到 0 条）：以本
                # 请求 token 重新主张共享墓碑。并发删除时先到者是墓碑所有者，
                # 它可能因「会话已不存在」回滚并按旧 token 删掉唯一的共享
                # 墓碑，覆盖后它的回滚不再命中，已删除会话保留删除保护
                await asyncio.to_thread(
                    state.reassert_deleted, user_id, session_id, token
                )
            elif not already_marked or not locally_marked_before:
                # 从未存在的 id：撤销本请求的墓碑，允许用该 id 新开对话；
                # 属于其它实例的共享墓碑因 token 不匹配而保留
                await asyncio.to_thread(
                    state.unmark_deleted, user_id, session_id, token
                )
            await asyncio.to_thread(state.drop_session, user_id, session_id)
            # 幂等缓存里的成功响应也属于该会话：不清理的话，删除后用同键
            # 重试会回放已删除会话的答案（客户端以为仍可继续使用）
            await asyncio.to_thread(
                state.idempotency.discard_session, user_id, session_id
            )
            await asyncio.to_thread(clear_short_term_session, session_id, user_id)
            # 检查点里是子智能体结果（含用户数据）：会话删除后不等 TTL
            await asyncio.to_thread(
                clear_session_checkpoints, user_id, session_id
            )
            # 摘要缓存可能仍含已删除会话的内容：长期总结对全用户失效，
            # 只有被删会话自己的滚动摘要需要清（其它会话的窗口无关）
            _invalidate_summary_caches(user_id, session_id)
            # 本进程失效只覆盖本进程的 MemoryManager；推进共享版本后，
            # 其它 worker 的长期总结与「刚删除会话」的滚动摘要在冷却期
            # 回退时也会被判定过期。force=True：版本键可能正处于故障
            # 冷却期，删除路径不能静默跳过跨进程失效；未配置 Redis 时
            # 为 no-op；从未存在的 id 没有可失效的已删除内容
            if existed or removed:
                await asyncio.to_thread(
                    bump_session_cache_version, user_id, force=True
                )
                await asyncio.to_thread(
                    bump_session_cache_version,
                    user_id,
                    session_id=session_id,
                    force=True,
                )
        finally:
            lock.release()
        return {"session_id": session_id, "deleted": removed}

    async def _delete_last_turn_impl(
        user_id: str,
        session_id: str,
        expect: str | None,
        turn_id: str | None = None,
        rollback_id: str | None = None,
        request: Request | None = None,
    ) -> dict[str, Any]:
        """删除最后一轮的共享实现（DELETE 查询串 / POST body 两种入口）。

        用户锁有界等待：同一用户的长回合（单智能体上限 300 秒）期间，删除
        请求此前会无限排队——前端 120 秒超时后已提示失败并解锁，但排队的
        请求在回合结束后仍照常删除，界面与服务端历史不一致。超过 10 秒
        直接返回 409「正在生成回复」，不再排队执行。

        ``turn_id`` 为助手消息 _meta.client_turn_id：带了它时还要确认
        「最后一轮确实是这一轮」，另一标签页 / CLI 并发追加同文提问时
        不会误删对方刚写入的问答。

        ``rollback_id`` 是客户端为一次编辑 / 重新生成生成的幂等令牌：
        同令牌的重试在成功删除后直接回放首次结果，不再按同文 expect
        继续删更早的一轮（连续同文提问时尤其危险）。
        """
        lock = state.lock_for(user_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_DELETE_LOCK_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError):
            # 取锁失败前没有任何删除 / 存储写入：归还入口已扣的写额度
            if request is not None:
                await asyncio.to_thread(
                    _refund_write_rate_limit, state, request
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    "该账号正在恢复备份，请稍后再试"
                    if state.is_user_import_active(user_id)
                    or state.is_import_pending(user_id)
                    else "会话正在生成回复，请稍后再试"
                ),
            ) from None
        try:
            replay_key = (
                make_key(
                    user_id,
                    session_id,
                    rollback_id,
                    endpoint="last-turn",
                    message=expect or "",
                )
                if rollback_id
                else None
            )
            if replay_key is not None:
                # 同一回退操作的重试（响应丢失 / 代理重发）：首次已删除时
                # 直接回放，绝不能按同文 expect 再删上一轮
                replay = await asyncio.to_thread(
                    state.idempotency.get, replay_key
                )
                if isinstance(replay, dict) and "removed" in replay:
                    return replay

            def _remove_last_turn() -> tuple[int, bool]:
                # 破坏性操作：PostgreSQL 不可用时 strict 打开返回 503，
                # 不能在回退 JSON 上删除并谎报成功
                store = _open_long_term(user_id, strict=True)
                try:
                    # turn_id 交给存储层在同一把写锁 / 事务内复核：删除前
                    # 整会话预读既撑大竞态窗口（预检与删除之间另一进程
                    # 追加同文提问会被删错轮次），也让长会话每次编辑 / 重发
                    # 都 O(n) 取回全部历史
                    removed = store.delete_last_turn(
                        session_id, expect, turn_id=turn_id or None
                    )
                    if removed <= 0:
                        return removed, False
                    # 删空判定只取一行：会话已无消息时检查点也要清理
                    # （与整会话 DELETE 同口径），未删空则保留供重试复用。
                    # limit 读会排除未来时间戳消息（导入允许 2100 年内），
                    # 而存储层删空的元数据 / 行程链接清理不过滤未来行：
                    # 限读判空时再用不限读复核，避免会话仍显示历史却被
                    # 误判删空、提前清掉检查点
                    now_empty = not store.get_chat_history(
                        limit=1, session_id=session_id
                    )
                    if now_empty:
                        now_empty = not store.get_chat_history(
                            session_id=session_id
                        )
                    return removed, now_empty
                finally:
                    _close_long_term(store)

            try:
                # 阻塞的数据库 / 文件操作放到线程池
                removed, now_empty = await asyncio.to_thread(_remove_last_turn)
            except HTTPException:
                # 422 / 记忆损坏的 503 恢复指引不能被重包成通用「删除失败」
                raise
            except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
                logger.warning("删除最后一轮对话失败: %s", redact_paths(exc))
                raise _storage_failure("删除失败", exc) from exc

            if removed < 0:
                return {"session_id": session_id, "removed": 0, "mismatch": True}

            if removed > 0:
                # 删除最后一轮不落会话墓碑：只有清掉该轮次的幂等缓存才能
                # 阻止旧答案在「编辑后重发」时被同键回放。按轮次精确清理：
                # 整会话清空会连带作废同会话其它轮次的回放与 __incomplete__
                # 防重标记（其它客户端响应丢失后同键重试会二次落库）。
                # 老客户端 / 只带 expect 的请求没有 turn_id，回退整会话清理。
                if turn_id:
                    await asyncio.to_thread(
                        state.idempotency.discard_turn,
                        user_id,
                        session_id,
                        turn_id,
                    )
                else:
                    await asyncio.to_thread(
                        state.idempotency.discard_session, user_id, session_id
                    )
                # 被删除轮次仍可能留在摘要缓存里（冷却期不校验窗口）：
                # 长期总结对全用户失效，滚动摘要只清本会话
                _invalidate_summary_caches(user_id, session_id)
                if replay_key is not None:
                    # 必须在轮次清理之后写入：整会话回退按会话清空全部
                    # 条目，会把刚写好的回退记录一并抹掉
                    await asyncio.to_thread(
                        state.idempotency.put,
                        replay_key,
                        {
                            "session_id": session_id,
                            "removed": removed,
                            "mismatch": False,
                        },
                    )

                if now_empty:
                    # 会话已被删空：执行检查点含用户提问与子智能体结果，
                    # 与整会话 DELETE 同口径立即清理（面板已无入口再删）。
                    # 未删空时保留失败 / 取消回合的检查点供同键重试复用
                    await asyncio.to_thread(
                        clear_session_checkpoints, user_id, session_id
                    )
                elif expect is None:
                    # 未提供 expect：无法推导被删轮次的检查点键（键绑定
                    # 提问内容摘要）。旧客户端 / 只带 turn_id 的请求按会话
                    # 整清兜底——删除优先于缓存复用，否则该轮检查点（含
                    # 用户提问与子智能体结果）会残留到 1 小时 TTL
                    await asyncio.to_thread(
                        clear_session_checkpoints, user_id, session_id
                    )
                elif turn_id:
                    # 非删空且能精确定位：只清被删这一轮的检查点（含用户
                    # 提问与子智能体结果），不能整会话清空——那会清掉其它
                    # 失败 / 取消回合供同键重试复用的缓存。检查点键绑定
                    # 提问内容摘要，存储层按 strip 后内容比较：原文与
                    # strip 后各试一次
                    for candidate in {expect, expect.strip()}:
                        if candidate:
                            await asyncio.to_thread(
                                clear_turn_checkpoint,
                                user_id,
                                session_id,
                                turn_id,
                                candidate,
                            )

                def _truncate_short_term() -> None:
                    # 短期记忆只是上下文缓存：清理失败不影响已完成的长期记忆删除。
                    # Redis 键按 user_id + session_id 隔离，未缓存的会话也可安全清理。
                    # turn_id 一并传入：另一实例正在生成同文本提问时，只按
                    # 内容匹配会删掉对方的轮次
                    # sessions 是 OrderedDict，读写都要求持 _sessions_lock：
                    # 只在锁内取引用，建连 / 清理都留在锁外
                    with state._sessions_lock:
                        session = state.sessions.get(
                            state._session_key(user_id, session_id)
                        )
                        memory = (
                            session.runtime.memory.short_term
                            if session is not None
                            else None
                        )
                    if memory is None:
                        memory = create_short_term_memory(
                            session_id, user_id=user_id
                        )
                    # 长期删除与这里之间另一实例 / 标签页可能已追加新消息，
                    # 末尾不再是被删轮次：先按回合 id 精确删除（无视位置）。
                    # 命中后不能再走末尾截断——那会多删并发追加的新一轮，
                    # 没命中（窗口未命中 / 无回合 id）才退回末尾匹配
                    removed = 0
                    if turn_id:
                        remove_turn = getattr(memory, "remove_turn", None)
                        if callable(remove_turn):
                            removed = remove_turn(expect, turn_id)
                    if removed <= 0:
                        memory.truncate_last_turn(expect, turn_id)

                try:
                    await asyncio.to_thread(_truncate_short_term)
                except Exception as exc:  # noqa: BLE001 - 缓存清理失败只记录
                    logger.warning(
                        "清理短期记忆失败（%s）: %s",
                        session_id,
                        redact_paths(exc),
                    )
                # 跨进程失效放在短期窗口清理之后：版本必须先于新窗口被
                # 其它 worker 读到，否则「新版本 + 旧窗口」会把被删轮次
                # 当成当前窗口缓存。长期总结用用户级版本，滚动摘要用
                # 会话级版本（同用户其它会话的摘要不受本次删除影响）
                await asyncio.to_thread(
                    bump_session_cache_version, user_id, force=True
                )
                await asyncio.to_thread(
                    bump_session_cache_version,
                    user_id,
                    session_id=session_id,
                    force=True,
                )
        finally:
            lock.release()
        return {
            "session_id": session_id,
            "removed": removed,
            "mismatch": removed == 0 and expect is not None,
        }

    @app.delete("/api/sessions/{session_id}/last-turn")
    async def delete_last_turn(
        request: Request,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
        expect: str | None = Query(default=None, max_length=6000),
        turn_id: str | None = Query(default=None, max_length=64),
        rollback_id: str | None = Query(default=None, max_length=64),
    ) -> dict[str, Any]:
        """删除会话最后一轮对话（供「编辑上一条提问」后重新发送使用）。

        ``expect`` 为待编辑提问的原文：与最后一轮用户提问不一致时不删除任何
        内容（例如这条提问在意图识别阶段就失败、并未写入历史），避免误删上一轮。
        查询串形式限制 6000 字（h11 请求行上限）；更长的提问用 POST body 形式。
        """
        await asyncio.to_thread(_enforce_write_rate_limit, state, request)
        return await _delete_last_turn_impl(
            user_id, session_id, expect, turn_id,
            rollback_id=rollback_id, request=request
        )

    @app.post("/api/sessions/{session_id}/last-turn")
    async def delete_last_turn_post(
        request: Request,
        payload: LastTurnPayload,
        session_id: str = ApiPath(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """同 DELETE，但 ``expect`` 走 JSON body。

        CLI 交互 / 备份导入产生的长提问没有 4000 字上限，放进查询串会撞
        FastAPI max_length 或 h11 请求行上限——面板的编辑 / 重新生成在长
        提问上会必然失败。
        """
        await asyncio.to_thread(_enforce_write_rate_limit, state, request)
        return await _delete_last_turn_impl(
            payload.user_id, session_id, payload.expect, payload.turn_id,
            rollback_id=payload.rollback_id,
            request=request,
        )

    @app.post("/api/chat")
    async def chat(
        request: Request, payload: ChatRequest, response: Response
    ) -> Any:
        # v2.0 幂等：键用请求里的 session_id（缺省空串）而不是服务端
        # 新生成的会话 id——首条消息不带 session_id 时，同键重试必须
        # 仍然命中缓存（否则会在新会话里再执行一遍、再落一份问答）；
        # 缓存响应里带着首次执行生成的会话 id，客户端据此继续原会话。
        # 键在熔断预检之前算好：已缓存结果的重试是零 LLM 开销的回放，
        # 熔断打开 / 半开名额被长回合占用时也应能回放
        idem_key = (
            make_key(
                payload.user_id,
                payload.session_id or "",
                payload.idempotency_key,
                endpoint="chat",
                message=payload.message,
            )
            if payload.idempotency_key
            else None
        )
        if (
            idem_key is None or state.idempotency.get(idem_key) is None
        ) and state.breaker.denies_new_calls():
            # 熔断打开（或半开且唯一试探名额已被长回合占用）时直接 503：
            # 零 LLM 开销的拒绝不能先扣限流额度，否则恢复后的重试者会被 429
            # 锁在滑动窗口里。只读状态判断：raise_if_open 在 HALF_OPEN 下会
            # 占用唯一试探名额（owner=本请求任务），真正的对话跑在另一个
            # asyncio 任务里再次申请会被拒——半开期所有对话永久 503，熔断器
            # 再也回不到 CLOSED
            raise HTTPException(
                status_code=503,
                detail=(
                    "服务暂时不可用，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                # 熔断恢复依赖真实探测试验：告知客户端短暂退避，与用户锁
                # / 预算耗尽等瞬时 503 的 Retry-After 口径一致
                headers={"Retry-After": "5"},
            )
        rate_headers = await asyncio.to_thread(
            _enforce_rate_limit, state, payload.user_id, request
        )
        async with _bounded_user_lock(
            request,
            state.lock_for(payload.user_id),
            _request_id(request),
            user_id=payload.user_id,
            on_acquire_failure=lambda: _refund_rate_limit_async(
                state, payload.user_id, request
            ),
        ):
            if await asyncio.to_thread(
                state.is_recently_deleted, payload.user_id, payload.session_id
            ):
                raise HTTPException(
                    status_code=404, detail="会话已删除，请开始新对话"
                )
            cached = (
                state.idempotency.get(idem_key)
                if idem_key is not None
                else None
            )
            if cached is None and idem_key is not None:
                # 跨端点同键重试：另一端点若已写入「未完成」防重标记，
                # 说明该轮已落库而响应未送达——不能换端点再执行一遍、
                # 再追加一份问答。只认 __incomplete__：另一端点成功负载
                # 形状不同（SSE done 事件），绝不回放
                cross = state.idempotency.get(
                    make_key(
                        payload.user_id,
                        payload.session_id or "",
                        payload.idempotency_key or "",
                        endpoint="chat_stream",
                        message=payload.message,
                    )
                )
                if cross is not None and cross.get("__incomplete__"):
                    cached = cross
            if cached is None and state.breaker.denies_new_calls():
                # 入口预检到锁内之间缓存可能过期 / 被淘汰，熔断也可能已
                # 打开：无幂等键的请求同样要复核，不能把打开期的请求放回
                # 限流 → 建会话 → ask 的重路径
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "服务暂时不可用，请稍后再试"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                    headers={"Retry-After": "5"},
                )
            if cached is not None:
                cached_session_id = str(
                    cached.get("session_id") or payload.session_id or ""
                )
                cached_deleted: bool = await asyncio.to_thread(
                    state.is_recently_deleted,
                    payload.user_id,
                    cached_session_id,
                )
                if cached_session_id and cached_deleted:
                    # 跨实例：本进程缓存未必被删除方清理，回放前按共享墓碑
                    # 复核缓存响应所属会话。必须先于 __incomplete__ 判断：
                    # 二者可同时成立（断连回合已落库 → 会话被删除 → 原窗口
                    # 同键重试），流式端点在同样状态下返回 404，这里不能
                    # 持续 409「刷新历史」直到缓存 TTL
                    raise HTTPException(
                        status_code=404, detail="会话已删除，请开始新对话"
                    )
                if cached.get("__incomplete__"):
                    # 上一请求已落库但客户端断连没收到响应：不能重放
                    # 空答案，也不能重新执行（会在历史里追加第二份问答）。
                    # 响应体带上已解析的会话 id，与流式端点的 session 帧
                    # 同口径——首条消息不带 session_id 的客户端从未收到
                    # 首次响应，只能靠这里拿到落库会话去对账，否则只能
                    # 去会话列表里猜或等标记过期后重发（再开一个新会话）。
                    content: dict[str, Any] = {
                        "detail": str(
                            cached.get("message")
                            or "上一请求已处理但响应未送达，请刷新会话历史"
                        ),
                        "persisted": True,
                    }
                    if cached_session_id:
                        content["session_id"] = cached_session_id
                    return JSONResponse(status_code=409, content=content)
                response.headers.update(rate_headers)
                response.headers["X-Idempotent-Replay"] = "1"
                return cached
            # 构造会话会同步连接 Redis / PostgreSQL（最长数秒），放到线程池；
            # mark_in_use 阻止会话在 ask 期间被 LRU 淘汰 close；请求在等待
            # 期间被取消时，_get_session_marked 负责在构造完成后补 end_turn
            try:
                session = await _get_session_marked(
                    state, payload.user_id, payload.session_id
                )
            except MemoryPersistenceError as exc:
                logger.warning(
                    "打开会话失败（%s）: %s",
                    _request_id(request),
                    redact_paths(exc),
                )
                # 打开会话失败在任何 LLM 调用之前：归还入口已扣的额度，
                # 否则存储恢复后的重试会被 429 锁在滑动窗口里
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                status = _persistence_failure_status(exc)
                raise HTTPException(
                    status_code=status,
                    detail=_persistence_failure_detail(
                        exc, _request_id(request)
                    ),
                    # 503 文案自称「稍后再试」：与导入 / 锁忙路径同口径
                    # 给出退避提示；409（聊天条数上限等永久状态）不带
                    headers={"Retry-After": "5"} if status == 503 else None,
                ) from exc
            except SessionCapacityError as exc:
                logger.warning(
                    "会话容纳上限（%s）: %s", _request_id(request), exc
                )
                # 容量拒绝同样没有发生 LLM 调用（并发会话满时正是重试
                # 风暴场景）：归还额度，避免等待中的客户端被 429
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=503,
                    detail=f"{exc}（请求 ID：{_request_id(request)}）",
                    headers={"Retry-After": "5"},
                ) from exc
            # v2.0 幂等缓存写入在下方成功路径统一完成（键与回放口径见上）
            disconnected = False
            try:
                result, disconnected = await _ask_cancellable_on_disconnect(
                    session.runtime.ask(
                        payload.message,
                        turn_id=payload.client_turn_id or "",
                        timezone=_usage_zone(payload.timezone),
                    ),
                    request,
                    runtime=session.runtime,
                )
                if disconnected:
                    # 客户端已断开：回合已取消、暂存提问已回滚；drain /
                    # end_turn 仍由 finally 完成，响应无人接收。
                    # 499（客户端中止）：不能记成 200 成功，也不把整段耗时
                    # 计入延迟分位（与中间件的 CancelledError/断连口径一致）
                    logger.info(
                        "客户端断连，已取消在途回合（%s）", _request_id(request)
                    )
                    return JSONResponse(
                        status_code=499,
                        content={
                            "session_id": session.session_id,
                            "cancelled": True,
                        },
                    )
            except CircuitOpenError as exc:
                # ask() 首行的熔断复检在锁内预检之后才拒绝：本请求没有
                # 发生任何 LLM 调用，与锁内预检分支同口径归还限流额度
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=503,
                    detail=f"服务暂时不可用，请稍后再试（请求 ID：{_request_id(request)}）",
                    headers={"Retry-After": "5"},
                ) from exc
            except MemoryPersistenceError as exc:
                # 与流式路径同口径：异常文本含绝对存储路径与底层 OSError
                logger.warning(
                    "对话存储失败（%s）: %s",
                    _request_id(request),
                    redact_paths(exc),
                )
                detail = _persistence_failure_detail(
                    exc, _request_id(request)
                )
                # 条数硬上限是永久状态：与偏好 / 行程上限同样回 409，
                # 客户端不能按「稍后重试」处理
                status = _persistence_failure_status(exc)
                raise HTTPException(
                    status_code=status,
                    detail=detail,
                    headers={"Retry-After": "5"} if status == 503 else None,
                ) from exc
            except UserFacingError as exc:
                # 该类异常的消息是给用户看的固定文案（流式路径同样原样返回），
                # 不能吞成通用 500 丢失「重试」提示；它全部来自服务端 / 上游
                # （解析失败、整轮预算耗尽），语义是 5xx 而不是「请求非法 400」
                logger.warning(
                    "对话失败（%s）: %s", _request_id(request), exc
                )
                status = getattr(exc, "status_code", 502)
                raise HTTPException(
                    status_code=status,
                    detail=f"{exc}（请求 ID：{_request_id(request)}）",
                    headers={"Retry-After": "5"} if status == 503 else None,
                ) from exc
            except Exception as exc:  # noqa: BLE001 - 对外返回友好错误
                # 未预期异常是核心链路的故障信号：ERROR 级别才能进入按级别
                # 路由的告警/日志采集；已知可重试错误（CircuitOpen /
                # MemoryPersistence / UserFacing）保持 WARNING
                logger.error(
                    "对话处理失败（%s）: %s",
                    _request_id(request),
                    _redacted_exc_log_text(exc),
                )
                raise HTTPException(
                    status_code=500,
                    detail=(
                        "服务器内部错误，请稍后重试"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                ) from exc
            finally:
                # 取消 / 出错只中断协程：在途的落库线程仍会写完，先等它
                # 结束再释放用户锁，否则删除会话 / 下一轮对话会与迟到的
                # 写入并发（已删除的会话被写回复活）
                try:
                    await session.runtime.drain_pending_persist()
                finally:
                    session.end_turn()
                if (
                    disconnected
                    and idem_key is not None
                    and getattr(
                        session.runtime,
                        "turn_persisted",
                        lambda _input: False,
                    )(payload.message)
                ):
                    # 断连 499 无法携带回答，但落库线程已把整轮写入：
                    # 给幂等键留标记，重试时返回 409 而不是再执行一遍
                    # （否则聊天历史会出现两条相同问答）
                    _remember_idempotent(
                        state.idempotency,
                        idem_key,
                        user_id=payload.user_id,
                        request_session_id=payload.session_id,
                        resolved_session_id=session.session_id,
                        key=payload.idempotency_key or "",
                        endpoint="chat",
                        message=payload.message,
                        payload={
                            "session_id": session.session_id,
                            "__incomplete__": True,
                            "message": "上一请求已处理但响应未送达，请刷新会话历史",
                        },
                        client_turn_id=payload.client_turn_id or "",
                    )
        response.headers.update(rate_headers)
        # reply / agents 来自模型输出：孤立代理项（截断 emoji 的转义）会让
        # JSONResponse 的 UTF-8 编码抛 UnicodeEncodeError（500），响应前统一转义
        response_payload = {
            "session_id": session.session_id,
            **_json_safe_value(result),
        }
        # assistant_timestamp 来自 MemoryManager（naive 服务器本地串）：与流式
        # done 事件、刷新后会话历史（均已归一为带偏移 ISO）同口径。否则脚本
        # 客户端按自身时区解释会出现数小时偏差，幂等缓存回放的也是 naive 形状
        if response_payload.get("assistant_timestamp"):
            response_payload["assistant_timestamp"] = _aware_timestamp_text(
                response_payload["assistant_timestamp"]
            )
        if idem_key is not None:
            _remember_idempotent(
                state.idempotency,
                idem_key,
                user_id=payload.user_id,
                request_session_id=payload.session_id,
                resolved_session_id=session.session_id,
                key=payload.idempotency_key or "",
                endpoint="chat",
                message=payload.message,
                payload=response_payload,
                client_turn_id=payload.client_turn_id or "",
            )
        return response_payload

    @app.post("/api/chat/stream")
    async def chat_stream(request: Request, payload: ChatRequest) -> StreamingResponse:
        """SSE 流式对话：先推送执行进度事件，最后推送完整结果或错误。"""
        # 幂等键提前计算：已缓存结果的重试是零 LLM 开销的回放，熔断打开 /
        # 半开名额被长回合占用时也应能回放（否则断网重试恰逢熔断窗口只能
        # 拿到 503，缓存里的完整回答形同丢失）
        idem_key = (
            make_key(
                payload.user_id,
                payload.session_id or "",
                payload.idempotency_key,
                endpoint="chat_stream",
                message=payload.message,
            )
            if payload.idempotency_key
            else None
        )
        if (
            idem_key is None or state.idempotency.get(idem_key) is None
        ) and state.breaker.denies_new_calls():
            # 熔断打开（或半开且唯一试探名额已被长回合占用）时直接 503：
            # 零 LLM 开销的拒绝不能先扣限流额度，否则恢复后的重试者会被 429
            # 锁在滑动窗口里。只读状态判断：raise_if_open 在 HALF_OPEN 下会
            # 占用唯一试探名额（owner=本请求任务），真正的对话跑在另一个
            # asyncio 任务里再次申请会被拒——半开期所有对话永久 503，熔断器
            # 再也回不到 CLOSED
            raise HTTPException(
                status_code=503,
                detail=(
                    "服务暂时不可用，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                # 熔断恢复依赖真实探测试验：告知客户端短暂退避，与用户锁
                # / 预算耗尽等瞬时 503 的 Retry-After 口径一致
                headers={"Retry-After": "5"},
            )
        rate_headers = await asyncio.to_thread(
            _enforce_rate_limit, state, payload.user_id, request
        )
        rid = _request_id(request)
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # 用户锁与会话构造放在返回 StreamingResponse 之前：此时 200 响应头
        # 尚未发出，会话已删除返回 404、存储故障返回 503，客户端能拿到明确
        # 的状态码；此前异常发生在首个事件之前，只能得到一个已建立又中断的
        # 空流。锁在流结束时释放。
        lock = state.lock_for(payload.user_id)
        try:
            await _acquire_chat_lock(
                request, lock, rid, user_id=payload.user_id
            )
        except HTTPException:
            # 取锁阶段（超时 503 / 断连 499）没有任何 LLM 调用：归还入口
            # 已扣的额度，避免重试风暴在服务恢复后仍被 429
            await asyncio.to_thread(
                _refund_rate_limit, state, payload.user_id, request
            )
            raise
        lease: _SessionTurnLease | None = None
        stream_state = {
            "completed": False,
            "turn_started": False,
            "terminal_delivered": False,
        }
        try:
            if await asyncio.to_thread(
                state.is_recently_deleted, payload.user_id, payload.session_id
            ):
                raise HTTPException(
                    status_code=404, detail="会话已删除，请开始新对话"
                )
            # 幂等回放：键在入口处已按请求里的 session_id（缺省空串）算好
            # ——不依赖服务端新生成的会话 id（否则不带 session_id 的首条
            # 消息同键重试永远命不中）；回放不创建会话，会话事件回放首次
            # 执行的会话 id
            cached = (
                state.idempotency.get(idem_key)
                if idem_key is not None
                else None
            )
            if cached is None and idem_key is not None:
                # 跨端点同键重试（见非流式端点同段注释）：只认另一端点
                # 的「未完成」防重标记，成功负载形状不同绝不回放
                cross = state.idempotency.get(
                    make_key(
                        payload.user_id,
                        payload.session_id or "",
                        payload.idempotency_key or "",
                        endpoint="chat",
                        message=payload.message,
                    )
                )
                if cross is not None and cross.get("__incomplete__"):
                    cached = cross
            if cached is None and state.breaker.denies_new_calls():
                # 入口预检到锁内之间缓存可能过期 / 被淘汰、熔断也可能已
                # 打开：无幂等键的请求同样复核，不让打开期的请求进入
                # 限流后的重路径
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        "服务暂时不可用，请稍后再试"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                    headers={"Retry-After": "5"},
                )
            if idem_key is not None:
                if cached is not None:
                    cached_session_id = str(
                        cached.get("session_id") or payload.session_id or ""
                    )
                    cached_deleted: bool = await asyncio.to_thread(
                        state.is_recently_deleted,
                        payload.user_id,
                        cached_session_id,
                    )
                    if cached_session_id and cached_deleted:
                        raise HTTPException(
                            status_code=404,
                            detail="会话已删除，请开始新对话",
                        )
                    # 回放同样要在响应体开始前复检断连：取锁后到此处的
                    # 墓碑复查是 Redis 往返（故障时可达秒级），期间客户端
                    # 可能已断开——回放帧无人接收却按 200 完成记账
                    if await request.is_disconnected():
                        await asyncio.to_thread(
                            _refund_rate_limit, state, payload.user_id, request
                        )
                        raise HTTPException(
                            status_code=499,
                            detail=f"客户端已断开（请求 ID：{rid}）",
                        )

                    replay_state = {"terminal_delivered": False}

                    async def replay_stream() -> Any:
                        yield (
                            "data: "
                            + json.dumps(
                                {
                                    "type": "session",
                                    "session_id": cached_session_id,
                                    "idempotent_replay": True,
                                },
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                        if cached.get("__incomplete__"):
                            # 上一流式请求已落库但客户端断连：回放错误终态，
                            # 不重放空答案、也不重新执行。该标记只在 drain
                            # 后确认整轮已写入历史时才会写下，必须带
                            # persisted=true 让前端据此清除临时提问标记
                            yield (
                                "data: "
                                + json.dumps(
                                    {
                                        "type": "error",
                                        "message": str(
                                            cached.get("message")
                                            or "上一请求已处理但响应未送达，"
                                            "请刷新会话历史"
                                        ),
                                        "idempotent_replay": True,
                                        "persisted": True,
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n\n"
                            )
                            # yield 恢复只说明 send 返回，不代表已送达（uvicorn
                            # 断连后 send 静默成功）：与 live 分支同口径补一次
                            # 探测，未送达时由响应包装器按断连（499）记账
                            if not await _terminal_frame_delivered(request):
                                return
                            # error 终态确认送达才计入对话错误率（与 live 同口径）
                            REQUEST_METRICS.record_sse_error()
                            replay_state["terminal_delivered"] = True
                            return
                        yield (
                            "data: "
                            + json.dumps(
                                _json_safe_value(
                                    {**cached, "idempotent_replay": True}
                                ),
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                        if not await _terminal_frame_delivered(request):
                            return
                        replay_state["terminal_delivered"] = True

                    return _LeasedStreamingResponse(
                        replay_stream(),
                        _LockReplayLease(lock),
                        stream_state=replay_state,
                        media_type="text/event-stream",
                        headers={
                            "Cache-Control": "no-store, no-cache",
                            "X-Accel-Buffering": "no",
                            "Connection": "keep-alive",
                            **rate_headers,
                        },
                    )
            try:
                session = await _get_session_marked(
                    state, payload.user_id, payload.session_id
                )
            except MemoryPersistenceError as exc:
                logger.warning("打开会话失败（%s）: %s", rid, redact_paths(exc))
                # 打开会话失败在任何 LLM 调用之前：归还入口已扣的额度
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                status = _persistence_failure_status(exc)
                raise HTTPException(
                    status_code=status,
                    detail=_persistence_failure_detail(exc, rid),
                    headers={"Retry-After": "5"} if status == 503 else None,
                ) from exc
            except SessionCapacityError as exc:
                logger.warning("会话容纳上限（%s）: %s", rid, redact_paths(exc))
                # 容量拒绝零 LLM 开销：归还额度（与相邻熔断分支同口径）
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=503,
                    detail=f"{exc}（请求 ID：{rid}）",
                    headers={"Retry-After": "5"},
                ) from exc
            lease = _SessionTurnLease(lock, session)
            # 构造会话（PG 连接 / 建表、Redis ping、隔离扫描，可达数秒）
            # 期间客户端可能已断开：与取锁路径同口径，不再为无人接收的
            # 请求启动回合；这里发生在任何 LLM / 存储工作之前，入口已扣
            # 的限流额度要一并归还
            if await request.is_disconnected():
                await asyncio.to_thread(
                    _refund_rate_limit, state, payload.user_id, request
                )
                raise HTTPException(
                    status_code=499,
                    detail=f"客户端已断开（请求 ID：{rid}）",
                )
            if idem_key is not None:

                def _mark_stream_incomplete() -> None:
                    # 在响应包装器的 drain 之后执行：作用域内被取消时
                    # stop_turn 会立即抛 CancelledError，此处才是最终落库结果
                    if stream_state.get("terminal_delivered"):
                        # 任一终态（done / error）已送达：客户端知道结果，
                        # 不能再改写成「响应未送达」——error 终态被覆盖会让
                        # 用户的重试无法重新执行
                        return
                    if not stream_state.get("turn_started"):
                        # 回合从未启动（响应体未迭代即被取消）：没有本轮
                        # 落库这回事，不能把上一轮同文本的成功算到本轮
                        return
                    try:
                        persisted = bool(
                            getattr(
                                session.runtime,
                                "turn_persisted",
                                lambda _input: False,
                            )(payload.message)
                        )
                    except Exception:  # noqa: BLE001 - 状态不明按未落库
                        persisted = False
                    if not persisted:
                        return
                    # 服务器已缓存终态（done 在入队后、发送前写入缓存，
                    # 断连可能发生在缓存之后）：同键重试应回放已缓存的
                    # 完整回答，不能用「未送达」标记覆盖掉它。缓存是双写
                    # 的（请求会话键先写、解析后会话键后写），LRU 淘汰顺序
                    # 可能只留下 resolved 键——两个键都要查
                    resolved_key = make_key(
                        payload.user_id,
                        session.session_id,
                        payload.idempotency_key or "",
                        endpoint="chat_stream",
                        message=payload.message,
                    )
                    if state.idempotency.get(idem_key) is not None or (
                        resolved_key != idem_key
                        and state.idempotency.get(resolved_key) is not None
                    ):
                        return
                    # 流在 done 之前结束（客户端断连），但 drain 后确认整轮
                    # 已落库：给幂等键留标记，同键重试回放错误终态而不是
                    # 重新执行
                    _remember_idempotent(
                        state.idempotency,
                        idem_key,
                        user_id=payload.user_id,
                        request_session_id=payload.session_id,
                        resolved_session_id=session.session_id,
                        key=payload.idempotency_key or "",
                        endpoint="chat_stream",
                        message=payload.message,
                        payload={
                            "session_id": session.session_id,
                            "__incomplete__": True,
                            "message": "上一请求已处理但响应未送达，请刷新会话历史",
                        },
                        client_turn_id=payload.client_turn_id or "",
                    )

                lease.set_after_stop(_mark_stream_incomplete)
        except BaseException:
            if lease is not None:
                lease.release()
            else:
                lock.release()
            raise

        async def event_stream() -> Any:
            task: asyncio.Task[None] | None = None
            heartbeat: asyncio.Task[None] | None = None
            completed = False
            terminal_queued = False

            def _emit_terminal(event: dict[str, Any]) -> None:
                # 无界队列：put_nowait 不会阻塞，且能在任务完成回调（事件
                # 循环线程）里安全调用；标志保证 done / error 只入队一次
                nonlocal terminal_queued
                terminal_queued = True
                queue.put_nowait(event)

            try:

                async def run() -> None:
                    try:
                        result = await session.runtime.ask(
                            payload.message,
                            on_event=queue.put_nowait,
                            turn_id=payload.client_turn_id or "",
                            timezone=_usage_zone(payload.timezone),
                        )
                        done_event = {
                            "type": "done",
                            "session_id": session.session_id,
                            **result,
                        }
                        # 助手回答落库时间归一为带偏移 ISO（与历史消息
                        # timestamp 同口径）：前端用完成时刻更新气泡时钟，
                        # 刷新前后不再显示两个时间
                        if done_event.get("assistant_timestamp"):
                            done_event["assistant_timestamp"] = (
                                _aware_timestamp_text(
                                    done_event["assistant_timestamp"]
                                )
                            )
                        if idem_key is not None:
                            _remember_idempotent(
                                state.idempotency,
                                idem_key,
                                user_id=payload.user_id,
                                request_session_id=payload.session_id,
                                resolved_session_id=session.session_id,
                                key=payload.idempotency_key or "",
                                endpoint="chat_stream",
                                message=payload.message,
                                payload=_json_safe_value(done_event),
                                client_turn_id=payload.client_turn_id or "",
                            )
                        _emit_terminal(done_event)
                    except asyncio.CancelledError:
                        raise
                    except CircuitOpenError:
                        logger.warning("流式对话触发熔断（%s）", rid)
                        # 零 LLM 拒绝（ask 首行熔断复检）：归还本次限流
                        # 额度，避免重试耗尽额度、服务恢复后仍被 429
                        await asyncio.to_thread(
                            _refund_rate_limit, state, payload.user_id, request
                        )
                        _emit_terminal(
                            {
                                "type": "error",
                                "message": f"服务暂时不可用，请稍后再试（请求 ID：{rid}）",
                            }
                        )
                    except MemoryPersistenceError as exc:
                        logger.warning(
                            "流式对话存储失败（%s）: %s",
                            rid,
                            redact_paths(exc),
                        )
                        # 与非流式端点同源分类：409 是永久、用户可修正的
                        # 状态（清理历史 / 改用户 ID），503 才可稍后重试；
                        # 200 已发出只能把状态放进事件，让客户端（含脚本）
                        # 不必按中文文案猜测是否值得重试
                        persist_status = _persistence_failure_status(exc)
                        _emit_terminal(
                            {
                                "type": "error",
                                "message": _persistence_failure_detail(exc, rid),
                                "status": persist_status,
                                "retryable": persist_status == 503,
                            }
                        )
                    except UserFacingError as exc:
                        # 异常消息是给用户看的固定文案（如「意图识别结果解析
                        # 失败，请重试」），可以原样返回
                        logger.warning(
                            "流式对话失败（%s）: %s", rid, redact_paths(exc)
                        )
                        _emit_terminal(
                            {
                                "type": "error",
                                "message": f"处理失败：{exc}（请求 ID：{rid}）",
                            }
                        )
                    except Exception as exc:  # noqa: BLE001 - 通过事件返回友好错误
                        # 流式响应已发出 200，异常只能通过 error 事件返回。
                        # 原始异常文本可能含内部细节（SQL / 文件路径 / 上游
                        # 响应体），只写日志，不返回给客户端；请求 ID 用于
                        # 与服务端日志对照。未预期异常按 ERROR 记录，供按级别
                        # 告警的部署发现核心链路故障
                        logger.error(
                            "流式对话失败（%s）: %s",
                            rid,
                            _redacted_exc_log_text(exc),
                        )
                        _emit_terminal(
                            {
                                "type": "error",
                                "message": (
                                    "处理失败：服务器内部错误，请稍后再试"
                                    f"（请求 ID：{rid}）"
                                ),
                            }
                        )

                # 先告知会话 ID：即使生成被停止或失败，前端也能对这条提问执行编辑 / 重试
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "session", "session_id": session.session_id},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                task = asyncio.create_task(run())
                stream_state["turn_started"] = True
                lease.bind_turn(task)

                def _ensure_terminal(finished: asyncio.Task[None]) -> None:
                    # 生产方必须给消费方一个终态：run() 正常返回或走
                    # except Exception 都会入队 done / error，但 BaseException
                    # （或未来处理器自身的 bug）跳出时不会。此时消费循环
                    # 只等 queue，心跳每 15s 续命又让客户端空闲看门狗永不
                    # 触发，界面会卡在「生成中」直到用户手动停止
                    if terminal_queued:
                        return
                    if not finished.cancelled():
                        exc = finished.exception()
                        logger.error(
                            "流式回合协程无终态结束（%s）: %s",
                            rid,
                            _redacted_exc_log_text(exc)
                            if exc is not None
                            else "returned without terminal",
                        )
                    _emit_terminal(
                        {
                            "type": "error",
                            "message": (
                                "处理失败：服务器内部错误，请稍后再试"
                                f"（请求 ID：{rid}）"
                            ),
                        }
                    )

                task.add_done_callback(_ensure_terminal)

                async def send_heartbeat() -> None:
                    while True:
                        await asyncio.sleep(SSE_HEARTBEAT_SEC)
                        await queue.put({"type": "heartbeat"})

                if SSE_HEARTBEAT_SEC > 0:
                    heartbeat = asyncio.create_task(send_heartbeat())
                while True:
                    event = await queue.get()
                    if event.get("type") == "heartbeat":
                        yield ": keep-alive\n\n"
                        continue
                    # SSE 帧按 UTF-8 传输：事件里的模型输出若含孤立代理项，
                    # json.dumps(ensure_ascii=False) 之后编码即抛错、200 流
                    # 无 error/done 直接中断；发送前统一转义
                    yield (
                        f"data: {json.dumps(_json_safe_value(event), ensure_ascii=False)}"
                        "\n\n"
                    )
                    if event["type"] in ("done", "error"):
                        # yield 恢复只说明 send 返回，不代表帧已送达
                        # （uvicorn 断连后 send 静默成功）：补一次非阻塞
                        # 探测，未送达时不置 terminal_delivered、不记
                        # sse_error，让响应包装器按断连（499）记账
                        if not await _terminal_frame_delivered(request):
                            break
                        if event["type"] == "error":
                            # HTTP 已发出 200 且 error 帧确认送达：对话错误率
                            # 需要独立口径；未送达的 error 帧由 499 单独记录
                            REQUEST_METRICS.record_sse_error()
                        completed = event["type"] == "done"
                        stream_state["terminal_delivered"] = True
                        break
            finally:
                stream_state["completed"] = completed
                if heartbeat is not None:
                    heartbeat.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat
                # 取消在途回合。生成器可能处在 Starlette 的 anyio 取消作用域
                # 内，作用域取消后这里的 await 会立刻再次抛 CancelledError：
                # 同步的取消必须在这里做，与 stop_turn 共用「只取消一次」守卫；
                # 等待落库线程由作用域外的 _LeasedStreamingResponse 兜底
                lease.request_cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await lease.stop_turn()
                # 断连未完成标记不在这里写：取消时上面的等待会立即抛错，
                # 拿不到最终落库结果；标记在 drain 之后由响应包装器触发的
                # lease.after_stop 写入
                # 释放租约统一由 _LeasedStreamingResponse 在取消作用域外执行：
                # 本轮在作用域内被取消时上面的等待无法完成，这里提前 release
                # 会让删除 / 新一轮请求在落库线程结束前拿到用户锁

        return _LeasedStreamingResponse(
            event_stream(),
            lease,
            stream_state=stream_state,
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, no-cache",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
                **rate_headers,
            },
        )

    @app.get("/api/trips", dependencies=[Depends(_cross_site_side_effect)])
    def list_trips(
        request: Request,
        response: Response,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        limit: Annotated[_StrictQueryInt, Query(ge=1, le=200)] = 50,
        offset: Annotated[_StrictQueryInt, Query(ge=0)] = 0,
        order: str = Query(default="asc", pattern="^(asc|desc)$"),
        q: str = Query(default="", max_length=100),
        status: Literal["active", "upcoming", "past"] | None = Query(default=None),
        today: Annotated[_StrictTodayQuery, Query()] = None,
    ) -> dict[str, Any]:
        """列出历史行程（默认记录顺序，支持分页；附带日期重叠信息）。

        ``order=desc`` 返回从最新记录开始的顺序，供记忆面板展示「最近 N 条」；
        ``q`` 按路线 / 日期 / 目的过滤（与面板、CLI ``trips --query`` 同一
        口径：按空白拆词，全部词出现在五字段拼接文本中即命中，词序无关），
        ``status`` 按面板状态徽标过滤（active / upcoming / past ↔
        进行中 / 即将出行 / 已结束），日期重叠仍按完整历史计算。``today``
        为面板上报的浏览器本地日期（与徽标同一函数），缺省用服务器本地
        日期（CLI / 旧客户端不变）。
        """
        response.headers.update(_enforce_read_rate_limit(state, request))
        # strict：列表与 /api/status、导出 / 日历 / 去重、CLI 统一口径——
        # PostgreSQL 已配置但故障时回退 JSON 会展示陈旧 / 缺失的行程，
        # 与同屏的状态、导出结果不一致；改为可重试的 503（前端保留旧列表）
        store = _open_long_term(user_id, strict=True)
        try:
            all_trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("列出历史行程失败: %s", redact_paths(exc))
            raise _storage_failure("读取行程失败", exc) from exc
        finally:
            _close_long_term(store)
        trips = _filter_trips_by_query(all_trips, q)
        trips = _filter_trips_by_status(trips, status, today)
        status_label = ""
        if status is not None:
            status_label = {
                "active": "进行中",
                "upcoming": "即将出行",
                "past": "已结束",
            }[status]
        total = len(trips)
        # order=desc 承诺「新→旧」：按出发日期排序而不是插入序倒排，
        # 备份恢复追加的旧行程不能排到真实近期行程之前
        ordered = (
            sorted(trips, key=trip_sort_key, reverse=True)
            if order == "desc"
            else trips
        )
        page = ordered[offset : offset + limit]
        # 页面冲突要按完整历史计算：区间表按完整历史建一次，当前页复用
        trip_intervals = {
            id(trip): _trip_interval(trip)
            for trip in all_trips
            if isinstance(trip, dict)
        }
        return _json_safe_value(
            {
                "trips": _aware_trip_views(
                    _trips_with_conflicts(
                        page, all_trips, intervals=trip_intervals
                    )
                ),
                "total": total,
                "offset": offset,
                "limit": limit,
                "order": order,
                "query": q.strip(),
                "status": status_label,
            }
        )

    @app.post("/api/trips", status_code=201)
    def create_trip(
        request: Request, payload: TripPayload
    ) -> dict[str, Any]:
        """手动添加一条行程（同路线 + 同起止日期自动去重）。"""
        _enforce_write_rate_limit(state, request)
        try:
            start = datetime.strptime(payload.start_date, "%Y-%m-%d")
            end = (
                datetime.strptime(payload.end_date, "%Y-%m-%d")
                if payload.end_date
                else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日期格式应为 YYYY-MM-DD") from exc
        if end is not None and end < start:
            raise HTTPException(status_code=422, detail="结束日期不能早于出发日期")

        # strict：PostgreSQL 故障期间不能把新增行程静默写进回退 JSON
        # （恢复后读 PG，行程「凭空消失」，与导入 / 删除的严格语义一致）
        store = _open_long_term(payload.user_id, strict=True)
        conflicts: list[dict[str, Any]] = []
        trip_id: str | None = None
        try:
            before_trips = store.get_trip_history(limit=None)
            # 未显式提供目的时才套默认值：命中既有行程（同路线 + 同起止
            # 日期）时不能把用户改过的目的重置成「出差」——CLI trip-add 与
            # 对话编排在未提供目的时都不写 purpose 键。预判仅用于选默认值，
            # 真正的去重在存储写锁内原子完成（竞态最坏退化为旧行为）
            record: dict[str, Any] = {
                "origin": payload.origin,
                "destination": payload.destination,
                "start_date": payload.start_date,
                "end_date": payload.end_date,
            }
            purpose = payload.purpose or None
            if purpose:
                record["purpose"] = purpose
            # 不在锁外按「存量 >= 上限」预检：存储写锁内只拦「恰好在上限、
            # 本次确属新增」的写入（同身份重复提交按更新放行；已越限的
            # 历史账号继续可用），预检会把可去重更新误拒且与写层结论分叉
            created_flag: list[bool] = []
            trip_id = store.save_trip_history(
                record,
                # 上限在存储写锁内复核：上面的长度预检挡不住并发创建，
                # 越限后 /api/export 会因条数上限永久 413
                max_total=MAX_TRIP_ENTRIES,
                # 写锁内确定的「新增 / 更新」：锁外按长度差判断会被窗口
                # 内其它请求的增删污染，误报已添加 / 已更新
                created_out=created_flag,
                # 默认目的只在写锁内确认新增时补：锁外按陈旧快照预判
                # 会把并发期间用户刚设置的 purpose 覆盖成「出差」
                default_new_purpose="出差",
            )
            trips = store.get_trip_history(limit=None)
            created = (
                created_flag[0]
                if created_flag
                else len(trips) > len(before_trips)
            )
            # 行程已写入：长期总结可能缓存了旧行程集合（冷却期不再校验
            # 窗口指纹），失效必须覆盖后面「读取失败」的早退路径
            _invalidate_trip_summaries(payload.user_id)
            # 按「id + 关键字段」定位本次保存的那条并按身份排除：历史里存在
            # 重复 trip_id 时，按 id 整条排除会连带隐藏其它行程的真实重叠
            saved_record = _find_saved_trip(
                trips,
                trip_id,
                {
                    "start_date": payload.start_date,
                    "end_date": payload.end_date,
                    "destination": payload.destination.strip(),
                    "origin": payload.origin.strip(),
                },
            )
            conflicts = _trip_conflicts(
                trips,
                start,
                end or start,
                exclude_id=trip_id,
                exclude_trip=saved_record,
            )
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
            # 写入已提交后的重读失败不能报成 503：用户重试会重复新增
            # （与 CLI trip-add 的「保存失败 / 读取失败」区分同一口径）
            if trip_id is None:
                logger.warning(
                    "添加行程失败（%s，%s）: %s",
                    payload.user_id,
                    _request_id(request),
                    redact_paths(exc),
                )
                raise _storage_failure("添加行程失败", exc) from exc
            logger.warning(
                "添加行程后读取失败（%s，%s）: %s",
                payload.user_id,
                _request_id(request),
                redact_paths(exc),
            )
            return _json_safe_value(
                {
                    "trip_id": trip_id,
                    "saved": True,
                    "created": created_flag[0] if created_flag else None,
                    "conflicts": [],
                    "warning": "行程已保存，但暂时无法读取以检查日期重叠",
                }
            )
        finally:
            _close_long_term(store)
        # 历史行程字段可能是备份恢复带入的脏数据（孤立代理项等）：
        # 不做 safe 转换会让 pydantic 序列化在写入生效后 500
        return _json_safe_value(
            {
                "trip_id": trip_id,
                "saved": True,
                "created": created,
                "conflicts": _aware_trip_views(conflicts),
            }
        )

    @app.post("/api/trips/import")
    def import_trips_endpoint(
        payload: TripImportPayload,
        request: Request,
        response: Response,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        dry_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        """从 CSV / iCalendar 文本导入行程（与 CLI ``trips-import`` 同语义）。

        解析与批量写入在导入专用执行器里执行（单 worker + 背压），批量
        保存是 O(N²) 且持用户锁：不能占用共享线程池，也不能并发跑多份。
        """
        # 与 /api/import 同口径：非法 user_id 在占导入槽 / 执行器排队之前
        # 就 422，而不是进 work() 后才经 _open_long_term 拒绝
        _require_valid_web_user_id(user_id)
        response.headers.update(_enforce_import_rate_limit(state, request))
        # 同一来源的并发导入上限为 1：两个慢速上传就能占满全局槽位到读体
        # 超时，期间所有用户的导入都 503
        import_client = _rate_identity(_client_host(request))
        if not state.try_begin_import(import_client):
            # 同来源并发上限拒绝是零成本（未做任何导入）：归还导入额度
            _refund_import_rate_limit(state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "该来源已有导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Retry-After": "5"},
            )
        if not state.import_queue_slots.acquire(blocking=False):
            state.end_import(import_client)
            # 全局槽位已满同样零成本：归还导入额度（与上面同口径）
            _refund_import_rate_limit(state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "已有导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Retry-After": "5"},
            )
        try:

            def work() -> dict[str, Any]:
                # 与备份恢复一致：配置了 PostgreSQL 但不可用时拒绝写入回退的
                # JSON 库，否则导入「成功」的数据在恢复后凭空消失
                store = _open_long_term(user_id, strict=True)
                try:
                    return import_trips_from_text(
                        store,
                        payload.content,
                        dry_run=dry_run,
                        user_tz=payload.timezone,
                    )
                finally:
                    _close_long_term(store)

            try:
                result = state.import_executor.submit(work).result()
            except HTTPException:
                # _open_long_term(strict=True) 的 503（存储暂时不可用）原样
                # 上抛，不能再包一层「导入行程失败」把状态 / 文案改掉
                raise
            except AccountCapacityError as exc:
                # 导入后总数越限与实时新增同口径：409（先清理再重试），
                # 不能混进 400 的「请求内容非法」分类
                raise _capacity_conflict(exc) from exc
            except ImportVolumeError as exc:
                # 导入后导出体积越限（会把账号推过 50MB 备份上限）：
                # ImportVolumeError 是 ValueError 子类，必须排在 400 之前
                raise HTTPException(status_code=413, detail=str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except PartialImportError as exc:
                # 部分行已提交：与 CLI trips-import 同口径如实报告，
                # 重试按同路线+同日期去重、可安全重跑（不回显底层文本）
                # 已提交的行程同样要让长期总结失效
                if not dry_run and (exc.created or exc.updated):
                    _invalidate_trip_summaries(user_id)
                logger.warning(
                    "导入行程部分完成: 已提交 %s 新增 / %s 更新",
                    exc.created,
                    exc.updated,
                )
                raise HTTPException(
                    status_code=503,
                    detail=(
                        f"导入部分失败：已提交 {exc.created} 条新增、"
                        f"{exc.updated} 条更新；重试会按同路线同日期去重，"
                        "可安全重跑"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                    headers=_partial_headers(
                        created=exc.created, updated=exc.updated
                    ),
                ) from exc
            except MemoryPersistenceError as exc:
                # 与 /api/import 同口径：保留「另一个导入正在进行」等用户能
                # 行动的原因（_import_exclusion 6 秒锁超时 / PG advisory 锁
                # 冲突），不能吞成通用「导入行程失败，请稍后再试」；503 带
                # Retry-After 与其它导入忙路径一致
                logger.warning("导入行程失败: %s", redact_paths(exc))
                status = _persistence_failure_status(exc)
                raise HTTPException(
                    status_code=status,
                    detail=_persistence_failure_detail(
                        exc, _request_id(request)
                    ),
                    headers={"Retry-After": "5"} if status == 503 else None,
                ) from exc
            except Exception as exc:  # noqa: BLE001 - 读取 / 写入失败统一提示
                logger.warning("导入行程失败: %s", redact_paths(exc))
                raise _storage_failure("导入行程失败", exc) from exc
        finally:
            state.import_queue_slots.release()
            state.end_import(import_client)
        if not dry_run and result.get("rows"):
            # 非 dry_run 真正写入了行程：长期总结的冷却期缓存同样要失效
            _invalidate_trip_summaries(user_id)
        if not result["rows"]:
            # CSV 标「第N行」（物理行号）、ICS 标「事件N」（事件序号）：
            # 与 CLI / 前端共用同一 helper，不能让 ICS 的错误丢掉序号
            reasons = "；".join(
                (
                    f"{label}：{item['reason']}"
                    if (
                        label := trip_skip_label(
                            item.get("line", 0), result["format"]
                        )
                    )
                    else str(item["reason"])
                )
                for item in result["skipped"][:5]
            )
            raise HTTPException(
                status_code=400,
                detail=f"没有可导入的行程{f'（{reasons}）' if reasons else ''}",
            )
        return result

    @app.put("/api/trips/{trip_id}")
    def update_trip(
        request: Request,
        payload: TripUpdatePayload,
        trip_id: str = ApiPath(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """更新一条行程（仅修改提供的字段；与其它行程重复时返回 409）。"""
        _enforce_write_rate_limit(state, request)
        fields = payload.model_dump(exclude_unset=True)
        fields.pop("user_id", None)
        if not fields:
            raise HTTPException(status_code=400, detail="没有需要更新的字段")
        if "destination" in fields and not fields["destination"]:
            raise HTTPException(status_code=422, detail="目的地不能为空")
        if "start_date" in fields and not fields["start_date"]:
            raise HTTPException(status_code=422, detail="出发日期不能为空")

        # strict：同 create_trip，编辑不能写进回退 JSON 后静默消失
        store = _open_long_term(payload.user_id, strict=True)
        conflicts: list[dict[str, Any]] = []
        try:
            trips = store.get_trip_history(limit=None)
            if _ambiguous_trip_id(trips, trip_id):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "该 trip_id 对应多条行程，请先运行 "
                        f"{_cli_command_prefix()} trips-dedupe 清理"
                    ),
                )
            current = next(
                (trip for trip in trips if str(trip.get("trip_id")) == trip_id),
                None,
            )
            if current is None:
                raise HTTPException(status_code=404, detail="行程不存在")

            merged = {**current, **fields}
            for key in ("start_date", "end_date"):
                value = fields.get(key)
                if value:
                    try:
                        datetime.strptime(value, "%Y-%m-%d")
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=422, detail="日期格式应为 YYYY-MM-DD"
                        ) from exc

            # 两个日期独立解析：返程日期非法（历史脏数据）时不能把已解析
            # 的出发日期一并置空——否则响应里的 conflicts 被静默清空
            start = None
            end = None
            if merged.get("start_date"):
                try:
                    # 存量未补零日期（2026-1-5）先归一：否则仅改其它字段时
                    # conflicts 恒空、补填返程日期被误拒「先设置出发日期」
                    start = datetime.strptime(
                        normalize_identity_date(merged["start_date"]),
                        "%Y-%m-%d",
                    )
                except ValueError:
                    start = None
            if merged.get("end_date"):
                try:
                    end = datetime.strptime(
                        normalize_identity_date(merged["end_date"]), "%Y-%m-%d"
                    )
                except ValueError:
                    end = None
            if fields.get("end_date") and start is None:
                raise HTTPException(status_code=422, detail="填写返程日期前请先设置出发日期")
            # 倒置复核只针对本次请求提交的日期：备份恢复会保真保留倒置的
            # 存量日期（见 user_import「按原样保留」），只改目的 / 出发地等
            # 无关字段不应被存量脏日期挡住（与存储层「脏日期不参与」同口径）
            if (
                ("start_date" in fields or "end_date" in fields)
                and start is not None
                and end is not None
                and end < start
            ):
                raise HTTPException(status_code=422, detail="结束日期不能早于出发日期")

            try:
                updated = store.update_trip(trip_id, fields)
            except ValueError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not updated:
                raise HTTPException(status_code=404, detail="行程不存在")
            # 已写入：后面「读取失败」早退前也要失效旧行程摘要
            _invalidate_trip_summaries(payload.user_id)

            try:
                trips = store.get_trip_history(limit=None)
            except Exception as exc:  # noqa: BLE001 - 已提交后的读取失败
                logger.warning("更新行程后读取失败: %s", redact_paths(exc))
                return _json_safe_value(
                    {
                        "trip_id": trip_id,
                        "saved": True,
                        "trip": _aware_trip_view({"trip_id": trip_id, **merged}),
                        "conflicts": [],
                        "warning": "行程已保存，但暂时无法读取以检查日期重叠",
                    }
                )
            saved = next(
                (trip for trip in trips if str(trip.get("trip_id")) == trip_id),
                {"trip_id": trip_id, **merged},
            )
            if start is not None:
                conflicts = _trip_conflicts(
                    trips, start, end or start, exclude_id=trip_id
                )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - 写入失败统一提示
            logger.warning("更新行程失败: %s", redact_paths(exc))
            raise _storage_failure("更新行程失败", exc) from exc
        finally:
            _close_long_term(store)
        return _json_safe_value(
            {
                "trip_id": trip_id,
                "saved": True,
                "trip": _aware_trip_view(saved),
                "conflicts": _aware_trip_views(conflicts),
            }
        )

    @app.get("/api/trips/calendar", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard()
    def export_trips_calendar(
        request: Request,
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> Response:
        """导出全部历史行程为一个 iCalendar 文件。"""
        rate_headers = _enforce_read_rate_limit(state, request)
        entry_epoch = _export_start_epoch(request, user_id)
        # strict：PostgreSQL 故障期不能把回退 JSON（可能为空 / 陈旧）当作
        # 成功数据返回 200 空日历（README 与 /api/trips/export 同口径）
        store = _open_long_term(user_id, strict=True)
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("导出行程日历失败: %s", redact_paths(exc))
            raise _storage_failure("导出失败", exc) from exc
        finally:
            _close_long_term(store)
        # 读完再确认：读取期间才开始（或已结束）的恢复同样让本次导出作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        content = render_trips_ics(trips, user_id)
        ics_events = count_ics_events(content)
        # 未生成事件的行程分两类：出发日期真缺失 / 存在但无法解析（备份
        # 恢复保真的 2026-02-30 之类），前端提示必须区分——既有的
        # Skipped 头只统计真缺失，新增 Bad-Start 头承载后者
        unexported = max(0, len(trips) - ics_events)
        bad_start = sum(
            1 for trip in trips if trip_ics_start_unparsable(trip)
        )
        skipped = max(0, unexported - bad_start)
        # 返程日期无法解析 / 早于出发时事件按单日导出（日历里少几天）：
        # 与 CLI 同一计数口径，经响应头告知面板，不能再静默截断
        truncated_end = sum(
            1 for trip in trips if trip_ics_end_unparsable(trip)
        )
        inverted_end = sum(
            1 for trip in trips if trip_ics_end_before_start(trip)
        )
        # 历史重复行程按旧公式得到同一 UID，客户端按同事件合并会丢一条：
        # 只告警、不改导出字节（去重等价于 trips-dedupe，由用户显式执行）
        duplicate_uids = duplicate_ics_uids(content)
        # 回导自检：用真实导入解析器复核渲染结果（字段超长等会被导入端
        # 拒绝），与 CLI trips-export 的告警同源
        unimportable, _ = trip_export_roundtrip_problems(content, is_ics=True)
        # 导出按合法数据渲染、不受导入上限约束：超过时导出仍成功，但回导
        # 会被整份拒绝——响应头告知面板（"" 时省略；rows 覆盖 5000 条上限）。
        # ICS 导入按解析后的事件行计（无/非法出发日期的行程不生成 VEVENT），
        # 与 CLI trips-export --ics 同口径；按条数判会对同一份可回导文件
        # 报假阳性
        export_limit = trip_export_import_limit(content, rows=ics_events)
        safe_user = _safe_filename(user_id, "user")
        return Response(
            content=content,
            media_type="text/calendar; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="aligo_{safe_user}_trips.ics"'
                ),
                "X-Aligo-Export-Skipped": str(skipped),
                "X-Aligo-Export-Bad-Start": str(bad_start),
                "X-Aligo-Export-Inverted-End": str(inverted_end),
                "X-Aligo-Export-Duplicate-Uid": str(duplicate_uids),
                "X-Aligo-Export-Truncated-End": str(truncated_end),
                "X-Aligo-Export-Unimportable": str(unimportable),
                **(
                    {"X-Aligo-Export-Over-Limit": export_limit}
                    if export_limit
                    else {}
                ),
                **rate_headers,
            },
        )

    @app.get("/api/trips/export", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard()
    def export_trips_file(
        request: Request,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        q: str = Query(default="", max_length=100),
        status: Literal["active", "upcoming", "past"] | None = Query(default=None),
        today: Annotated[_StrictTodayQuery, Query()] = None,
        format: Literal["csv", "html", "ics"] = Query(default="csv"),
    ) -> Response:
        """导出历史行程为 CSV（UTF-8 BOM）/ HTML 台账 / iCalendar 合集。

        ``q`` / ``status`` 与列表接口同一口径过滤后再导出（与面板筛选、
        CLI ``trips-export --status`` 保持一致）；``today`` 为面板上报的
        浏览器本地日期（与状态徽标同口径，缺省用服务器本地日期）；
        ``format=html`` 与 CLI ``trips-export --html``、``format=ics`` 与
        CLI ``trips-export --ics`` 同一渲染口径（ics 缺少出发日期的行程
        按既有语义跳过）。
        """
        rate_headers = _enforce_read_rate_limit(state, request)
        entry_epoch = _export_start_epoch(request, user_id)
        # strict：PostgreSQL 故障期不能把回退 JSON（可能为空 / 陈旧）当作
        # 成功导出（静默产出空台账），与去重 / 写入的降级语义一致
        store = _open_long_term(user_id, strict=True)
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("导出行程失败: %s", redact_paths(exc))
            raise _storage_failure("导出失败", exc) from exc
        finally:
            _close_long_term(store)
        # 读完再确认：读取期间才开始（或已结束）的恢复同样让本次导出作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        filtered = _filter_trips_by_status(
            _filter_trips_by_query(trips, q), status, today
        )
        safe_user = _safe_filename(user_id, "user")
        if format == "ics":
            # 与 CLI `trips-export --ics` 同一渲染：过滤后的行程合成一个
            # VCALENDAR（/api/trips/calendar 保留为不带筛选的旧入口）
            content = render_trips_ics(filtered, user_id)
            ics_events = count_ics_events(content)
            unexported = max(0, len(filtered) - ics_events)
            bad_start = sum(
                1 for trip in filtered if trip_ics_start_unparsable(trip)
            )
            skipped = max(0, unexported - bad_start)
            truncated_end = sum(
                1 for trip in filtered if trip_ics_end_unparsable(trip)
            )
            inverted_end = sum(
                1 for trip in filtered if trip_ics_end_before_start(trip)
            )
            duplicate_uids = duplicate_ics_uids(content)
            unimportable, _ = trip_export_roundtrip_problems(
                content, is_ics=True
            )
            export_limit = trip_export_import_limit(
                content, rows=ics_events
            )
            return Response(
                content=content,
                media_type="text/calendar; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="aligo_{safe_user}_trips.ics"'
                    ),
                    "X-Aligo-Export-Skipped": str(skipped),
                    "X-Aligo-Export-Bad-Start": str(bad_start),
                    "X-Aligo-Export-Inverted-End": str(inverted_end),
                    "X-Aligo-Export-Duplicate-Uid": str(duplicate_uids),
                    "X-Aligo-Export-Truncated-End": str(truncated_end),
                    "X-Aligo-Export-Unimportable": str(unimportable),
                    **(
                        {"X-Aligo-Export-Over-Limit": export_limit}
                        if export_limit
                        else {}
                    ),
                    **rate_headers,
                },
            )
        if format == "html":
            return Response(
                content=render_trips_html(filtered, user_id),
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="aligo_{safe_user}_trips.html"'
                    ),
                    **rate_headers,
                },
            )
        content = render_trips_csv(filtered)
        # 与 CLI trips-export 同一回导自检：日期非法 / 倒置、字段超长的行
        # 导入时会被整行拒绝，导出侧必须提前暴露（只读解析，不改导出字节）
        unimportable, _ = trip_export_roundtrip_problems(content, is_ics=False)
        export_limit = trip_export_import_limit(content, rows=len(filtered))
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="aligo_{safe_user}_trips.csv"'
                ),
                "X-Aligo-Export-Unimportable": str(unimportable),
                **(
                    {"X-Aligo-Export-Over-Limit": export_limit}
                    if export_limit
                    else {}
                ),
                **rate_headers,
            },
        )

    @app.post("/api/trips/dedupe")
    async def dedupe_trips_endpoint(
        payload: TripDedupePayload, request: Request, response: Response
    ) -> dict[str, Any]:
        """清理重复行程（与 CLI ``trips-dedupe`` 同语义）。

        同路线 + 同起止日期视为重复，保留最早一条；``dry_run`` 只返回
        将删除的条目。判定 / 复核 / 删除与 CLI 共用 ``utils.trip_dedupe``，
        两条入口不会漂移。破坏性操作走 strict 打开：PostgreSQL 配置了但
        不可用时 503，不在回退 JSON 上「清理成功」；全量扫描按读取限流桶
        限速（与列表 / 导出同额度），真实删除（``dry_run=False``）另按
        写桶约束——它与其它写接口一样会整段重写行程。

        整个「计划 + 执行」持用户锁：并发的两个去重请求（双标签页 / 超时
        重试）不能各自基于同一快照各删一次（同 id 副本会被删光）。
        """
        user_id = payload.user_id
        dry_run = payload.dry_run
        # async 端点：Redis 限流（eval）是阻塞网络 I/O，必须走线程池——
        # 裸调用会在 Redis 慢 / 黑洞时占住事件循环，冻结所有请求与 SSE 心跳
        if not dry_run:
            # 真实去重会批量删除行程（破坏性写）：同样受写桶约束；dry_run
            # 只做全量扫描，按读桶限速即可。先查写桶再查读桶：被写限拒绝
            # 的请求不消耗读额度
            await asyncio.to_thread(_enforce_write_rate_limit, state, request)
        try:
            response.headers.update(
                await asyncio.to_thread(
                    _enforce_read_rate_limit, state, request
                )
            )
        except HTTPException:
            # 读桶拒绝发生在任何计划 / 删除工作之前：归还刚记的写桶，与
            # 写桶拒绝不消耗读桶、取锁失败回退额度同口径（dry_run 未记
            # 写桶，不退还）
            if not dry_run:
                await asyncio.to_thread(
                    _refund_write_rate_limit, state, request
                )
            raise

        def _run() -> dict[str, Any]:
            store = _open_long_term(user_id, strict=True)
            try:
                try:
                    plan = plan_trip_dedupe(store)
                except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
                    logger.warning("读取行程失败（去重，%s）: %s", user_id, redact_paths(exc))
                    raise _storage_failure("读取行程失败", exc) from exc
                if dry_run:
                    return _json_safe_value(
                        {
                            "user_id": user_id,
                            "dry_run": True,
                            "total_trips": plan["total_trips"],
                            "would_remove": len(plan["duplicates"]),
                            "duplicates": plan["duplicates"],
                            "ambiguous_ids": plan["ambiguous_ids"],
                            "removed": 0,
                        }
                    )
                removed, failure = apply_trip_dedupe(
                    store, plan["duplicate_entries"], plan.get("verify")
                )
                if removed:
                    # 成功或部分删除都已改变行程集合：长期总结冷却期缓存
                    # 不能再回放含重复行程的旧文本
                    _invalidate_trip_summaries(user_id)
                if failure is not None:
                    # 部分删除已生效：如实报告已删除数，重试可继续清理剩余。
                    # 底层失败文本可能含 SQL 语句 / 表名，与 _storage_failure
                    # 同口径只进日志，不回显给客户端
                    logger.warning(
                        "行程去重部分失败（%s，已删除 %d 条）：%s",
                        user_id,
                        removed,
                        redact_paths(failure),
                    )
                    raise HTTPException(
                        status_code=503,
                        detail=f"删除过程中失败，已删除 {removed} 条，可重试",
                        headers=_partial_headers(removed=removed),
                    )
                return _json_safe_value(
                    {
                        "user_id": user_id,
                        "dry_run": False,
                        "total_trips": plan["total_trips"],
                        "removed": removed,
                        "duplicates": plan["duplicates"],
                        "ambiguous_ids": plan["ambiguous_ids"],
                    }
                )
            finally:
                _close_long_term(store)

        # 长回合期间有界等待用户锁：超时明确 503，不让写请求无上限挂起
        async def _refund_on_lock_failure() -> None:
            # 取锁失败没有任何计划 / 删除工作：归还本次已扣的写桶（仅真实
            # 删除扣过）与读桶额度，重试不会耗尽共享桶
            if not dry_run:
                await asyncio.to_thread(
                    _refund_write_rate_limit, state, request
                )
            await asyncio.to_thread(_refund_read_rate_limit, state, request)

        async with _bounded_user_lock(
            request,
            state.lock_for(user_id),
            _request_id(request),
            timeout=10.0,
            user_id=user_id,
            on_acquire_failure=_refund_on_lock_failure,
        ):
            return await asyncio.to_thread(_run)

    @app.get("/api/trips/{trip_id}/calendar", dependencies=[Depends(_cross_site_side_effect)])
    def export_trip_calendar(
        request: Request,
        trip_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> Response:
        """导出一条行程为 iCalendar（.ics）全天事件。"""
        rate_headers = _enforce_read_rate_limit(state, request)
        # strict：PG 故障期不能把回退 JSON 当作「行程不存在」返回 404
        store = _open_long_term(user_id, strict=True)
        try:
            trips = store.get_trip_history(limit=None)
        except Exception as exc:  # noqa: BLE001 - 读取失败统一提示
            logger.warning("导出行程日历失败（%s）：%s", trip_id, redact_paths(exc))
            raise _storage_failure("导出失败", exc) from exc
        finally:
            _close_long_term(store)
        if _ambiguous_trip_id(trips, trip_id):
            raise HTTPException(
                status_code=409,
                detail=(
                    "该 trip_id 对应多条行程，请先运行 "
                    f"{_cli_command_prefix()} trips-dedupe 清理"
                ),
            )
        trip = next(
            (item for item in trips if str(item.get("trip_id")) == trip_id),
            None,
        )
        if trip is None:
            raise HTTPException(status_code=404, detail="行程不存在")
        content = render_trip_ics(trip, user_id)
        if content is None:
            # 区分「日期没填」与「填了但无法解析」（备份恢复保真的
            # 2026-02-30 之类），提示才可操作
            if trip_ics_start_unparsable(trip):
                raise HTTPException(
                    status_code=400,
                    detail="该行程的出发日期无法解析，无法生成日历",
                )
            raise HTTPException(
                status_code=400, detail="该行程缺少出发日期，无法生成日历"
            )
        # 与批量导出同一契约：返程日期无法解析 / 早于出发按单日导出、
        # 回导不可用的数据都以响应头告知（单条事件的计数只有 0 / 1）
        truncated_end = 1 if trip_ics_end_unparsable(trip) else 0
        inverted_end = 1 if trip_ics_end_before_start(trip) else 0
        unimportable, _ = trip_export_roundtrip_problems(content, is_ics=True)
        safe_user = _safe_filename(user_id, "user")
        return Response(
            content=content,
            media_type="text/calendar; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="aligo_{safe_user}_'
                    f'{_safe_filename(trip_id, "trip")}.ics"'
                ),
                "X-Aligo-Export-Inverted-End": str(inverted_end),
                "X-Aligo-Export-Truncated-End": str(truncated_end),
                "X-Aligo-Export-Unimportable": str(unimportable),
                **rate_headers,
            },
        )

    @app.delete("/api/trips/{trip_id}")
    async def delete_trip(
        request: Request,
        trip_id: str = ApiPath(..., pattern=_ID_PATTERN),
        user_id: str = Query(..., pattern=_ID_PATTERN),
    ) -> dict[str, Any]:
        """删除一条历史行程（清理误记录）。

        与删除会话 / 偏好同口径持每用户锁：回合结束时的
        ``save_trip_history`` 也在该锁内执行，删除不能再与它交错——否则
        被删行程会被晚到的落库以同路线 + 同起止日期的身份重建。
        """
        await asyncio.to_thread(_enforce_write_rate_limit, state, request)

        def _run_delete() -> bool:
            # 破坏性操作：PostgreSQL 不可用时不能静默作用在回退 JSON 上
            # （恢复后行程会「复活」），strict 打开会返回 503
            store = _open_long_term(user_id, strict=True)
            try:
                trips = store.get_trip_history(limit=None)
                if _ambiguous_trip_id(trips, trip_id):
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "该 trip_id 对应多条行程，请先运行 "
                            f"{_cli_command_prefix()} trips-dedupe 清理"
                        ),
                    )
                return bool(store.delete_trip(trip_id))
            except HTTPException:
                raise
            except Exception as exc:  # noqa: BLE001 - 存储写入失败要显式返回 503
                logger.warning("删除行程失败: %s", redact_paths(exc))
                raise _storage_failure("删除失败", exc) from exc
            finally:
                _close_long_term(store)

        lock = state.lock_for(user_id)
        try:
            await asyncio.wait_for(lock.acquire(), timeout=_DELETE_LOCK_TIMEOUT_SEC)
        except (asyncio.TimeoutError, TimeoutError):
            # 取锁失败前没有任何删除 / 存储写入：归还刚扣的写额度
            await asyncio.to_thread(_refund_write_rate_limit, state, request)
            raise HTTPException(
                status_code=409,
                detail=(
                    "该账号正在恢复备份，请稍后再试"
                    if state.is_user_import_active(user_id)
                    or state.is_import_pending(user_id)
                    else "回答正在生成，请稍后再试"
                ),
            ) from None
        try:
            removed = await asyncio.to_thread(_run_delete)
            if not removed:
                raise HTTPException(status_code=404, detail="行程不存在")
            # 摘要冷却期可能继续注入已删行程：与删除会话同口径失效
            await asyncio.to_thread(_invalidate_trip_summaries, user_id)
        finally:
            lock.release()
        return {"trip_id": trip_id, "deleted": True}

    @app.get("/api/export", dependencies=[Depends(_cross_site_side_effect)])
    @_export_guard()
    def export(
        request: Request,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        format: Literal["json", "md"] = Query(default="json"),
        with_knowledge: bool = Query(default=False),
    ) -> Response:
        """导出用户数据（JSON 备份或 Markdown 摘要）。

        ``with_knowledge=1``（仅 JSON）把全局知识库片段一并写入备份的
        ``knowledge`` 字段（与 CLI ``user-export --with-knowledge`` 同一
        字段），可由 ``/api/import`` 一体化恢复；``format=md`` 忽略该参数。
        仅知识轴超限（或分片计划暂无法核对）且用户数据本身仍可导出时，
        备份省略 ``knowledge`` 段继续返回 200，响应头
        ``X-Knowledge-Omitted`` 给出原因（``over-limit`` / ``planning-failed``）；
        用户数据轴超限仍返回 413。``with_knowledge`` 会整库扫描知识片段，
        因此同时占用知识库桶（先查 KB 桶再查读桶：被 KB 额度拒绝的请求
        不消耗读额度，避免连带锁死同 IP 的面板读）。
        """
        kb_headers: dict[str, str] | None = None
        if with_knowledge and format == "json":
            kb_headers = _enforce_kb_rate_limit(state, request, "知识库导出操作")
        try:
            rate_headers = _enforce_read_rate_limit(state, request)
        except HTTPException:
            # 读桶拒绝发生在任何导出工作之前：归还刚记的知识库额度，
            # 与 /api/trips/dedupe 的「被另一个桶 429 不消耗本桶」同口径
            if kb_headers is not None:
                _refund_kb_rate_limit(state, request)
            raise
        if kb_headers is not None:
            rate_headers = _tighter_rate_headers(rate_headers, kb_headers)
        entry_epoch = _export_start_epoch(request, user_id)
        if format == "json":
            _reject_oversized_json_export(user_id)
        data = _load_user_data(
            user_id, strict=True, oversized_export_guard=(format == "json")
        )
        # 读完再确认：读取期间才开始（或已结束）的恢复同样让本次导出作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        safe_user = _safe_filename(user_id)
        if format == "md":
            # md 摘要只读偏好 / 行程 / 统计 / 标题等小字段，不输出任何消息
            # 正文：对着整份历史跑 sanitize_backup_data（深拷贝 + 逐条助手
            # JSON 重编码）对输出来说几乎全是无用功（60k 消息实测约 0.7s
            # 与一份约 30MB 的清洗副本）。只清洗实际读取的字段，最后对
            # 生成的 Markdown 兜底一次 NUL / 孤立代理项。
            from utils.json_safe import sanitize_json

            md_data = dict(data)
            for key in (
                "preferences",
                "trip_history",
                "session_titles",
                "archived_sessions",
                "statistics",
            ):
                if key in data:
                    md_data[key] = sanitize_json(
                        data.get(key), strip_nuls=True
                    )
            markdown = sanitize_json(
                _user_data_markdown(user_id, md_data), strip_nuls=True
            )
            return Response(
                content=markdown,
                media_type="text/markdown; charset=utf-8",
                headers={
                    "Content-Disposition": f'attachment; filename="aligo_{safe_user}.md"',
                    **rate_headers,
                },
            )
        from utils.exporter import sanitize_backup_data

        # 与 CLI user-export 同一清洗：助手 JSON 文本里的 NaN / 消息里的
        # NUL 若不处理，备份能导出却会在 /api/import 恢复时被整条拒绝
        data = sanitize_backup_data(data)
        # 偏好可见口径与面板 / JSON 后端加载清洗一致：PostgreSQL 后端不做
        # 加载期清洗，历史脏行（不可寻址键 / 空值）若进入备份，会让导入端
        # 的类型计数自检把本可恢复的账号判成 413
        raw_preferences = data.get("preferences")
        if isinstance(raw_preferences, dict):
            visible_preferences = _visible_preferences(raw_preferences)
            if visible_preferences != raw_preferences:
                data = {**data, "preferences": visible_preferences}

        backup: dict[str, Any] = {
            "version": 1,
            "user_id": user_id,
            "exported_at": datetime.now().isoformat(),
            **data,
        }
        if with_knowledge:
            try:
                backup["knowledge"] = export_documents()
            except FileNotFoundError as exc:
                raise HTTPException(
                    status_code=503,
                    detail=f"知识库导出失败：{exc}（先运行初始化脚本）",
                ) from exc
            except Exception as exc:  # noqa: BLE001 - 导出失败统一提示
                logger.warning("导出知识片段失败: %s", redact_paths(exc))
                raise _storage_failure("知识库导出失败", exc) from exc
        # 知识片段同样是快照：读取期间才开始（或已结束）的恢复整份备份作废
        _reject_export_during_restore(request, user_id, entry_epoch)
        # data 已在前面整份清洗；这里只补知识片段——export_documents 原样
        # 返回库内内容，而再次整份清洗会按账号体积重复深拷贝与助手 JSON
        # 重编码，超限账号在 413 之前的内存放大因此近乎翻倍
        if backup.get("knowledge"):
            backup["knowledge"] = sanitize_backup_data(
                {"knowledge": backup["knowledge"]}
            )["knowledge"]
        knowledge_omitted = ""
        if backup.get("knowledge"):
            # 知识段单独已超过面板导入上限时（知识库可被 CLI kb-import /
            # 知识管理导入推到远超上限），不必先把整份超限备份 indent=2
            # 序列化一遍再发现超限：整串 str + bytes 同时驻留会让单请求
            # 内存逼近 1GB。按逐条紧凑序列化估算下界（不物化大对象），
            # 直接走下面「省略知识段」的同一下游分支
            from utils.user_import import MAX_BACKUP_BYTES

            estimated_knowledge = _estimated_export_bytes(
                backup["knowledge"]
            )
            if estimated_knowledge > MAX_BACKUP_BYTES:
                backup = {
                    key: value
                    for key, value in backup.items()
                    if key != "knowledge"
                }
                knowledge_omitted = "over-limit"
        # 超出导入上限的备份「看起来成功、永远无法恢复」：宁可明确拒绝，
        # 让用户先清理数据（消息 / 行程 / 偏好 / 知识片段的条数与 50 MB 上限）
        from utils.user_import import export_backup_limit_problem

        # 原始备份与「导入空库」的分片计划都要可导入：前者是导入端规划前
        # 的硬上限，后者覆盖长文档重切分后的真实恢复体积
        warnings: dict[str, object] = {}
        knowledge_reasons: dict[str, object] = {}
        # 同一份已清洗备份只序列化一次：字节数直接复用给上限自检，通过后
        # 同一串字节就是响应体。此前自检内部会对整份备份再清洗深拷贝 +
        # 再 indent=2 序列化一遍，37MB 账号要多付一份全量内存与 CPU
        payload_bytes = json.dumps(
            backup, ensure_ascii=False, indent=2
        ).encode("utf-8")
        limit_problem = export_backup_limit_problem(
            backup,
            warning_out=warnings,
            reason_out=knowledge_reasons,
            precomputed_size=len(payload_bytes),
        )
        if limit_problem and "knowledge" in backup:
            # 知识库是全局存量：知识管理导入 / CLI kb-import 不受导出上限
            # 约束，可被推到超出上限，之后所有 with_knowledge 导出都会 413，
            # 用户数据本身却仍可恢复。只让知识轴超限/无法规划时省略知识段
            # （用户数据轴仍超限则保持原拒绝），响应头携带原因提示。
            without_knowledge = {
                key: value for key, value in backup.items() if key != "knowledge"
            }
            fallback_bytes = json.dumps(
                without_knowledge, ensure_ascii=False, indent=2
            ).encode("utf-8")
            if (
                export_backup_limit_problem(
                    without_knowledge, precomputed_size=len(fallback_bytes)
                )
                is None
            ):
                backup = without_knowledge
                payload_bytes = fallback_bytes
                # 原始备份轴失败（行数 / 字节超限）时 reason_out 未回填，
                # 能走到这里说明去掉知识后通过，原因即知识轴超限
                knowledge_omitted = str(
                    knowledge_reasons.get("knowledge") or "over-limit"
                )
                limit_problem = None
        if limit_problem:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"备份超过导入上限：{limit_problem}。"
                    "该文件无法再导入恢复，请先删除部分旧会话 / 行程后重试"
                ),
            )
        # 含知识段的备份单独命名：与面板的备用下载名一致，也避免与普通
        # 备份同名落盘后迁移时选错文件（静默缺失知识段）
        filename = (
            f"aligo_{safe_user}_with_knowledge.json"
            if backup.get("knowledge")
            else f"aligo_{safe_user}.json"
        )
        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            **rate_headers,
        }
        skipped = warnings.get("knowledge_skipped_count")
        if skipped:
            # 文件仍可导出（用户数据可恢复），但部分知识行恢复时会被跳过；
            # 面板 / 脚本可据响应头提示（正文是备份文件，不能混入额外字段）
            headers["X-Knowledge-Skipped"] = str(skipped)
        trips_skipped = warnings.get("trips_skipped_count")
        if trips_skipped:
            # 旧版本落库的无出发日期等行程：能导出但恢复时会被逐条跳过
            headers["X-Trips-Skipped"] = str(trips_skipped)
        preferences_skipped = warnings.get("preferences_skipped_count")
        if preferences_skipped:
            headers["X-Preferences-Skipped"] = str(preferences_skipped)
        if knowledge_omitted:
            # 备份整体不含知识段：恢复仍成功，但知识库需要单独 kb-export。
            # 头值携带原因：over-limit（清理知识库）与 planning-failed
            # （暂无法核对，稍后重试）对用户是不同处置
            headers["X-Knowledge-Omitted"] = knowledge_omitted
        return Response(
            content=payload_bytes,
            media_type="application/json",
            headers=headers,
        )

    @app.post("/api/import")
    async def user_data_import(
        request: Request,
        response: Response,
        user_id: str = Query(..., pattern=_ID_PATTERN),
        dry_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        """从 ``/api/export`` 的 JSON 备份恢复用户数据（面板「恢复备份」）。

        ``dry_run=1`` 只预览将新增 / 更新 / 跳过的数量，不写库（与知识库
        导入预览同一语义）。

        恢复偏好 / 行程 / 聊天消息 / 会话标题与置顶归档；重复导入幂等
        （行程按路线+日期去重、消息按「会话/角色/内容」多重集去重）。
        整个恢复持有该用户锁（与对话 / 删除串行，避免在途回合把删除的会话
        写回或并发导入重复插入）；墓碑期（最近被删除）的会话消息会被跳过，
        恢复不能复活已删除的会话。PostgreSQL 配置但不可用时用 strict 打开
        返回 503——恢复不能写进回退的本地 JSON。
        """
        import asyncio

        from utils.user_import import (
            _enforce_import_limits,
            _require_import_baseline,
            drop_sessions,
            import_user_data,
            knowledge_only_limit_hint,
            merged_backup_limit_problem,
            parse_user_export_data,
            preview_user_import,
        )

        # 破坏性写入接口只接受 application/json：text/plain / 表单属于
        # CORS 简单请求（无预检），任意网页都能跨站提交备份、把会话与行程
        # 写进任意 user_id；JSON 请求会先触发预检，浏览器会拦截跨站写入
        content_type = (
            (request.headers.get("content-type") or "")
            .split(";")[0]
            .strip()
            .lower()
        )
        # 与 FastAPI 的 strict content-type 校验同一口径：接受
        # application/json 与 application/*+json（带参数已剥离），其余
        # （含缺失 / text/plain / 表单）在这一入口统一 415——手动检查早于
        # 64MB 请求体读取，比其它破坏性端点的 422 更明确且能提前断开上传
        is_json_type = content_type == "application/json" or (
            content_type.startswith("application/")
            and content_type.endswith("+json")
        )
        if not is_json_type:
            raise HTTPException(
                status_code=415,
                detail="备份恢复只接受 application/json 请求体",
                # 请求体（可达 64MB）尚未读取：明确关闭连接，让客户端立即停止
                # 上传，而不是在服务端排队等请求体被丢弃
                headers={"Connection": "close"},
            )

        # user_id 强校验（设备保留名 / 字节上限）放到读体、占导入槽与解析
        # 之前：此前要等 _run_import 里 _open_long_term 才 422，非法 ID 也会
        # 先读完 64MB 请求体、占用全局导入槽，与普通对话入口的即时 422 不一致
        _require_valid_web_user_id(user_id)

        # 限流先于解析，而且都走线程池：请求体可达 64MB，Pydantic body 参数
        # 会让 FastAPI 在事件循环上同步 json.loads（实测 64MB 约 3 秒），
        # 所有 SSE 与请求一起停摆；超限的风暴请求也不该先付出解析代价
        try:
            response.headers.update(
                await asyncio.to_thread(
                    _enforce_kb_rate_limit, state, request, "备份恢复操作"
                )
            )
        except HTTPException as exc:
            if exc.status_code == 429:
                # 被限流的客户端仍在向 64MB 上限的接口上传请求体：明确关闭
                # 连接，与 415/503/413/408 的早期拒绝同一约定
                exc.headers = {**(exc.headers or {}), "Connection": "close"}
            raise
        # 排队背压：单 worker + 无界队列会让并发大备份（各 64MB）全部
        # 驻留内存直到 OOM；已有一个导入在跑 / 排队时直接 503，不读请求体
        # 同一来源的并发导入上限为 1：两个慢速上传就能占满两个全局槽位
        # 到读体超时，期间所有用户的导入都 503
        import_client = _rate_identity(_client_host(request))
        if not state.try_begin_import(import_client):
            # 准入失败没有任何恢复工作：归还刚扣的知识库额度，并按可重试
            # 口径给出 Retry-After（与对话忙 503 一致）。Redis 归还是一次
            # 同步网络往返，不能在事件循环线程上执行
            await asyncio.to_thread(_refund_kb_rate_limit, state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "该来源已有导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Connection": "close", "Retry-After": "5"},
            )
        if not state.import_queue_slots.acquire(blocking=False):
            state.end_import(import_client)
            await asyncio.to_thread(_refund_kb_rate_limit, state, request)
            raise HTTPException(
                status_code=503,
                detail=(
                    "已有导入任务在处理，请稍后再试"
                    f"（请求 ID：{_request_id(request)}）"
                ),
                headers={"Connection": "close", "Retry-After": "5"},
            )
        try:
            loop = asyncio.get_running_loop()
            # 备份体积上限与 CLI user-import / 面板一致：请求体允许到 64MB，
            # 但 50–64MB 的备份恢复后会让该用户 /api/export 永久 413。
            # 先按 Content-Length 预检，超限时连请求体都不读取
            # 不再按请求体字节数提前 413：备份对象的上限按导出格式
            # （indent=2、UTF-8 原文）衡量，而客户端可能以 Unicode 转义
            # 发送（requests 默认 ensure_ascii=True，CJK 内容体积翻倍）——
            # 27 MB 的合法备份会得到 57 MB 的请求体并在解析前被误拒。
            # 请求体上限由 64 MB 中间件把关；对象本身是否超限交给解析后
            # 的 sections / merged 体积复核（同一 413 文案）
            try:
                raw_body = await asyncio.wait_for(
                    request.body(), timeout=IMPORT_BODY_READ_TIMEOUT_SEC
                )
            except asyncio.TimeoutError:
                raise HTTPException(
                    status_code=408,
                    detail=(
                        f"读取备份数据超时（{int(IMPORT_BODY_READ_TIMEOUT_SEC)} 秒），"
                        "请重试"
                        f"（请求 ID：{_request_id(request)}）"
                    ),
                    headers={"Connection": "close"},
                ) from None
            # 与 json.loads 同口径识别 BOM 编码：model_validate_json 只接受
            # UTF-8 字节，合法的 UTF-16 / UTF-32 备份（CLI / 第三方工具产物）
            # 此前被当成 Invalid JSON 422；无法解码的非 UTF-8 给出明确的
            # 415，而不是把编码问题伪装成备份内容损坏
            try:
                if raw_body.startswith(
                    (b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")
                ):
                    backup_text = raw_body.decode("utf-32")
                elif raw_body.startswith((b"\xff\xfe", b"\xfe\xff")):
                    backup_text = raw_body.decode("utf-16")
                else:
                    # utf-8-sig 同时剥掉 UTF-8 BOM（与 CLI 的读取口径一致）
                    backup_text = raw_body.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise HTTPException(
                    status_code=415,
                    detail=(
                        "备份恢复只接受 UTF-8 编码的 JSON"
                        "（可另存为 UTF-8 后重试）"
                    ),
                    headers={"Connection": "close"},
                ) from None
            try:
                payload = await loop.run_in_executor(
                    state.import_executor,
                    _parse_user_import_payload,
                    backup_text,
                )
            except _BackupStructureTooLarge as exc:
                # 结构预算内才进入完整解析：提前拒绝退化载荷，与其它
                # 早期拒绝同口径关闭连接，让客户端立即停止上传
                raise HTTPException(
                    status_code=413,
                    detail=str(exc),
                    headers={"Connection": "close"},
                ) from exc
            except ValidationError as exc:
                # 与全局 RequestValidationError 处理器同一口径：input 截断为
                # 200 字符并归一 NaN——手工解析路径直接回显整份 body 会把 64MB
                # 备份放大进 422 响应（内存 / 响应体积双放大），NaN 还会让响应
                # 序列化失败变 500；错误条数同样先切片（见 _bounded_validation_errors）
                validation_errors, _total = _bounded_validation_errors(exc)
                raise HTTPException(
                    status_code=422,
                    detail=_json_safe_value(jsonable_encoder(validation_errors)),
                ) from exc
            # 解析阶段被整组丢弃的残缺知识分片不会进入 import_documents，
            # 其 knowledge_skipped 恒为 0；解析器回填丢弃行数，响应里并入
            # 同一计数（README 承诺这些行「恢复时计入 knowledge_skipped」）
            parse_stats: dict[str, int] = {}
            parse_backup = functools.partial(
                parse_user_export_data, payload.backup, stats_out=parse_stats
            )
            try:
                sections, errors = await loop.run_in_executor(
                    state.import_executor, parse_backup
                )
            except Exception as exc:  # noqa: BLE001 - 边界年份 / 畸形条目等解析异常
                logger.warning("备份解析失败：%s", redact_paths(exc))
                raise HTTPException(
                    status_code=400, detail=f"备份解析失败：{exc}"
                ) from exc
            # 恢复可能持续数十秒：此后不再使用解码文本、校验模型与解析
            # 部分绑定（解析结果 sections 自带容器），及时释放可省约
            # 1.7× 请求体的 str 数据。raw_body 的字节仍被 Starlette 的
            # request._body 引用，del 只缩短本函数帧，不触碰其私有属性
            del backup_text, payload, parse_backup
            if not sections:
                detail = "；".join(errors[:3]) or "没有可恢复的数据"
                raise HTTPException(status_code=400, detail=f"无法恢复：{detail}")
            # 与 CLI user-import 同序：先剔除墓碑期刚删除 / 保留字会话，
            # 再做 50MB 自检——被剔除的消息不能计入体积，否则同一备份在
            # Web 413、CLI 却可恢复。真正剔除放在用户锁内（见下）：DELETE
            # 失败会撤销墓碑，锁外的「查询 → 剔除」窗口里一旦撤销，已从
            # sections 删掉的消息就永远恢复不了，接口却仍报告成功。
            #
            # 墓碑期内的会话刚被删除：跳过其消息与元数据，避免恢复把
            # 已删除的会话重新写回（DELETE 的墓碑只需覆盖这段时间）。
            # 行程里引用的会话同样计入：只有行程、没有消息的保留字会话
            # 也要清掉关联，否则面板里出现一条永远打不开的行程会话链接
            unique_sessions = {
                message["session_id"]
                for message in sections["messages"]
                if message["session_id"]
            } | {
                trip.get("session_id")
                for trip in sections["trips"]
                if trip.get("session_id")
            }
            # 保留字会话（如 export）在 Web 端永远打不开：备份恢复时与墓碑
            # 同一处理，跳过其消息与元数据，避免导入一个无法查看的会话
            reserved_sessions = {
                session_id
                for session_id in unique_sessions
                if session_id in _RESERVED_SESSION_IDS
            }

            # 有界等待用户锁：同一用户有在途长回合时不能在持有全局导入
            # 槽位的情况下无上限等待（两个请求即可让所有用户的导入 503），
            # 超时明确 503 并释放槽位。取锁失败（超时 / 断连）时归还
            # 已扣的知识库额度：与 trips-dedupe 的 _refund_on_lock_failure
            # 同口径，重试风暴不能把额度留在滑动窗口里
            # 共享墓碑通道是否真的查过（未配置 Redis / 读失败为 False）：
            # 两次复查共用一份状态，响应据此给出「删除可能被写回」提示
            tombstone_status: dict[str, Any] = {}

            async def _refund_kb_on_lock_failure() -> None:
                await asyncio.to_thread(_refund_kb_rate_limit, state, request)

            async with _bounded_user_lock(
                request,
                state.lock_for(user_id),
                _request_id(request),
                timeout=10.0,
                user_id=user_id,
                on_acquire_failure=_refund_kb_on_lock_failure,
            ):
                sessions_dropped_in_queue: set[str] = set()

                if unique_sessions:
                    # 按会话而不是按消息查询，并走批量流水线（配置 Redis 时
                    # 逐键 EXISTS 意味着数十万次串行网络往返），整批放在
                    # 一次 to_thread 里完成
                    deleted_sessions = await asyncio.to_thread(
                        state.recently_deleted_many,
                        user_id,
                        unique_sessions,
                        status_out=tombstone_status,
                    )
                else:
                    deleted_sessions = set()
                for session_id in sorted(deleted_sessions):
                    errors.append(f"会话 {session_id} 最近被删除，已跳过其消息")
                for session_id in sorted(reserved_sessions):
                    errors.append(f"会话 {session_id} 使用了保留字，已跳过其消息")
                # 剔除消息 / 标题 / 置顶 / 归档并清空行程关联（与 CLI user-import
                # 共用同一实现，两条恢复路径不再有语义差）
                drop_sessions(sections, deleted_sessions | reserved_sessions)
                active_sessions = (
                    set(unique_sessions) - deleted_sessions - reserved_sessions
                )

                def _run_import() -> dict[str, Any]:
                    # 恢复标记的生命周期必须覆盖整个 _run_import（含迟到
                    # 删除回滚），由外层 finally 统一解除；异常 / 预览路径
                    # 未开始导入时保持 False
                    began_import = False
                    if not dry_run:
                        # 排队期间（单 worker 可能等数分钟）会话可能被其它
                        # 实例删除：快照与写库之间必须复查墓碑，避免把已删除
                        # 会话写回
                        recheck_sessions = {
                            message["session_id"]
                            for message in sections["messages"]
                            if message["session_id"]
                        } | {
                            trip.get("session_id")
                            for trip in sections["trips"]
                            if trip.get("session_id")
                        }
                        late_deleted = state.recently_deleted_many(
                            user_id,
                            recheck_sessions,
                            status_out=tombstone_status,
                        )
                        if late_deleted:
                            for session_id in sorted(late_deleted):
                                errors.append(
                                    f"会话 {session_id} 在恢复排队期间被删除，"
                                    "已跳过其消息"
                                )
                            drop_sessions(sections, late_deleted)
                            sessions_dropped_in_queue.update(late_deleted)
                    store = _open_long_term(
                        user_id, strict=True, allow_quarantined=True
                    )
                    try:
                        # 备份自身不超限不代表合并后不超限：与存量偏好取
                        # 并集后越过上限时，恢复虽成功但 /api/export 会
                        # 永久 413（账号再也导不出可恢复的备份）。预览与
                        # 真实执行同一结论。
                        incoming_prefs = sections.get("preferences") or {}
                        if incoming_prefs:
                            try:
                                existing_prefs = _visible_preferences(
                                    store.get_preference()
                                )
                            except Exception:  # noqa: BLE001 - 读取失败交给导入层
                                existing_prefs = None
                            if isinstance(existing_prefs, dict):
                                merged_count = len(
                                    set(existing_prefs) | set(incoming_prefs)
                                )
                                # 与导入侧同口径的基线豁免：存量类型数已
                                # 超上限的账号（上限上线前的存量）恢复
                                # 「只更新既有类型」的备份不能让偏好轴更糟
                                if (
                                    len(existing_prefs)
                                    <= MAX_PREFERENCE_ENTRIES
                                    and merged_count > MAX_PREFERENCE_ENTRIES
                                ):
                                    raise HTTPException(
                                        status_code=409,
                                        detail=(
                                            "恢复后偏好类型总数将超过上限"
                                            f"（{MAX_PREFERENCE_ENTRIES}），"
                                            "请先删除不用的偏好后重试"
                                        ),
                                    )
                        # 合并体积复核：dry_run 需要它给出预览与知识跳过原因。
                        # 非 dry_run 不在锁外再跑一次——import_user_data 会在
                        # 导入互斥锁内先用更新快照执行同一复核（且在任何写入
                        # 之前），锁外这次只会把全量知识库导出与 indent=2
                        # 序列化重复一遍，备份不含知识时也一样。
                        knowledge_skip_reason = ""
                        if dry_run:
                            # 预览需要账号现有数据做基线豁免与合并复核；
                            # 非 dry_run 不再整表读快照——解析并剔除后的
                            # sections 已被截断到各条数上限、知识轴与体积轴
                            # 在该函数里本来就被跳过，预检恒为空操作，真正
                            # 的权威复核在导入互斥锁内（import_user_data）
                            # 用更新快照执行。读取失败按可重试 503 处理，
                            # 预览与真实执行同口径
                            snapshot = _require_import_baseline(store)
                            # 条数轴与真实执行同一预检：import_user_data 会
                            # 在写锁内调用它并映射 409；预览若只走下面的
                            # merged 体积复核会把同一超限报成 413，预览与
                            # 真实执行结论不一致（README 承诺容量上限 409）
                            _enforce_import_limits(store, sections)
                            knowledge_unverified: dict[str, str] = {}
                            merged_problem = merged_backup_limit_problem(
                                store,
                                sections,
                                existing=snapshot,
                                crlf=False,
                                knowledge_unverified=knowledge_unverified,
                            )
                            if merged_problem:
                                # 与真实写入同口径：仅知识轴越限时给出
                                # 面板可执行的补救方向（面板没有
                                # --skip-knowledge 入口）
                                hint = knowledge_only_limit_hint(
                                    store,
                                    sections,
                                    existing=snapshot,
                                    channel="web",
                                )
                                raise HTTPException(
                                    status_code=413,
                                    detail=(
                                        f"恢复中止：{merged_problem}"
                                        + (
                                            hint
                                            if hint
                                            else "（恢复后账号导出的备份将"
                                            "超过导入上限，请先清理部分数据"
                                            "后重试）"
                                        )
                                    ),
                                )
                            knowledge_skip_reason = knowledge_unverified.get(
                                "reason", ""
                            )
                            return preview_user_import(
                                store,
                                sections,
                                knowledge_unverified=knowledge_skip_reason,
                            )
                        # 写入前标记该用户：导出入口与读完快照时的检查都会
                        # 拒绝并发导出，避免导出半截备份。标记必须覆盖
                        # 「写库 + 迟到删除回滚」的整个生命周期（见外层
                        # finally），否则回滚写库期间导出会读到半截快照
                        state.begin_user_import(user_id)
                        began_import = True
                        applied: dict[str, Any] = {}

                        def _rollback_late_deleted(
                        ) -> tuple[set[str], list[str], set[str]]:
                            """回滚「写库期间被其它实例 / CLI 删除」的会话。

                            成功路径与异常路径共用：import_user_data 在消息
                            批次已提交后仍可能抛 PartialImportError（元数据
                            段失败），此时若跳过复查，写入期间被删除的会话
                            会把消息永久写回（删除被静默撤销）。

                            只删除本次导入实际写入的消息：墓碑可能来自
                            「删除失败、撤销墓碑又失败」的窗口，按整会话
                            删除会连导入前既有历史一起抹掉。回滚后会话仍有
                            历史时保留其余数据并如实报告；仅当会话已无消息
                            时才清理导入带来的标题 / 置顶 / 归档与行程链接。
                            返回（已回滚会话, 失败会话, 已清元数据会话）。
                            """
                            late_deleted = state.recently_deleted_many(
                                user_id,
                                [
                                    session_id
                                    for session_id in active_sessions
                                    if session_id not in sessions_dropped_in_queue
                                ],
                                status_out=tombstone_status,
                            )
                            added_messages = list(
                                applied.get("added_messages") or []
                            )
                            rolled: set[str] = set()
                            failed: list[str] = []
                            cleared_metadata: set[str] = set()
                            for session_id in sorted(late_deleted):
                                target = str(session_id)
                                mine = [
                                    message
                                    for message in added_messages
                                    if str(message.get("session_id") or "")
                                    == target
                                ]
                                try:
                                    deleter = getattr(
                                        store,
                                        "delete_imported_messages",
                                        None,
                                    )
                                    if mine:
                                        if not callable(deleter):
                                            raise RuntimeError(
                                                "存储后端不支持按导入批次回滚"
                                            )
                                        removed = int(deleter(mine) or 0)
                                    else:
                                        removed = 0
                                    remaining = store.get_chat_history(
                                        session_id=target
                                    )
                                except Exception as exc:  # noqa: BLE001 - 尽力回滚
                                    logger.warning(
                                        "回滚恢复期间被删除的会话 %s 失败：%s",
                                        session_id,
                                        redact_paths(exc),
                                    )
                                    # 回滚失败 = 被删会话的消息仍在库中（已复活）：
                                    # 必须让整体 ok=false，不能只留一条日志
                                    failed.append(target)
                                    errors.append(
                                        f"会话 {target} 在恢复写入期间被删除，"
                                        f"回滚失败：{redact_paths(exc)}"
                                    )
                                    continue
                                if not remaining:
                                    # 会话已无消息（删除确实生效 / 只由本次
                                    # 导入写入）：清元数据与行程链接，避免
                                    # 面板残留永远打不开的幽灵
                                    try:
                                        clear_meta = getattr(
                                            store,
                                            "clear_session_metadata",
                                            None,
                                        )
                                        if callable(clear_meta):
                                            clear_meta(target)
                                        clear_links = getattr(
                                            store,
                                            "clear_session_trip_links",
                                            None,
                                        )
                                        if callable(clear_links):
                                            clear_links(target)
                                    except Exception as exc:  # noqa: BLE001
                                        logger.warning(
                                            "清理被删会话 %s 的元数据失败：%s",
                                            target,
                                            redact_paths(exc),
                                        )
                                    else:
                                        cleared_metadata.add(target)
                                    rolled.add(target)
                                    errors.append(
                                        f"会话 {target} 在恢复写入期间被删除，"
                                        f"已回滚 {removed} 条消息"
                                    )
                                elif removed:
                                    rolled.add(target)
                                    errors.append(
                                        f"会话 {target} 在恢复写入期间被删除，"
                                        f"已回滚本次导入的 {removed} 条消息，"
                                        "导入前的历史保持不变"
                                    )
                                else:
                                    # 墓碑存在但会话仍有历史：删除未生效或已
                                    # 被撤销，不能把导入前的数据当回滚对象
                                    errors.append(
                                        f"会话 {target} 曾被标记删除但仍有历史"
                                        "（删除未生效或已撤销），未改动"
                                    )
                            return rolled, failed, cleared_metadata

                        try:
                            counts = import_user_data(
                                store,
                                sections,
                                knowledge_unverified=knowledge_skip_reason,
                                applied_out=applied,
                                hint_channel="web",
                            )
                        except Exception:
                            # 部分成功（消息段已提交、后续段失败）也要执行迟到
                            # 删除回滚；applied 可能为空，不做计数扣减（重跑
                            # 幂等，503 文案口径不变），原异常照常上抛
                            if not dry_run:
                                _rollback_late_deleted()
                            raise
                        # 导入可能覆盖 / 删除偏好：清掉已建会话的 5 秒快照
                        _invalidate_preference_caches(user_id)
                        # 恢复可能覆盖 / 丢弃会话：旧长期总结不能再注入
                        # 其它会话；导入不写短期窗口，各会话滚动摘要的
                        # 跨窗口累积保留（include_recent=False）
                        _invalidate_summary_caches(
                            user_id, include_recent=False
                        )
                        # 写库期间（大备份可能数十秒）其它实例 / CLI 可能删除
                        # 某个会话：最后再查一次墓碑并回滚本次导入写入的消息，
                        # 避免迟到的删除被恢复写回。若删除发生在本次检查之后，
                        # 它自己的 DELETE 会再次清掉已插入的行，不会被复活。
                        (
                            rolled_back_sessions,
                            rollback_failed_sessions,
                            cleared_metadata_sessions,
                        ) = _rollback_late_deleted()
                        if rolled_back_sessions:
                            # 按本次**实际生效**的集合扣减（备份段会把从未恢复
                            # 的会话也扣掉；消息数则需按实际新增逐会话求和，
                            # 否则「备份有 10 条、只成功写入 2 条」会多扣 8）
                            messages_by_session = applied.get(
                                "messages_by_session"
                            ) or {}
                            deducted = sum(
                                int(messages_by_session.get(session_id, 0))
                                for session_id in rolled_back_sessions
                            )
                            if deducted:
                                counts["messages_added"] = max(
                                    0,
                                    int(counts.get("messages_added") or 0)
                                    - deducted,
                                )
                            for key in ("titles", "pinned", "archived"):
                                applied_keys = set(applied.get(key) or ())
                                counts[key] = max(
                                    0,
                                    int(counts.get(key) or 0)
                                    - len(
                                        cleared_metadata_sessions
                                        & applied_keys
                                    ),
                                )
                        if rollback_failed_sessions:
                            counts["rollback_failed"] = True
                        return counts
                    finally:
                        _close_long_term(store)
                        # 解除「正在恢复」标记放在迟到删除回滚之后（成功
                        # 路径的回滚在 return 前已执行，异常路径在 except
                        # 中执行）：回滚仍在写库时导出必须继续被拒绝
                        if began_import:
                            state.end_user_import(user_id)
                        # dry_run 预览不改变任何数据：会话 / 用量缓存与
                        # 时间戳 memo 无需失效，共享版本也不应被推进
                        # （与 CLI 预览只读同口径）
                        if not dry_run:
                            # 导入 / 迟到回滚都可能让「条数 + 首尾」指纹
                            # 回到原值（净零），必须显式丢弃会话聚合缓存
                            # 与用量汇总缓存，并推进跨进程版本让其它
                            # worker 一起失效（force：冷却期也真实尝试）
                            _invalidate_sessions_base_cache(user_id)
                            _invalidate_usage_summary_cache(user_id)
                            # 时间戳记忆化是纯函数缓存：导入后旧时间戳串
                            # 不再出现，整体清空回收驻留
                            _cached_chronological_key.cache_clear()
                            _cached_aware_timestamp_text.cache_clear()
                            _cached_usage_day.cache_clear()
                            bump_session_cache_version(user_id, force=True)

                async def _submit_import() -> dict[str, Any]:
                    # 排队期 begin_user_import 尚未执行（它在线程真正开始
                    # 跑时才调用）：用 pending 登记覆盖「已准入、等执行器」
                    # 的空窗，超时归因才能如实报「正在恢复备份」
                    if dry_run:
                        return await loop.run_in_executor(
                            state.import_executor, _run_import
                        )
                    state.begin_pending_import(user_id)
                    try:
                        return await loop.run_in_executor(
                            state.import_executor, _run_import
                        )
                    finally:
                        state.end_pending_import(user_id)

                emptied_after_skip = False
                try:
                    counts = await _submit_import()
                    dropped_knowledge = int(
                        parse_stats.get("knowledge_dropped") or 0
                    )
                    if dropped_knowledge:
                        counts["knowledge_skipped"] = (
                            int(counts.get("knowledge_skipped") or 0)
                            + dropped_knowledge
                        )
                    # 与 CLI user-import 同口径：备份条目全部落在墓碑期 /
                    # 保留字会话（drop_sessions 之后已无可恢复内容）时本次
                    # 什么都没恢复，不能报 ok=true 让灾难恢复被误认为成功
                    emptied_after_skip = bool(
                        deleted_sessions
                        | reserved_sessions
                        | sessions_dropped_in_queue
                    ) and not any(
                        sections.get(key)
                        for key in (
                            "preferences",
                            "trips",
                            "messages",
                            "titles",
                            "pinned",
                            "archived",
                            "knowledge",
                        )
                    )
                    if emptied_after_skip:
                        errors.append(
                            "没有可恢复的数据（备份中的会话均处于墓碑期或使用了"
                            "保留字，已全部跳过）"
                        )
                except HTTPException:
                    # 存储打开失败的 503（_open_long_term strict）原样上抛，
                    # 不再被下面的通用分支改成「恢复失败」丢掉原因
                    raise
                except ImportVolumeError as exc:
                    # 锁内体积复核拒绝：恢复后账号将无法再导出全量备份，
                    # 与锁外预检同一 413 口径（不是可重试的存储故障）。
                    # 必须排在 except ValueError 之前：本类是 ValueError
                    # 的子类，父类分支在前会让 413 / 专用日志全部不可达
                    logger.warning(
                        "恢复用户备份被体积复核拒绝（%s）：%s",
                        user_id,
                        redact_paths(exc),
                    )
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"{exc}（请求 ID：{_request_id(request)}）"
                        ),
                    ) from exc
                except AccountCapacityError as exc:
                    # 恢复后总量 / 类型数越限（消息、行程、偏好）与实时写入
                    # 同口径：409 + 可行动文案；请求内容非法才是 400
                    raise _capacity_conflict(exc) from exc
                except ValueError as exc:
                    # 存量 + 备份越过导出上限等用户可修正的问题：明确 400，
                    # 不能吞成「稍后重试」的 503
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                except PartialImportError as exc:
                    # 批量保存部分已提交：如实报告条数（CLI trips-import
                    # 同口径）；重复导入按路线+日期去重，可安全重跑
                    logger.warning(
                        "恢复用户备份部分完成（%s）：已提交 %s 新增 / %s 更新",
                        user_id,
                        exc.created,
                        exc.updated,
                    )
                    raise HTTPException(
                        status_code=503,
                        detail=(
                            f"恢复部分完成：已提交 {exc.created} 条新增、"
                            f"{exc.updated} 条更新；重复导入按路线+日期"
                            "去重，可安全重跑"
                            f"（请求 ID：{_request_id(request)}）"
                        ),
                        headers=_partial_headers(
                            created=exc.created, updated=exc.updated
                        ),
                    ) from exc
                except MemoryPersistenceError as exc:
                    logger.warning(
                        "恢复用户备份失败（%s）：%s",
                        user_id,
                        redact_paths(exc),
                    )
                    status = _persistence_failure_status(exc)
                    # 瞬时占用类 503 给出退避提示；409（大小写冲突 /
                    # 聊天条数上限）是永久状态，不能带 Retry-After
                    raise HTTPException(
                        status_code=status,
                        detail=_persistence_failure_detail(
                            exc, _request_id(request)
                        ),
                        headers={"Retry-After": "5"} if status == 503 else None,
                    ) from exc
                except Exception as exc:  # noqa: BLE001 - 写入失败统一可重试提示
                    # 恢复可能部分成功（按条目写入）：详情只写日志，避免把
                    # 底层存储异常文本暴露给客户端；重复导入可补齐剩余部分
                    logger.warning(
                        "恢复用户备份失败（%s）：%s",
                        user_id,
                        redact_paths(exc),
                    )
                    raise HTTPException(
                        status_code=503, detail="恢复失败，请稍后重试"
                    ) from exc
            # 知识片段恢复失败 / 隔离账号未写回任何用户数据（主文件未
            # 重建）/ 备份条目全部被墓碑期或保留字会话跳过 / 迟到删除的
            # 会话回滚失败（消息已复活）都视为恢复未完成（与 CLI
            # ok=false/退出码 1 同口径）。skipped 只返回前 50 条说明 +
            # skipped_total：20 万条消息预算下逐条说明会把响应放大到 10MB
            shown_errors = errors[:_MAX_WEB_IMPORT_SKIPPED]
            if (
                emptied_after_skip
                and errors
                and errors[-1] not in shown_errors
            ):
                # 「没有可恢复的数据」原因必须保留：面板按它展示失败原因
                shown_errors = [
                    *shown_errors[: _MAX_WEB_IMPORT_SKIPPED - 1],
                    errors[-1],
                ]
            # 共享墓碑通道不可用 / 读取失败时，本次恢复无法确认跨实例删除：
            # fail-open 结论不能静默当成「没有会话被删」，但也不改变 ok 与
            # skipped 口径（提示单独放 warnings，避免破坏 skipped_total 契约）
            tombstone_unchecked = bool(unique_sessions) and not (
                tombstone_status.get("shared_checked", False)
            )
            warnings = (
                [
                    "本次无法检查共享删除墓碑（未配置 REDIS_URL 或读取失败），"
                    "刚在面板 / 命令行删除的会话可能被备份恢复写回；"
                    "如刚删除过会话，请刷新面板确认"
                ]
                if tombstone_unchecked
                else []
            )
            return {
                "ok": not emptied_after_skip
                and not counts.get("knowledge_error")
                and not counts.get("recovery_incomplete")
                and not counts.get("rollback_failed"),
                "dry_run": dry_run,
                **counts,
                "skipped": shown_errors,
                "skipped_total": len(errors),
                "tombstone_check_unavailable": tombstone_unchecked,
                "warnings": warnings,
            }
        finally:
            state.import_queue_slots.release()
            state.end_import(import_client)

    # RFC 9110 §9.3.2：支持 GET 的资源应支持 HEAD（与 GET 同头、无 body）。
    # FastAPI 的 APIRoute 只登记显式方法，HEAD 探测此前全部 405。这里只给
    # 轻量探活路由补 HEAD：导出 / 全库扫描 / 上游查询类 GET 的 HEAD 会完整
    # 执行端点（读库、序列化、gzip）再丢弃 body，没有探测价值——与 SSE
    # 端点同口径。
    head_probe_paths = {"/", "/index.html", "/api/health", "/api/metrics", "/metrics"}
    for _route in app.routes:
        if getattr(_route, "path", "") not in head_probe_paths:
            continue
        _methods = getattr(_route, "methods", None)
        if _methods and "GET" in _methods and "HEAD" not in _methods:
            _methods.add("HEAD")

    return app


def _configure_app_logging() -> None:
    """配置应用根日志，并压低第三方噪声（请求行 / 推理进度条）。

    httpx 在 INFO 会逐请求记录完整 URL（``HTTP Request: POST https://…``），
    ``str(httpx.URL)`` 保留 userinfo 与查询串；``LLM_BASE_URL`` 允许内嵌
    网关凭据（doctor 也把 base_url 当凭据脱敏），INFO 根日志会让凭据原样
    进入应用日志与采集管道。httpcore / openai SDK 只在 DEBUG 输出，无需处理。
    """
    if access_log_format(warn=False) == "json":
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    else:
        logging.basicConfig(
            level=logging.INFO,
            format=(
                "%(asctime)s %(levelname)s %(name)s [%(threadName)s] "
                "[%(request_id)s] %(message)s"
            ),
        )
    # 请求 ID 注入到根 handler：文本格式用 %(request_id)s、JSON 由
    # JsonLogFormatter 输出同名字段；无请求上下文时为 "-"。basicConfig
    # 在 root 已有 handler 时是 no-op，因此统一遍历现有 handler 补 filter
    # （重复调用不重复挂）。
    for _handler in logging.getLogger().handlers:
        if not any(
            isinstance(_filter, RequestIdLogFilter)
            for _filter in _handler.filters
        ):
            _handler.addFilter(RequestIdLogFilter())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # 重新探测会触发「LOG_FORMAT 非法」的一次性告警：此时 handler 已装好，
    # 告警带时间/级别/来源且 JSON 模式下是合法 JSON 行
    access_log_format()
    # config 在 import 期（handler 安装前）暂存的校验告警在此时重放
    from config import flush_early_warnings

    flush_early_warnings()
    # sentence-transformers 的 encode / predict 在 logger 有效级别为 INFO 时
    # 会自动向 stderr 画 tqdm 批进度条（show_progress_bar=None 的默认判定），
    # 与 JSON 日志 / 采集管道混流；模型推理无逐批进度需求（CLI 的根日志
    # 本为 WARNING，不受影响）
    logging.getLogger("sentence_transformers").setLevel(logging.WARNING)


def main() -> None:
    """启动 Web 服务（默认仅监听本机 8000 端口）。

    应用在启动时创建（而非模块导入时）：缺少 API Key 等配置错误只会让启动失败，
    不会影响其它模块导入（例如 CI 中导入 create_app 进行 API 测试）。
    """
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="启动 Aligo Web 服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    parser.add_argument(
        "--uds",
        default=None,
        help="监听 Unix socket 路径（仅 POSIX，如 /run/aligo.sock；设置后忽略 --host / --port）",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"Aligo Web {APP_VERSION}",
        help="显示版本号并退出",
    )
    # --help / --version / 用法错误都由 argparse 直接写 stdout/stderr：Windows
    # 非 CJK 代码页（cp1252 等）下中文帮助会抛 UnicodeEncodeError，必须在
    # parse_args 之前把输出切到 UTF-8；下面的 configure_stdio() 仍要保留以
    # 处理 stdin
    configure_stdio(probe_stdin=False)
    args = parser.parse_args()

    configure_stdio()
    # uvicorn 只配置自己的日志：为应用日志（访问日志 / 智能体等）补一个根
    # handler，同时关闭 httpx 的请求行日志（见 _configure_app_logging）
    _configure_app_logging()
    if not args.uds and not _is_loopback_host(args.host):
        logger.warning(
            "服务监听在 %s，可能对外可访问；请通过反向代理提供认证与 HTTPS，"
            "并按 SECURITY.md 配置 REDIS_URL / TRUST_PROXY_HEADERS",
            args.host,
        )
    if _test_client_host_allowed():
        # 测试缝会放行 Host: testserver 并跳过同源守卫：误设环境变量的
        # 长时间运行实例会削弱 DNS rebinding 防护，启动时必须可见
        logger.warning(
            "ALIGO_TEST_CLIENT=1：已启用测试客户端缝隙（放行 Host: testserver "
            "并跳过同源标记检查），仅测试环境使用；生产运行请移除该环境变量"
        )
    try:
        application = create_app()
    except Exception as exc:  # noqa: BLE001 - 启动失败时给出友好提示
        # SystemExit 的 __cause__ 解释器不会渲染：之前只有一行无时间戳、
        # 无堆栈的 stdout，且 str(exc) 未经脱敏。先经 logger 记录脱敏后的
        # 完整 traceback（JSON 模式下是合法 JSON 行），再给终端友好提示
        logger.error("Web 启动失败: %s", _redacted_exc_log_text(exc))
        hint_lines = [f"启动失败：{redact_secret(str(exc))}"]
        # 与 CLI 交互模式同口径：只有确实没配置密钥时才引导配置，
        # 否则已配置密钥的用户会被带向错误的排查方向
        if not LLM_CONFIG.get("api_key"):
            hint_lines.append(
                "请先配置 API Key（环境变量 LLM_API_KEY，或创建 config_local.py）"
            )
        else:
            hint_lines.append(
                f"密钥已配置，请运行 {_cli_command_prefix()} doctor 查看环境自检；"
                "上面的错误不是密钥缺失"
            )
        if access_log_format() == "json":
            # JSON 模式 stdout 只应承载结构化日志：提示行同样走 logger
            for line in hint_lines:
                logger.error("%s", line)
        else:
            for line in hint_lines:
                print(line)
        raise SystemExit(1) from exc

    uvicorn.run(
        application,
        host=args.host,
        port=args.port,
        # --uds 时 uvicorn 忽略 host/port 走 Unix socket；保留同一套硬化参数
        uds=args.uds,
        log_level="info",
        # uvicorn 默认会用客户端可伪造的 X-Forwarded-For 覆盖 scope["client"]
        # （对 loopback 对端无条件下信任）：本机进程即可轮换「客户端 IP」
        # 绕过按 IP 的限流桶，与 TRUST_PROXY_HEADERS 的显式开关语义冲突。
        # 关闭后由应用层统一按配置决定是否采信 XFF（见 _client_host）
        proxy_headers=False,
        # SSE 心跳让长回合连接持续活跃：不给优雅退出设上限会让
        # Ctrl+C / SIGTERM 无限等待在途回合，被 SIGKILL 时 lifespan 的
        # close_all() 不会执行
        timeout_graceful_shutdown=5,
        # h11 默认 16 KB 的请求行上限放不下长中文提问的 expect 查询串
        # （4000 字 × 9 字节 percent-encoding），编辑 / 重发会被协议层拒绝
        h11_max_incomplete_event_size=64 * 1024,
        # 自带访问日志不记录查询串（避免把编辑原文等用户内容写入日志），
        # /api/ 请求由 RequestContextMiddleware 结构化记录
        access_log=False,
    )


if __name__ == "__main__":
    main()
