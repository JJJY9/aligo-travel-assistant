"""Open-Meteo 天气查询（无需 API Key）。

城市名 → 地理编码 → 实时天气 + 未来 3 天预报。Web 侧栏与查询技能共用同一套
天气码映射；结果带 10 分钟进程内缓存，避免频繁请求免费 API。
"""
import json
import logging
import math
import threading
import time
from collections import deque
from typing import Any

import requests

logger = logging.getLogger(__name__)

GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
TIMEZONE_DEFAULT = "Asia/Shanghai"
CACHE_TTL_SEC = 600.0
# 上游故障时最多沿用最近一次成功结果的窗口（stale-while-error）
STALE_TTL_SEC = 3600.0
# 失败结果（城市不存在 / 上游故障）短时缓存：避免侧栏每次刷新都重打上游
FAILURE_TTL_SEC = 60.0
# 降级结果（stale）在短窗内直接复用：不再重打已故障的上游
_DEGRADED_REUSE_SEC = 60.0
# 单飞等待者最多等待的轮数：每轮等待领先线程 timeout*2+1 秒后重新登记；
# 全部轮次用尽仍无结果时按「服务繁忙」报错，绝不各自重打上游（惊群）
_FOLLOWER_WAIT_ROUNDS = 3
def _positive_env_int(name: str, default: int) -> int:
    """数值环境变量：正数才生效，非法 / 非正回退默认（config 同口径清洗）。

    多 worker / 同出口多实例共享一个客户端 IP 时，进程内闸门会按进程数
    放大（并发 5×N、每分钟 120×N），越过 Open-Meteo 的上限触发 429 并把
    城市短时降级；部署方可用这两个变量按进程数下调每进程额度。
    """
    try:
        from config import _env_int

        value = _env_int(name, default)
    except Exception:  # noqa: BLE001 - 配置模块异常按默认值
        return default
    return value if value > 0 else default


# 全进程上游请求窗口上限：/api/weather 有按 IP 的桶，但对话链路（query-info
# 的 fetch_weather）不受它约束——没有全局限额时轮换城市名即可把 Open-Meteo
# 免费额度（约 600/分钟、5000/小时）打爆，所有用户的天气一起退化
_UPSTREAM_MAX_PER_MINUTE = _positive_env_int(
    "WEATHER_UPSTREAM_MAX_PER_MINUTE", 120
)
# 单次 fetch_weather 最坏预扣的上界（中文非别名 3、别名城市 4，见
# _max_upstream_requests）：额度低于该值时中文 / 别名城市查询会被本地
# 闸门直接拒绝，按 README「按进程数下调」除到 3 以下时必须可见
_MAX_FETCH_UNITS = 4
if _UPSTREAM_MAX_PER_MINUTE < _MAX_FETCH_UNITS:
    try:
        # 模块导入早于入口日志配置：走 config 的暂存队列，配置日志后重放
        from config import _warn_config
    except Exception:  # noqa: BLE001 - 配置模块异常不阻断天气模块
        pass
    else:
        _warn_config(
            "WEATHER_UPSTREAM_MAX_PER_MINUTE=%s 低于单次抓取最坏预扣 %s："
            "中文城市（≥3）与别名城市（4）天气查询会被本地额度直接拒绝；"
            "建议不低于 %s",
            _UPSTREAM_MAX_PER_MINUTE,
            _MAX_FETCH_UNITS,
            _MAX_FETCH_UNITS,
        )
