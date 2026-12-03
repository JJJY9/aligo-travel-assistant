"""
短期记忆 (Short-term Memory)
存储当前会话最近的对话历史，用于理解上下文和消歧

两种实现：
- ShortTermMemory：进程内列表（默认，零依赖）
- RedisShortTermMemory：Redis List + TTL（配置 REDIS_URL 后由存储工厂自动启用，
  可用于分布式部署的会话共享）
"""
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Sequence

from utils.access_log import _safe_log_text
from utils.log_redact import redact_secret
from utils.timestamps import parse_iso_datetime
from utils.tombstones import DEFAULT_TOMBSTONE_TTL_SEC
from utils.turn_meta import extract_turn_meta

logger = logging.getLogger(__name__)

# Redis 运行中故障的冷却：期间短期记忆回退进程内缓存（多实例共享暂时退化为
# 单实例），60 秒后自动重试；健康检查用它区分「配置了 Redis 但当前降级」
_REDIS_RETRY_COOLDOWN_SEC = 60.0
_redis_degraded_until = 0.0
# 单次持锁重放的时间预算：故障期积压的操作逐条重放，每条最多一次 socket
# 超时（1.5s）外加墓碑 EXISTS。没有预算时同键其它线程会在 journal.lock
# 的无超时 acquire 上长期阻塞（这些线程都在共享线程池里）。
_REPLAY_BUDGET_SEC = 5.0
# 预算耗尽后的按会话键短退避：期间该键的请求直接走影子缓存并登记重放，
# 不再排队等 journal 锁；1 秒后自动重试（Redis 本身没坏，不进 60s 冷却）
_JOURNAL_BUSY_SEC = 1.0
_journal_busy_until: dict[str, float] = {}


class _ReplayBudgetExceeded(RuntimeError):
    """持锁重放超出时间预算：保留队列剩余操作，等下次继续。"""


def _mark_journal_busy(key: str) -> None:
    now = time.monotonic()
    _journal_busy_until[key] = now + _JOURNAL_BUSY_SEC
    if len(_journal_busy_until) > 256:
        for stale_key in [
            item for item, until in _journal_busy_until.items() if until <= now
        ]:
            _journal_busy_until.pop(stale_key, None)


def _journal_is_busy(key: str) -> bool:
    until = _journal_busy_until.get(key)
    return until is not None and time.monotonic() < until
# 最近一次 Redis 操作是否成功：冷却窗口到期不等于恢复（期间可能一次都
# 没成功过），健康接口必须看真实结果，否则 Redis 仍不可用时上报健康
_redis_available = True

# 截断脚本一次性标记的存活时间：标记覆盖「脚本已执行、响应丢失、故障期
# 操作日志排队等待重放」的整段时间。新增类日志在超过 _PENDING_MAX_AGE_SEC
# （= 共享墓碑 TTL，1 小时）后丢弃，删除类操作仍保留重放；没有内容校验的
# truncate 重放只能靠标记识别「已执行」，标记过期后重放会多删一轮并写墓碑
# ——因此 truncate 操作的保留窗口与标记存活期对齐（2 小时），超窗丢弃。
# 标记不会再被重放使用后残留的计数会在 2 小时内自动过期（旧值 30 天让
# 会话删除后依旧留下成批的标记键）。
_OP_MARKER_TTL_SEC = int(2 * DEFAULT_TOMBSTONE_TTL_SEC)

# 第三方 SDK（redis-py）的连接 / 超时异常不是内置 ConnectionError /
# TimeoutError 的子类，按类名识别（与 utils/llm_resilience 的做法一致）。
# ReadOnlyError（主从切换后连到只读副本）/ OutOfMemoryError（noeviction）/
# ClusterDownError / MasterDownError / TryAgainError 是服务端可用性状态，
# 操作本身没问题，恢复后重放可以成功：若按永久错误计入毒操作，同一队首
# 连续 3 次失败就会被静默丢弃，故障期消息永久缺失、已删轮次恢复后复活。
_TRANSIENT_REDIS_ERROR_NAMES = frozenset(
    {
        "ConnectionError",
        "TimeoutError",
        "ReadOnlyError",
        "OutOfMemoryError",
        "ClusterDownError",
        "MasterDownError",
        "TryAgainError",
    }
)

# MISCONF（stop-writes-on-bgsave-error / 磁盘满拒绝写）/ BUSY（长脚本拒绝
# 执行）/ LOADING（停机加载中）没有专用异常类，redis-py 映射成通用
# ResponseError，只能按服务端错误码前缀识别。与 READONLY / OOM 同属
# 服务端可用性状态：读仍可用、恢复后重放能成功。按永久毒操作处理会让
# 同一队首连续失败 3 次后被静默丢弃——已删除的问答在恢复后复活。
_TRANSIENT_REDIS_ERROR_PREFIXES = ("MISCONF", "BUSY", "LOADING")


def _is_transient_redis_error(exc: BaseException) -> bool:
    """是否为「Redis 暂时不可达」类故障（重试有意义，操作本身没问题）。"""
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    if str(exc).startswith(_TRANSIENT_REDIS_ERROR_PREFIXES):
        return True
    return any(
        cls.__name__ in _TRANSIENT_REDIS_ERROR_NAMES for cls in type(exc).__mro__
    )



def redis_short_term_degraded() -> bool:
    """短期记忆是否处于「故障重试冷却」窗口内（内部重试节流用）。"""
    return time.monotonic() < _redis_degraded_until


def redis_short_term_available() -> bool:
    """最近一次 Redis 操作是否成功（健康接口用）。

    与 :func:`redis_short_term_degraded` 的区别：冷却窗口到期但期间没有
    任何成功操作时，本函数仍返回 False——Redis 实际不可用时健康页不能
    因为「冷却结束」就报告恢复。
    """
    return _redis_available


def reset_redis_degraded() -> None:
    """清空降级冷却与失败标记（测试隔离 / 配置热更新后立即重试）。"""
    global _redis_degraded_until, _redis_available
    _redis_degraded_until = 0.0
    _redis_available = True


def note_redis_operation_failure(exc: BaseException) -> None:
    """记录一次不在 ``_call_redis`` 内的真实 Redis 操作失败（清理等）。

    与 ``_call_redis`` 的故障语义一致：连接 / 服务级错误进入 60 秒重试
    冷却并把 ``_redis_available`` 置 False（健康接口「最近一次真实操作」
    的口径保持准确）；确定性错误（WRONGTYPE / ACL）只影响单个键，不改变
    进程级状态。
    """
    global _redis_available, _redis_degraded_until
    if not _is_transient_redis_error(exc):
        return
    _redis_available = False
    _redis_degraded_until = time.monotonic() + _REDIS_RETRY_COOLDOWN_SEC


def note_redis_operation_success() -> None:
    """记录一次不在 ``_call_redis`` 内的真实 Redis 操作成功。

    与 :func:`note_redis_operation_failure` 不对称：只复位「可达」标志，
    不清 60 秒重试冷却。偏好版本键 / 天气共享缓存与短期记忆的成败并不
    等价——主从切换后连到只读副本或 maxmemory noeviction 时，前者读成功、
    后者写失败；若读成功也清零冷却，每轮偏好读取都会把 ``/api/health``
    的降级状态抹成正常，并让下一条注定失败的短期记忆写入绕过节流。
    冷却窗口内降级仍持续；窗口到期后，只要期间有过任意 Redis 操作成功
    （含跨模块的偏好版本键 / 天气缓存），健康接口即按「可达」上报——
    这是 #918 的刻意取舍（没有对话流量时不永久误报降级）；随后若短期
    记忆写入再次失败，会重新进入冷却并如实降级。
    """
    global _redis_available
    _redis_available = True


def session_key(session_id: str, user_id: str = "") -> str:
    """Redis 中一个会话对应的键名。

    传入 user_id 时按用户隔离（``aligo:session:{user}:{id}:messages``），
    避免不同用户恰好复用同一 session_id 时共享上下文；不传时保留旧格式，
    仅用于清理历史遗留键。
    """
    if user_id:
        return f"aligo:session:{user_id}:{session_id}:messages"
    return f"aligo:session:{session_id}:messages"


def applied_key(key: str) -> str:
    """会话消息键对应的「已追加 op_id」集合键（幂等重放用，TTL 同消息）。"""
    return f"{key}:applied"


def seen_key(key: str) -> str:
    """会话消息键对应的「已写入消息内容指纹」集合键（TTL 同消息）。

    跨实例 / 回填去重：同一批来自长期记忆的消息（角色 + 内容 + 时间戳
    相同）经任一实例写入后，其它实例的重放 / 回填据此跳过，不会把同一
    问答再推一遍、把真实旧轮次挤出窗口。
    """
    return f"{key}:seen"


def seen_queue_key(key: str) -> str:
    """``seen`` 集合的写入顺序队列（与集合一一对应的指纹列表）。

    Redis 集合无序、无法按写入时刻淘汰，``_ADD_MESSAGES_LUA`` 只能在
    每次 SADD 时把指纹 RPUSH 进这个队列，再按队列长度把最旧的指纹连同
    集合成员一起淘汰——否则长活会话的 seen 只增不减（每条消息 32 字节
    孤儿指纹，且每次 push 都把 TTL 续期，永远不会过期）。
    """
    return f"{key}:seenq"


def tomb_key(key: str) -> str:
    """会话消息键对应的「已删除消息内容指纹」墓碑集合键（TTL 同消息）。

    truncate / 精确删除只删用户主动删除的轮次：把它们的指纹写进墓碑，
    ``_ADD_MESSAGES_LUA`` 命中墓碑一律跳过——故障重放 / 长期记忆回填不能把
    已删除的问答写回窗口。与 ``seen`` 分开：seen 表达「曾写入 / 去重」，
    墓碑表达「已删除」——删空整键时 seen 可以清（回填恢复被窗口裁掉的
    更早轮次），已删除内容仍由墓碑挡住；clear / 会话删除同时清墓碑。
    """
    return f"{key}:tomb"


def tomb_queue_key(key: str) -> str:
    """``:tomb`` 集合的写入顺序队列（与集合一一对应的指纹列表）。

    与 ``seenq`` 同一动机：墓碑每次写入都刷新 TTL，长活会话内只增不减
    （每删除一轮留下 1-2 个 32 字节指纹），Redis 无 maxmemory 时持续
    膨胀、allkeys-lru 时会挤占其它会话键。队列按写入顺序保留最近
    ``max(4096, window*256)`` 个指纹，淘汰时同步 SREM 集合成员。
    """
    return f"{key}:tombq"


def _iso_order_key(value: Any) -> str:
    """ISO 时间戳的字典序比较键（与 Lua ``timestamp_key`` 同一口径）。

    空格分隔归一为 ``'T'``、截断到微秒（26 字符）；缺失 / 非字符串返回
    空串（不参与比较）。
    """
    if not isinstance(value, str) or len(value) < 10:
        return ""
    normalized = value
    if len(normalized) >= 11 and normalized[10] == " ":
        normalized = normalized[:10] + "T" + normalized[11:]
    return normalized[:26]


def _local_offset_at(epoch: float) -> timedelta:
    """该时刻的进程本地 UTC 偏移（按当日 DST 规则，而不是当前时刻）。"""
    local_wall = datetime.fromtimestamp(epoch)
    utc_wall = datetime.fromtimestamp(epoch, timezone.utc).replace(tzinfo=None)
    return local_wall - utc_wall


# DST 回拨的重复窗口宽度（常见 1 小时，Lord Howe 等 30 分钟）：epoch
# 向前移动这些量仍得到同一墙钟，说明该时刻是「重复小时的第二次出现」
_SECOND_OCCURRENCE_DELTAS = (1800.0, 3600.0, 7200.0)


def _local_wall_is_second_occurrence(epoch: float) -> bool:
    """该时刻是否落在 DST 回拨重复小时的第二次出现。

    不能用 ``astimezone()`` 返回值判断：无参 ``astimezone()`` 的 tzinfo 是
    定值偏移，``fold`` 恒为 0，夏令时地区也识别不出歧义。第二次出现的
    特征是「向前移动回拨量后本地墙钟不变」（第一次出现则向后移动才不变）。
    """
    wall = datetime.fromtimestamp(epoch)
    return any(
        datetime.fromtimestamp(epoch - delta) == wall
        for delta in _SECOND_OCCURRENCE_DELTAS
    )


