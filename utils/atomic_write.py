"""导出文件的原子写入（临时文件 + os.replace）。

导出命令支持 ``--force`` 覆盖旧备份；直接 ``Path.write_text`` 会先截断
目标再编码：磁盘满、进程中断或内容含无法编码的字符（孤立代理项）时，
旧备份被清成 0 字节并留下半截新文件。这里在目标目录写临时文件、fsync
后原子替换；失败时清理临时文件，原文件保持不变。
"""
import errno
import hashlib
import os
import re
import tempfile
import time
from pathlib import Path

# Windows 上目标文件被其它进程短暂打开（杀软扫描 / 同步盘 / 读者句柄）时
# os.replace 会抛 PermissionError / WinError 5；重试预算与长期记忆 _save 对齐
_REPLACE_RETRY_WINDOW_SEC = 1.5
# 崩溃 / 断电可能在 mkstemp 与 replace 之间留下临时文件：只清理超过该
# 年龄的条目，避免误删并发写者的活跃临时文件
_STALE_TEMP_AGE_SEC = 600.0
# mtime 落在未来超过该容差的条目同样视为陈旧：时钟前跳 / 快照恢复 /
# 同步工具保留未来 mtime 时「now - mtime」恒为负，孤儿临时文件
# （可能是完整用户数据快照）会永久驻留。容差覆盖 FAT/SMB 粗粒度时间戳
# 与轻微时钟抖动，避免误删刚写入的活跃临时文件。
FUTURE_MTIME_TOLERANCE_SEC = 600.0
# 只有「目标被短暂占用」类 errno 值得重试：EACCES / WinError 5（读者 /
# 杀软 / 同步盘，与只读目标同一形态无法再细分）、EBUSY / ENOTEMPTY。
# ENOENT（临时文件被并发清理清走）、ENOSPC / EDQUOT（磁盘满）、EISDIR、
# ENAMETOOLONG、EROFS 等重试不会自愈，继续轮询只会让每次失败多付 1.5 秒。
# errno 为 None 的裸 OSError 仍按可重试处理（与 utils/llm_resilience.py 同口径）。
_REPLACE_RETRY_ERRNOS = frozenset(
    {errno.EACCES, errno.EBUSY, getattr(errno, "ENOTEMPTY", errno.EACCES)}
)


def _temp_prefix(target: Path) -> str:
    """临时文件名前缀与目标名解耦：``.<目标名>.`` + 随机 + ``.tmp`` 比目标名
    长 14 字节，目标名接近 NAME_MAX（255）时 mkstemp 会 ENAMETOOLONG——
    原名本身合法、占名（claim_export_path）也已成功，写盘时才失败。"""
    digest = hashlib.sha1(os.fsencode(target.name)).hexdigest()[:16]
    return f".tmp-{digest}."


def fsync_parent_dir(path: str | os.PathLike[str]) -> None:
    """尽力让目标目录项（rename / 新建）落盘。

    ``fsync`` 临时文件只保证内容落盘，目录项（重命名）仍可能在掉电后
    丢失，重启回退到旧版本。Windows 不能以普通方式打开目录，静默跳过
    （NTFS 的重命名走日志，受影响较小）。网络盘 / FUSE 不支持目录
    fsync 时同样保持原有的 best-effort 语义，不能让保存变失败。
    """
    if os.name != "posix":
        return
    try:
        parent = os.path.dirname(os.path.abspath(os.fspath(path))) or "."
        fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def replace_with_retry(
    src: str | os.PathLike[str],
    dst: str | os.PathLike[str],
    timeout: float = _REPLACE_RETRY_WINDOW_SEC,
) -> None:
    """``os.replace`` 有界重试：Windows 上目标被其它进程短暂打开时
    会报 PermissionError / WinError 5（与长期记忆 ``_save`` 同口径）。"""
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if (
                exc.errno is not None and exc.errno not in _REPLACE_RETRY_ERRNOS
            ) or time.monotonic() >= deadline:
                raise
            time.sleep(0.03)