_upstream_calls: deque[float] = deque()
# Open-Meteo 免费 API 对同一客户端超过 5 个并发上游请求直接 429（排队中的
# 也计入）：Web 线程池 8 worker 加技能侧每会话 4 worker，跨城市并发未命中
# 会越过阈值，把一次瞬时 429 固化成一分钟的失败缓存
_UPSTREAM_MAX_IN_FLIGHT = _positive_env_int("WEATHER_UPSTREAM_MAX_IN_FLIGHT", 5)
_upstream_slots = threading.BoundedSemaphore(_UPSTREAM_MAX_IN_FLIGHT)
# 中文城市名的地理编码（language=zh）对境外城市排序很差：「罗马」只命中
# 澳大利亚同名小镇、「东京」命中江苏村庄、「纽约」直接零结果。常去的境外
# 城市用一个小型别名表改查英文名（language=en 的索引与排序准确）。只收录
# 中文名——中文国内城市走 zh 索引的「裸名 / 市后缀」双变体补查（见
# _geocode），不需要二次请求英文索引
_CITY_ALIASES_ZH_EN = {
    "东京": "Tokyo",
    "大阪": "Osaka",
    "京都": "Kyoto",
    "奈良": "Nara",
    "札幌": "Sapporo",
    "福冈": "Fukuoka",
    "名古屋": "Nagoya",
    "冲绳": "Okinawa",
    "首尔": "Seoul",
    "釜山": "Busan",
    "济州": "Jeju",
    "新加坡": "Singapore",
    "曼谷": "Bangkok",
    "普吉": "Phuket",
    "清迈": "Chiang Mai",
    "吉隆坡": "Kuala Lumpur",
    "雅加达": "Jakarta",
    "巴厘岛": "Bali",
    "河内": "Hanoi",
    "胡志明市": "Ho Chi Minh City",
    "马尼拉": "Manila",
    "迪拜": "Dubai",
    "多哈": "Doha",
    "阿布扎比": "Abu Dhabi",
    "纽约": "New York",
    "洛杉矶": "Los Angeles",
    "旧金山": "San Francisco",
    "西雅图": "Seattle",
    "芝加哥": "Chicago",
    "波士顿": "Boston",
    # en 索引里特区名为 "Washington D.C."；查 "Washington" 会按「同名优先」
    # 命中宾州同名小镇（PPLA2、人口 1.3 万），首都（PPLC）被排序键跳过
    "华盛顿": "Washington D.C.",
    "拉斯维加斯": "Las Vegas",
    "温哥华": "Vancouver",
    "多伦多": "Toronto",
    "伦敦": "London",
    "巴黎": "Paris",
    "罗马": "Rome",
    "米兰": "Milan",
    "威尼斯": "Venice",
    "佛罗伦萨": "Florence",
    "法兰克福": "Frankfurt",
    "慕尼黑": "Munich",
    "柏林": "Berlin",
    "阿姆斯特丹": "Amsterdam",
    "布鲁塞尔": "Brussels",
    "苏黎世": "Zurich",
    "日内瓦": "Geneva",
    "维也纳": "Vienna",
    "布拉格": "Prague",
    "布达佩斯": "Budapest",
    "马德里": "Madrid",
    "巴塞罗那": "Barcelona",
    "里斯本": "Lisbon",
    "莫斯科": "Moscow",
    "伊斯坦布尔": "Istanbul",
    "悉尼": "Sydney",
    "墨尔本": "Melbourne",
    "奥克兰": "Auckland",
    "台北": "Taipei",
    "香港": "Hong Kong",
    "澳门": "Macau",
}
# 可信的地理编码结果：首都 / 行政中心，或人口达到规模的城市；两者都不满足
# 说明命中的很可能是同名村庄 / 机场，境外中文名改查英文索引
_GEO_TRUSTED_FEATURES = frozenset({"PPLC", "PPLA", "PPLA2"})
_GEO_MIN_TRUSTED_POPULATION = 100_000
_GEO_FEATURE_PRIORITY = {"PPLC": 0, "PPLA": 1, "PPLA2": 2, "PPL": 3}
# 缓存条目上限：城市名来自请求参数，不能让缓存随查询过的城市无限增长
_CACHE_MAX_ENTRIES = 256
_USER_AGENT = "Mozilla/5.0 (compatible; AligoTravel/1.0)"

WEATHER_CODE_MAP: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "有雾",
    48: "雾凇",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "大毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "阵雨",
    81: "强阵雨",
    82: "暴雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷暴",
    96: "雷暴伴冰雹",
    99: "强雷暴伴冰雹",
}

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_failures: dict[str, tuple[float, str]] = {}
# 刚降级返回过的 stale 结果：短窗内复用，与成功缓存分开存（时间戳不混用）
_degraded: dict[str, tuple[float, dict[str, Any]]] = {}
_cache_lock = threading.Lock()
# 同一城市并发未命中时，只让一个线程访问上游，其余线程等待它的结果
_inflight: dict[str, threading.Event] = {}


class WeatherError(Exception):
    """天气查询失败（城市不存在或接口不可用）。"""


class WeatherBusyError(WeatherError):
    """本地排队繁忙（上游并发闸门 / 单飞等待轮次耗尽），不是上游故障。"""


# 兼容旧引用：内部历史名与公开名同义
_WeatherBusyError = WeatherBusyError


class UpstreamQuotaError(WeatherError):
    """全进程上游额度用尽（未发出任何上游请求，可稍后重试）。"""

    def __init__(self, message: str, retry_after: int = 60) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def clear_weather_cache() -> None:
    """清空天气成功 / 失败 / 降级缓存（测试或运维需要时使用）。"""
    with _cache_lock:
        _cache.clear()
        _failures.clear()
        _degraded.clear()
        _upstream_calls.clear()
    reset_shared_cache_failure()


def peek_cached_weather(city: str) -> dict[str, Any] | None:
    """返回不访问上游即可返回的结果：10 分钟成功缓存，或 60 秒降级复用。

    端点在限流之前先查缓存：缓存命中不产生上游请求，不应占用为保护
    Open-Meteo 额度而设的 IP 桶（此前每轮面板刷新都白扣一次额度）。
    """
    name = str(city or "").strip()
    if not name:
        return None
    key = _cache_key(name)
    cached = _cache_hit(key)
    if cached is not None:
        return cached
    # fetch_weather 在降级复用窗口内同样直接返回 stale（零上游请求）；
    # 端点只认成功缓存会让这些 200 白扣一次天气 IP 桶
    return _degraded_hit(key)


def _cache_key(name: str) -> str:
    """归一化城市键：忽略大小写与多余空白，避免同一地点重复占用缓存。"""
    return " ".join(name.casefold().split())