def _canonical_timestamp(value: Any) -> str | None:
    """调用方时间戳统一为本地 naive ISO（与 ``datetime.now().isoformat()``
    同形）；空 / 非法返回 None。

    PostgreSQL 回读的时间戳带连接会话时区偏移（``10:00+08:00``）：换算成
    同一时刻的本地 naive 串后，Redis 实时副本 / 回填副本 / 影子缓存的
    时间戳逐字节一致——内容指纹（角色+内容+原始时间戳）才能跨来源命中。
    注意这里用的是**进程本地时区**：多实例共享 Redis / PostgreSQL 时必须
    统一各实例的 TZ（建议全部设为 UTC），仅时钟同步不足以保证跨实例
    指纹、有序插入与截断守卫口径一致。升级前以 naive 串写入 seen 集合的
    旧指纹继续匹配；升级前经 PG 回填写入的 aware 串指纹（若有）在消息
    TTL 窗口内不会命中，属一次性的发布过渡影响。

    naive 输入也先经解析再格式化：ISO 基本格式（``20261202T163641``）与
    空格分隔写法在同一天按字典序恒大于扩展格式，Lua 排序键 / 截断守卫
    会把过去的消息误判为未来；归一化后与实时写入同形。DST 回拨的重复
    小时里，第二次出现的时刻保留本地偏移：两个不同绝对时刻折叠成同一
    naive 串会让内容指纹碰撞、第二条被当作重复丢弃。"""
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return value
    try:
        if parsed.tzinfo is None:
            return parsed.isoformat()
        local = parsed.astimezone()
        naive_local = local.replace(tzinfo=None)
        try:
            epoch = parsed.timestamp()
        except (OverflowError, OSError, ValueError):
            return naive_local.isoformat()
        # 用该时刻的 localtime 墙钟（按当日 DST 规则），而不是 astimezone()
        # 的定值偏移推算结果
        wall = datetime.fromtimestamp(epoch)
        if _local_wall_is_second_occurrence(epoch):
            return wall.replace(
                tzinfo=timezone(_local_offset_at(epoch))
            ).isoformat()
        return wall.isoformat()
    except (OverflowError, ValueError, OSError):
        return value


