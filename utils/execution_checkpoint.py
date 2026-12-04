"""执行检查点存储（v2.0 持久化执行的基础设施）。

按幂等键把一轮编排的中间结果落盘（默认数据目录下的
``runtime/checkpoints``），供进程重启 / 失败重试时复用已完成的子智能体
结果，避免重复调用模型。

设计：
- 每个键一个 JSON 文件（文件名 = SHA-256(key)），内容只存键哈希：键里
  带用户 / 会话标识，落盘原始值等于把个人数据写进运行期文件；
- 原子写：同目录临时文件 → fsync → ``os.replace``；
- TTL + 最大条目数：读取过期文件视为不存在并清理，写入后超限按用户
  公平淘汰——优先只淘汰条目最多的归属自己最旧的一条；当最大条目数在
  多个归属间并列且写入者不在其中时，退回淘汰全局最旧条目（尽力而为：
  活跃归属数达到上限时没有「任一用户都不挤掉他人」的绝对保证）。归属
  按 key / scope 首段（用户）计，只存哈希；无法解析归属的旧文件归入
  共享桶，仍按全局最旧淘汰；
- 损坏文件按不存在处理并移出（不阻断调用方）；
- 进程内互斥保证同进程并发写同一键不互相覆盖：互斥按根目录在进程内
  共享（多实例 CheckpointStore 同根也串行），跨进程写同一键不在本层
  承诺（多实例部署应按用户 / 请求分片或换 Redis 实现）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from utils.atomic_write import fsync_parent_dir, replace_with_retry
from utils.file_lock import file_lock
from utils.paths import default_data_root, ensure_private_dir, package_root

logger = logging.getLogger(__name__)

# 同一进程内共享同一根目录的互斥锁：每个会话实例持有自己的
# CheckpointStore，实例级锁挡不住两个实例对同一哈希文件做「load 整份 →
# 修改 → save 整份」（超时被放弃的写线程仍在跑、会话被 LRU 淘汰后同键
# 重试新建实例等），后写者会用旧快照覆盖、丢掉对方刚保存的步骤，重试
# 因此重跑已成功的子智能体。按解析后的根目录共享一把 RLock 序列化。
_ROOT_LOCKS: weakref.WeakValueDictionary[str, threading.RLock] = (
    weakref.WeakValueDictionary()
)
_ROOT_LOCKS_GUARD = threading.Lock()


def _lock_for_root(root: Path) -> threading.RLock:
    try:
        key = str(root.resolve())
    except OSError:
        key = os.path.normcase(os.path.abspath(str(root)))
    with _ROOT_LOCKS_GUARD:
        lock = _ROOT_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[key] = lock
        return lock

DEFAULT_TTL_SEC = 3600.0
# mtime 落在未来超过该容差的文件视为不可信时间戳（改用 TTL 视为过期）：
# 写入主机时钟超前 / 备份同步工具保留未来 mtime 时，now - mtime 为负，
# 按差值判断的 TTL 永远不命中，过期检查点会被当成有效状态复用。容差
# 覆盖 FAT/SMB 的粗粒度时间戳向上取整与轻微时钟抖动，避免把刚写入的
# 有效检查点误删（代价只是一次重复的子智能体调用）。
FUTURE_MTIME_TOLERANCE_SEC = 120.0


def _checkpoint_expired(
    mtime: float, now: float, ttl_sec: float
) -> bool:
    """检查点是否过期：超过 TTL 或 mtime 落在未来容差之外。"""
    if ttl_sec <= 0:
        return False
    if mtime - now > FUTURE_MTIME_TOLERANCE_SEC:
        return True
    return (now - mtime) > ttl_sec
DEFAULT_MAX_ENTRIES = 256

# 按根目录共享的进程内锁等待上限：持锁方可能卡在 fsync / 跨进程 file_lock
# （6 秒上限）上，而调用方的 asyncio.wait_for 超时只会放弃等待、不会中断
# 持锁线程。无界等待会让后继检查点 I/O 各自占住共享线程池 worker 直到
# 池耗尽。10 秒大于文件锁上限，健康争用不会误降级；真卡死时按「检查点
# 不可用」既有语义失败，调用方均已宽泛捕获（丢一步 / 重跑 / 等 TTL）。
LOCK_WAIT_TIMEOUT_SEC = 10.0

# 检查点文件名 = SHA-256(key) 的 64 位十六进制 + .json；临时文件是同目录
# 下 ``.<64hex>.json.<随机>.tmp``。旧目录清理只删这种形态的文件（见
# :meth:`CheckpointStore._cleanup_legacy_roots`）。
_CHECKPOINT_NAME_RE = re.compile(r"^[0-9a-f]{64}\.json$")
_CHECKPOINT_TEMP_RE = re.compile(r"^\.[0-9a-f]{64}\.json\..+\.tmp$")


class _Unreadable:
    """哨兵：文件存在但暂时不可读（与「不存在 / 已损坏」区分）。

    瞬时读失败（Windows 共享冲突 / 杀软 / I/O 抖动）时保留文件是对的，
    但调用方不能把「读不到」当成「没有状态」：``update_step`` 据此跳过
    本次写入，避免整份覆盖并清空此前已保存的步骤。
    """


_UNREADABLE = _Unreadable()


class CheckpointStore:
    """基于文件的任务检查点存储（单进程安全）。"""

    def __init__(
        self,
        root: str | Path | None = None,
        ttl_sec: float = DEFAULT_TTL_SEC,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> None:
        # 默认路径必须跟长期数据目录走：此前是 CWD 相对字面量，从其它目录
        # 启动时检查点散落在任意工作目录，且默认路径不在 .gitignore 里
        explicit_root = root is not None
        self.root = (
            Path(root) if root is not None
            else default_data_root() / "runtime" / "checkpoints"
        )
        self.ttl_sec = max(0.0, float(ttl_sec))
        self.max_entries = max(1, int(max_entries))
        self._lock = _lock_for_root(self.root)
        # 文件名 → 归属哈希缓存：裁剪只在超限时读取负载解析归属，缓存后
        # 稳态（容量已满、缓存已热）不再读盘
        self._owner_cache: dict[str, str] = {}
        # 瞬时读失败只记一次 INFO：prune / clear_scope 会反复读同一文件，
        # 不记则每次重试刷屏
        self._read_fail_logged: set[str] = set()
        if explicit_root:
            # 调用方显式指定的目录可能是共享位置：保持原有 mkdir 语义，
            # 不擅自收紧权限
            self.root.mkdir(parents=True, exist_ok=True)
        else:
            # 默认检查点根是应用自有的用户数据目录：新建时 POSIX 下
            # 0700，避免其他本地用户枚举会话键（内容本身由 mkstemp 0600）
            ensure_private_dir(self.root)
        with self._locked():
            self._clean_temp_files()
            self._prune()
        if not explicit_root:
            # 旧版本默认目录是 CWD 相对路径：升级后这些文件不会再被读取，
            # 但含原始用户 / 会话键；仅当使用默认根时清理已过 TTL 的残片
            self._cleanup_legacy_roots()

    # ---------- 内部工具 ----------

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """有界获取按根目录共享的进程内锁（见 LOCK_WAIT_TIMEOUT_SEC）。"""
        if not self._lock.acquire(timeout=LOCK_WAIT_TIMEOUT_SEC):
            raise TimeoutError("检查点进程内锁等待超时")
        try:
            yield
        finally:
            self._lock.release()

    @staticmethod
    def _digest(key: str) -> str:
        return hashlib.sha256(str(key).encode("utf-8")).hexdigest()

    def _path(self, key: str) -> Path:
        return self.root / f"{self._digest(key)}.json"

    def _read(self, path: Path) -> dict[str, Any] | _Unreadable | None:
        # 先取 stat 身份：解析失败后的清理必须按身份复核——读取与 unlink
        # 之间另一实例可能已用 os.replace 提交了新检查点，裸 unlink 会删掉
        # 那份新鲜条目。stat 失败不在此下结论，read_text 仍区分「不存在 /
        # 暂时不可读」
        stat_result = self._stat_or_none(path)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            # 暂时不可读（Windows 共享冲突 / 句柄耗尽 / I/O 抖动）：内容
            # 未证实损坏，保留文件，否则重试会重复执行子智能体；用哨兵
            # 与「不存在」区分，写路径不得在未知状态上整份覆盖
            #
            # 记 INFO 而非 DEBUG：Web 根日志 INFO 下要能看见「读失败 → 已
            # 完成的子步骤可能重跑」这一因果；path.name 即键哈希可关联；
            # 同一文件只记一次，避免 prune / clear_scope 反复刷屏
            fname = path.name
            if fname not in self._read_fail_logged:
                if len(self._read_fail_logged) >= 1024:
                    self._read_fail_logged.clear()
                self._read_fail_logged.add(fname)
                logger.info(
                    "读取检查点暂时失败，保留文件：%s（%s）；"
                    "已保存的子步骤可能重跑",
                    fname,
                    exc,
                )
            return _UNREADABLE
        except ValueError:  # UnicodeDecodeError：内容确实不是 UTF-8 文本
            # 解码在 read_text 阶段失败，到不了下方的 json.loads 分支；
            # 与非法 JSON 同一口径按损坏处理（模块契约：移出、不阻断）
            self._unlink_if_unchanged(path, stat_result)
            return None
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            # JSONDecodeError / 超深嵌套（RecursionError）：确实损坏。
            # 损坏：移出，避免每次重试都撞同一个坏文件。按 stat 身份复核，
            # 并发实例刚提交的新文件不能被误删
            self._unlink_if_unchanged(path, stat_result)
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _stat_or_none(path: Path) -> os.stat_result | None:
        try:
            return path.stat()
        except OSError:
            return None

    @staticmethod
    def _identity(stat_result: os.stat_result) -> tuple[int, int, int]:
        return (
            stat_result.st_ino,
            stat_result.st_mtime_ns,
            stat_result.st_size,
        )

    def _unlink_if_unchanged(
        self, path: Path, stat_result: os.stat_result | None
    ) -> bool:
        """按 stat 身份复核后再删除：同机多实例会在 stat 与 unlink 之间用
        ``os.replace`` 提交新检查点，直接 unlink 会删掉另一实例刚写入的
        新鲜条目。"""
        if stat_result is None:
            return False
        current = self._stat_or_none(path)
        if current is None:
            return False
        if self._identity(current) != self._identity(stat_result):
            return False
        try:
            path.unlink()
            return True
        except OSError:
            return False

    def _prune(self) -> None:
        now = time.time()
        entries: list[tuple[float, Path, os.stat_result]] = []
        for path in self.root.glob("*.json"):
            stat_result = self._stat_or_none(path)
            if stat_result is None:
                # 暂时 stat 不到：不按过期删除，也不参与淘汰
                continue
            if _checkpoint_expired(stat_result.st_mtime, now, self.ttl_sec):
                if self._unlink_if_unchanged(path, stat_result):
                    self._owner_cache.pop(path.name, None)
                continue
            entries.append((stat_result.st_mtime, path, stat_result))
        live_names = {path.name for _, path, _ in entries}
        for name in list(self._owner_cache):
            if name not in live_names:
                self._owner_cache.pop(name, None)
        entries.sort(key=lambda item: (item[0], item[1].name))
        if len(entries) <= self.max_entries:
            return
        # 只在超限时解析归属（缓存命中后不再读盘）；旧格式 / 无归属文件
        # 按共享桶（空串）处理，仍按全局最旧淘汰
        owners: dict[str, str] = {}
        for _, path, _ in entries:
            name = path.name
            cached = self._owner_cache.get(name)
            if cached is None:
                payload = self._read(path)
                if isinstance(payload, dict):
                    cached = str(payload.get("owner_hash") or "")
                    self._owner_cache[name] = cached
                else:
                    # _UNREADABLE / None：本次按共享桶参与计数，但不缓存——
                    # 瞬时不可读被当成空归属永久钉死，会让公平淘汰误算
                    # 受害者；文件恢复可读后应重新解析真实归属
                    cached = ""
            owners[name] = cached
        while len(entries) > self.max_entries:
            # 全局 FIFO 会让任一用户的写入把另一用户在途回合的检查点挤出，
            # 重试因此重复执行子智能体：只淘汰条目最多的归属自己的最旧一条
            counts: dict[str, int] = {}
            for _, path, _ in entries:
                owner = owners.get(path.name, "")
                counts[owner] = counts.get(owner, 0) + 1
            victim_owner = max(counts, key=lambda owner: counts[owner])
            index = next(
                (
                    position
                    for position, (_, path, _) in enumerate(entries)
                    if owners.get(path.name, "") == victim_owner
                ),
                None,
            )
            if index is None:  # 不可达；防御性回退到全局最旧
                index = 0
            _, path, stat_result = entries.pop(index)
            self._unlink_if_unchanged(path, stat_result)
            self._owner_cache.pop(path.name, None)
            owners.pop(path.name, None)

    def _clean_temp_files(self) -> None:
        """清理崩溃 / 断电遗留的临时文件（调用方已持有 ``self._lock``）。

        清扫与写入用同一把跨进程文件锁：系统时钟回拨超过容差时，在途
        写入线程刚创建的临时文件 mtime 看起来在未来，没有互斥会被另一
        实例的清扫当作孤儿 unlink，随后 ``os.replace`` 报 ENOENT、丢步骤。
        拿不到锁（另一进程正在写 / 清扫）时跳过本次清扫，残留留待下次
        构造处理（安全方向），绝不在锁外删除。
        """
        try:
            with file_lock(str(self.root / ".checkpoint-io")):
                self._clean_temp_files_locked()
        except TimeoutError:
            return

    def _clean_temp_files_locked(self) -> None:
        now = time.time()
        cutoff = now - max(self.ttl_sec, 60.0)
        for path in self.root.glob(".*.tmp"):
            try:
                mtime = path.stat().st_mtime
                # mtime 落在未来容差之外与 _checkpoint_expired 同口径：
                # 时钟前跳 / 快照恢复 / 同步工具保留未来 mtime 时差值恒为
                # 负，只按 `< cutoff` 永远不会清理，孤儿临时文件无限累积
                if mtime < cutoff or mtime - now > FUTURE_MTIME_TOLERANCE_SEC:
                    path.unlink()
            except OSError:
                continue

    @staticmethod
    def _owner_bucket(key: str, scope: str | None) -> str:
        """归属段：scope / key 第一个 ``:`` 之前的部分（通常是用户 ID）。

        无法解析（无 scope 且 key 不含 ``:``）时返回空串，归入共享桶。
        """
        source = str(scope if scope else key)
        head, sep, _ = source.partition(":")
        return head if (scope or sep) else ""

    def _payload(
        self,
        key: str,
        state: dict[str, Any],
        scope: str | None = None,
        owner_digest: str | None = None,
    ) -> dict[str, Any]:
        """落盘负载：只留键哈希，不把含用户 / 会话标识的原始键写进文件。

        ``scope``（``user:session``）同样只存哈希：会话删除时按它清理
        检查点，不必落盘用户 / 会话标识。``owner_hash`` 供裁剪时按用户
        公平淘汰，同样只存哈希。
        """
        payload = {**state, "key_hash": self._digest(key)}
        if scope:
            payload["scope_hash"] = self._digest(scope)
        if owner_digest:
            payload["owner_hash"] = owner_digest
        return payload

    def _write_unlocked(
        self,
        key: str,
        state: dict[str, Any],
        scope: str | None = None,
    ) -> None:
        """原子写入（调用方已持有 ``self._lock``）。"""
        bucket = self._owner_bucket(key, scope)
        owner_digest = self._digest(bucket) if bucket else ""
        path = self._path(key)
        payload = self._payload(key, state, scope, owner_digest)
        # 临时文件从创建到 replace 全程持跨进程文件锁（清扫端用同一把）：
        # 时钟回拨时在途临时文件不会被其它实例误当孤儿清理
        with file_lock(str(self.root / ".checkpoint-io")):
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=self.root
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                # Windows 上检查点文件被其它进程短暂打开时 replace 会
                # PermissionError（与长期记忆 _save 同口径的有界重试）
                replace_with_retry(temp_name, path)
                fsync_parent_dir(path)
            except Exception:
                try:
                    Path(temp_name).unlink()
                except OSError:
                    pass
                raise
        self._owner_cache[path.name] = owner_digest
        self._prune()

    @staticmethod
    def _is_checkpoint_payload(path: Path) -> bool:
        """旧目录中的 ``*.json`` 是否为本模块形态的检查点。

        名字必须是 64 位十六进制 + ``.json``，且内容为 dict（旧格式带
        ``key``，现格式带 ``key_hash``）；解析失败 / 不可读一律视为不是，
        留给用户自行处理。
        """
        if not _CHECKPOINT_NAME_RE.match(path.name):
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return False
        return isinstance(data, dict) and (
            isinstance(data.get("key"), str)
            or isinstance(data.get("key_hash"), str)
        )

    def _cleanup_legacy_roots(self) -> None:
        """清理升级前按 CWD 相对路径写下的过期检查点。

        旧版本默认目录是 ``<当前工作目录>/data/runtime/checkpoints``，
        升级后新默认根随数据目录走，旧文件不会再被任何读取路径触达，
        但其中可能含原始用户 / 会话键。只删除已超过 TTL 的文件：仍可能
        被旧进程使用的近期文件保留，避免误删活跃检查点。
        """
        try:
            current = self.root.resolve()
        except OSError:
            current = self.root
        candidates = [
            Path.cwd() / "data" / "runtime" / "checkpoints",
            package_root() / "data" / "runtime" / "checkpoints",
        ]
        now = time.time()
        cutoff = now - max(self.ttl_sec, DEFAULT_TTL_SEC)
        removed = 0
        for legacy in candidates:
            try:
                resolved = legacy.resolve()
            except OSError:
                continue
            if resolved == current or not legacy.is_dir():
                continue
            for path in list(legacy.glob("*.json")) + list(legacy.glob(".*.tmp")):
                try:
                    mtime = path.stat().st_mtime
                    # 未来 mtime 与刚写入同等不可信：按过期处理（与
                    # _checkpoint_expired 的容差同口径），否则永不清理
                    if (
                        mtime >= cutoff
                        and mtime - now <= FUTURE_MTIME_TOLERANCE_SEC
                    ):
                        continue
                    # 只删本模块形态的文件：wheel 部署下 CWD 可能是任意
                    # 应用目录，宽匹配会删掉别人 data/runtime/checkpoints
                    # 里的普通 *.json
                    if path.name.endswith(".tmp"):
                        if not _CHECKPOINT_TEMP_RE.match(path.name):
                            continue
                    elif not self._is_checkpoint_payload(path):
                        continue
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
            try:
                legacy.rmdir()
            except OSError:
                pass
        if removed:
            logger.info("已清理旧版检查点目录过期文件 %s 个", removed)

    def _load_unlocked(self, key: str) -> dict[str, Any] | _Unreadable | None:
        """调用方已持有 ``self._lock`` 时使用。"""
        path = self._path(key)
        try:
            stat_result = path.stat()
        except FileNotFoundError:
            return None
        except OSError:
            # 暂时 stat 不到不等于不存在：保留哨兵让写路径放弃覆盖
            return _UNREADABLE
        if _checkpoint_expired(stat_result.st_mtime, time.time(), self.ttl_sec):
            # 按 stat 身份复核后再删：多实例可能在读取前后用新文件替换
            self._unlink_if_unchanged(path, stat_result)
            return None
        return self._read(path)

    # ---------- 公共接口 ----------

    def load(self, key: str) -> dict[str, Any] | None:
        """读取检查点；不存在 / 过期 / 损坏 / 暂时不可读均返回 None。"""
        with self._locked():
            state = self._load_unlocked(key)
            return None if isinstance(state, _Unreadable) else state

    def save(
        self, key: str, state: dict[str, Any], *, scope: str | None = None
    ) -> None:
        """原子写入检查点（整份状态）。"""
        with self._locked():
            self._write_unlocked(key, state, scope)

    def update_step(
        self,
        key: str,
        step: str,
        result: Any,
        *,
        scope: str | None = None,
        task_digest: str | None = None,
    ) -> None:
        """记录某个子步骤的结果（读-改-写在进程锁内完成）。

        ``task_digest`` 可选：记录该步骤对应的任务摘要（计划字段哈希），
        复用方据此确认「同键重试的计划没有变化」；不传时保持旧行为。
        """
        with self._locked():
            state = self._load_unlocked(key)
            if isinstance(state, _Unreadable):
                # 状态未知时整份覆盖会清空此前已保存的步骤（随后重试把
                # 已成功的子智能体全部重跑）：跳过本次写入，等下一次成功
                # 读取后再合并。丢一步结果比丢整份安全
                # scope 是 user:session 原始键：日志只写哈希前缀，避免把
                # 身份信息落进日志，同时仍可跨事件关联同一轮
                logger.warning(
                    "读取检查点暂时失败，跳过本次写入以免覆盖已保存步骤："
                    "%s（scope=%s）",
                    step,
                    self._digest(scope)[:16] if scope else "-",
                )
                return
            state = state or {}
            steps = state.get("steps")
            if not isinstance(steps, dict):
                steps = {}
            steps[str(step)] = result
            state["steps"] = steps
            if task_digest is not None:
                step_keys = state.get("step_keys")
                if not isinstance(step_keys, dict):
                    step_keys = {}
                step_keys[str(step)] = task_digest
                state["step_keys"] = step_keys
            self._write_unlocked(key, state, scope)

    def clear_scope(self, scope: str) -> int:
        """删除属于某作用域（``user:session``）的全部检查点，返回条数。"""
        if not scope:
            return 0
        digest = self._digest(scope)
        removed = 0
        failed: list[str] = []
        with self._locked():
            for path in self.root.glob("*.json"):
                data = self._read(path)
                if not isinstance(data, dict):
                    continue
                if data.get("scope_hash") != digest:
                    continue
                try:
                    path.unlink()
                    removed += 1
                    self._owner_cache.pop(path.name, None)
                except FileNotFoundError:
                    # 另一实例已删：目标已达成，不算失败
                    self._owner_cache.pop(path.name, None)
                except OSError:
                    # 瞬时共享冲突（杀软 / 读者 / 同步盘）：重试一次再记失败
                    try:
                        path.unlink()
                        removed += 1
                        self._owner_cache.pop(path.name, None)
                    except FileNotFoundError:
                        self._owner_cache.pop(path.name, None)
                    except OSError:
                        failed.append(path.name)
        if failed:
            shown = "、".join(failed[:3])
            if len(failed) > 3:
                shown += f" 等 {len(failed)} 个"
            # 只记文件名的 SHA-256 键，不回显 scope 原文（可能含用户内容）
            logger.warning(
                "清理执行检查点失败 %d 个（已删除 %d 个）: %s",
                len(failed),
                removed,
                shown,
            )
        return removed

    def clear(self, key: str) -> None:
        with self._locked():
            path = self._path(key)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                # 与 clear_scope 同口径：失败不再静默，残留由 TTL / 上限兜底
                logger.warning(
                    "清理执行检查点失败：%s（%s）", path.name, exc
                )
            self._owner_cache.pop(path.name, None)

    def __len__(self) -> int:
        with self._locked():
            return len(list(self.root.glob("*.json")))


def turn_checkpoint_key(
    user_id: str, session_id: str, turn_id: str, content: str
) -> str:
    """一轮编排的执行检查点键（与 agents.conversation 共用一个构造）。

    键绑定本轮提问内容：同一 turn_id 换了消息不能复用上一问的子智能体
    结果；落盘只存该键的哈希，原始用户 / 会话标识不落到运行期文件。
    """
    content_digest = hashlib.sha256(str(content).encode("utf-8")).hexdigest()[
        :16
    ]
    return f"{user_id}:{session_id}:{turn_id}:{content_digest}"


def clear_turn_checkpoint(
    user_id: str,
    session_id: str,
    turn_id: str,
    content: str,
    store: CheckpointStore | None = None,
) -> bool:
    """删除某一轮的执行检查点（编辑 / 重新生成删除该轮时调用）。

    只清目标轮次：同会话其它轮次的检查点仍供失败重试复用。删除失败只
    记日志（长期记忆的删除已完成），残留由 TTL 与条目上限兜底。
    """
    try:
        target = store if store is not None else CheckpointStore()
        target.clear(
            turn_checkpoint_key(user_id, session_id, turn_id, content)
        )
        return True
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断删除操作
        logger.warning("清理轮次执行检查点失败: %s", exc)
        return False


def clear_session_checkpoints(
    user_id: str, session_id: str, store: CheckpointStore | None = None
) -> int:
    """删除某用户会话的执行检查点（DELETE 会话时调用），返回删除条数。

    检查点里是子智能体结果（含用户提问与行程内容）：会话删除后不能等
    TTL 自然过期。清理失败只记日志（删除操作本身已完成），残留由 TTL
    与条目上限兜底。
    """
    try:
        # ``store or ...`` 会把「空存储」当成缺省：CheckpointStore 定义了
        # __len__，没有文件时真值为假，传入的自定义 store 会被静默忽略、
        # 清理落到默认目录
        target = store if store is not None else CheckpointStore()
        return target.clear_scope(f"{user_id}:{session_id}")
    except Exception as exc:  # noqa: BLE001 - 清理失败不阻断会话删除
        logger.warning("清理会话执行检查点失败: %s", exc)
        return 0