def cleanup_stale_temp_files(
    directory: str | os.PathLike[str],
    name_prefix: str | tuple[str, ...],
    older_than_sec: float = _STALE_TEMP_AGE_SEC,
) -> int:
    """清理目录下 ``name_prefix`` 开头且以 ``.tmp`` 结尾、超过年龄阈值的
    遗留临时文件。

    原子写崩溃残留的 ``.tmp-<哈希>.<随机>.tmp`` 可能含完整用户数据（记忆
    快照 / 导出内容），不能永久累积。只删超过阈值的条目：并发写者的
    临时文件刚创建，mtime 新鲜，不会被误删。mtime 落在未来容差之外
    （时钟前跳 / 快照恢复 / 同步工具保留未来 mtime）同样视为陈旧：按
    ``now - mtime`` 的差值判断时未来值恒为负，孤儿临时文件永不清理。
    必须带 ``.tmp`` 后缀守卫：前缀匹配还会命中用户自建的同名隐藏文件
    （如 ``.backup.json.keep``），那些不是本模块的临时文件。返回删除
    条数，失败静默。
    """
    prefixes = (name_prefix,) if isinstance(name_prefix, str) else name_prefix
    now = time.time()
    cutoff = now - max(0.0, older_than_sec)
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        if not entry.name.endswith(".tmp"):
            continue
        if not any(entry.name.startswith(prefix) for prefix in prefixes):
            continue
        try:
            mtime = entry.stat().st_mtime
            if (
                mtime >= cutoff
                and mtime - now <= FUTURE_MTIME_TOLERANCE_SEC
            ):
                continue
            os.remove(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


# 本模块 mkstemp 生成的完整临时文件名形状：``.tmp-<16位哈希>.<随机>.tmp``
_TEMP_NAME_RE = re.compile(r"\.tmp-[0-9a-f]{16}\.[A-Za-z0-9_]{6,}\.tmp\Z")
# 旧版本（逐目标名前缀）的完整临时名形状：``.<目标名>.<8位随机>.tmp``。
# 随机段必须精确 8 位（mkstemp 的 [a-z0-9_] 字符集），避免误删用户自建
# 的 ``.notes.json.backup.tmp`` 这类 dotfile。
_LEGACY_EXPORT_TEMP_RE = re.compile(
    r"\..+\.(?:json|md|ics|csv|html)\.[a-z0-9_]{8}\.tmp\Z"
)


def cleanup_legacy_export_temp_files(
    directory: str | os.PathLike[str],
    older_than_sec: float = _STALE_TEMP_AGE_SEC,
) -> int:
    """清扫旧版原子写（逐目标名前缀）在一次性导出目录中的崩溃残留，返回删除条数。

    升级前的 ``write_*_atomic`` 用 ``.<目标名>.`` 作临时前缀；导出目标名
    由时间戳 / uuid 生成、每次不同，同名前缀清理永远命中不到上次硬崩溃
    （SIGKILL / 断电）留下的含完整用户备份的临时文件。只匹配导出实际使用
    的扩展名与旧版完整形状，同样只删超过年龄阈值的条目；失败静默。
    """
    now = time.time()
    cutoff = now - max(0.0, older_than_sec)
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        if not _LEGACY_EXPORT_TEMP_RE.fullmatch(entry.name):
            continue
        try:
            mtime = entry.stat().st_mtime
            if mtime >= cutoff and mtime - now <= FUTURE_MTIME_TOLERANCE_SEC:
                continue
            os.remove(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


# 时钟命名的导出正式名形状：``<user>_<YYYYMMDD>T<时间>``，占名撞名时
# 追加 ``-N``。只用于清扫 0 字节占位，非空文件一律不删
_EXPORT_STEM_TIME_RE = re.compile(
    r"(?:[0-9]{8}T[0-9A-Za-z.+]+|export)(?:-[0-9]+)?\Z"
)


def cleanup_incomplete_export_placeholders(
    directory: str | os.PathLike[str],
    stem_prefix: str,
    older_than_sec: float = _STALE_TEMP_AGE_SEC,
) -> int:
    """清扫硬崩溃在正式备份名上留下的 0 字节占位，返回删除条数。

    ``O_CREAT|O_EXCL`` 占名先在最终文件名上建 0 字节占位、随后才原子写
    覆盖；SIGKILL / 断电 / 强关窗口时 except 清理不会执行，正式名上留下
    0 字节 ``.json`` / ``.md``——备份脚本会把它当成一次成功备份，真正
    恢复时解析失败。正常导出（临时文件 + os.replace）不会产出 0 字节
    目标，因此只删「前缀匹配 + 时间戳形状匹配 + 大小为 0 + 超过年龄
    阈值」的条目；年龄阈值同时保护并发导出刚建立的新鲜占位。失败静默。
    """
    now = time.time()
    cutoff = now - max(0.0, older_than_sec)
    prefix = f"{stem_prefix}_"
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        name = entry.name
        if not name.startswith(prefix):
            continue
        rest = name[len(prefix):]
        if rest.endswith(".json"):
            rest = rest[: -len(".json")]
        elif rest.endswith(".md"):
            rest = rest[: -len(".md")]
        else:
            continue
        if not _EXPORT_STEM_TIME_RE.fullmatch(rest):
            continue
        try:
            stat = entry.stat()
            if stat.st_size != 0:
                continue
            mtime = stat.st_mtime
            if (
                mtime >= cutoff
                and mtime - now <= FUTURE_MTIME_TOLERANCE_SEC
            ):
                continue
            os.remove(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def cleanup_orphan_temp_files(
    directory: str | os.PathLike[str],
    older_than_sec: float = _STALE_TEMP_AGE_SEC,
) -> int:
    """清扫本模块在任意目标名下遗留的过期临时文件，返回删除条数。

    :func:`cleanup_stale_temp_files` 只清理「当前目标名派生前缀」的残留：
    一次性目标名（带时间戳的导出文件 / 脚本指定的一次性路径）每次都不
    同，崩溃残留的完整数据临时文件永远匹配不到后续目标。这里按本模块
    临时名的完整形状精确匹配（不做宽前缀，避免误删同目录其它程序以
    ``.tmp-`` 开头的文件），同样只删超过年龄阈值的条目。mtime 落在未来
    容差之外的条目与陈旧条目同等处理（见 :func:`cleanup_stale_temp_files`）。
    失败静默。
    """
    now = time.time()
    cutoff = now - max(0.0, older_than_sec)
    removed = 0
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return 0
    for entry in entries:
        if not _TEMP_NAME_RE.fullmatch(entry.name):
            continue
        try:
            mtime = entry.stat().st_mtime
            if (
                mtime >= cutoff
                and mtime - now <= FUTURE_MTIME_TOLERANCE_SEC
            ):
                continue
            os.remove(entry.path)
            removed += 1
        except OSError:
            continue
    return removed


def write_text_atomic(
    path: str | os.PathLike[str],
    text: str,
    encoding: str = "utf-8",
    newline: str | None = None,
) -> Path:
    """原子写入文本文件（``newline`` 语义同 ``open``）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix = _temp_prefix(target)
    # 旧版本的临时前缀含完整目标名，升级后仍需清理其遗留
    cleanup_stale_temp_files(target.parent, (prefix, f".{target.name}."))
    fd, temp_path = tempfile.mkstemp(
        prefix=prefix, suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline=newline) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temp_path, target)
        fsync_parent_dir(target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return target


def write_bytes_atomic(
    path: str | os.PathLike[str], data: bytes
) -> Path:
    """原子写入二进制文件（iCalendar 等固定行尾的输出）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix = _temp_prefix(target)
    # 旧版本的临时前缀含完整目标名，升级后仍需清理其遗留
    cleanup_stale_temp_files(target.parent, (prefix, f".{target.name}."))
    fd, temp_path = tempfile.mkstemp(
        prefix=prefix, suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        replace_with_retry(temp_path, target)
        fsync_parent_dir(target)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise
    return target