def message_content_id(message: dict[str, Any]) -> str:
    """消息内容指纹：角色 + 内容 + 时间戳的 sha256 前缀。

    与随机 op_id 不同，同一历史消息在任何实例 / 任何时刻都得到同一指纹：
    回填与故障重放用它在 Redis 侧做跨实例内容去重。实时消息的时间戳唯一，
    正常重复提问（内容相同、时间不同）不会被误判为同一条。

    时间戳在入口处经 ``_canonical_timestamp`` 统一为本地 naive ISO：
    同一后端 / 同一部署（进程时区一致）下不同进程写同一消息得到逐字节
    相同的指纹串；跨时区混布时指纹不一致，见 ``_canonical_timestamp``
    的部署前提。"""
    import hashlib

    raw = json.dumps(
        [
            str(message.get("role") or ""),
            str(message.get("content") or ""),
            str(message.get("timestamp") or ""),
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _assistant_turn_id_after(
    messages: Sequence[dict[str, Any]], index: int
) -> str:
    """回填历史里用户消息的回合 id：取紧随其后助手消息的 _meta。

    长期记忆只把 ``client_turn_id`` 写在助手消息的 ``_meta`` 里；回填时
    把它补到对应用户消息的 metadata 上，重启 / LRU 淘汰后回填的旧轮次
    也能按回合 id 精确截断（否则只能退回文本匹配）。
    """
    for item in messages[index + 1 :]:
        if not isinstance(item, dict):
            continue
        if item.get("role") != "assistant":
            continue
        content = item.get("content")
        if not isinstance(content, str):
            return ""
        meta = extract_turn_meta(content)
        if isinstance(meta, dict):
            return str(meta.get("client_turn_id") or "")
        return ""
    return ""


# 原子地删除最后一轮（助手 + 用户）消息。ARGV[1] 为 "1" 时校验最后一条
# 用户提问的内容是否等于 ARGV[2]（不一致则不删除），避免与并发写入交错。
_TRUNCATE_LAST_TURN_LUA = """
local key = KEYS[1]
local marker = nil
if #KEYS >= 2 then marker = KEYS[2] end
local seenq = nil
if #KEYS >= 3 then seenq = KEYS[3] end
local check = ARGV[1]
local expected = ARGV[2]
local marker_ttl = ARGV[3]
local cutoff = ARGV[4]
-- 故障重放的一次性标记：脚本已执行（含「无需删除」）但响应丢失时，重试凭
-- 标记不再重复删除。脚本在 Redis 中原子执行，标记与删除不存在「只置标记
-- 未删除」的中间态。删除明细（含消息原文）存在与标记同寿（2 小时重放
-- 窗口）的 ``<标记>:del`` 旁键里，重放据此补写 :tomb 墓碑——响应丢失后
-- 调用方拿不到删除内容，而删空分支已在脚本内清掉 seen，不补写墓碑会让
-- 跨实例排队重放把已删除问答写回窗口。标记本身只存计数（存活 2 小时，
-- 与重放窗口对齐）：既保持「重放不再删一次」的语义，又不会让已删除的
-- 用户内容滞留整个标记生命周期。
local marker_payload = '{"count":-1,"deleted":[]}'
if marker then
  local prior = redis.call('GET', marker)
  if prior then
    local detail = redis.call('GET', marker .. ':del')
    if detail then return detail end
    return prior
  end
  if marker_ttl and marker_ttl ~= '' then
    redis.call('SET', marker, marker_payload, 'EX', tonumber(marker_ttl))
  end
end
local n = redis.call('LLEN', key)
if n == 0 then return 0 end
local last_raw = redis.call('LINDEX', key, -1)
local last_ok, last = pcall(cjson.decode, last_raw)
local count = 1
local user_raw = nil
if last_ok and type(last) == 'table' and last['role'] == 'assistant' then
  if n >= 2 then
    local prev_raw = redis.call('LINDEX', key, -2)
    local prev_ok, prev = pcall(cjson.decode, prev_raw)
    if prev_ok and type(prev) == 'table' and prev['role'] == 'user' then
      count = 2
      user_raw = prev_raw
    end
  end
elseif last_ok and type(last) == 'table' and last['role'] == 'user' then
  user_raw = last_raw
end
-- 时间戳归一（与 _ADD_MESSAGES_LUA 的 timestamp_key 同一口径）：cutoff
-- 与消息时间戳按同一格式比较，空格分隔 / 超长微秒不会让在线与降级两条
-- 路径对同一请求得出相反结论
local function timestamp_key(value)
  if type(value) ~= 'string' or #value < 10 then
    return ''
  end
  local normalized = value
  if string.sub(normalized, 11, 11) == ' ' then
    normalized = string.sub(normalized, 1, 10)
      .. 'T' .. string.sub(normalized, 12)
  end
  if #normalized > 26 then
    normalized = string.sub(normalized, 1, 26)
  end
  return normalized
end
-- 回合 id 校验（跨实精确截断）：另一实例正在生成同文本提问时，只按
-- 文本匹配会误删对方的轮次；传入 turn_id 时要求末尾用户消息的
-- metadata.client_turn_id 完全一致。消息没有回合 id（长期记忆回填 /
-- 旧数据 / CLI）时退回内容校验，不能因缺 id 拒删——那会把已删除的
-- 旧提问继续留在短期上下文里。空串 turn_id 视为「无回合 id」。
-- 完全匹配的回合 id 是精确身份（回合 id 全局唯一）：跳过下面的 cutoff
-- 守卫——时钟回拨 / 导入自超前机器的未来时间戳不应挡住显式删除，
-- 否则长期记忆已删、短期留着，已删除的问答会继续进入模型上下文
local turn_id = ARGV[5]
local identified = false
if turn_id and turn_id ~= '' then
  if user_raw == nil then return 0 end
  local tid_ok, tid_msg = pcall(cjson.decode, user_raw)
  if not tid_ok or type(tid_msg) ~= 'table' then return 0 end
  local meta = tid_msg['metadata']
  local got = ''
  if type(meta) == 'table' and type(meta['client_turn_id']) == 'string' then
    got = meta['client_turn_id']
  end
  if got ~= '' and got ~= turn_id then return 0 end
  identified = got ~= ''
end
-- 只删除「发起时刻之前」的末尾轮次：迟到的重放（含无内容校验的无条件
-- 删除）不会误删故障期间其它实例新写入的轮次。cutoff 与消息时间戳都是
-- 各实例本地时钟的 ISO 字符串，前提是同一部署内各实例时钟基本同步
-- （容器部署通常为 UTC）；时钟偏差超过故障窗口时不保证判断正确
if not identified and cutoff and cutoff ~= '' and user_raw ~= nil then
  local cut_ok, cut_msg = pcall(cjson.decode, user_raw)
  if cut_ok and type(cut_msg) == 'table' then
    local msg_time = timestamp_key(cut_msg['timestamp'])
    local cut_time = timestamp_key(cutoff)
    if msg_time ~= '' and cut_time ~= '' and msg_time > cut_time then
      return 0
    end
  end
end
if check == '1' then
  if user_raw == nil then return 0 end
  local msg_ok, msg = pcall(cjson.decode, user_raw)
  if not msg_ok or type(msg) ~= 'table' or msg['role'] ~= 'user' then return 0 end
  local content = msg['content']
  if type(content) ~= 'string' then return 0 end
  -- Python 端用 str.strip()（全 Unicode 空白），Lua 的 %s 只覆盖 ASCII。
  -- 两侧必须按同一字符集裁剪两端空白，否则带全角空格的提问会被误判为
  -- 不一致（长期记忆删了、短期记忆还留着旧一轮）。多字节空白只按精确
  -- 字节序列用 string.sub 比对，绝不写进字符类或加量词——那会匹配到
  -- 汉字（如「丠」= E4 B8 A0）的末尾字节，裁出非法 UTF-8；也不能全局
  -- 替换，否则提问内部的空白被改掉，与 expected 对不上。
  -- ws 与 Python str.isspace() 的多字节部分一致（ASCII 空白与 0x1C-0x1F
  -- 在 ws_at 里按字节判断）。用「逐字节前进 / 回退」的线性扫描，而不是
  -- 每轮 gsub 整串：4000 字的纯空白提问在 Redis 单线程里不会退化到
  -- O(n^2) 的长阻塞。
  local ws = {
    '\\194\\133', '\\194\\160', '\\225\\154\\128',
    '\\226\\128\\128', '\\226\\128\\129', '\\226\\128\\130',
    '\\226\\128\\131', '\\226\\128\\132', '\\226\\128\\133',
    '\\226\\128\\134', '\\226\\128\\135', '\\226\\128\\136',
    '\\226\\128\\137', '\\226\\128\\138', '\\226\\128\\168',
    '\\226\\128\\169', '\\226\\128\\175', '\\226\\129\\159',
    '\\227\\128\\128'
  }
  local function ascii_ws(byte)
    if byte == nil then return false end
    return byte == 32 or (byte >= 9 and byte <= 13) or (byte >= 28 and byte <= 31)
  end
  local function ws_at(s, pos)
    if ascii_ws(string.byte(s, pos)) then return 1 end
    for _, w in ipairs(ws) do
      if string.sub(s, pos, pos + #w - 1) == w then return #w end
    end
    return 0
  end
  local function ws_before(s, pos)
    if ascii_ws(string.byte(s, pos)) then return 1 end
    for _, w in ipairs(ws) do
      local size = #w
      if pos >= size and string.sub(s, pos - size + 1, pos) == w then
        return size
      end
    end
    return 0
  end
  local function strip_ends(s)
    local total = #s
    local head = 1
    while head <= total do
      local size = ws_at(s, head)
      if size == 0 then break end
      head = head + size
    end
    local tail = total
    while tail >= head do
      local size = ws_before(s, tail)
      if size == 0 then break end
      tail = tail - size
    end
    if tail < head then return '' end
    return string.sub(s, head, tail)
  end
  if strip_ends(content) ~= expected then return 0 end
end
local deleted = {}
if count >= n then
  for i = 0, n - 1 do
    deleted[#deleted + 1] = redis.call('LINDEX', key, i)
  end
  redis.call('DEL', key)
  -- 删空整键时 seen 一并清：回填需要能恢复「仅被窗口裁出、从未删除」
  -- 的更早轮次；本次删除的条目由调用方写入 :tomb 墓碑（ARGV[6] 是
  -- 目标键的 seen 名），重放不会复活已删除内容
  local seen = ARGV[6]
  if seen and seen ~= '' then redis.call('DEL', seen) end
  if seenq then redis.call('DEL', seenq) end
else
  for i = -count, -1 do
    deleted[#deleted + 1] = redis.call('LINDEX', key, i)
  end
  redis.call('LTRIM', key, 0, -count - 1)
end
-- 返回删除明细：调用方据此把被删消息的指纹写入 :tomb 墓碑。明细同时写进
-- 短 TTL 的 ``<标记>:del`` 旁键（ARGV[7] 为排队重放窗口）：响应丢失时
-- 重放从旁键取删除明细补写墓碑；标记本身只留计数（见脚本开头）
local out = cjson.encode({count = count, deleted = deleted})
if marker and marker_ttl and marker_ttl ~= '' then
  local detail_ttl = ARGV[7]
  if detail_ttl and detail_ttl ~= '' then
    redis.call('SET', marker .. ':del', out, 'EX', tonumber(detail_ttl))
  end
  redis.call(
    'SET', marker, cjson.encode({count = count}),
    'EX', tonumber(marker_ttl)
  )
end
return out
"""

# 按完整消息项（含时间戳，实际唯一）精确删除故障期间从影子缓存裁掉的
# 消息：LREM 0 删除所有完全相等的项，原子执行，不触碰其它实例写入的新
# 轮次。逐条条件式 LTRIM 只能在「要删的一轮仍是列表末尾」时生效；恢复
# 重放时其它实例可能已追加新消息，届时条件不成立就会把已删除的轮次留在
# Redis 里。
_REMOVE_MESSAGES_LUA = """
local key = KEYS[1]
local seen = KEYS[2]
local seenq = nil
if #KEYS >= 3 then seenq = KEYS[3] end
for i = 1, #ARGV do
  redis.call('LREM', key, 0, ARGV[i])
end
-- 删空时清 seen（回填恢复被窗口裁出的更早轮次）；本次删除的条目由
-- 调用方写入 :tomb 墓碑，重放不会复活已删除内容
if seen and redis.call('LLEN', key) == 0 then
  redis.call('DEL', seen)
  if seenq then redis.call('DEL', seenq) end
end
return 1
"""

# 原子写入删除墓碑：SADD 指纹、EXPIRE、SREM seen 在同一脚本内完成——分开
# 执行时「SADD 成功、EXPIRE 失败 / 进程退出」会留下没有 TTL 的 :tomb 键
# 永不自动过期（同 session_id 复用后回填被永久跳过）。SREM 放在 EXPIRE
# 之后：即使中途出错，已删除指纹仍留在 seen 里继续挡重放，保护不变。
# TTL 由调用方取「消息 TTL 与排队重放窗口（_PENDING_MAX_AGE_SEC = 共享墓碑
# TTL）的较大者」——REDIS_TTL_SEC 调小于 3600 时墓碑不能先于迟到重放过期。
# 删除与墓碑写入是两次 EVAL：删空分支已在截断脚本里清掉 seen，间隙里另一
# 实例排队的同内容 add 重放（内容指纹相同、seen 已空、墓碑未写）会把用户
# 刚删除的问答写回窗口；墓碑事后补写只挡未来写入，不会清理已溜进来的副本。
# 因此同一脚本内按删除明细原文 LREM 消息列表（与 _REMOVE_MESSAGES_LUA 的
# 「完整载荷 LREM 0」同语义，时间戳微秒级唯一，只会删掉这一条被删消息的
# 副本），关闭「先复活、后补墓碑」的窗口。
# KEYS: 墓碑，seen，seenq，(可选)消息列表键，(可选)tombq
# ARGV: TTL，指纹条数 N，tombq 上限，随后 N 个指纹，再随后为删除明细原文
# （LREM 用）
_RECORD_TOMBSTONES_LUA = """
local tomb = KEYS[1]
local seen = KEYS[2]
local seenq = nil
if #KEYS >= 3 then seenq = KEYS[3] end
local messages = nil
if #KEYS >= 4 then messages = KEYS[4] end
local tombq = nil
if #KEYS >= 5 then tombq = KEYS[5] end
local ttl = tonumber(ARGV[1])
local id_count = tonumber(ARGV[2]) or 0
local cap = tonumber(ARGV[3]) or 0
local first_id = 4
local last_id = 3 + id_count
-- 升级前的墓碑集合没有配套队列：一次性按现有成员接管（沿用剩余 TTL），
-- 此后每次写入都能按队列修剪。必须在 SADD 循环之前执行，否则队列已被
-- 新指纹填上，「队列为空」的迁移条件永远不成立。
if tombq and redis.call('LLEN', tombq) == 0
   and redis.call('SCARD', tomb) > 0 then
  for _, hash in ipairs(redis.call('SMEMBERS', tomb)) do
    redis.call('RPUSH', tombq, hash)
  end
  local tomb_ttl = redis.call('TTL', tomb)
  if tomb_ttl and tomb_ttl > 0 then
    redis.call('EXPIRE', tombq, tomb_ttl)
  end
end
for i = first_id, last_id do
  -- SADD 返回 1 才入队：队列与集合一一对应，淘汰队列项时不会误删后来
  -- 重新加入的同指纹成员。先 LREM 同指纹旧队列项：解禁用非事务
  -- pipeline 部分执行（SREM 已落、LREM 未落）会留下「集合没有、队列
  -- 还有」的孤儿项，重新删除时若直接 RPUSH 会出现重复项，后续裁剪
  -- 弹出旧副本时会把仍在生效的集合成员误删
  if redis.call('SADD', tomb, ARGV[i]) == 1 and tombq then
    redis.call('LREM', tombq, 0, ARGV[i])
    redis.call('RPUSH', tombq, ARGV[i])
  end
end
redis.call('EXPIRE', tomb, ttl)
for i = first_id, last_id do
  redis.call('SREM', seen, ARGV[i])
  -- 队列与集合一一对应：SREM 的同时把队列项一并移除，否则淘汰旧队列项时
  -- 会把同指纹后来重新加入的集合成员误删
  if seenq then redis.call('LREM', seenq, 0, ARGV[i]) end
end
if tombq then
  if cap > 0 then
    local tomb_excess = redis.call('LLEN', tombq) - cap
    if tomb_excess > 0 then
      local tomb_evicted = redis.call('LRANGE', tombq, 0, tomb_excess - 1)
      redis.call('LTRIM', tombq, tomb_excess, -1)
      for _, hash in ipairs(tomb_evicted) do
        -- 队列里仍存在同指纹副本（中断解禁遗留的重复项）时不能 SREM：
        -- 被裁掉的只是旧副本，集合成员仍由新副本代表、墓碑仍在生效
        if not redis.call('LPOS', tombq, hash) then
          redis.call('SREM', tomb, hash)
        end
      end
    end
  end
  redis.call('EXPIRE', tombq, ttl)
end
-- 删除与墓碑之间的间隙里被重放写回的同一条消息：与墓碑写入原子清掉
if messages then
  for i = last_id + 1, #ARGV do
    redis.call('LREM', messages, 0, ARGV[i])
  end
end
return 1
"""

# 故障期清空的延迟重放：只删除「清空发起时刻（cutoff）之前」写入的消息，
# 保留之后由其它实例写入的新消息。会话删除后墓碑过期、session_id 被合法
# 复用时，新会话的消息时间戳晚于 cutoff，不会被迟到的清空误删；旧对话
# 则一定早于 cutoff，会被清掉——不依赖操作年龄，也不怕故障持续很久。
# 无时间戳的条目保守保留。ARGV[1] 为空时退化为整键删除（兼容旧日志）。
_CLEAR_BEFORE_LUA = """
local key = KEYS[1]
local seen = KEYS[2]
local tomb = KEYS[3]
local seenq = nil
if #KEYS >= 4 then seenq = KEYS[4] end
local tombq = nil
if #KEYS >= 5 then tombq = KEYS[5] end
local cut = ARGV[1]
local n = redis.call('LLEN', key)
if cut == '' then
  redis.call('DEL', key)
  if seen then redis.call('DEL', seen) end
  if seenq then redis.call('DEL', seenq) end
  if tomb then redis.call('DEL', tomb) end
  if tombq then redis.call('DEL', tombq) end
  return n
end
-- 时间戳归一（与 _TRUNCATE_LAST_TURN_LUA 同一口径）：空格分隔 / 超长
-- 微秒归一后再比较，迟到的清空重放不会把带非规范时间戳的新消息误删
local function timestamp_key(value)
  if type(value) ~= 'string' or #value < 10 then
    return ''
  end
  local normalized = value
  if string.sub(normalized, 11, 11) == ' ' then
    normalized = string.sub(normalized, 1, 10)
      .. 'T' .. string.sub(normalized, 12)
  end
  if #normalized > 26 then
    normalized = string.sub(normalized, 1, 26)
  end
  return normalized
end
local cut_key = timestamp_key(cut)
local stale = {}
for i = 0, n - 1 do
  local raw = redis.call('LINDEX', key, i)
  local ok, msg = pcall(cjson.decode, raw)
  if ok and type(msg) == 'table' then
    local ts = timestamp_key(msg['timestamp'])
    if ts ~= '' and cut_key ~= '' and ts <= cut_key then
      stale[#stale + 1] = raw
    end
  end
end
for _, raw in ipairs(stale) do
  redis.call('LREM', key, 0, raw)
end
-- 列表删空时一并删除 seen 与 tomb（与在线 clear / 会话删除同一契约）：
-- 清空后旧历史应由回填恢复；截断 / 精确删除路径则相反——它们刻意清
-- seen 但保留/写入 tomb 墓碑（见 _TRUNCATE_LAST_TURN_LUA）
if seen and redis.call('LLEN', key) == 0 then
  redis.call('DEL', seen)
  if seenq then redis.call('DEL', seenq) end
  if tomb then redis.call('DEL', tomb) end
  if tombq then redis.call('DEL', tombq) end
end
return #stale
"""

# 幂等追加消息：以 op_id 在 applied 集合中记账，与时间序插入在同一脚本里
# 原子完成。故障期重放时同一条消息（同 op_id）不会重复追加；而只按消息列表
# 去重无法区分「已追加但被新消息挤出窗口」与「从未写入」——前者应跳过，
# 后者必须补写，靠窗口内容判断会静默丢消息。
# seen 集合按「角色 + 内容 + 时间戳」指纹去重：另一实例的回填 / 重放已写入
# 同一条消息时，本次重放跳过，跨实例的重复回填不会把同一问答推两遍。
# ARGV: 窗口大小、消息 TTL、墓碑 TTL（下限口径由调用方取
# max(消息 TTL, 排队重放窗口)），然后每四条为一组
# (op_id, content_hash, mode, payload)。
_ADD_MESSAGES_LUA = """
local key = KEYS[1]
local applied = KEYS[2]
local seen = KEYS[3]
local tomb = KEYS[4]
local seenq = KEYS[5]
local deleted = KEYS[6]
local window = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local tomb_ttl = tonumber(ARGV[3])
local pushed = 0

-- 会话删除墓碑与追加在同一脚本里原子检查：故障重放的「检查未删除 → 批量
-- EVAL」之间删除方可能已清空会话键，晚到的重放会把已删除对话重新写回。
-- 删除进行中（墓碑有效）一律拒绝追加，与 Python 侧的预检查同语义。
-- KEYS[6] 缺省（旧调用方 / 测试直接传 5 个键）时保持旧行为
if deleted and redis.call('EXISTS', deleted) == 1 then
  return 0
end

-- 升级前的 seen 集合没有配套队列：一次性按任意顺序接管现有指纹（沿用
-- seen 的剩余 TTL），此后每次追加都能按队列修剪。必须放在推送循环之前：
-- 循环里的 SADD 会先把队列填上，之后再检测「队列为空」就永远不成立。
if redis.call('LLEN', seenq) == 0 and redis.call('SCARD', seen) > 0 then
  for _, hash in ipairs(redis.call('SMEMBERS', seen)) do
    redis.call('RPUSH', seenq, hash)
  end
  local seen_ttl = redis.call('TTL', seen)
  if seen_ttl and seen_ttl > 0 then
    redis.call('EXPIRE', seenq, seen_ttl)
  end
end

-- 时间序插入（v2.0）：回填的历史消息必须按 timestamp 放到对应位置。
-- 无条件 RPUSH 会把更旧的消息放到窗口尾部，LTRIM 随后把真实的最近轮次
-- 挤出窗口。实时消息走 append 模式，不参与时间排序。
--
-- 时间戳键保留到微秒（26 字符）并把空格分隔符归一为 'T'：Python
-- datetime.isoformat() 带微秒，只截到秒会让同一秒内的回填消息失去顺序；
-- 空格 / T 两种写法的字典序不同（空格 < 'T'），不归一会直接比较错。
local function timestamp_key(value)
  if type(value) ~= 'string' or #value < 10 then
    return ''
  end
  local normalized = value
  if string.sub(normalized, 11, 11) == ' ' then
    normalized = string.sub(normalized, 1, 10)
      .. 'T' .. string.sub(normalized, 12)
  end
  if #normalized > 26 then
    normalized = string.sub(normalized, 1, 26)
  end
  return normalized
end

local function insert_ordered(payload)
  local ok, msg = pcall(cjson.decode, payload)
  local new_ts = ''
  if ok and type(msg) == 'table' then
    new_ts = timestamp_key(msg['timestamp'])
  end
  if new_ts == '' then
    redis.call('RPUSH', key, payload)
    return
  end
  local n = redis.call('LLEN', key)
  local insert_after = -1
  for index = n - 1, 0, -1 do
    local raw = redis.call('LINDEX', key, index)
    local ok_old, old = pcall(cjson.decode, raw)
    local old_ts = ''
    if ok_old and type(old) == 'table' then
      old_ts = timestamp_key(old['timestamp'])
    end
    if old_ts ~= '' and old_ts <= new_ts then
      insert_after = index
      break
    end
    -- 旧条目没有可比时间戳（升级前的历史）：跳过继续向前找锚点。
    -- 不能退回 RPUSH——那会把旧历史放到窗口尾部、挤出真正的最近轮次
  end
  if insert_after >= 0 then
    local anchor = redis.call('LINDEX', key, insert_after)
    redis.call('LINSERT', key, 'AFTER', anchor, payload)
  else
    redis.call('LPUSH', key, payload)
  end
end

local function insert_payload(payload, mode)
  if mode == 'append' then
    -- 实时消息永远追加：时钟回拨 / 多实例时间偏差时按时间插入可能把
    -- 新消息放到窗口头部，随后的 LTRIM 直接把它丢掉
    redis.call('RPUSH', key, payload)
    return
  end
  insert_ordered(payload)
end

for i = 4, #ARGV, 4 do
  local op_id = ARGV[i]
  local content_hash = ARGV[i + 1]
  local mode = ARGV[i + 2]
  local payload = ARGV[i + 3]
  local skip = redis.call('SISMEMBER', applied, op_id) == 1
  if not skip and content_hash ~= ''
     and redis.call('SISMEMBER', seen, content_hash) == 1 then
    skip = true
  end
  if not skip and content_hash ~= ''
     and redis.call('SISMEMBER', tomb, content_hash) == 1 then
    -- 已删除消息的墓碑：重放 / 回填不能把它写回窗口（seen 可能已被
    -- 删空整键的清空动作一并清掉）
    skip = true
  end
  if not skip then
    -- 先插入再登记：脚本不回滚，若先 SADD 后插入失败（WRONGTYPE /
    -- 内存不足），op_id 已被当作「已追加」写入 applied，恢复重放会永久
    -- 跳过这条消息。插入出错时脚本中断，op_id 不落 applied，重放可补写。
    insert_payload(payload, mode)
    redis.call('SADD', applied, op_id)
    if content_hash ~= ''
       and redis.call('SADD', seen, content_hash) == 1 then
      -- 指纹队列与集合一一对应（SREM 处同步 LREM）：集合无序，只能靠
      -- 队列按写入时刻淘汰，见下方修剪
      redis.call('RPUSH', seenq, content_hash)
    end
    pushed = pushed + 1
  end
end
if pushed > 0 then
  redis.call('LTRIM', key, -window, -1)
  redis.call('EXPIRE', key, ttl)
  redis.call('EXPIRE', applied, ttl)
  redis.call('EXPIRE', seen, ttl)
  -- 墓碑 TTL 不能低于排队重放窗口（tomb_ttl）：REDIS_TTL_SEC 调小于 1 小时
  -- 时，每次追加都把 :tomb 刷成消息 TTL，晚到的跨实例重放会在墓碑过期后
  -- 把用户已删除的问答写回窗口
  redis.call('EXPIRE', tomb, tomb_ttl)
  -- seen 修剪：只为「最近 window*4 条」指纹保留去重记录。无界增长的长活
  -- 会话会让集合只增不减（每次 push 还续期，永不自动过期）
  local keep = window * 4
  local excess = redis.call('LLEN', seenq) - keep
  if excess > 0 then
    local evicted = redis.call('LRANGE', seenq, 0, excess - 1)
    redis.call('LTRIM', seenq, excess, -1)
    for _, hash in ipairs(evicted) do
      redis.call('SREM', seen, hash)
    end
  end
  redis.call('EXPIRE', seenq, ttl)
end
return pushed
"""


class _PendingJournal:
    """进程内按会话键共享的故障期操作日志。

    「删除最后一轮」对未命中会话缓存的会话会临时创建短期记忆对象、调用后
    立即丢弃；日志若只挂在实例上，排队的删除永远不会被重放。按 Redis 键
    共享后，同进程内任何后续的短期记忆实例都会先重放它。其它进程在故障
    期间无法得知这些变更（Redis 不可用），恢复后由本进程的下一次访问补上。
    """

    __slots__ = ("lock", "ops", "stuck", "started_at")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.ops: list[tuple[str, Any]] = []
        # 首条操作的入队时刻：超过删除保护窗口（墓碑 TTL）的排队操作
        # 不能再安全重放（墓碑已过期，可能复活已删除会话）
        self.started_at: float | None = None
        # 队首操作的连续失败计数：确定性错误（键类型损坏 / 载荷无法编码
        # 等）每次重试都会失败，连续三次后丢弃该操作，避免整本日志卡死
        self.stuck: tuple[str, int] = ("", 0)


_PENDING_JOURNALS: dict[str, _PendingJournal] = {}
_PENDING_JOURNALS_LOCK = threading.Lock()
# 注册表总量上限：正常路径下日志在重放后立即移除，只有长时间故障且不断
# 出现新会话时才会积累；超过上限时优先淘汰已空的最旧日志，其次丢弃最旧
# 会话的待重放操作（记录警告），避免进程内存无界增长
_PENDING_JOURNALS_MAX = 2048
# 排队操作的最大存活时间：与共享墓碑 TTL 对齐。墓碑过期后无法再判断排队
# 的新增是否属于已删除会话（纪元未参与重放检查），重放可能把已删除对话
# 写回 Redis——长时间故障后宁可有界丢弃
_PENDING_MAX_AGE_SEC = DEFAULT_TOMBSTONE_TTL_SEC
# 截断删除明细旁键的 TTL：截断操作本身按标记存活期（_OP_MARKER_TTL_SEC，
# 2 小时）保留重放，明细若只活 1 小时，故障后 1–2 小时的迟到重放只能拿回
# 计数、拿不回被删明细，:tomb 墓碑静默不写，已删问答可能被后续重放复活。
# 明细与标记同寿（取两者较大者），保证整个重放窗口都能补写墓碑
_TRUNCATE_DETAIL_TTL_SEC = max(_OP_MARKER_TTL_SEC, _PENDING_MAX_AGE_SEC)
# 墓碑队列的最小保留条数：1 小时故障重放窗口内需要淘汰墓碑的情况应极罕见
# （每次删除 1-2 个指纹），太小会让有效墓碑被过早淘汰、已删问答被迟到
# 重放 / 回填补回；上限仍随窗口扩大，保证最坏情况占用有界。
_TOMB_QUEUE_MIN = 4096


def _journal_owner(key: str) -> str:
    """从会话键解析待重放日志的归属用户；旧格式（无用户段）返回空串。

    会话键格式见 :func:`session_key`：``aligo:session:{user}:{id}:messages``。
    用户 / 会话 ID 的字符集均不含冒号（Web 端 ``^[\\w-]{1,64}$``），按冒号
    切分无歧义；不带用户段的旧键归属未知，按共享桶处理。
    """
    parts = key.split(":")
    if (
        len(parts) == 5
        and parts[0] == "aligo"
        and parts[1] == "session"
        and parts[4] == "messages"
    ):
        return parts[2]
    return ""


def _evict_journal_locked() -> tuple[str, int, str] | None:
    """注册表满时淘汰一条日志（调用方持有注册表锁）。

    按「空日志 → 只含新增的日志 → 任意日志」的顺序淘汰：删除类操作丢失会
    让已清空 / 已删除的轮次在恢复后复活，放到最后才牺牲。同一层内按用户
    公平淘汰：优先牺牲待重放会话最多的用户自己的最旧日志，单个用户的大量
    故障期会话不会挤掉其他用户仍在窗口内的新增 / 删除操作；旧格式（无用户
    段）的日志在没有归属候选时才兜底（单用户场景仍等价全局 FIFO）。
    返回 (会话键, 丢弃条数, 类别)，由调用方在释放注册表锁后再记录日志，
    避免日志 I/O 拉长全局锁的持有时间。
    """
    for stale_key, stale in _PENDING_JOURNALS.items():
        if stale.lock.acquire(blocking=False):
            if not stale.ops:
                del _PENDING_JOURNALS[stale_key]
                stale.lock.release()
                return None
            stale.lock.release()
    # 非阻塞取锁：_drop_idle_journal 是「持 journal.lock 再取注册表锁」，
    # 这里持注册表锁阻塞等 journal.lock 会形成锁序反转
    held: list[tuple[str, _PendingJournal, str]] = []
    try:
        for stale_key, stale in list(_PENDING_JOURNALS.items()):
            if stale.lock.acquire(blocking=False):
                held.append((stale_key, stale, _journal_owner(stale_key)))
        if not held:
            return None
        order = {key: index for index, key in enumerate(_PENDING_JOURNALS)}
        for only_adds in (True, False):
            candidates = [
                item
                for item in held
                if not only_adds
                or all(kind == "add" for kind, _ in item[1].ops)
            ]
            if not candidates:
                continue
            known = [item for item in candidates if item[2]]
            if known:
                counts: dict[str, int] = {}
                for key in _PENDING_JOURNALS:
                    owner = _journal_owner(key)
                    if owner:
                        counts[owner] = counts.get(owner, 0) + 1
                oldest: dict[str, tuple[str, _PendingJournal, str]] = {}
                for item in known:
                    current = oldest.get(item[2])
                    if current is None or order[item[0]] < order[current[0]]:
                        oldest[item[2]] = item
                chosen = min(
                    oldest.values(),
                    key=lambda item: (-counts.get(item[2], 0), order[item[0]]),
                )
            else:
                chosen = min(candidates, key=lambda item: order[item[0]])
            stale_key, stale, _owner = chosen
            dropped = len(stale.ops)
            del _PENDING_JOURNALS[stale_key]
            return stale_key, dropped, "消息" if only_adds else "操作"
        return None
    finally:
        for _, stale, _ in held:
            stale.lock.release()


@contextmanager
def _pending_journal(key: str) -> Iterator[_PendingJournal]:
    """获取会话键对应的操作日志并持有其锁（跨实例共享）。"""
    while True:
        evicted = None
        with _PENDING_JOURNALS_LOCK:
            journal = _PENDING_JOURNALS.get(key)
            if journal is None:
                if len(_PENDING_JOURNALS) >= _PENDING_JOURNALS_MAX:
                    evicted = _evict_journal_locked()
                journal = _PendingJournal()
                _PENDING_JOURNALS[key] = journal
        if evicted is not None:
            logger.warning(
                "短期记忆故障操作日志过多，丢弃会话（%s）的 %s 条待重放%s",
                evicted[0],
                evicted[1],
                evicted[2],
            )
        journal.lock.acquire()
        with _PENDING_JOURNALS_LOCK:
            owned = _PENDING_JOURNALS.get(key) is journal
        if owned:
            try:
                yield journal
            finally:
                journal.lock.release()
            return
        # 取锁期间日志已被清理或淘汰：重新从注册表解析
        journal.lock.release()


def _drop_idle_journal(key: str, journal: _PendingJournal) -> None:
    """日志已空时从注册表移除（调用方持有 journal.lock）。"""
    with _PENDING_JOURNALS_LOCK:
        if _PENDING_JOURNALS.get(key) is journal:
            del _PENDING_JOURNALS[key]


def discard_pending_ops(key: str) -> int:
    """丢弃某个会话键排队的故障期操作（会话删除 / 清空时调用）。

    返回被丢弃的操作条数。删除会话后复用的同一 session_id 不能把旧会话
    排队的消息或删除动作重放进新会话。
    """
    for _ in range(3):
        with _PENDING_JOURNALS_LOCK:
            journal = _PENDING_JOURNALS.get(key)
        if journal is None:
            return 0
        with journal.lock:
            with _PENDING_JOURNALS_LOCK:
                owned = _PENDING_JOURNALS.get(key) is journal
            if not owned:
                # 等待锁期间日志已被重放 / 淘汰替换：重新查找新日志（有界重试）
                continue
            dropped = len(journal.ops)
            journal.ops.clear()
            journal.started_at = None
            # 持锁时判空并移除：释放锁后再移除会把并发追加的操作一起丢掉
            _drop_idle_journal(key, journal)
            return dropped
    # 连续三次都遇到日志被替换（极端的同键并发）：本次放弃，下次删除再处理
    logger.debug("丢弃排队操作时日志持续被替换，跳过：%s", key)
    return 0


def queue_clear(key: str) -> None:
    """登记一次整键删除（会话删除时 Redis 清理失败的后备）。

    与 ``clear()`` 的故障路径一致：清空覆盖此前所有变更，恢复后由该会话
    的下一次访问重放；墓碑过期后复用同一 session_id 不会读到旧对话。
    """
    with _pending_journal(key) as journal:
        journal.ops.clear()
        journal.started_at = time.monotonic()
        journal.ops.append(("clear", datetime.now().isoformat()))


def _turn_aligned_tail(
    messages: list[dict[str, Any]], n_turns: int | None
) -> list[dict[str, Any]]:
    """取最近 ``n_turns`` 轮对话，切片首条尽量对齐到用户提问。

    编排前本轮用户提问会先暂存进短期记忆，窗口长度是奇数：直接按
    ``2 * n`` 从尾部切片会以一条「失去提问的助手回答」开头，模型看到
    2 个完整回合 + 当前提问而不是 3 个。这里从尾部取窗口后向前补回该
    回答对应的提问（最多 ``2n + 1`` 条）；若提问已被窗口裁剪掉，则向后
    跳过开头的孤儿回答，保证首条是 user。``n_turns=None`` 返回全量。
    """
    if n_turns is None:
        return list(messages)
    start = max(0, len(messages) - n_turns * 2)
    while start < len(messages) and messages[start].get("role") != "user":
        if start > 0 and messages[start - 1].get("role") == "user":
            # 向前补回这条回答对应的提问：n 个完整回合 + 当前提问
            start -= 1
            break
        # 窗口起点的提问已被裁剪：跳过孤儿回答
        start += 1
    return messages[start:]


class ShortTermMemory:
    """
    短期记忆：存储最近的对话历史
    - 存储最近 5-10 轮对话
    - 自动淘汰旧消息
    - 用于上下文理解
    """

    def __init__(self, max_turns: int = 10):
        """
        初始化短期记忆

        Args:
            max_turns: 最大保存轮数（一轮 = 一对用户-助手消息）
        """
        self.max_turns = max_turns
        self.messages: list[dict[str, Any]] = []
        # 同一实例会被多个线程并发使用：迟到 persist / 回滚线程（drain 超时后
        # 仍在跑）与删除末轮、新一轮暂存可交错。追加+整体重绑裁剪、按索引删除
        # 都是读-改-写，必须互斥，否则会丢掉刚追加的消息或误删活跃回合
        self._lock = threading.RLock()

    def add_message(
        self,
        role: str,
        content: str,
        metadata: dict | None = None,
        timestamp: str | None = None,
    ) -> str:
        """
        添加消息到短期记忆；返回实际使用的时间戳。

        ``timestamp`` 由调用方给出时沿用（与长期记忆落库共享同一
        时间戳，跨来源的内容指纹才能对齐）。
        """
        ts = _canonical_timestamp(timestamp) or datetime.now().isoformat()
        message = {
            "role": role,
            "content": content,
            "timestamp": ts,
            "metadata": metadata or {}
        }
        self._append_message(message)
        logger.debug(f"Added message to short-term memory: {role}")
        return ts

    def _append_message(self, message: dict[str, Any]) -> None:
        """追加一条已成形的消息（Redis 实现复用同一对象，保证两侧内容一致）。"""
        with self._lock:
            self.messages.append(message)

            # 自动淘汰旧消息（保持 max_turns 轮对话）
            # 每轮 = 2条消息（用户 + 助手）
            max_messages = self.max_turns * 2
            if len(self.messages) > max_messages:
                self.messages = self.messages[-max_messages:]

    def replace_messages(self, messages: list[dict[str, Any]]) -> None:
        """整体替换窗口（Redis 影子缓存重放 / 清空路径）；与追加同一把锁。"""
        with self._lock:
            self.messages = list(messages)

    def snapshot_messages(self) -> list[dict[str, Any]]:
        """返回窗口副本：调用方在锁外遍历不被并发写入影响。"""
        with self._lock:
            return self.messages.copy()

    def get_recent_context(self, n_turns: int | None = None) -> list[dict[str, Any]]:
        """
        获取最近 n 轮对话

        Args:
            n_turns: 获取轮数，默认为全部

        Returns:
            最近的消息列表
        """
        with self._lock:
            if n_turns is None:
                return self.messages.copy()

            # n轮 = 2n条消息；首条对齐到用户提问（编排前本轮提问已在窗口内）
            return _turn_aligned_tail(self.messages, n_turns)

    def get_context_string(self, n_turns: int = 5) -> str:
        """
        获取最近对话的字符串表示

        Args:
            n_turns: 获取轮数

        Returns:
            格式化的对话字符串
        """
        messages = self.get_recent_context(n_turns)
        if not messages:
            return "无历史对话"

        lines = []
        for msg in messages:
            role_name = "用户" if msg["role"] == "user" else "助手"
            lines.append(f"{role_name}: {msg['content']}")

        return "\n".join(lines)

    def clear(self):
        """清空短期记忆"""
        with self._lock:
            self.messages = []
        logger.info("Short-term memory cleared")

    def truncate_last_turn(
        self, expect: str | None = None, turn_id: str | None = None
    ) -> int:
        """删除最后一轮对话（助手 + 提问的用户），返回删除条数。

        历史以用户提问结尾（例如回答过程中被停止）时只删除该条提问。
        ``expect`` 不为 None 时先校验最后一条用户提问的内容，不一致则不做修改
        （例如这条提问并未真正写入）。``turn_id`` 为非空字符串且该提问带
        ``metadata.client_turn_id`` 时要求两者一致——另一实例正在生成同文本
        提问时，只按内容匹配会误删对方的轮次；消息没有回合 id（长期记忆回填 /
        旧数据 / CLI）或 turn_id 为空串时退回内容校验，不因缺 id 拒删。
        """
        with self._lock:
            return self._truncate_last_turn_locked(expect, turn_id)

    def _truncate_last_turn_locked(
        self, expect: str | None, turn_id: str | None
    ) -> int:
        if not self.messages:
            return 0
        count = 1
        last_user = self.messages[-1] if self.messages[-1].get("role") == "user" else None
        if (
            len(self.messages) >= 2
            and self.messages[-1].get("role") == "assistant"
            and self.messages[-2].get("role") == "user"
        ):
            count = 2
            last_user = self.messages[-2]
        # 与 Redis Lua 同一口径（顺序也一致）：回合 id 校验在前，完全匹配
        # 的回合 id 是精确身份（全局唯一），跳过 cutoff 守卫——时钟回拨 /
        # 导入自超前机器的未来时间戳不应挡住显式删除，否则长期记忆已删、
        # 短期留着，已删除的问答会继续进入模型上下文
        identified = False
        if isinstance(turn_id, str) and turn_id:
            if last_user is None:
                return 0
            metadata = last_user.get("metadata")
            got = (
                str(metadata.get("client_turn_id") or "")
                if isinstance(metadata, dict)
                else ""
            )
            # 消息没有回合 id（回填 / 旧数据 / CLI）时退回内容校验；空串
            # turn_id 视为「无回合 id」（与 Redis Lua 口径一致）
            if got and got != str(turn_id):
                logger.info("Skip truncating last turn: turn id mismatch")
                return 0
            identified = bool(got)
        if last_user is not None and not identified:
            message_time = _iso_order_key(last_user.get("timestamp"))
            cutoff_time = _iso_order_key(datetime.now().isoformat())
            if message_time and cutoff_time and message_time > cutoff_time:
                logger.info("Skip truncating last turn: future timestamp")
                return 0
        if expect is not None:
            if last_user is None:
                return 0
            if str(last_user.get("content", "")).strip() != expect.strip():
                logger.info("Skip truncating last turn: content mismatch")
                return 0
        del self.messages[-count:]
        logger.info("Truncated last turn from short-term memory (%s messages)", count)
        return count

    def remove_turn(self, expect: str | None, turn_id: str | None) -> int:
        """按回合身份删除窗口中的一轮（无论它是否仍是末尾），返回删除条数。

        「删除最后一轮」的长期删除与短期截断是两步：两步之间另一实例 /
        标签页可能已追加新消息，末尾不再是被删轮次，``truncate_last_turn``
        只按末尾匹配会放弃清理，已删除问答继续进入模型上下文。这里按
        用户提问的内容 + 回合 id 定位具体一轮并精确删除（存在相邻助手时
        一并删除）。回合 id 为空时不做任何删除，调用方退回末尾匹配。
        """
        with self._lock:
            return self._remove_turn_locked(expect, turn_id)

    def _remove_turn_locked(self, expect: str | None, turn_id: str | None) -> int:
        if not isinstance(turn_id, str) or not turn_id or not self.messages:
            return 0
        target = expect.strip() if expect is not None else None
        for index, message in enumerate(self.messages):
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            if target is not None and str(message.get("content", "")).strip() != target:
                continue
            metadata = message.get("metadata")
            got = (
                str(metadata.get("client_turn_id") or "")
                if isinstance(metadata, dict)
                else ""
            )
            assistant = (
                self.messages[index + 1]
                if index + 1 < len(self.messages)
                and isinstance(self.messages[index + 1], dict)
                and self.messages[index + 1].get("role") == "assistant"
                else None
            )
            assistant_id = ""
            if assistant is not None:
                meta = extract_turn_meta(assistant.get("content") or "")
                if isinstance(meta, dict):
                    assistant_id = str(meta.get("client_turn_id") or "")
            # 用户消息通常在暂存时带回合 id；回填 / 旧数据只有助手 _meta。
            # 两边都没有 id 时无法确认这一轮就是目标轮次，保守跳过
            if got != turn_id and assistant_id != turn_id:
                continue
            count = 2 if assistant is not None else 1
            del self.messages[index : index + count]
            logger.info(
                "Removed turn from short-term memory by turn id (%s messages)",
                count,
            )
            return count
        return 0

    def get_statistics(self) -> dict[str, Any]:
        """获取统计信息"""
        with self._lock:
            return {
                "total_messages": len(self.messages),
                "max_turns": self.max_turns,
                "oldest_message_time": self.messages[0].get("timestamp") if self.messages else None,
                "newest_message_time": self.messages[-1].get("timestamp") if self.messages else None
            }


class RedisShortTermMemory:
    """基于 Redis 的短期记忆。

    - 每条消息以 JSON 存入 Redis List：``aligo:session:{session_id}:messages``
    - 滑动窗口：LTRIM 只保留最近 ``max_turns * 2`` 条消息
    - TTL：默认 1 小时（``REDIS_TTL_SEC``），会话闲置后自动过期
    """

    def __init__(
        self,
        client: Any,
        session_id: str,
        max_turns: int = 10,
        ttl_sec: int = 3600,
        user_id: str = "",
        client_factory: Any = None,
    ) -> None:
        self.client = client
        # 启动 / 重连失败时工厂返回 None，此处保留工厂：恢复后首次访问自动
        # 重新接入共享客户端；否则实例会永久停留在影子缓存（连健康 Redis
        # 之后的实例也继续「失败」，把进程级降级标志一次次重新置位）
        self._client_factory = client_factory
        self.session_id = session_id
        self.max_turns = max_turns
        # TTL 必须 >= 1：Redis 的 EXPIRE 在超时非正数时直接删除键，配置成
        # 0（「永不过期」的常见写法）会让每次写入推入消息后立刻整体删除，
        # 短期记忆静默为空且无任何错误
        self.ttl_sec = max(1, int(ttl_sec))
        # 影子缓存最近一次与 Redis 成功交互的时刻：Redis 的 TTL 是「键在
        # 最后一次写入后闲置 ttl_sec 才过期」，按消息时间戳裁剪会把持续
        # 使用的会话里较早的轮次误删
        self._shadow_touched = time.monotonic()
        # 影子缓存最后一次本地活动（降级期写入 / 回填种子）的时刻：降级
        # 期间不会有 Redis 成功交互，只用 _shadow_touched 会让持续活跃但
        # 长时间降级的会话在 ttl 后被每次读取整段清空
        self._shadow_last_activity = self._shadow_touched
        # 降级影子读取前的会话删除检查节流状态。用 None 而不是 0.0 表示
        # 「从未检查」：monotonic 零点未定义（Linux 以开机为起点），拿 0.0
        # 当哨兵会让开机 60 秒内的首次降级读取跳过墓碑检查
        self._shadow_deleted_checked_at: float | None = None
        self._shadow_deleted_cached = False
        self.user_id = user_id
        self.key = session_key(session_id, user_id)
        # Redis 故障时的进程内影子缓存：对话继续可用（跨实例共享暂时失效）。
        # 成功的写入也镜像一份，故障切换时上下文与删除操作仍然正确。
        self._fallback = ShortTermMemory(max_turns=max_turns)
        # 故障期变更记入按会话键共享的操作日志（见 _PendingJournal）：
        # ("add", (JSON 项, op_id, 内容指纹, 模式)) /
        # ("truncate", (expect, op_id, cutoff, turn_id)) /
        # ("remove", [JSON 项]) / ("clear", cutoff)，恢复后按发生顺序重放。
        # 只补写新增会在恢复后复活已删除的轮次；按影子缓存整键重写会丢掉
        # 其它实例在故障期间写入、而本对象从未见过的消息。

    @property
    def _pending_ops(self) -> list[tuple[str, Any]]:
        """当前会话键待重放操作的快照（调试与测试用，不参与业务逻辑）。"""
        with _PENDING_JOURNALS_LOCK:
            journal = _PENDING_JOURNALS.get(self.key)
        return list(journal.ops) if journal is not None else []

    def seed_fallback_context(self, messages: list[dict[str, Any]]) -> None:
        """把长期记忆回填的上下文写入短期记忆（影子缓存 + Redis / 故障日志）。

        消息来自长期记忆，其它实例的 Redis 里可能已有同一批：每条按
        「角色 + 内容 + 时间戳」指纹走 ``_ADD_MESSAGES_LUA`` 的 seen 去重，
        重复回填不会把同一问答再推一遍。Redis 可用时直接写入（回填历史
        从此留在窗口里，恢复后不会被 Redis 内容整体覆盖掉）；不可用时登记
        重放（此前只写影子、不登记——故障期回填的历史在恢复后第一次成功
        读取就被 Redis 内容覆盖，本会话更早的轮次从此不再进入模型上下文）。
        """
        items = list(messages)
        for index, message in enumerate(items):
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str):
                continue
            timestamp = _canonical_timestamp(message.get("timestamp"))
            metadata: dict[str, Any] = {}
            if role == "user":
                turn_id = _assistant_turn_id_after(items, index)
                if turn_id:
                    # 与实时暂存同口径：回填的用户消息也带回合 id，后续
                    # 「删除最后一轮」可以精确匹配而不是退回文本匹配
                    metadata["client_turn_id"] = turn_id
            entry = {
                "role": role,
                "content": content,
                "timestamp": timestamp or datetime.now().isoformat(),
                "metadata": metadata,
            }
            self._push_message(entry, ordered=True)
        self._shadow_last_activity = time.monotonic()

    def _push_message(self, message: dict[str, Any], ordered: bool = False) -> None:
        """把一条成形消息写入影子缓存并（尽力）追加到 Redis；失败登记重放。

        ``ordered=True`` 只用于回填的历史消息：按 timestamp 插入到窗口对应
        位置。实时消息保持追加（``ordered=False``），时钟回拨 / 多实例时间
        偏差时按时间插入会把新消息放到头部、被 LTRIM 直接丢掉。

        内容指纹跨实例稳定：同一历史消息经回填 / 重放重复提交时由
        ``_ADD_MESSAGES_LUA`` 按 seen 集合跳过。
        """
        payload = json.dumps(message, ensure_ascii=False)
        op_id = uuid.uuid4().hex
        content_id = message_content_id(message)
        mode = "ordered" if ordered else "append"

        def op() -> Any:
            # 幂等追加：op_id 写入 applied 集合与 RPUSH 在同一脚本里完成，
            # 故障重放时同一消息不会重复追加（响应丢失语义下也成立）。
            # 返回值是真正写入的条数：seen / tomb 命中时为 0，影子缓存
            # 不能镜像这条 Redis 明确没有接收的消息
            return self.client.eval(
                _ADD_MESSAGES_LUA,
                6,
                self.key,
                applied_key(self.key),
                seen_key(self.key),
                tomb_key(self.key),
                seen_queue_key(self.key),
                self._session_deleted_key(),
                str(self.max_turns * 2),
                str(self.ttl_sec),
                str(max(self.ttl_sec, int(DEFAULT_TOMBSTONE_TTL_SEC))),
                op_id,
                content_id,
                mode,
                payload,
            )

        result, via_redis = self._call_redis(
            op,
            lambda: None,
            lambda journal: self._append_op(
                journal, "add", (payload, op_id, content_id, mode)
            ),
        )
        # 影子只镜像「确定已写入」或「Redis 失败（影子是唯一副本）」的消息：
        # 脚本按 seen / tomb 跳过（pushed=0）说明 Redis 明确没有这条内容，
        # 镜像会让降级读取把已删除的问答重新送进模型。脚本返回值不可识别
        # （测试替身 / 自定义客户端）时保守保持旧行为——镜像。
        pushed: int | None = None
        if via_redis:
            try:
                pushed = int(result) if result is not None else None
            except (TypeError, ValueError):
                pushed = None
        if not via_redis or pushed is None or pushed > 0:
            # 影子缓存复用同一个消息对象：时间戳与 Redis 中的 JSON 完全
            # 一致，故障期截断时才能按完整消息项精确删除 Redis 里的对应项。
            # 同一内容指纹（回填 / 重放重复提交）只镜像一次：实时消息时间戳
            # 唯一，不会被误判；重复回填不能在影子里堆出重复问答。
            if content_id not in {
                message_content_id(item)
                for item in self._fallback.snapshot_messages()
            }:
                self._fallback._append_message(message)
        if via_redis:
            # 成功拿到响应后 op_id 不会再被重放，从 applied 集合移除：集合
            # 只保留「写入结果不确定」的少量条目，不随消息总量增长
            self._forget_applied(op_id)
        logger.debug("Added message to short-term memory: %s", message.get("role"))

    def _append_op(
        self, journal: _PendingJournal, kind: str, payload: Any = None
    ) -> None:
        """在已持锁的日志里登记一条操作，并把新增项限制在有界范围内。"""
        if kind == "clear":
            # 清空会覆盖之前所有变更，旧操作不再需要重放
            journal.ops.clear()
            journal.started_at = None
        if not journal.ops:
            # 队列已空（此前的操作刚刚重放成功、本次调用又在随后的真实
            # 操作上失败）：新操作开启新的计速窗口。否则它会继承旧起点，
            # 可能入队一两分钟后就被当成「超窗操作」整体丢弃
            journal.started_at = None
        if journal.started_at is None:
            journal.started_at = time.monotonic()
        if kind == "add":
            # 每条新增记录自己的入队时刻：队列里只要还有较早的操作，
            # journal.started_at 就会被钉在过去，超窗判断不能只看它，
            # 否则冷却窗口内刚入队的新消息也会被一并丢弃
            payload = tuple(payload) + (time.monotonic(),)
        elif kind == "truncate":
            # 截断重放的无内容校验分支依赖一次性标记识别「已执行」：
            # 标记过期后重放会多删一轮。记录入队时刻，重放时与标记存活期
            # （_OP_MARKER_TTL_SEC）对齐丢弃超窗操作（追加在末尾，
            # _replay_head 的 ``expect, op_id, cutoff, *rest`` 解包兼容）
            payload = tuple(payload) + (time.monotonic(),)
        journal.ops.append((kind, payload))
        cap = max(64, self.max_turns * 8)
        add_indexes = [
            i for i, (op_kind, _) in enumerate(journal.ops) if op_kind == "add"
        ]
        # 只丢最旧的新增项：恢复后的窗口内容仍与全程在线写入一致
        for index in reversed(add_indexes[: max(len(add_indexes) - cap, 0)]):
            del journal.ops[index]
        # 删除类操作单独限额（clear 是「覆盖此前全部变更」的单条记录，不参与
        # 裁剪）：极端情况下丢一条最旧的删除可能复活一轮已删除对话，但没有
        # 上限会让单个会话在长时间故障中无界占用内存
        delete_indexes = [
            i for i, (op_kind, _) in enumerate(journal.ops)
            if op_kind in ("truncate", "remove")
        ]
        excess = len(delete_indexes) - cap
        if excess > 0:
            logger.warning(
                "短期记忆故障操作日志过多，丢弃 %s 条最早的删除操作", excess
            )
            for index in reversed(delete_indexes[:excess]):
                del journal.ops[index]

    def _op_marker_key(self, op_id: str) -> str:
        """截断脚本的一次性标记键（与删除在同一脚本里原子写入）。"""
        return f"{self.key}:op:{op_id}"

    def _replay_ops(self, journal: _PendingJournal) -> None:
        ops = journal.ops
        window = self.max_turns * 2
        # 截断操作的无内容校验重放只能靠一次性标记识别「已执行但响应
        # 丢失」：标记已过期后重放无法区分「未执行」与「已执行」，expect
        # 为空时会无条件多删当前尾部一轮并写墓碑。超窗截断直接丢弃
        # （长期记忆里的删除已完成，短期键通常也已过期）
        now = time.monotonic()
        expired_truncates: list[int] = []
        for index, (kind, payload) in enumerate(ops):
            if kind != "truncate" or not isinstance(payload, tuple):
                continue
            if len(payload) <= 4:
                continue
            enqueued = payload[4]
            if (
                isinstance(enqueued, (int, float))
                and now - enqueued > _OP_MARKER_TTL_SEC
            ):
                expired_truncates.append(index)
        if expired_truncates:
            for index in reversed(expired_truncates):
                del ops[index]
            logger.warning(
                "丢弃 %d 条超窗截断重放（一次性标记已过期）：%s",
                len(expired_truncates),
                self.key,
            )
            if not ops:
                journal.started_at = None
                journal.stuck = ("", 0)
                return
        if ops and journal.started_at is not None:
            age = time.monotonic() - journal.started_at
            if age > _PENDING_MAX_AGE_SEC:
                # 超过删除保护窗口：超窗的新增可能复活已删除轮次，丢弃；
                # 删除类操作（clear / truncate / remove / tombstone）幂等，
                # 且各自带发起时刻 / 内容守卫，迟到重放仍然安全——整队
                # 丢弃会让故障期的删除永久不落地，恢复后已删问答重新进入
                # 模型上下文，删除方的队列也再无任何防复活记录
                cutoff = time.monotonic() - _PENDING_MAX_AGE_SEC
                kept: list[tuple[str, Any]] = []
                dropped_adds = 0
                for op in ops:
                    kind, payload = op
                    if kind == "add":
                        enqueued = (
                            payload[4]
                            if isinstance(payload, tuple) and len(payload) > 4
                            else journal.started_at
                        )
                        if enqueued is None or enqueued <= cutoff:
                            dropped_adds += 1
                            continue
                    kept.append(op)
                if dropped_adds:
                    logger.warning(
                        "短期记忆故障操作排队超过 %s 秒（%.0fs），丢弃 %s 条"
                        "超窗新增（保留 %s 条删除类操作）：%s",
                        int(_PENDING_MAX_AGE_SEC),
                        age,
                        dropped_adds,
                        len(kept),
                        self.key,
                    )
                ops[:] = kept
                journal.stuck = ("", 0)
                add_times = [
                    payload[4]
                    for kind, payload in ops
                    if kind == "add"
                    and isinstance(payload, tuple)
                    and len(payload) > 4
                ]
                journal.started_at = min(add_times) if add_times else None
                if not ops:
                    return
        if ops and self.user_id and self.session_id:
            # 跨进程删除墓碑：其它实例 / CLI 已删除该会话时，本进程日志里
            # 排队的新增会把已删除对话重新写回 Redis 并注入模型上下文
            # （进程内日志各管各的，删除方只能清掉自己的队列）。新增整体
            # 丢弃并清空影子缓存；删除类操作保留重放——否则 Redis 里残留
            # 的内容会在后续读取时把已删除对话重新送回模型。
            from utils.tombstones import is_session_deleted

            # force：跳过墓碑模块的失败冷却真实读取一次——本检查紧邻真实
            # 网络调用，冷却期直接返回 False 会把已删除会话的排队消息放行
            if is_session_deleted(self.user_id, self.session_id, force=True):
                kept = [op for op in ops if op[0] != "add"]
                if not kept:
                    logger.warning("会话已删除，丢弃短期记忆重放队列：%s", self.key)
                    ops.clear()
                    journal.started_at = None
                    journal.stuck = ("", 0)
                    self._fallback.replace_messages([])
                    return
                logger.warning(
                    "会话已删除，丢弃 %s 条新增、保留 %s 条删除类操作重放：%s",
                    len(ops) - len(kept),
                    len(kept),
                    self.key,
                )
                ops[:] = kept
                journal.stuck = ("", 0)
                self._fallback.replace_messages([])
        deadline = time.monotonic() + _REPLAY_BUDGET_SEC
        while ops:
            if time.monotonic() >= deadline:
                # 剩余操作保持原顺序留在队列里：持锁线程必须让出 journal
                # 锁，否则同键的其它线程会无界阻塞（见 _REPLAY_BUDGET_SEC）
                raise _ReplayBudgetExceeded(self.key)
            signature = repr(ops[0])
            try:
                self._replay_head(ops, window)
            except Exception as exc:  # noqa: BLE001 - 按异常类别决定是否计毒
                if _is_transient_redis_error(exc):
                    # 连接类故障只说明 Redis 暂时不可达，操作本身没有毒：
                    # 保留队首等下次恢复后重放。若把它计入「连续失败」，
                    # 每分钟一次的冷却重试会在长时间故障（约三分钟）后
                    # 静默丢弃故障期新增 / 删除，恢复后消息永久缺失或
                    # 已删除轮次复活。
                    journal.stuck = ("", 0)
                    raise
                if journal.stuck[0] == signature:
                    journal.stuck = (signature, journal.stuck[1] + 1)
                else:
                    journal.stuck = (signature, 1)
                if journal.stuck[1] >= 3:
                    # 只记录操作类型与队列长度：签名 repr 里含消息正文 /
                    # 用户提问原文，写进日志会把聊天内容泄露到日志采集
                    logger.warning(
                        "短期记忆重放操作连续失败 %s 次，丢弃队首 %s 操作"
                        "（队列剩余 %s 条）",
                        journal.stuck[1],
                        ops[0][0] if ops else "?",
                        max(0, len(ops) - 1),
                    )
                    if ops:
                        ops.pop(0)
                    journal.stuck = ("", 0)
                    continue
                raise
            journal.stuck = ("", 0)

    def _replay_head(
        self, ops: list[tuple[str, Any]], window: int
    ) -> None:
        """执行队首的一条（或一批连续的新增）操作，成功后从日志移除。"""
        kind, payload = ops[0]
        if kind == "add":
            # 连续新增合并为一次脚本调用（最多 100 条）：脚本按 op_id 与
            # 内容指纹幂等，逐条往返会把恢复后的首次调用拖成几十次网络往返
            batch: list[tuple[str, ...]] = []
            consumed = 0
            for op_kind, op_payload in ops:
                if op_kind != "add" or len(batch) >= 100:
                    break
                consumed += 1
                batch.append(op_payload)
            arguments: list[str] = [
                str(window),
                str(self.ttl_sec),
                str(max(self.ttl_sec, int(DEFAULT_TOMBSTONE_TTL_SEC))),
            ]
            for op_payload in batch:
                stored_payload, op_id, content_id = op_payload[:3]
                # 升级前排队的内存日志没有模式字段：按实时追加处理，
                # 只影响顺序，不会丢消息
                mode = op_payload[3] if len(op_payload) > 3 else "append"
                arguments.extend([op_id, content_id, mode, stored_payload])
            self.client.eval(
                _ADD_MESSAGES_LUA,
                6,
                self.key,
                applied_key(self.key),
                seen_key(self.key),
                tomb_key(self.key),
                seen_queue_key(self.key),
                self._session_deleted_key(),
                *arguments,
            )
            # 这些操作已成功出队、不会再重放，回收对应的去重记录；
            # 回收失败只是多留几条无用记录（集合带 TTL），不回调错误
            try:
                self.client.srem(
                    applied_key(self.key), *[op[1] for op in batch]
                )
            except Exception:  # noqa: BLE001 - 清理失败不影响重放结果
                logger.debug("清理已重放 applied 记录失败：%s", self.key)
            del ops[:consumed]
            return
        if kind == "truncate":
            expect, op_id, cutoff, *rest = payload
            turn_id = rest[0] if rest else None
            raw_result = self.client.eval(
                _TRUNCATE_LAST_TURN_LUA,
                3,
                self.key,
                self._op_marker_key(op_id),
                seen_queue_key(self.key),
                "1" if expect is not None else "0",
                (expect or "").strip(),
                str(_OP_MARKER_TTL_SEC),
                cutoff or "",
                turn_id or "",
                seen_key(self.key),
                # 删除明细旁键的 TTL：与标记/重放保留窗口同寿，避免
                # 1–2 小时窗口内的迟到重放丢墓碑
                str(int(_TRUNCATE_DETAIL_TTL_SEC)),
            )
            result, replay_deleted = self._parse_truncate_result(raw_result)
            if replay_deleted:
                # 已在日志锁内：墓碑写失败时直接抛出保留操作重试，不能再入队
                self._remember_deleted(replay_deleted, defer=False)
            if result == 0:
                logger.warning(
                    "短期记忆故障期截断重放未匹配（列表末尾已变化），已跳过：%s",
                    self.key,
                )
            # 拿到脚本响应后标记不会再被使用，删除标记与明细旁键避免残留
            self._forget_marker(op_id)
            ops.pop(0)
        elif kind == "remove":
            if payload:
                self.client.eval(
                    _REMOVE_MESSAGES_LUA,
                    3,
                    self.key,
                    seen_key(self.key),
                    seen_queue_key(self.key),
                    *payload,
                )
                self._remember_deleted(list(payload), defer=False)
            ops.pop(0)
        elif kind == "tombstone":
            # 在线删除墓碑写入失败：Redis 恢复后补写（删空分支的 seen 已被
            # 脚本清掉，不补写则已删除问答没有任何防复活记录）
            if payload:
                self._remember_deleted(list(payload), defer=False)
            ops.pop(0)
        else:  # clear
            cutoff = payload if isinstance(payload, str) else ""
            self.client.eval(
                _CLEAR_BEFORE_LUA,
                5,
                self.key,
                seen_key(self.key),
                tomb_key(self.key),
                seen_queue_key(self.key),
                tomb_queue_key(self.key),
                cutoff,
            )
            ops.pop(0)

    def _call_redis(self, operation, fallback, on_failure=None):
        """执行 Redis 操作；返回 (结果, 是否走了 Redis)，故障时回退影子缓存。

        重放故障期变更、本次操作与失败登记在同一把按会话键的锁内完成：
        日志顺序始终与真实调用顺序一致（并发的清空不会让更早的失败新增
        排到清空之后）。``on_failure(journal)`` 在锁内登记失败操作。
        """
        global _redis_degraded_until, _redis_available
        if time.monotonic() < _redis_degraded_until:
            fallback_result = fallback()
            if on_failure is not None:
                with _pending_journal(self.key) as journal:
                    on_failure(journal)
            return fallback_result, False
        if _journal_is_busy(self.key):
            # 另一线程的持锁重放刚超出预算：本键短退避期间直接走影子缓存
            # 并登记重放，避免继续排队等 journal 锁（queued 会被上限约束）
            fallback_result = fallback()
            if on_failure is not None:
                with _pending_journal(self.key) as journal:
                    on_failure(journal)
            return fallback_result, False
        if self.client is None and self._client_factory is not None:
            # 工厂自身带失败冷却（不会每次 ping）：恢复后这里自动重新接入
            self.client = self._client_factory()
        if self.client is None:
            # 没有可用客户端：只走影子缓存并登记重放，不重置进程级降级标志——
            # 其它持有健康客户端的实例不应被本实例的「失败」拖累 60 秒
            fallback_result = fallback()
            if on_failure is not None:
                with _pending_journal(self.key) as journal:
                    on_failure(journal)
            return fallback_result, False
        fallback_result: Any = None
        fallback_done = False
        try:
            with _pending_journal(self.key) as journal:
                try:
                    self._replay_ops(journal)
                    result = operation()
                except Exception:
                    # 先执行回退（截断需要知道影子缓存里具体删了哪些消息），
                    # 再在锁内登记失败操作；重放中途失败时本次操作还没发出，
                    # 但影子缓存里已删除的轮次同样必须登记，否则恢复后复活
                    fallback_result = fallback()
                    fallback_done = True
                    if on_failure is not None:
                        on_failure(journal)
                    raise
                if not journal.ops:
                    _drop_idle_journal(self.key, journal)
        except _ReplayBudgetExceeded:
            # 内层已执行 fallback 并登记本次操作；这里只做按会话键的短退避，
            # 不置进程级降级标志（Redis 本身可能完全健康，只是积压重放慢）
            _mark_journal_busy(self.key)
            logger.warning(
                "短期记忆重放超出时间预算（%s），本会话短暂回退影子缓存",
                self.key,
            )
            if not fallback_done:
                fallback_result = fallback()
            return fallback_result, False
        except Exception as exc:  # noqa: BLE001 - 短期缓存故障不能中断对话
            if _is_transient_redis_error(exc):
                # 连接 / 服务级故障：本进程全部会话进入重试冷却并走影子缓存
                _redis_available = False
                _redis_degraded_until = (
                    time.monotonic() + _REDIS_RETRY_COOLDOWN_SEC
                )
                # 有工厂时丢弃可能已坏的客户端：冷却结束后经由工厂重新解析
                # （共享工厂通常直接返回缓存客户端，连接池会在下次命令时自动
                # 重连）；没有工厂的实例保持原客户端重试，行为与旧版一致
                if self._client_factory is not None:
                    self.client = None
                logger.warning(
                    "Redis 短期记忆不可用（%s），本进程回退内存缓存 %ss",
                    _safe_log_text(redact_secret(exc)),
                    int(_REDIS_RETRY_COOLDOWN_SEC),
                )
            else:
                # 确定性错误（WRONGTYPE、ACL 拒绝等）只影响本会话键：不能
                # 把进程级冷却续期——一个中毒会话会让同进程所有健康会话
                # 在重叠窗口里都退回影子缓存（多实例上下文共享失效）
                logger.warning(
                    "短期记忆操作确定性失败（%s，会话 %s），仅本次回退：%s",
                    type(exc).__name__,
                    self.key,
                    _safe_log_text(redact_secret(exc)),
                )
            if not fallback_done:
                fallback_result = fallback()
            return fallback_result, False
        _redis_degraded_until = 0.0
        _redis_available = True
        self._shadow_touched = time.monotonic()
        return result, True

    def _redis(self, operation, fallback):
        """执行 Redis 操作；连接级故障时回退影子缓存并进入 60 秒冷却。"""
        return self._call_redis(operation, fallback)[0]

    def _shadow_session_deleted(self) -> bool:
        """降级影子读取前的会话删除检查（实例级 60 秒节流）。

        Redis 冷却 / 不可达期间 ``_replay_ops`` 的墓碑检查不会执行：其它
        实例删除会话后，删除前的对话会一直从影子缓存进入模型，直到 Redis
        恢复可读或进程退出。墓碑模块自带失败冷却，这里再按实例节流，避免
        冷却窗口内每次读取都等满 socket 超时。
        """
        if not (self.user_id and self.session_id):
            return False
        now = time.monotonic()
        last_checked = getattr(self, "_shadow_deleted_checked_at", None)
        if (
            last_checked is not None
            and now - last_checked < _REDIS_RETRY_COOLDOWN_SEC
        ):
            return getattr(self, "_shadow_deleted_cached", False)
        self._shadow_deleted_checked_at = now
        try:
            from utils.tombstones import is_session_deleted

            deleted = bool(is_session_deleted(self.user_id, self.session_id))
        except Exception:  # noqa: BLE001 - 删除检查失败不能阻断降级读取
            deleted = False
        self._shadow_deleted_cached = deleted
        return deleted

    def _fallback_context(self, n_turns: int | None) -> list[dict[str, Any]]:
        """Redis 降级时的影子读取：按空闲时长对齐 Redis 的键 TTL 语义。

        影子缓存只按条数裁剪、从不按时间过期：Redis 键闲置超过 ``ttl_sec``
        已过期后，降级窗口仍会把旧对话送进模型（多实例删除的会话也会借
        影子回放）。Redis 的过期是「最后一次写入后闲置」，不是消息时间戳，
        因此这里只在「影子最后一次活动（Redis 成功交互或降级期本地写入）
        已超过 ttl_sec」时清空影子——持续使用的会话不会被误删早期轮次。
        """
        last_activity = max(self._shadow_touched, self._shadow_last_activity)
        if self.ttl_sec > 0 and time.monotonic() - last_activity > self.ttl_sec:
            self._fallback.replace_messages([])
            # 清空后重置计时：否则同一段空闲会让之后每次读取都再清一次，
            # 把清空后新写入影子的消息也一并抹掉
            self._shadow_touched = time.monotonic()
            self._shadow_last_activity = self._shadow_touched
        if self._fallback.snapshot_messages() and self._shadow_session_deleted():
            # 会话已被其它实例删除：Redis 冷却期 _replay_ops 的墓碑检查
            # 不会执行，影子里的删除前对话不能再进入模型上下文
            self._fallback.replace_messages([])
        messages = self._fallback.get_recent_context()
        return _turn_aligned_tail(messages, n_turns)

    def add_message(
        self,
        role: str,
        content: str,
        metadata: dict | None = None,
        timestamp: str | None = None,
    ) -> str:
        ts = _canonical_timestamp(timestamp) or datetime.now().isoformat()
        message = {
            "role": role,
            "content": content,
            "timestamp": ts,
            "metadata": metadata or {},
        }
        self._shadow_last_activity = time.monotonic()
        self._push_message(message)
        return ts

    def _forget_applied(self, op_id: str) -> None:
        try:
            self.client.srem(applied_key(self.key), op_id)
        except Exception:  # noqa: BLE001 - 清理失败只留下一条无用记录
            logger.debug("清理 applied 记录失败：%s", self.key)

    def _parse_truncate_result(self, raw: Any) -> tuple[int, list[str]]:
        """解析截断脚本返回值：``{count, deleted}``（JSON）或数字（-1 / 0）。"""
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                parsed = json.loads(raw)
            except (ValueError, RecursionError):
                return 0, []
            if isinstance(parsed, dict):
                try:
                    count = int(parsed.get("count") or 0)
                except (TypeError, ValueError):
                    count = 0
                deleted = [
                    str(item)
                    for item in parsed.get("deleted") or []
                    if isinstance(item, str)
                ]
                return count, deleted
        try:
            return int(raw or 0), []
        except (TypeError, ValueError):
            return 0, []

    def _session_deleted_key(self) -> str:
        """会话删除墓碑键：ADD 脚本据此原子拒绝已删除会话的追加。

        测试替身 / 未带用户身份的旧实例没有共享墓碑可查，使用会话键下
        永不存在的占位键（EXISTS 恒为 0，保持旧行为）。
        """
        if self.user_id and self.session_id:
            from utils.tombstones import deleted_key

            return deleted_key(self.user_id, self.session_id)
        return f"{self.key}:__no-session-deletion__"

    def _tombstone_ids(self, deleted: list[str]) -> list[str]:
        ids: list[str] = []
        for raw in deleted:
            try:
                message = json.loads(raw)
            except (TypeError, ValueError, RecursionError):
                continue
            if isinstance(message, dict):
                content_id = message_content_id(message)
                if content_id:
                    ids.append(content_id)
        return ids

    def _write_tombstones(self, ids: list[str], raws: list[str]) -> None:
        """把指纹写入 ``:tomb`` 墓碑，并按原文清掉间隙里被写回的副本。"""
        ttl = max(self.ttl_sec, int(DEFAULT_TOMBSTONE_TTL_SEC))
        # 墓碑队列上限取大：1 小时故障重放窗口内需要淘汰的情况应极罕见
        # （每次删除 1-2 个指纹），太小的上限会让有效墓碑被过早淘汰、
        # 已删问答被迟到重放 / 回填补回
        tomb_cap = max(_TOMB_QUEUE_MIN, self.max_turns * 2 * 128)
        self.client.eval(
            _RECORD_TOMBSTONES_LUA,
            5,
            tomb_key(self.key),
            seen_key(self.key),
            seen_queue_key(self.key),
            self.key,
            tomb_queue_key(self.key),
            str(ttl),
            str(len(ids)),
            str(tomb_cap),
            *ids,
            *raws,
        )

    def _remember_deleted(self, deleted: list[str], defer: bool = True) -> bool:
        """把本次删除消息的指纹写入 ``:tomb`` 墓碑并同步清理 seen。

        SADD / EXPIRE / SREM 在一个 Lua 脚本里原子完成——分开执行时
        「SADD 成功、EXPIRE 失败 / 进程退出」会留下没有 TTL 的墓碑键，
        同 session_id 复用后回填被永久跳过。TTL 取消息 TTL 与排队重放
        窗口的较大者：REDIS_TTL_SEC 调小时墓碑不会先于迟到的故障重放过期。

        写失败时默认（``defer=True``，在线路径、日志锁外）把删除明细登记
        进故障期日志，Redis 恢复后的下一次调用补写——删空整键的分支已在
        脚本内清掉 seen，不补写墓碑（也不保留标记）会让被删消息没有任何
        防复活记录。``defer=False`` 用于重放路径（已持有日志锁，不能再
        入队）：直接抛出，让队首操作保留下来稍后重试。
        """
        ids = self._tombstone_ids(deleted)
        if not ids:
            return True
        try:
            self._write_tombstones(ids, list(deleted))
            return True
        except Exception as exc:  # noqa: BLE001 - 在线路径登记补写，重放路径抛出
            logger.warning(
                "记录删除墓碑失败：%s", _safe_log_text(redact_secret(exc))
            )
            if not defer:
                raise
            with _pending_journal(self.key) as journal:
                self._append_op(journal, "tombstone", list(deleted))
            return False

    def _forget_marker(self, op_id: str) -> None:
        try:
            marker = self._op_marker_key(op_id)
            # 删除明细旁键一并清理：已处理完的删除不应让用户内容继续滞留
            self.client.delete(marker, f"{marker}:del")
        except Exception:  # noqa: BLE001 - 标记带 TTL，清理失败也会自动过期
            logger.debug("清理截断标记失败：%s", self.key)

    def get_recent_context(self, n_turns: int | None = None) -> list[dict[str, Any]]:
        window = self.max_turns * 2

        def op() -> list[dict[str, Any]]:
            # 总是读取整个窗口：既要返回调用方要的轮数，也要用 Redis 的
            # 真实内容校正影子缓存（重启 / LRU 淘汰后的新实例、其它实例
            # 的写入、已过期的旧消息都以这里为准）
            raw = self.client.lrange(self.key, -window, -1)
            messages = self._parse_window(raw)
            self._fallback.replace_messages(messages[-window:])
            if n_turns is None:
                return messages
            return _turn_aligned_tail(messages, n_turns)

        return self._redis(op, lambda: self._fallback_context(n_turns))

    def _parse_window(self, raw) -> list[dict[str, Any]]:
        """解析窗口内的消息条目；坏元素跳过而不是让整次读取失败。

        无法解析的条目（旧版本或人工修复写入）与形状非法的条目都要跳过：
        前者按 Redis 故障处理会触发进程级冷却，后者会让下游
        ``message["role"]`` 每轮 KeyError。
        """
        messages: list[dict[str, Any]] = []
        for item in raw:
            try:
                message = json.loads(item)
            except (TypeError, ValueError, RecursionError):
                # 深嵌套 JSON 解析抛 RecursionError、超 4300 位整数字面量
                # 抛普通 ValueError（不是 JSONDecodeError）：都按坏条目跳过，
                # 不能被 _call_redis 当成 Redis 故障触发进程级降级
                logger.warning("跳过无法解析的短期记忆条目：%s", self.key)
                continue
            if (
                isinstance(message, dict)
                and isinstance(message.get("role"), str)
                and isinstance(message.get("content"), str)
            ):
                messages.append(message)
            elif isinstance(message, dict):
                logger.warning("跳过形状非法的短期记忆条目：%s", self.key)
        return messages

    def _refresh_fallback(self, window: int) -> None:
        """用 Redis 的真实内容整体替换影子缓存；读取失败时保持影子不动。

        在线截断成功后不能按 expect 在影子缓存里再删一次：影子可能没见过
        其它实例写入的最新轮次，按文本匹配会删掉仍在 Redis 的旧轮次（用户
        重复提问时）或删不掉已删除的轮次。删除是低频操作，多一次读取可接受。
        """
        try:
            raw = self.client.lrange(self.key, -window, -1)
        except Exception:  # noqa: BLE001 - 刷新失败不能保留可能已删除的轮次
            # 截断 / 清空已在 Redis 生效：影子若保留旧轮次，Redis 降级时
            # 会把已删除对话重新送进模型。保守清空，等下一次成功读取重建
            # （影子本就是尽力而为的可用性缓存，宁可暂时少上下文）。
            self._fallback.replace_messages([])
            logger.debug("刷新短期记忆影子缓存失败：%s", self.key, exc_info=True)
            return
        self._fallback.replace_messages(self._parse_window(raw)[-window:])

    def get_context_string(self, n_turns: int = 5) -> str:
        messages = self.get_recent_context(n_turns)
        if not messages:
            return "无历史对话"
        lines = []
        for message in messages:
            role = message.get("role")
            content = message.get("content")
            if not isinstance(role, str) or not isinstance(content, str):
                continue
            role_name = "用户" if role == "user" else "助手"
            lines.append(f"{role_name}: {content}")
        return "\n".join(lines)

    def clear(self) -> None:
        cutoff = datetime.now().isoformat()

        def on_failure(journal: _PendingJournal) -> None:
            # 故障期间删不掉 Redis 里的旧内容：恢复后重放一次删除（该操作
            # 会覆盖日志中更早的变更，_append_op 已按此合并）
            self._append_op(journal, "clear", cutoff)

        self._call_redis(
            lambda: self.client.delete(
                self.key,
                applied_key(self.key),
                seen_key(self.key),
                seen_queue_key(self.key),
                tomb_key(self.key),
                tomb_queue_key(self.key),
            ),
            lambda: None,
            on_failure,
        )
        # 无论 Redis 是否可用都清空影子缓存，否则故障切换后
        # 已清空的对话会从内存里“复活”
        self._fallback.clear()
        logger.info("Redis short-term memory cleared: %s", self.key)

    def remove_turn(self, expect: str | None, turn_id: str | None) -> int:
        """按回合身份精确删除 Redis 窗口中的一轮（无视其是否为末尾）。

        「删除最后一轮」先删长期记忆、再清短期窗口：两步之间另一实例 /
        标签页可能已追加新消息，``truncate_last_turn`` 只匹配末尾会放弃
        清理，已删除的问答继续进入模型上下文。这里在窗口内按「用户提问
        内容 + 回合 id」定位具体一轮，交给 ``_remember_deleted`` 的
        Lua 脚本按原文精确 LREM 并写 ``:tomb`` 指纹——原子且不会触碰
        并发追加的新轮次。回合 id 为空时不做任何删除（调用方退回末尾
        匹配）；Redis 读失败返回 0（调用方退回 truncate 的故障降级）。
        """
        if not isinstance(turn_id, str) or not turn_id:
            return 0
        try:
            raw = self.client.lrange(self.key, 0, -1)
        except Exception as exc:  # noqa: BLE001 - 退回 truncate 的故障降级
            logger.warning(
                "读取短期窗口以精确删除回合失败：%s",
                _safe_log_text(redact_secret(exc)),
            )
            return 0

        def _decode(item: Any) -> dict[str, Any] | None:
            try:
                value = json.loads(item)
            except (TypeError, ValueError):
                return None
            return value if isinstance(value, dict) else None

        target = expect.strip() if expect is not None else None
        for index, item in enumerate(raw):
            message = _decode(item)
            if message is None or message.get("role") != "user":
                continue
            if target is not None and str(message.get("content", "")).strip() != target:
                continue
            metadata = message.get("metadata")
            got = (
                str(metadata.get("client_turn_id") or "")
                if isinstance(metadata, dict)
                else ""
            )
            assistant = _decode(raw[index + 1]) if index + 1 < len(raw) else None
            if assistant is not None and assistant.get("role") != "assistant":
                assistant = None
            assistant_id = ""
            if assistant is not None:
                meta = extract_turn_meta(assistant.get("content") or "")
                if isinstance(meta, dict):
                    assistant_id = str(meta.get("client_turn_id") or "")
            # 用户消息通常在暂存时带回合 id；回填 / 旧数据只有助手 _meta。
            # 两边都没有 id 时无法确认这一轮就是目标轮次，保守跳过
            if got != turn_id and assistant_id != turn_id:
                continue
            deleted = raw[index : index + (2 if assistant is not None else 1)]
            # 写墓碑与按原文 LREM 在同一脚本里完成；失败时在线路径会登记
            # 补写（重放时补删），不会把删除静默丢掉
            self._remember_deleted([str(entry) for entry in deleted])
            self._refresh_fallback(self.max_turns * 2)
            return len(deleted)
        return 0

    def truncate_last_turn(
        self, expect: str | None = None, turn_id: str | None = None
    ) -> int:
        """删除 Redis 中最后一轮对话，返回删除条数（保留的条目 TTL 不变）。

        使用 Lua 脚本把「读取最后两条 → 判断 → 裁剪」放在一次原子调用里，
        避免与其它进程 / worker 追加消息的写入交错后裁错条目；``expect`` 不为
        None 时内容不一致则不修改；``turn_id`` 为非空字符串且末尾用户消息带
        ``metadata.client_turn_id`` 时要求两者一致（另一实例正在生成同文本
        提问时，只按内容匹配会误删对方的轮次；消息没有回合 id 时退回内容
        校验）。在线调用与故障重放使用同一个一次性标记（op_id）：脚本已在
        服务端执行但响应丢失时，重放会凭标记直接跳过，不会把上一轮同文本的
        对话再删一次。
        """
        removed: list[dict[str, Any]] = []
        op_id = uuid.uuid4().hex
        cutoff = datetime.now().isoformat()

        def fallback() -> int:
            tail = self._fallback.snapshot_messages()[-2:]
            count = self._fallback.truncate_last_turn(expect, turn_id)
            if count:
                # 记录从影子缓存删除的完整消息，恢复后按项精确删除
                removed[:] = tail[len(tail) - count:]
            return count

        def on_failure(journal: _PendingJournal) -> None:
            if removed:
                # 故障期间在影子缓存里删掉了这一轮：恢复后按完整消息项精确
                # 删除。不能用「删除列表末尾一轮」——重放发生在本进程冷却
                # 结束后的下一次调用，期间其它实例可能已追加新消息，末尾
                # 已不是这一轮，条件删除会失效、把已删除的轮次留在 Redis。
                # 影子缓存可能没见过其它实例写入的更新轮次：此处只删本对象
                # 确实写入过的消息，宁可少删也不误删别人的轮次。
                self._append_op(
                    journal,
                    "remove",
                    [json.dumps(m, ensure_ascii=False) for m in removed],
                )
            else:
                # 影子缓存里没有这一轮（临时对象 / 重启后未命中缓存）：
                # 恢复后按「发起时刻之前」条件删除末尾轮次——有内容校验时
                # 还需内容一致；没有校验时只靠 cutoff，迟到的重放不会误删
                # 故障期间其它实例新写入的轮次
                self._append_op(
                    journal, "truncate", (expect, op_id, cutoff, turn_id)
                )

        raw, via_redis = self._call_redis(
            lambda: self.client.eval(
                _TRUNCATE_LAST_TURN_LUA,
                3,
                self.key,
                self._op_marker_key(op_id),
                seen_queue_key(self.key),
                "1" if expect is not None else "0",
                (expect or "").strip(),
                str(_OP_MARKER_TTL_SEC),
                # 在线调用同样带发起时刻：另一实例在删除发起之后写入的
                # 同文本新轮次（时间戳晚于 cutoff）不会被这次删除误删，
                # 与故障重放的判定口径一致（此前在线传空串，跨实例并发
                # 删除最后一轮可能删掉刚写入的新一轮）
                cutoff,
                # 回合 id：跨实例精确区分「同一文本的不同回合」
                (turn_id or ""),
                # 删空整键时一并清 seen（tomb 墓碑由下方 _remember_deleted
                # 写入被删消息的指纹，重放不会复活）
                seen_key(self.key),
                # 删除明细旁键的 TTL（排队重放窗口）：响应丢失后重放
                # 据此补写墓碑；与标记存活期同寿，1–2 小时窗口内的迟到
                # 重放也能拿到明细，不会静默丢墓碑
                str(int(_TRUNCATE_DETAIL_TTL_SEC)),
            ),
            fallback,
            on_failure,
        )
        count, deleted_raws = self._parse_truncate_result(raw)
        if via_redis and deleted_raws:
            # 被删除消息的指纹写进 :tomb 墓碑：故障重放 / 长期记忆回填
            # 不能把用户删除的问答写回窗口
            self._remember_deleted(deleted_raws)
        if via_redis:
            # 已拿到响应，标记不会再被重放使用；删除后键空间只保留失败
            # 场景的少量标记（未删除的成功会随 TTL 过期）
            self._forget_marker(op_id)
        if via_redis and count:
            # Redis 删除成功：以 Redis 为准整体刷新影子缓存。不能按 expect
            # 在本地再删一次——影子可能缺少其它实例写入的最新轮次，文本
            # 匹配会删掉仍在 Redis 的旧轮次（用户重复提问时）或删不掉已
            # 删除的轮次；读取失败时保持影子不动，绝不盲删
            self._refresh_fallback(self.max_turns * 2)
        logger.info(
            "Truncated last turn from Redis memory: %s (%s messages)", self.key, count
        )
        return count

    def get_statistics(self) -> dict[str, Any]:
        def op() -> dict[str, Any]:
            total = int(self.client.llen(self.key) or 0)
            oldest = newest = None

            def _timestamp(raw: Any) -> Any:
                if not raw:
                    return None
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError, RecursionError):
                    # 含 ValueError：超 4300 位整数字面量抛的是普通
                    # ValueError，漏捕会把统计读取误判为 Redis 故障
                    return None
                # 可解析但非对象（null / 数字 / 列表）：不能让 .get 的
                # AttributeError 逃进 _call_redis 被误判为 Redis 故障、
                # 触发 60 秒进程级短期记忆降级
                return parsed.get("timestamp") if isinstance(parsed, dict) else None

            if total:
                try:
                    first = self.client.lindex(self.key, 0)
                    last = self.client.lindex(self.key, -1)
                    oldest = _timestamp(first)
                    newest = _timestamp(last)
                except (TypeError, ValueError):
                    pass
            return {
                "total_messages": total,
                "max_turns": self.max_turns,
                "oldest_message_time": oldest,
                "newest_message_time": newest,
            }

        return self._redis(op, self._fallback.get_statistics)