# ---------- 跨进程共享缓存（可选，配置 REDIS_URL 时） ----------
# 只共享「成功的新鲜结果」：失败 / 降级缓存留在进程内（不同实例的上游
# 状态不同，共享失败缓存会互相钉死）。与偏好版本键同一降级约定：Redis
# 未配置 / 不可用 / 操作失败时退回进程内缓存；操作失败进入 60 秒本地
# 冷却，避免 Redis 黑洞时每次查天气（侧栏刷新频繁）都等满 socket 超时。
_SHARED_CACHE_FAILURE_COOLDOWN_SEC = 60.0
# 信封时刻最多允许读取方墙钟之后的小幅抖动；明显未来的信封按未命中处理
# ——负年龄被钳 0 回填时，年龄未知的旧快照会被当成「刚抓取」，本地副本
# 越过共享键 Redis TTL 仍可再存活一个 CACHE_TTL
_SHARED_FETCHED_AT_MAX_SKEW_SEC = 120.0
_shared_cache_failed_until = 0.0
_shared_cache_lock = threading.Lock()


def reset_shared_cache_failure() -> None:
    """清空共享缓存冷却（测试隔离 / 配置热更新）。"""
    global _shared_cache_failed_until
    with _shared_cache_lock:
        _shared_cache_failed_until = 0.0


def _shared_cache_client() -> Any | None:
    with _shared_cache_lock:
        if time.monotonic() < _shared_cache_failed_until:
            return None
    try:
        from context.storage import get_shared_redis_client

        return get_shared_redis_client()
    except Exception:  # noqa: BLE001 - 存储模块不可用时退回进程内
        return None


def _note_shared_cache_failure(exc: BaseException) -> None:
    global _shared_cache_failed_until
    with _shared_cache_lock:
        _shared_cache_failed_until = (
            time.monotonic() + _SHARED_CACHE_FAILURE_COOLDOWN_SEC
        )
    try:
        from context.short_term_memory import note_redis_operation_failure

        note_redis_operation_failure(exc)
    except Exception:  # noqa: BLE001 - 健康标记失败不影响降级
        pass


def _note_shared_cache_success() -> None:
    """成功操作复位 Redis 可用性标记：故障标记不能在没有对话流量时永挂。"""
    try:
        from context.short_term_memory import note_redis_operation_success

        note_redis_operation_success()
    except Exception:  # noqa: BLE001 - 健康标记失败不影响主流程
        pass


def _shared_cache_key(name: str) -> str:
    return f"aligo:weather:{name}"


def _valid_shared_payload(payload: Any) -> dict[str, Any] | None:
    """共享负载的结构 / 数值校验：来自进程外，不能直接当成功结果返回。"""
    if not isinstance(payload, dict):
        return None
    if not isinstance(payload.get("city"), str):
        return None
    current = payload.get("current")
    daily = payload.get("daily")
    if not isinstance(current, dict) or not isinstance(daily, list):
        return None
    if not all(isinstance(day, dict) for day in daily):
        return None
    try:
        _ensure_finite(payload)
    except WeatherError:
        return None
    return payload


def _shared_cache_get(name: str) -> tuple[float, dict[str, Any]] | None:
    """读取共享缓存：返回 (抓取时刻墙钟秒, 结果)；不可用 / 陈旧 / 非法为 None。

    负载带抓取时刻：回填进程内缓存的「新鲜度锚点」按真实抓取时间计，
    否则 10 分钟的共享条目被回填后可再活 10 分钟（陈旧窗口翻倍，stale
    兜底窗口同样被拉长）。墙钟只用于计算年龄，跨实例时钟偏差按 0 年龄
    下限处理（Redis TTL 仍然兜底过期）。
    """
    client = _shared_cache_client()
    if client is None:
        return None
    try:
        raw = client.get(_shared_cache_key(name))
    except Exception as exc:  # noqa: BLE001 - Redis 故障退回进程内缓存
        _note_shared_cache_failure(exc)
        return None
    _note_shared_cache_success()
    if raw is None:
        return None
    try:
        envelope = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(envelope, dict):
        return None
    fetched_at = envelope.get("fetched_at")
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return None
    fetched_at = float(fetched_at)
    if not math.isfinite(fetched_at):
        return None
    payload = _valid_shared_payload(envelope.get("data"))
    if payload is None:
        return None
    now = time.time()
    if fetched_at > now + _SHARED_FETCHED_AT_MAX_SKEW_SEC:
        # 写入实例墙钟明显超前（或单位写错）：按未命中处理，避免把未知
        # 年龄的旧快照当「刚抓取」回填、借本地新鲜期续命
        return None
    if now - fetched_at >= CACHE_TTL_SEC:
        # 本地墙钟看到已超过 10 分钟（Redis TTL 与墙钟的偏差兜底）：
        # 按未命中处理，下一次成功抓取会覆盖共享键
        return None
    return fetched_at, payload


def _shared_cache_set(name: str, result: dict[str, Any]) -> None:
    client = _shared_cache_client()
    if client is None:
        return
    envelope = {"fetched_at": time.time(), "data": result}
    try:
        client.setex(
            _shared_cache_key(name),
            int(CACHE_TTL_SEC),
            json.dumps(envelope, ensure_ascii=False),
        )
    except Exception as exc:  # noqa: BLE001 - 缓存写失败不影响主流程
        _note_shared_cache_failure(exc)
    else:
        _note_shared_cache_success()


def _describe(code: Any) -> str:
    """把 Open-Meteo 天气码转为中文描述（未知 / 非数字返回「未知」）。"""
    try:
        number = int(code)
    except (TypeError, ValueError, OverflowError):
        # float('inf') / float('nan') 转 int 会抛 OverflowError / ValueError
        return "未知"
    return WEATHER_CODE_MAP.get(number, "未知")


def _ensure_finite(value: Any) -> None:
    """递归校验响应中的数值都是有限值。

    ``json.loads`` 对 ``1e400`` 会静默溢出为 ``inf``（不触发 parse_constant），
    非有限值进入缓存后 ``/api/weather`` 的 JSON 序列化（allow_nan=False）每次
    500，因此解析后必须显式校验。
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WeatherError("天气接口返回异常数值")
        return
    if isinstance(value, dict):
        for item in value.values():
            _ensure_finite(item)
        return
    if isinstance(value, list):
        for item in value:
            _ensure_finite(item)


def _reject_constant(constant: str) -> Any:
    raise WeatherError(f"天气接口返回异常数值：{constant}")


# 连接与读取分离超时 + 单次请求总墙钟预算：requests 的 read timeout 只是
# 单次 socket 读的上限，慢速滴流（每个字节都在超时内到达）能让请求永久
# 占住天气线程池（技能池 4 / Web 池 8），耗尽后所有天气查询排队到进程重启
_WEATHER_CONNECT_TIMEOUT_SEC = 5.0
_WEATHER_TOTAL_TIMEOUT_FACTOR = 2.0
# Open-Meteo 正常响应约 2–6KB；分块响应也需要上限，防止无界内存占用
_WEATHER_MAX_BODY_BYTES = 2 * 1024 * 1024
_WEATHER_READ_CHUNK_BYTES = 64 * 1024


def _response_socket(response: Any) -> Any:
    """取底层 socket 供总截止强制中断；结构不兼容时返回 None（仅靠超时兜底）。"""
    try:
        sock = getattr(getattr(response.raw, "connection", None), "sock", None)
        if sock is not None:
            return sock
    except Exception:  # noqa: BLE001 - urllib3 各版本内部结构不同
        pass
    try:
        return response.raw._fp.fp.raw._sock
    except Exception:  # noqa: BLE001
        return None


def _read_streamed_json(response: Any, deadline: float) -> Any:
    """分块读取响应体：总截止 + 体积上限，超限统一转 WeatherError。"""
    try:
        length = int(response.headers.get("Content-Length") or 0)
    except (AttributeError, TypeError, ValueError):
        length = 0
    if length > _WEATHER_MAX_BODY_BYTES:
        raise WeatherError("天气接口响应异常")
    timer = None
    sock = _response_socket(response)
    if sock is not None:
        import socket as _socket

        def _abort() -> None:
            try:
                sock.shutdown(_socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(max(0.1, deadline - time.monotonic()), _abort)
        timer.daemon = True
        timer.start()
    try:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(_WEATHER_READ_CHUNK_BYTES):
            if time.monotonic() >= deadline:
                raise WeatherError("天气接口响应超时")
            if not chunk:
                continue
            total += len(chunk)
            if total > _WEATHER_MAX_BODY_BYTES:
                raise WeatherError("天气接口响应异常")
            chunks.append(chunk)
        try:
            return json.loads(b"".join(chunks), parse_constant=_reject_constant)
        except ValueError as exc:
            raise WeatherError("天气接口返回格式异常") from exc
    finally:
        if timer is not None:
            timer.cancel()


def _get_json(url: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
    connect_timeout = min(timeout, _WEATHER_CONNECT_TIMEOUT_SEC)
    deadline = time.monotonic() + timeout * _WEATHER_TOTAL_TIMEOUT_FACTOR
    response = requests.get(
        url,
        params=params,
        timeout=(connect_timeout, timeout),
        headers={"User-Agent": _USER_AGENT},
        stream=True,
    )
    try:
        response.raise_for_status()
        if getattr(response, "raw", None) is None:
            # 测试替身（仅实现 json()）：沿用原有解析路径
            try:
                data = response.json(parse_constant=_reject_constant)
            except ValueError as exc:
                raise WeatherError("天气接口返回格式异常") from exc
        else:
            data = _read_streamed_json(response, deadline)
        if not isinstance(data, dict):
            raise WeatherError("天气接口返回格式异常")
        _ensure_finite(data)
        return data
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _cache_hit(name: str) -> dict[str, Any] | None:
    """返回未过期的缓存结果（过期条目留给写入时的清理）。

    进程内未命中时再看跨进程共享缓存（配置 Redis 时）：命中则按真实
    抓取时刻回填进程内缓存。Redis 读取在 ``_cache_lock`` 之外，避免网络
    等待阻塞其它城市的缓存读写。
    """
    with _cache_lock:
        cached = _cache.get(name)
        if cached is not None and time.monotonic() - cached[0] < CACHE_TTL_SEC:
            return cached[1]
    shared = _shared_cache_get(name)
    if shared is not None:
        fetched_at, payload = shared
        age = max(0.0, time.time() - fetched_at)
        return _fill_from_shared(name, payload, age)
    return None


def _fill_from_shared(
    name: str, payload: dict[str, Any], age_sec: float
) -> dict[str, Any]:
    """把共享条目回填进程内缓存，新鲜度锚点按真实抓取时刻。

    回填同样受进程内缓存上限与过期清理约束（统一走 `_store_cache`），
    且不覆盖更新的本地结果——返回实际生效的数据。
    """
    stamp = time.monotonic() - max(0.0, age_sec)
    return _store_cache(name, payload, share=False, stamp=stamp)


def _claim_fetch(name: str) -> tuple[bool, threading.Event]:
    """登记「该城市正在请求上游」，返回 (是否由本线程发起, 完成事件)。"""
    with _cache_lock:
        event = _inflight.get(name)
        if event is not None:
            return False, event
        event = threading.Event()
        _inflight[name] = event
        return True, event


def _finish_fetch(name: str, event: threading.Event) -> None:
    with _cache_lock:
        if _inflight.get(name) is event:
            _inflight.pop(name, None)
    event.set()


def _store_cache(
    name: str,
    result: dict[str, Any],
    *,
    share: bool = True,
    stamp: float | None = None,
) -> dict[str, Any]:
    """写入成功缓存：清过期、按上限淘汰，返回实际生效的结果。

    ``stamp`` 用于共享缓存回填（按真实抓取时刻设置新鲜度锚点，且不覆盖
    更新的本地条目）；``share=False`` 不回写共享缓存（避免读取续期）。
    """
    now = time.monotonic()
    keep_sec = max(CACHE_TTL_SEC, STALE_TTL_SEC)
    # 负锚点是合法的：共享条目的真实年龄可能超过本进程的 monotonic 时钟
    # （主机 / 容器启动不足 10 分钟），钳到 0 会把旧条目当「刚抓取」，让
    # 新鲜度 / stale 窗口凭空延长最多一个 CACHE_TTL
    entry_stamp = now if stamp is None else min(now, stamp)
    with _cache_lock:
        if stamp is not None:
            existing = _cache.get(name)
            if existing is not None and existing[0] >= entry_stamp:
                # 回填的旧快照不能盖掉本地更新的结果
                return existing[1]
        expired = [key for key, (at, _) in _cache.items() if now - at >= keep_sec]
        for key in expired:
            del _cache[key]
        if name not in _cache and len(_cache) >= _CACHE_MAX_ENTRIES:
            oldest = min(_cache, key=lambda key: _cache[key][0])
            del _cache[oldest]
        _cache[name] = (entry_stamp, result)
        _failures.pop(name, None)
        # 新鲜数据到达后，短窗内的降级复用立即失效
        _degraded.pop(name, None)
    if share:
        _shared_cache_set(name, result)
    return result


def _stale_entry(key: str) -> tuple[float, dict[str, Any]] | None:
    """上游失败时的降级数据：(最近一次成功的时间戳, 带 stale 标记的结果)。"""
    with _cache_lock:
        cached = _cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < STALE_TTL_SEC:
            return cached[0], {**cached[1], "stale": True}
    return None


def _store_degraded(key: str, stale: dict[str, Any]) -> None:
    """登记「刚刚降级返回过」：短窗内后续请求直接复用，不再重打故障上游。

    与成功缓存分开存储：降级结果不能拿当前时间去刷新新鲜度锚点，否则
    上游长时间故障时过期数据会被无限期沿用。
    """
    now = time.monotonic()
    with _cache_lock:
        expired = [
            name
            for name, (at, _) in _degraded.items()
            if now - at >= _DEGRADED_REUSE_SEC
        ]
        for name in expired:
            del _degraded[name]
        _degraded[key] = (now, stale)


def _degraded_hit(key: str) -> dict[str, Any] | None:
    """短窗内刚降级过的结果（单飞等待者 / 紧接着的请求直接复用）。"""
    now = time.monotonic()
    with _cache_lock:
        entry = _degraded.get(key)
        if entry is not None and now - entry[0] < _DEGRADED_REUSE_SEC:
            return {**entry[1]}
    return None


def _failure_hit(key: str) -> str | None:
    with _cache_lock:
        failed = _failures.get(key)
        if failed is not None and time.monotonic() - failed[0] < FAILURE_TTL_SEC:
            return failed[1]
    return None


def _store_failure(key: str, message: str) -> None:
    """失败结果短时缓存：同样的错误在 TTL 内直接复用，不再请求上游。"""
    now = time.monotonic()
    with _cache_lock:
        expired = [
            name for name, (at, _) in _failures.items() if now - at >= FAILURE_TTL_SEC
        ]
        for name in expired:
            del _failures[name]
        if key not in _failures and len(_failures) >= _CACHE_MAX_ENTRIES:
            oldest = min(_failures, key=lambda name: _failures[name][0])
            del _failures[oldest]
        _failures[key] = (now, message)


def _max_upstream_requests(name: str) -> int:
    """单次 fetch_weather 最坏情况下会发出的上游 HTTP 请求数。

    全局额度按真实上游请求记账：非中文 2（en 地理编码 + 预报）；中文
    非别名 3（zh 原名 + 「X市」变体补查 + 预报）；别名城市 4（en 无可信
    结果时回退 zh + 变体 + 预报的最坏复合路径）。
    """
    raw = name.strip()
    if not _has_cjk(raw):
        return 2
    units = 3
    if raw in _CITY_ALIASES_ZH_EN:
        units += 1
    return units


def _admit_upstream(units: int = 1) -> list[float]:
    """全进程上游额度：滑动窗口内请求数达到上限时直接拒绝。

    /api/weather 的按 IP 桶保护不到对话链路（query-info 直接调
    fetch_weather），城市名由用户输入、缓存按城市隔离，轮换城市名即可
    把 Open-Meteo 免费额度打爆——所有用户一起退化为 stale / 503。

    按本次调用最坏 fan-out 预扣 ``units`` 个窗口名额（单次 fetch 实际
    会发 2–4 个上游请求，按 1 计会让保护额度被稀释 2–4 倍）。

    返回本次占用的窗口时间戳 token 列表：随后未真正发出上游请求（并发
    闸门超时 / 单飞等待耗尽）时用 ``_refund_upstream`` 逐个退还，避免
    幽灵调用压低真实可用额度。
    """
    now = time.monotonic()
    units = max(1, int(units))
    with _cache_lock:
        while _upstream_calls and now - _upstream_calls[0] >= 60.0:
            _upstream_calls.popleft()
        if len(_upstream_calls) + units > _UPSTREAM_MAX_PER_MINUTE:
            # 没有发出任何上游请求：带上真实恢复等待，调用方据此回 429
            # 而不是把它当上游故障重试（503）
            retry_after = (
                60.0 - (now - _upstream_calls[0]) if _upstream_calls else 60.0
            )
            raise UpstreamQuotaError(
                "天气查询过于频繁，请稍后再试",
                retry_after=max(1, math.ceil(retry_after)),
            )
        tokens = []
        for _ in range(units):
            _upstream_calls.append(now)
            tokens.append(now)
        return tokens


def _refund_upstream(tokens: list[float] | None) -> None:
    """退还 _admit_upstream 占用的窗口额度（未发出上游请求的本地拒绝）。"""
    if not tokens:
        return
    with _cache_lock:
        for token in tokens:
            try:
                _upstream_calls.remove(token)
            except ValueError:
                # 已被过窗清理：无需处理
                pass


class WeatherResult(dict):
    """天气结果（与 dict 完全兼容）；``zero_upstream`` 表示本次未发出上游请求。

    /api/weather 在调用前按 IP 记账；本地降级返回的 stale（降级窗口复用、
    全局额度用尽、单飞等待耗尽、并发闸门拒绝）与缓存命中同属零上游，
    端点据此归还本次额度。用属性而不是 JSON 键：不污染 CLI --json、
    技能结果与共享缓存载荷。
    """

    zero_upstream: bool = False


def _zero_upstream_result(data: dict[str, Any]) -> WeatherResult:
    result = WeatherResult(data)
    result.zero_upstream = True
    return result


def fetch_weather(city: str, timeout: float = 8.0) -> dict[str, Any]:
    """查询城市的实时天气与未来 3 天预报。

    同一城市的并发未命中只放行一个线程访问上游，其余线程等待并复用
    结果；成功结果缓存 10 分钟，失败结果缓存 60 秒。缓存键忽略大小写
    与多余空白。上游故障时，若该城市 1 小时内有过成功结果，则沿用旧
    数据并带 ``stale: true`` 标记。

    Raises:
        WeatherError: 城市为空 / 未找到，或 Open-Meteo 不可用且无旧数据可用。
    """
    name = city.strip()
    if not name:
        raise WeatherError("城市不能为空")
    key = _cache_key(name)

    cached = _cache_hit(key)
    if cached is not None:
        return cached
    failed = _failure_hit(key)
    if failed is not None:
        raise WeatherError(failed)
    # 刚降级返回过（60 秒内）：直接复用旧数据，不重打已故障的上游
    degraded = _degraded_hit(key)
    if degraded is not None:
        return _zero_upstream_result(degraded)

    # 单飞：同一城市只让一个线程打上游，其余等待并复用结果。等待者每轮
    # event.wait(timeout*2+1) 后重新登记；轮次用尽仍无结果时按「服务繁忙」
    # 报错——绝不能未抢到名额就自行请求上游（慢上游 / DNS 挂起时所有等待
    # 线程会同时重打，把单飞变成惊群并放大上游请求）
    admitted_tokens: list[float] | None = None
    for _ in range(_FOLLOWER_WAIT_ROUNDS + 1):
        leader, event = _claim_fetch(key)
        if leader:
            # 检查缓存 / 失败 / 降级与登记在途之间可能有别的线程刚好写入
            cached = _cache_hit(key)
            if cached is not None:
                _finish_fetch(key, event)
                return cached
            failed = _failure_hit(key)
            if failed is not None:
                _finish_fetch(key, event)
                raise WeatherError(failed)
            degraded = _degraded_hit(key)
            if degraded is not None:
                _finish_fetch(key, event)
                return _zero_upstream_result(degraded)
            try:
                admitted_tokens = _admit_upstream(_max_upstream_requests(name))
            except WeatherError:
                # 全局额度用尽：先沿用该城市 1 小时内的成功数据。额度是全局
                # 状态，不能按城市写失败缓存——否则窗口释放后该城市仍被钉住
                # 60 秒，额度恢复也看不到天气
                _finish_fetch(key, event)
                entry = _stale_entry(key)
                if entry is not None:
                    _stored_at, stale = entry
                    logger.warning("天气上游额度用尽，沿用最近一次成功数据")
                    _store_degraded(key, stale)
                    return _zero_upstream_result(stale)
                raise
            break
        # 等待领先线程：成功时缓存已写入，直接复用；失败或降级同理
        event.wait(timeout * 2 + 1)
        cached = _cache_hit(key)
        if cached is not None:
            return cached
        failed = _failure_hit(key)
        if failed is not None:
            raise WeatherError(failed)
        degraded = _degraded_hit(key)
        if degraded is not None:
            return _zero_upstream_result(degraded)
    else:
        # 本地单飞等待耗尽同属「本地繁忙」：与闸门繁忙同口径，有旧数据先沿用；
        # 仍不写失败缓存（不是上游故障）
        entry = _stale_entry(key)
        if entry is not None:
            _stored_at, stale = entry
            logger.warning("天气服务繁忙，沿用最近一次成功数据")
            _store_degraded(key, stale)
            return _zero_upstream_result(stale)
        raise WeatherBusyError("天气服务繁忙，请稍后再试")
    try:
        return _fetch_weather_uncached(name, key, timeout)
    except WeatherBusyError as exc:
        # 上游并发闸门繁忙（本地排队）同样不是上游故障：不写失败缓存，
        # 否则名额释放后该城市仍被钉住 60 秒；有旧数据则沿用。未发出上游
        # 请求时退还 _admit_upstream 占用的全局窗口额度（上游 429 是真实
        # 发出的请求，保留计数）
        if admitted_tokens is not None and not getattr(
            exc, "upstream_request_sent", False
        ):
            _refund_upstream(admitted_tokens)
        entry = _stale_entry(key)
        if entry is not None:
            _stored_at, stale = entry
            logger.warning("天气服务繁忙，沿用最近一次成功数据")
            _store_degraded(key, stale)
            if getattr(exc, "upstream_request_sent", False):
                # 上游 429 是真实发出的请求（已计费），不属于零上游
                return stale
            return _zero_upstream_result(stale)
        raise
    except WeatherError as exc:
        message = str(exc)
        # 上游抖动 / 格式异常时沿用最近一次成功数据；城市不存在没有旧数据可用
        entry = None if message.startswith("未找到城市") else _stale_entry(key)
        if entry is not None:
            _stored_at, stale = entry
            logger.warning("天气接口失败，沿用最近一次成功数据")
            # 降级结果单独登记（不写成功缓存）：短窗内复用给并发等待者与后续
            # 请求，但不会刷新「最近一次成功」的时间戳、把 1 小时窗口无限滑动
            _store_degraded(key, stale)
            return stale
        _store_failure(key, message)
        raise
    finally:
        if leader:
            _finish_fetch(key, event)


def _has_cjk(text: str) -> bool:
    return any("一" <= char <= "鿿" for char in text)


def _is_trusted_location(item: dict[str, Any]) -> bool:
    feature = str(item.get("feature_code") or "")
    if feature in _GEO_TRUSTED_FEATURES:
        return True
    try:
        population = int(item.get("population") or 0)
    except (TypeError, ValueError):
        population = 0
    return population >= _GEO_MIN_TRUSTED_POPULATION


def _best_geocode_match(
    name: str, candidates: list[dict[str, Any]]
) -> dict[str, Any]:
    """按「同名优先 → 人口 → 行政级别」排序，取最可信的一条。"""
    wanted = name.strip().casefold()

    def rank(item: dict[str, Any]) -> tuple[int, int, int]:
        item_name = str(item.get("name") or "").strip().casefold()
        exact = 0 if item_name == wanted else 1
        try:
            population = int(item.get("population") or 0)
        except (TypeError, ValueError):
            population = 0
        feature = str(item.get("feature_code") or "")
        return (exact, -population, _GEO_FEATURE_PRIORITY.get(feature, 4))

    return min(candidates, key=rank)


def _geocode_candidates(
    name: str, language: str, timeout: float
) -> list[dict[str, Any]]:
    geo = _get_json(
        GEO_URL,
        {"name": name, "count": 10, "language": language, "format": "json"},
        timeout,
    )
    return [item for item in (geo.get("results") or []) if isinstance(item, dict)]


def _city_name_variant(name: str) -> str:
    """zh 索引的「裸名 / 市后缀」双变体：索引在两种写法间并不一致。

    Open-Meteo 的 zh 地名索引里，部分地级市只登记「X市」（青岛市 / 厦门市），
    部分只登记裸名（北京 / 杭州），同名村庄又大多以裸名存在。补查一个变体
    可以在原名只命中村庄 / 零结果时拿到可信的行政中心。
    """
    if name.endswith("市"):
        # 「沙市」这类本身以「市」结尾的两字地名去掉后会只剩单字，不补查
        return name[:-1] if len(name) > 2 else ""
    return f"{name}市" if len(name) >= 2 else ""


def _geocode(name: str, timeout: float) -> dict[str, Any]:
    """城市名 → 地理编码最优匹配。

    中文名查 zh 索引；别名表里的境外城市先查 en 索引并以可信英文结果为
    准（zh 索引的境外城市排序/覆盖都不可靠），en 无可信结果时才回退 zh
    索引；国内城市的原名只命中同名村庄 / 零结果时补查「裸名 / X市」变体，
    并只在可信候选里挑。
    """
    raw = name.strip()
    if not _has_cjk(raw):
        candidates = _geocode_candidates(raw, "en", timeout)
        if not candidates:
            raise WeatherError(f"未找到城市「{name}」")
        return _best_geocode_match(raw, candidates)

    alias = _CITY_ALIASES_ZH_EN.get(raw)
    if alias:
        # 别名表里的中文境外城市一律以 en 索引为准：zh 索引里可能只有同名
        # 小城（「伦敦」→ 加拿大 London，人口 42 万，按人口门槛也会被当成
        # 可信结果），英文索引才能拿到真正的伦敦 / 纽约 / 罗马。先查 en：
        # 先查 zh 会让它的瞬时失败阻断权威的 en 查询，白耗一次上游请求
        english = [
            item
            for item in _geocode_candidates(alias, "en", timeout)
            if _is_trusted_location(item)
        ]
        if english:
            return _best_geocode_match(alias, english)
    candidates = _geocode_candidates(raw, "zh", timeout)
    trusted = [item for item in candidates if _is_trusted_location(item)]
    if not trusted:
        variant = _city_name_variant(raw)
        if variant:
            extra = _geocode_candidates(variant, "zh", timeout)
            # 变体补查必须与国家口径一致：原名候选全是中国村庄时，
            # 「X市」可能命中境外同名城市（河北市 / 海南市在日本），
            # 按可信度放行会拿日本坐标与 Asia/Tokyo 出预报
            base_codes = {
                str(item.get("country_code") or "").upper()
                for item in candidates
                if item.get("country_code")
            }
            allowed = base_codes or {"CN"}
            extra_trusted = [
                item
                for item in extra
                if _is_trusted_location(item)
                and (
                    not item.get("country_code")
                    or str(item.get("country_code") or "").upper() in allowed
                )
            ]
            if extra_trusted:
                candidates, trusted = extra, extra_trusted
    if not candidates:
        raise WeatherError(f"未找到城市「{name}」")
    return _best_geocode_match(raw, trusted or candidates)


def _fetch_weather_uncached(name: str, key: str, timeout: float) -> dict[str, Any]:
    # 上游并发闸门：Open-Meteo 免费 API 同一客户端超过 5 个并发请求即 429；
    # 等待超过单个请求超时就按繁忙报错，由上层走 stale / 503
    if not _upstream_slots.acquire(timeout=timeout):
        raise WeatherBusyError("天气服务繁忙，请稍后再试")
    try:
        try:
            location = _geocode(name, timeout)
            data = _get_json(
                FORECAST_URL,
                {
                    "latitude": location["latitude"],
                    "longitude": location["longitude"],
                    "current": "temperature_2m,relative_humidity_2m,weather_code",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min",
                    "timezone": str(location.get("timezone") or TIMEZONE_DEFAULT),
                    "forecast_days": 3,
                },
                timeout,
            )
        except requests.RequestException as exc:
            # requests 的异常文本含完整上游 URL 与查询参数（城市名）：只记
            # 异常类型，原始异常由 raise ... from 保留给调用栈
            logger.warning("天气请求失败：%s", type(exc).__name__)
            if getattr(getattr(exc, "response", None), "status_code", None) == 429:
                # 上游限流是「稍后重试」信号，不是本城市失败：不写 60 秒
                # 失败缓存，有旧数据走 stale，没有则按本地繁忙立即允许重试。
                # 429 是真实发出的上游请求：标记后不退还窗口额度
                busy = WeatherBusyError("天气服务繁忙，请稍后再试")
                busy.upstream_request_sent = True  # type: ignore[attr-defined]
                raise busy from exc
            raise WeatherError("天气接口暂时不可用") from exc
        except WeatherError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise WeatherError("天气接口返回格式异常") from exc
    finally:
        _upstream_slots.release()

    result = _parse_weather(name, location, data)
    _store_cache(key, result)
    return result


def _parse_weather(name: str, location: Any, data: Any) -> dict[str, Any]:
    """把 Open-Meteo 响应整理为统一结构；形状异常统一抛 WeatherError。"""
    try:
        if not isinstance(data, dict):
            raise WeatherError("天气接口返回格式异常")
        current_raw = data.get("current") or {}
        daily_raw = data.get("daily") or {}
        if not isinstance(current_raw, dict) or not isinstance(daily_raw, dict):
            raise WeatherError("天气接口返回格式异常")
        dates = daily_raw.get("time") or []
        codes = daily_raw.get("weather_code") or []
        lows = daily_raw.get("temperature_2m_min") or []
        highs = daily_raw.get("temperature_2m_max") or []
        if not all(isinstance(series, list) for series in (dates, codes, lows, highs)):
            raise WeatherError("天气接口返回格式异常")
        daily = []
        for index, date in enumerate(dates[:3]):
            code = codes[index] if index < len(codes) else None
            daily.append(
                {
                    "date": date,
                    "description": _describe(code),
                    "min": lows[index] if index < len(lows) else None,
                    "max": highs[index] if index < len(highs) else None,
                }
            )
        return {
            "city": str(location.get("name") or name),
            "timezone": str(location.get("timezone") or TIMEZONE_DEFAULT),
            "current": {
                "description": _describe(current_raw.get("weather_code")),
                "temperature": current_raw.get("temperature_2m"),
                "humidity": current_raw.get("relative_humidity_2m"),
                "weather_code": current_raw.get("weather_code"),
            },
            "daily": daily,
            "source": {"name": "Open-Meteo", "url": "https://open-meteo.com"},
        }
    except WeatherError:
        raise
    except (AttributeError, IndexError, TypeError, ValueError) as exc:
        raise WeatherError("天气接口返回格式异常") from exc
