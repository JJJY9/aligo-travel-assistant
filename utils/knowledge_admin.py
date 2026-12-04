"""
知识库内容管理（Web 维护面板使用）

提供知识片段的列表 / 新增 / 删除。列表只读 Milvus 集合，不加载嵌入模型；
新增需要向量化，懒加载并复用 RAGKnowledgeAgent（首次调用会加载嵌入模型）。
仅面向本地单机部署：所有写操作串行执行，避免并发插入产生相同主键。
"""
from __future__ import annotations

import contextlib
import json
import re
import logging
import threading
import time
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from utils.errors import AccountCapacityError, PartialImportError
from utils.invisible_text import has_visible_content, strip_invisible_format
from utils.knowledge_paths import COLLECTION_NAME, knowledge_db_path
from utils.milvus_client import get_milvus_client
from utils.text_chunker import split_text
from utils.text_search import nfkc_cannot_create_cjk_match

logger = logging.getLogger(__name__)

# 导入时每次嵌入 / 插入的条数，控制大文件的峰值内存
_IMPORT_CHUNK = 500
# 全量扫描的迭代批（与嵌入 / 插入批解耦）：调用方本就物化整个集合，批越
# 小往返越多——50k 片段按 500/批扫描 12.6s，4096/批仅 4.7s。峰值单批约
# 8-32MB，仍远低于嵌入 / 插入批的内存预算。
_SCAN_BATCH = 4096
# 单条内容超过该长度时按语义边界拆片：嵌入模型只编码前 512 token
# （约 400 个汉字），更长的尾部内容对检索完全不可见
_MAX_CONTENT_CHARS = 400
# 文档大小上限（各分片内容长度之和）。回填 / 还原时按分片拼接会插入分隔符，
# 因此允许的拼接文本长度略高（每 400 字一片，20000 字最多 50 片）
DOC_MAX_CHARS = 20000
JOINED_MAX_CHARS = DOC_MAX_CHARS + 100
# 导入备份时的拼接上限：旧数据可能有很多极短的分片（每片 1 字时 20000 字
# 文档拼接后接近 40000 字），按分片数放宽；文档大小仍以 DOC_MAX_CHARS 为准，
# 该上限只拦住用空白撑大拼接文本的异常备份
_RESTORE_JOINED_MAX_CHARS = DOC_MAX_CHARS * 2 + 100
# 分片数硬上限：parts 声明来自备份元数据，无上限时 set(range(1, parts+1))
# 会被 1e12 之类的声明直接撑爆内存（恶意 / 损坏备份即可触发）；旧备份
# 可能有上千个极短分片（每片几个字），上限取 10 万留足正常空间
_GROUP_PARTS_MAX = 100000
# 导入时逐组保留的结构问题明细上限：一份 2 万条的恶意备份可以全是坏组，
# 每组一条 reason 会让响应与内存随组数线性放大；超出后只保留汇总（片数
# 仍准确累计），明细过多本身也无法逐条阅读
_PROBLEMS_MAX = 100


class _GroupOrderConflict(ValueError):
    """备份组内容齐全但 part 顺序与库内组不同：可修复的布局冲突。

    与结构坏组（声明异常 / 重复 part / 缺片）区分：默认输出要把这类
    组计入 ``skipped_conflict`` 并提示「整份编辑后重新导入」，而不是
    笼统的「N 条无效」。
    """
# 导入时单条内容上限（用户输入 / 任意备份的安全边界）；从导出备份还原的
# 多分片记录是完整文档，用上面的拼接上限避免备份恢复被截断
_IMPORT_CONTENT_MAX_CHARS = 2000
# 元数据最多 10 个键（与导入清洗保持一致），分片标记只在放得下时添加
_METADATA_MAX_KEYS = 10
# 元数据键 / 值长度上限（与 Web 接口 schema 同一口径）。CLI 与导入此前
# 不受限制：写进去的超长 category 在面板按分类筛选时撞查询参数
# max_length=200 → 422，该分类下的知识永远无法筛选；备份往返也会被截断
METADATA_KEY_MAX_CHARS = 32
METADATA_VALUE_MAX_CHARS = 200
# 由拆分逻辑派生、不接受调用方回传的分片元数据
_DERIVED_CHUNK_KEYS = {
    "part",
    "parts",
    "group",
    # 检索 / 诊断侧计算的内部键：用户元数据里同名键会被回答 prompt 当成
    # 真实的缺片标记，入库与编辑时必须剥掉
    "missing_parts",
    "retrieved_parts",
    "parts_abnormal",
}
# 服务端自己维护、不由用户编辑的内部键：分片派生标记 + 内置文档编辑标记。
# 它们不占用户的 10 键额度，面板回传时要先丢弃、快照比较时也要剔除——
# 否则 10 个用户键的片段首次保存被追加 user_edited 后变 11 键，面板此后
# 每次保存都在校验阶段 422，正文与分类都无法再修改
_INTERNAL_META_KEYS = _DERIVED_CHUNK_KEYS | {"user_edited"}
# 导入清洗时原样保留的内部键：分片标记 + 编辑标记。检索侧诊断键
# （missing_parts 等）即使出现在备份里也不能入库——回答 prompt 会把它
# 当成真实的缺片标记
_PERSISTED_INTERNAL_KEYS = {"part", "parts", "group", "user_edited"}


def _bounded_metadata(metadata: dict[str, Any]) -> dict[str, str]:
    """导入清洗：保留最多 10 个用户键 + 持久化内部键。

    此前按 ``list(items)[:10]`` 截断：内部键（user_edited 等）排在后面时
    与用户键一起被丢弃，导出→导入会静默丢编辑标记（init 重建还原用户
    编辑）或 category/title。
    """
    bounded: dict[str, str] = {}
    user_keys = 0
    for meta_key, meta_value in metadata.items():
        key_text = str(meta_key)[:METADATA_KEY_MAX_CHARS]
        value_text = str(meta_value)[:METADATA_VALUE_MAX_CHARS]
        if key_text in _PERSISTED_INTERNAL_KEYS:
            bounded[key_text] = value_text
            continue
        if key_text in _INTERNAL_META_KEYS:
            continue
        if user_keys < _METADATA_MAX_KEYS:
            bounded[key_text] = value_text
            user_keys += 1
    return bounded


class _ReadWriteLock:
    """读写锁：读并发、写独占，读写都有界等待（防止钉死共享线程池）。

    读并发是面板 / 列表 / 导出的正常形态：此前的「读」也在全局互斥锁上
    排队，多个全量扫描同时打开时会互相把对方判成「正在写入」返回 503。
    写者优先：有写者在等待时新的读者排队，避免长读流饿死写操作。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0

    def acquire_read(self, timeout: float | None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._writer or self._writers_waiting:
                remaining = (
                    None if deadline is None else deadline - time.monotonic()
                )
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self._readers += 1
            return True

    def release_read(self) -> None:
        with self._cond:
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire_write(self, timeout: float | None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            self._writers_waiting += 1
            try:
                while self._writer or self._readers:
                    remaining = (
                        None if deadline is None else deadline - time.monotonic()
                    )
                    if remaining is not None and remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                self._writer = True
                return True
            finally:
                self._writers_waiting -= 1
                # 写者超时退出后，排队等写者的读者必须被唤醒重新判定
                self._cond.notify_all()

    def release_write(self) -> None:
        with self._cond:
            self._writer = False
            self._cond.notify_all()

    # threading.Lock 兼容接口（测试与少量调用方用它模拟「库正在写入」）
    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not blocking:
            return self.acquire_write(0.0)
        return self.acquire_write(None if timeout < 0 else timeout)

    def release(self) -> None:
        self.release_write()

    def locked(self) -> bool:
        with self._cond:
            return self._writer or self._readers > 0

    def writer_waiting(self) -> bool:
        """是否有写者正在等待写锁（长只读扫描据此提前让出，避免把
        普通写请求误判成「知识库正在写入」）。非阻塞、不改变锁状态。"""
        with self._cond:
            return self._writers_waiting > 0

    # 兼容 `with _WRITE_LOCK:`（测试 / 外部调用方模拟「库正在写入」）
    def __enter__(self) -> "_ReadWriteLock":
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release_write()


_WRITE_LOCK = _ReadWriteLock()
# 只读路径等待写锁的上限：导入 / 更新会在锁内逐条嵌入（分钟级甚至更久），
# Web 请求线程无超时地排队会把 anyio 共享线程池占满、冻结所有同步接口。
_READ_LOCK_TIMEOUT_SEC = 0.5
# 写路径的有界等待：长导入持锁期间，并发写请求最多等 1 秒即失败（503），
# 不能像此前那样无超时排队——40 个并发写就能把共享线程池全部钉在锁上，
# /api/health 等所有同步接口一起超时。
_WRITE_LOCK_TIMEOUT_SEC = 1.0


class KnowledgeBusyError(RuntimeError):
    """知识库写锁在限时内未释放（导入 / 更新正在进行）。"""


@contextlib.contextmanager
def _read_lock(timeout: float = _READ_LOCK_TIMEOUT_SEC):
    """只读路径的有界共享锁：拿不到立即失败，由调用方快速返回「正在写入」。"""
    if not _WRITE_LOCK.acquire_read(timeout):
        raise KnowledgeBusyError(
            "知识库正在写入（导入 / 编辑 / 删除 / 导出等操作进行中），"
            "读取请稍后重试"
        )
    try:
        yield
    finally:
        _WRITE_LOCK.release_read()


@contextlib.contextmanager
def _write_lock(timeout: float = _WRITE_LOCK_TIMEOUT_SEC):
    """写路径的有界独占锁：长导入进行中时快速失败，不占住线程池排队。"""
    if not _WRITE_LOCK.acquire_write(timeout):
        raise KnowledgeBusyError(
            "知识库正在写入（导入 / 编辑 / 删除 / 导出等操作进行中），"
            "请稍后重试"
        )
    try:
        yield
    finally:
        _WRITE_LOCK.release_write()


def knowledge_write_pending() -> bool:
    """是否有写者正等待写锁。

    长只读扫描（如聊天链路的 BM25 索引重建，可跨数秒全表扫描）在扫描
    循环里查询本函数并提前放弃：否则写者要等满读锁释放，超过 1 秒预算
    就会被误判为「知识库正在写入」返回 503，而实际只是检索在读。
    """
    return _WRITE_LOCK.writer_waiting()


_agent: Any = None
# 检索路径专用的只读 Agent（create_if_missing=False）：语义检索不会在
# 「库存在但集合缺失」时静默创建空集合、把未初始化伪装成 0 结果
_read_agent: Any = None
_agent_lock = threading.Lock()
# 等待另一个线程完成 Agent / 嵌入模型构造的上限：首载（import torch +
# 模型下载）可达分钟级，无界等待会把 anyio 共享线程池的 worker 全部钉在
# 这把锁上，/api/health、/api/status 等同步接口一起排队超时
_AGENT_LOCK_TIMEOUT_SEC = 2.0


def _acquire_agent_lock() -> None:
    if not _agent_lock.acquire(timeout=_AGENT_LOCK_TIMEOUT_SEC):
        raise KnowledgeBusyError(
            "知识库正在加载（首次使用需加载嵌入模型），请稍后重试"
        )


def reset_knowledge_agent() -> None:
    """丢弃缓存的 RAG Agent（测试或知识库重建后使用）。"""
    global _agent, _read_agent
    # 与检索 / 写入路径同一有界等待：首载可在锁内停留分钟级，无界
    # 等待会把调用方（及其共享线程池 worker）一直钉在这把锁上
    _acquire_agent_lock()
    try:
        _agent = None
        _read_agent = None
    finally:
        _agent_lock.release()


def _get_agent() -> Any:
    """懒加载并复用 RAGKnowledgeAgent。"""
    global _agent
    if _agent is not None:
        return _agent
    _acquire_agent_lock()
    try:
        if _agent is None:
            from agents.rag_knowledge_agent import RAGKnowledgeAgent

            # 写入 / 管理路径负责创建知识库；检索路径默认不创建空库
            _agent = RAGKnowledgeAgent(
                collection_name=COLLECTION_NAME, create_if_missing=True
            )
    finally:
        _agent_lock.release()
    return _agent


def _get_read_agent() -> Any:
    """只读检索用的 Agent：不创建空库 / 空集合。"""
    global _read_agent
    if _read_agent is not None:
        return _read_agent
    _acquire_agent_lock()
    try:
        if _read_agent is not None:
            return _read_agent
        from agents.rag_knowledge_agent import RAGKnowledgeAgent

        agent = RAGKnowledgeAgent(
            collection_name=COLLECTION_NAME, create_if_missing=False
        )
        # initialized=False（集合缺失 / 依赖未装）的实例不能缓存：用户随后
        # 通过面板导入或初始化脚本补齐集合后，检索应自动恢复而不是永久
        # 报「知识库缺少集合」直到进程重启（LazyAgentRegistry 同款守卫）
        if getattr(agent, "initialized", True) is not False:
            _read_agent = agent
        return agent
    finally:
        _agent_lock.release()


def _client() -> Any:
    db = knowledge_db_path()
    if not db.exists():
        raise FileNotFoundError("知识库未初始化")
    return get_milvus_client(str(db))


def _invalidate_hybrid_cache() -> None:
    """知识写入 / 删除后让进程内 BM25 缓存失效。

    缓存版本号放在 utils.hybrid_retrieval（进程级），技能脚本以不同模块名
    被加载多次时所有副本一起过期；失败只影响新鲜度，由索引 TTL 兜底。
    """
    try:
        from utils.hybrid_retrieval import invalidate_bm25_cache

        invalidate_bm25_cache()
    except Exception:  # noqa: BLE001 - 失效失败由 TTL 兜底
        logger.debug("BM25 缓存失效失败", exc_info=True)


def _collection_exists() -> bool:
    """集合是否已建立；探测失败按「存在」处理（沿用原错误路径）。"""
    try:
        return bool(_client().has_collection(COLLECTION_NAME))
    except Exception:  # noqa: BLE001 - 探测失败不改变原有错误口径
        return True


def _client_for(directory: str | Path) -> Any:
    """按显式目录取 Milvus 客户端（初始化脚本读取旧部署的来源库）。"""
    db = knowledge_db_path(directory)
    if not db.exists():
        raise FileNotFoundError("知识库未初始化")
    return get_milvus_client(str(db))


def _load_collection(client: Any, collection: str) -> None:
    try:
        client.load_collection(collection)
    except Exception as exc:  # noqa: BLE001 - 2.x 无该调用 / 已加载
        logger.debug("load_collection skipped: %s", exc)


# 批量取行的分块大小：`id in [...]` 表达式过长会超过解析上限，按块查询
_ID_QUERY_CHUNK = 500


def _rows_by_ids(
    client: Any, ids: list[int], output_fields: list[str] | None = None
) -> dict[int, dict[str, Any]]:
    """按 id 批量取行（分块 ``id in [...]``），返回 {id: row}。

    整组编辑回填 / 原样保存预检此前对组内每个分片各发一次 query（N+1）：
    上千片的组在持锁期间可冻结所有知识库写与聊天检索数十秒。
    """
    fields = list(output_fields or ["content", "metadata"])
    if "id" not in fields:
        fields.append("id")
    rows_by_id: dict[int, dict[str, Any]] = {}
    chunk: list[int] = []
    for raw_id in ids:
        chunk.append(int(raw_id))
        if len(chunk) >= _ID_QUERY_CHUNK:
            _collect_rows_by_ids(client, chunk, fields, rows_by_id)
            chunk = []
    if chunk:
        _collect_rows_by_ids(client, chunk, fields, rows_by_id)
    return rows_by_id


def _collect_rows_by_ids(
    client: Any,
    ids: list[int],
    fields: list[str],
    out: dict[int, dict[str, Any]],
) -> None:
    rows = client.query(
        collection_name=COLLECTION_NAME,
        filter=f"id in {ids}",
        output_fields=fields,
        limit=len(ids),
    )
    for row in rows:
        try:
            out[int(row.get("id"))] = row
        except (TypeError, ValueError):
            continue


def _parse_metadata(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def _meta_int(value: Any, default: int = 0) -> int:
    """metadata 里的整数字段：非数字 / 非有限值（JSON Infinity / NaN）按默认值。

    ``json.loads`` 接受 ``Infinity`` / ``NaN``：``int(float("inf"))`` 抛
    OverflowError、``int(float("nan"))`` 抛 ValueError。只捕获 TypeError /
    ValueError 的路径会让损坏行把去重扫描、删除 / 编辑接口打成 500/503，
    损坏行反而无法清理。
    """
    try:
        return int(value or default)
    except (TypeError, ValueError, OverflowError):
        return default


def list_documents(
    limit: int = 20,
    offset: int = 0,
    query: str = "",
    category: str = "",
) -> dict[str, Any]:
    """列出知识片段（按 id 倒序，可按内容 / 元数据 / 分类过滤）。

    全量扫描（``query_iterator``）后在内存中排序 / 过滤 / 分页：单次 query
    受 16384 条上限约束，直接用 offset 翻页在更大的集合上会翻不到后面的行。
    扫描与写锁互斥：整组替换分多步写库，读到中间状态会出现「只看到部分
    分片」的列表；单机部署下让读等待写完成即可。

    Returns:
        {"total": int, "items": [{"id", "content", "metadata"}]}

    Raises:
        FileNotFoundError: 知识库未初始化
        Exception: Milvus 查询失败（由上层映射为 503，不能伪装成空库）
    """
    # 集合加载（首次冷启动可能耗时数百毫秒到数秒）放在写锁外：
    # Milvus Lite 的 load_collection 会阻塞等待加载完成，不应占用写锁
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _read_lock():
        return _list_documents(client, limit, offset, query, category)


def _search_fold(text: object) -> str:
    """搜索文本归一：内部空白折叠为单空格并小写（查询 / 正文同口径）。"""
    return " ".join(str(text or "").split()).lower()


def _search_hit(needle: str, text: object) -> bool:
    """关键词命中判定（与折叠口径一致，含兼容字符 / 不可见格式符兜底）。

    查询与正文都不做 NFKC 时，兼容字符（「２０２６」「①」「㎏」）与 NFD
    组合重音无法命中；零宽格式符夹在正文里也会让匹配断开。会话与行程
    搜索都有同类兜底，这里保持一致。
    """
    folded = _search_fold(text)
    if needle in folded:
        return True
    stripped_needle = strip_invisible_format(needle)
    stripped_folded = strip_invisible_format(folded)
    if stripped_needle and stripped_needle in stripped_folded:
        return True
    if nfkc_cannot_create_cjk_match(folded, needle):
        return False
    if unicodedata.is_normalized("NFKC", needle) and unicodedata.is_normalized(
        "NFKC", folded
    ):
        return False
    normalized_needle = " ".join(
        unicodedata.normalize("NFKC", needle).split()
    ).lower()
    normalized_text = " ".join(
        unicodedata.normalize("NFKC", folded).split()
    ).lower()
    return normalized_needle in normalized_text


def _list_documents(
    client: Any, limit: int, offset: int, query: str, category: str
) -> dict[str, Any]:
    # 查询内部空白折叠为单空格：双空格 / Tab 与正文单空格不应造成 0 结果
    # （与行程搜索按空白拆词、会话搜索折叠空白的口径一致）
    needle = " ".join(query.split()).lower()
    wanted_category = category.strip()
    start = max(0, int(offset))
    size = max(0, int(limit))
    if needle:
        # 关键词要扫正文与元数据：保留全量物化路径（搜索本就低频）。大库
        # 全量扫描可达数秒，写者排队时按批让出读锁（与 BM25 扫描同口径），
        # 否则并发写会误报「知识库正在写入」
        documents: list[dict[str, Any]] = [
            {
                "id": int(row.get("id", 0) or 0),
                "content": str(row.get("content", "")),
                "metadata": _parse_metadata(row.get("metadata")),
            }
            for row in _iter_all_rows(
                client, should_abort=knowledge_write_pending
            )
        ]
        documents.sort(key=lambda item: item["id"], reverse=True)
        documents = [
            doc
            for doc in documents
            # 元数据只匹配值、不匹配键名与 JSON 结构字符：json.dumps 会把
            # title/source 等键名带进搜索文本，搜索这些词命中整库
            if _search_hit(needle, doc["content"])
            or _search_hit(
                needle,
                " ".join(str(value) for value in doc["metadata"].values()),
            )
        ]
        if wanted_category:
            documents = [
                doc
                for doc in documents
                if str(doc["metadata"].get("category", "")).strip()
                == wanted_category
            ]
        return {"total": len(documents), "items": documents[start : start + size]}

    # 无关键词的浏览 / 翻页：两阶段取数。先只扫 id（分类过滤附带
    # metadata）排序、过滤、切片出当前页，再按本页 ≤100 个 id 取回
    # content/metadata——此前每翻一页都把整库正文物化进内存并 json.loads
    # 全部元数据（5 万片段约 5 秒、单请求峰值 37MB）。
    id_rows: list[tuple[int, Any]] = [
        (
            int(row.get("id", 0) or 0),
            row.get("metadata") if wanted_category else None,
        )
        for row in _iter_all_rows(
            client,
            output_fields=["id", "metadata"] if wanted_category else ["id"],
        )
    ]
    id_rows.sort(key=lambda pair: pair[0], reverse=True)
    if wanted_category:
        id_rows = [
            (doc_id, metadata)
            for doc_id, metadata in id_rows
            if str(_parse_metadata(metadata).get("category", "")).strip()
            == wanted_category
        ]
    page_ids = [doc_id for doc_id, _ in id_rows[start : start + size]]
    rows = _rows_by_ids(client, page_ids, ["content", "metadata"])
    items: list[dict[str, Any]] = []
    for doc_id in page_ids:
        row = rows.get(doc_id)
        if row is None:
            # 本页取回前被并发删除（写路径已被读锁挡住，这里只是防御）
            continue
        items.append(
            {
                "id": doc_id,
                "content": str(row.get("content", "")),
                "metadata": _parse_metadata(row.get("metadata")),
            }
        )
    return {"total": len(id_rows), "items": items}


def list_categories() -> list[dict[str, Any]]:
    """统计知识片段的分类分布（供维护面板的筛选下拉框使用）。"""
    # 分类只存在 metadata：只扫 id + metadata，不再借道 list_documents
    # 把整库正文拉进内存（面板打开时这里会与列表扫描各触发一次）
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    counts: dict[str, int] = {}
    with _read_lock():
        for row in _iter_all_rows(client, output_fields=["id", "metadata"]):
            category = str(
                _parse_metadata(row.get("metadata")).get("category", "")
            ).strip()
            if category:
                counts[category] = counts.get(category, 0) + 1
    return [
        {"category": name, "count": count}
        for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    ]


def _restore_pieces_with_sources(
    parts: Any, fallback: str
) -> list[tuple[str, int | None]]:
    """还原分片并保留来源下标：``[(分片文本, 原始分片下标或 None), ...]``。

    分片数量超过单批上限时，无分隔合并相邻分片（内容不变）以减少批内条目；
    单个分片超过 400 字（旧数据）按语义边界切开。重新切分 / 合并后，每个
    输出分片映射回它在备份 ``parts`` 里的来源下标——逐片元数据（title 的
    …(Part N) 等）据此对齐，而不是因为片数变化整组丢弃。
    """
    raw: list[tuple[str, int | None]] = []
    if isinstance(parts, list):
        raw = [
            (str(piece).strip(), index)
            for index, piece in enumerate(parts)
            if isinstance(piece, str) and str(piece).strip()
        ]
    if not raw:
        text = _normalize_newlines(fallback.strip())
        if not text:
            return []
        if len(text) <= _MAX_CONTENT_CHARS:
            return [(text, None)]
        return [
            (piece.strip(), None)
            for piece in split_text(text, _MAX_CONTENT_CHARS)
            if piece.strip()
        ]
    pieces: list[tuple[str, int | None]] = []
    for piece, source in raw:
        piece = _normalize_newlines(piece)
        if len(piece) <= _MAX_CONTENT_CHARS:
            pieces.append((piece, source))
        else:
            pieces.extend(
                (sub.strip(), source)
                for sub in split_text(piece, _MAX_CONTENT_CHARS)
                if sub.strip()
            )
    if len(pieces) > _IMPORT_CHUNK:
        merged: list[tuple[str, int | None]] = []
        buffer = ""
        buffer_source: int | None = None
        for piece, source in pieces:
            if buffer and len(buffer) + len(piece) > _MAX_CONTENT_CHARS:
                merged.append((buffer, buffer_source))
                buffer = piece
                buffer_source = source
            else:
                if not buffer:
                    buffer_source = source
                buffer += piece
        if buffer:
            merged.append((buffer, buffer_source))
        pieces = merged
    return pieces


def _restore_pieces(parts: Any, fallback: str) -> list[str]:
    """还原分片（兼容包装）：只返回文本，见 ``_restore_pieces_with_sources``。"""
    return [piece for piece, _ in _restore_pieces_with_sources(parts, fallback)]


def _normalize_imported_group(value: object) -> str:
    """导入备份里的 group 规范化（strip + 长度上限，与 Web expect_group 同口径）。

    备份可以是任意来源的 JSON（group 不一定是代码生成的 12 位 hex）：带首尾
    空白或超过 200 字的 group 若原样入库，面板整份编辑回传的 expect_group
    会被 schema 422 拒绝、或经单侧 strip 比较永远 409——该行从此无法编辑。
    """
    return str(value or "").strip()[:METADATA_VALUE_MAX_CHARS]


def _validate_metadata_lengths(
    metadata: dict[str, Any],
    allowed_user_keys: set[str] | None = None,
    existing_user_meta: dict[str, str] | None = None,
) -> None:
    """元数据键 / 值长度与键数上限，超限直接拒绝（不静默截断）。

    键数上限此前只在 Web schema 与导入截断上执行：CLI kb-update 合并库内
    元数据后可写出 11+ 键，该片段在面板随后每次保存都 422。内部键
    （分片标记 / user_edited）不占用户的 10 键额度。

    ``allowed_user_keys`` 是库内已有的用户键集合（更新既有记录时传入）：
    历史遗留的 >10 键记录原样保存不再被锁死，但不允许在此基础上再新增
    键；新增 / 导入仍按严格上限执行。

    ``existing_user_meta`` 是库内该片段的用户元数据键值：历史遗留的超长
    键 / 值原样保留时跳过长度错误（否则该片段在面板上永远无法保存，只能
    删除重建）；新增键或改成另一个超长值仍按上限拒绝。
    """
    preserved = existing_user_meta or {}
    user_keys = 0
    for meta_key, meta_value in metadata.items():
        key_text = str(meta_key)
        value_text = str(meta_value)
        unchanged = preserved.get(key_text) == value_text
        if len(key_text) > METADATA_KEY_MAX_CHARS and not unchanged:
            raise ValueError(
                f"元数据键不能超过 {METADATA_KEY_MAX_CHARS} 字：{key_text[:20]}…"
            )
        if len(value_text) > METADATA_VALUE_MAX_CHARS and not unchanged:
            raise ValueError(
                f"元数据值不能超过 {METADATA_VALUE_MAX_CHARS} 字（键 {key_text}）"
            )
        if key_text not in _INTERNAL_META_KEYS:
            user_keys += 1
    if user_keys > _METADATA_MAX_KEYS:
        new_keys = {
            str(meta_key)
            for meta_key in metadata
            if str(meta_key) not in _INTERNAL_META_KEYS
            and (
                allowed_user_keys is None
                or str(meta_key) not in allowed_user_keys
            )
        }
        if new_keys:
            raise ValueError(
                f"元数据最多 {_METADATA_MAX_KEYS} 个键（当前 {user_keys} 个），"
                "请合并或删除多余字段"
            )


def _chunk_documents(
    text: str,
    metadata: dict[str, str] | None,
    group_override: str = "",
    allowed_user_keys: set[str] | None = None,
    existing_user_meta: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """长内容按语义边界拆成 ≤400 字的片段（嵌入模型 512 token 截断）。

    多分片结果带 ``part`` / ``parts`` / ``group`` 元数据：group 是本次拆分的
    稳定标识，编辑 / 删除整组时靠它定位其余分片；旧数据没有 group 时仍按
    单条处理（编辑被拒绝，避免留下无法定位的旧分片）。

    分片一律 strip：备份还原先把分片用换行拼回整篇再重新切分，切分残留
    的行首 / 行尾换行若原样入库，会把文档撑过 20000 字上限（导出→导入
    不再闭合）。``group_override`` 供备份还原沿用原组号，重试补齐残缺组
    时能按内容与编号续写。

    换行统一为 LF：面板编辑读取 textarea 时 CRLF 会被浏览器归一，服务端
    若保留 CRLF，原样保存的基线永远对不上（每次保存都误报并发冲突）。
    """
    text = _normalize_newlines(text)
    chunks = (
        [text.strip()]
        if len(text) <= _MAX_CONTENT_CHARS
        else [
            chunk.strip()
            for chunk in split_text(text, max_chars=_MAX_CONTENT_CHARS)
            if chunk.strip()
        ]
    )
    if not chunks:
        # split_text 会过滤不含字母数字的分片：纯破折号 / emoji / 标点的
        # 长文本会整体落到这里。不能整篇当一个分片（嵌入只编码前 512
        # token，尾部永久检索不到），按上限硬切成多片维持 ≤400 字契约
        stripped = text.strip()
        chunks = [
            stripped[index : index + _MAX_CONTENT_CHARS]
            for index in range(0, len(stripped), _MAX_CONTENT_CHARS)
            if stripped[index : index + _MAX_CONTENT_CHARS].strip()
        ] or [stripped]
    # 分片标记是派生字段：调用方回传的旧 part/parts/group 必须丢弃，
    # 否则编辑后会沿用旧编号 / 旧组。派生标记是内部记账字段，不受用户
    # 元数据 10 键上限约束（该上限只约束输入 / 导入），否则用户元数据
    # 占用 8 个键时分片记录会没有任何标记、面板与整组删除都无法识别。
    base_meta = {
        key: value
        for key, value in (metadata or {}).items()
        if key not in _DERIVED_CHUNK_KEYS
    }
    _validate_metadata_lengths(
        base_meta,
        allowed_user_keys=allowed_user_keys,
        existing_user_meta=existing_user_meta,
    )
    # 与 Web 写接口同口径：NUL / 孤立代理项入库后，面板每次保存（整份
    # metadata 随请求提交）都会被 422 拒绝，片段从此无法编辑
    problem = _encoding_problem(text)
    if problem:
        raise ValueError(f"知识内容{problem}")
    problem = _metadata_encoding_problem(base_meta)
    if problem:
        raise ValueError(problem)
    group_id = (
        (group_override or uuid.uuid4().hex[:12]) if len(chunks) > 1 else ""
    )
    documents: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks):
        meta = dict(base_meta)
        if group_id:
            meta["part"] = str(index + 1)
            meta["parts"] = str(len(chunks))
            meta["group"] = group_id
        documents.append({"content": chunk, "metadata": meta})
    return documents


def add_document(content: str, metadata: dict[str, str] | None = None) -> dict[str, Any]:
    """新增知识片段；长内容按语义边界拆成多条（返回最后一条 id 与分片数）。"""
    text = content.strip()
    if not text or not has_visible_content(text):
        raise ValueError("知识内容不能为空")
    if len(text) > DOC_MAX_CHARS:
        # Web / CLI / 导入共用同一文档大小上限：超长内容按 400 字拆片后
        # 会变成数百次嵌入调用，必须让调用方先拆分
        raise ValueError(
            f"知识内容超过上限（{DOC_MAX_CHARS} 字），请拆分后分多次添加"
        )
    if not knowledge_db_path().exists():
        raise FileNotFoundError("知识库未初始化")
    # 库文件存在但集合缺失（半初始化）：单条新增不能走 _get_agent 的
    # create_if_missing 静默建一个只含本条的空集合，把「集合不存在」的
    # 健康状态翻成可用；与 CLI kb-add/kb-update 及 README 的
    # 「先重新初始化」口径一致。批量导入仍是刻意的恢复路径，不受此限。
    if not _collection_exists():
        raise FileNotFoundError("知识库集合不存在（请先重新初始化）")
    documents = _chunk_documents(text, metadata)

    # 全局上限预检放在模型加载前：统计失败按 0 放行（导出端有降级兜底），
    # 越限明确拒绝而不是把知识库推过导出上限（此后备份只能省略知识段）
    problem = _knowledge_row_limit_problem(_collection_row_count(), len(documents))
    if problem:
        raise AccountCapacityError(problem)

    # 模型加载可能耗时数秒，放在锁外；锁只保护 id 生成 + 写入
    agent = _get_agent()
    with _write_lock():
        # 锁内复核：锁外预检与真正写入之间可能有并发添加 / 批量导入写入，
        # 仅按锁外统计快照放行会把全局知识库推过导出上限（导入路径在
        # 同一把写锁内计数，锁内复核后全部写入方串行一致）
        problem = _knowledge_row_limit_problem(
            _collection_row_count(), len(documents)
        )
        if problem:
            raise AccountCapacityError(problem)
        result = agent.add_documents(documents)
    if result.get("status") != "success":
        raise RuntimeError(str(result.get("message") or "添加知识片段失败"))
    ids = result.get("ids") or []
    total = result.get("total_count")
    payload: dict[str, Any] = {
        "status": "success",
        "id": int(ids[-1]) if ids else None,
        "total_count": int(total) if total is not None else None,
    }
    if len(documents) > 1:
        payload["parts"] = len(documents)
    return payload


def _document_info(client: Any, doc_id: int) -> tuple[int, str]:
    """已有片段的分片信息：(分片数, 组 id)。

    记录不存在返回 (0, "")；非多分片或旧数据没有 group 时返回 ("",)。
    """
    rows = client.query(
        collection_name=COLLECTION_NAME,
        filter=f"id == {doc_id}",
        output_fields=["metadata"],
        limit=1,
    )
    return _document_info_from_row(rows[0] if rows else None)


def _document_info_from_row(row: dict[str, Any] | None) -> tuple[int, str]:
    """分片信息解析（供已批量取回的行复用，口径同 :func:`_document_info`）。"""
    if row is None:
        return 0, ""
    meta = _parse_metadata(row.get("metadata"))
    try:
        parts = max(1, _meta_int(meta.get("parts"), 1))
    except (TypeError, ValueError):
        parts = 1
    return parts, str(meta.get("group") or "") if parts > 1 else ""


def _group_incomplete(declared_parts: int, part_numbers: list[int]) -> bool:
    """声明分片数与实际成员不符（缺片 / 重复 part 号）即为残缺组。"""
    if declared_parts <= 1:
        return False
    valid = {part for part in part_numbers if 1 <= part <= declared_parts}
    return len(valid) < declared_parts


def _iter_all_rows(
    client: Any,
    output_fields: list[str] | None = None,
    should_abort: Callable[[], bool] | None = None,
):
    """遍历集合的全部行。

    单次 query 受 limit（16384）与 offset 组合上限约束；query_iterator 由
    引擎分批下发，集合超过单页规模时也不会漏行（CLI 导入不受条数限制）。

    ``output_fields`` 可缩小投影（默认 id/content/metadata）：只做 id 排序
    与分页时传 ``["id"]`` / ``["id", "metadata"]``，避免把整库正文拉进内存。
    ``should_abort`` 供持读锁的长扫描（关键词列表 / 导入预览）在写者
    排队时尽快让出：每批前调用一次，返回 True 即抛「正在写入」503，
    避免大库扫描把并发的写请求顶到 1 秒写锁预算之外。
    """
    iterator = client.query_iterator(
        collection_name=COLLECTION_NAME,
        filter="id >= 0",
        batch_size=_SCAN_BATCH,
        output_fields=list(output_fields or ["id", "content", "metadata"]),
    )
    try:
        while True:
            if should_abort is not None and should_abort():
                raise KnowledgeBusyError(
                    "知识库有写操作在等待（正在写入），本次扫描请稍后重试"
                )
            batch = iterator.next()
            if not batch:
                break
            yield from batch
    finally:
        close = getattr(iterator, "close", None)
        if callable(close):
            with contextlib.suppress(Exception):
                close()


def _group_member_ids(client: Any, group: str) -> list[int]:
    """同一拆分组的其它分片 id（遍历全部行，不受单页 16384 条限制）。"""
    if not group:
        return []
    members: list[int] = []
    # 只需要 id + metadata：不投影会顺带把整库正文拉进内存（仅扫描元数据）
    for row in _iter_all_rows(client, output_fields=["id", "metadata"]):
        meta = _parse_metadata(row.get("metadata"))
        if str(meta.get("group") or "") == group:
            members.append(int(row.get("id", 0) or 0))
    return members


def _locked_user_snapshot_details(
    client: Any, doc_id: int, group: str, members: list[int] | None = None
) -> tuple[str, dict[str, str], list[dict[str, str]], list[int]] | None:
    """快照 + 组内逐片用户元数据 + 实际 part 号（按 part 升序）。

    ``members`` 供整组编辑在写锁内只扫描一次组成员：快照与随后计算旧分片
    删除集复用同一列表，避免对全库重复全表扫描。第 4 项供「残缺组」判定：
    原样保存捷径不能绕过整组重建，否则声明的缺片永远清不掉。
    """

    def _user_meta(raw: Any) -> dict[str, str]:
        meta = _parse_metadata(raw)
        return {
            str(key): str(value)
            for key, value in meta.items()
            if key not in _INTERNAL_META_KEYS
        }

    if not group:
        rows = client.query(
            collection_name=COLLECTION_NAME,
            filter=f"id == {int(doc_id)}",
            output_fields=["content", "metadata"],
            limit=1,
        )
        if not rows:
            return None
        meta = _user_meta(rows[0].get("metadata"))
        return str(rows[0].get("content", "")), meta, [meta], [1]
    pieces: list[tuple[int, str, dict[str, str]]] = []
    user_meta: dict[str, str] | None = None
    if members is None:
        members = _group_member_ids(client, group)
    rows_by_id = _rows_by_ids(client, members)
    for member in members:
        row = rows_by_id.get(int(member))
        if row is None:
            continue
        meta = _parse_metadata(row.get("metadata"))
        try:
            part_no = _meta_int(meta.get("part"), 0)
        except (TypeError, ValueError):
            part_no = 0
        row_meta = _user_meta(row.get("metadata"))
        pieces.append((part_no, str(row.get("content", "")), row_meta))
        if member == int(doc_id):
            # 原样保存判定必须对「被点击的这一片」比较元数据：整组编辑的
            # 表单回填的是当前片。用扫描到的第一片会让从其它分片原样保存
            # 判定失败、触发重切整组并用第一片元数据覆盖逐片元数据
            user_meta = row_meta
        elif user_meta is None:
            user_meta = row_meta
    if user_meta is None:
        return None
    pieces.sort(key=lambda item: item[0])
    return (
        "".join(text for _, text, _ in pieces),
        user_meta,
        [meta for _, _, meta in pieces],
        [part_no for part_no, _, _ in pieces],
    )


class DocumentConflictError(ValueError):
    """编辑冲突：客户端载入的版本与服务端当前状态不一致（并发修改）。"""


_PART_TITLE_RE = re.compile("^(.*?)([ 	]*)[（(]Part[ 	]*([0-9]+)[）)]$")


def _apply_per_part_metadata(
    documents: list[dict[str, Any]],
    submitted: dict[str, str] | None,
    per_part_metas: list[dict[str, str]],
    reference: dict[str, str] | None = None,
) -> None:
    """整组重建时保留逐片用户元数据，只把真正改动的字段应用到全组。

    面板「编辑整份文档」回填的是被点击分片的元数据；若把这份元数据原样
    复制给每个新分片，内置文档的「… (Part N)」标题与导入备份里逐片不同
    的 category/title 会被整体压平成被点击片的值。这里以旧第 i 片元数据
    为底，仅把调用方相对「被点击片」改动过的字段应用到所有分片；分片数
    变化时按同一约定重建标题的 Part 后缀。

    ``reference`` 是被点击片的权威旧元数据（调用方在写锁内已读到）：
    不传时才退回「与提交值重合键最多的一片」。按重合键猜测在逐片元数据
    不同时会选错片——用户把后一片的分类改成前一片已有的值时，改动相对
    错误参考片为空、被静默丢弃，接口仍返回成功。
    """
    if not per_part_metas:
        return
    wanted = {
        str(key): str(value)
        for key, value in (submitted or {}).items()
        if key not in _INTERNAL_META_KEYS
    }

    def _overlap(meta: dict[str, str]) -> int:
        return sum(1 for key, value in wanted.items() if meta.get(key) == value)

    if reference is not None:
        base_reference = {str(key): str(value) for key, value in reference.items()}
    else:
        base_reference = max(per_part_metas, key=_overlap)
    changed = {
        key: value
        for key, value in wanted.items()
        if base_reference.get(key) != value
    }
    removed = [key for key in base_reference if key not in wanted]
    total = len(documents)
    # 整份编辑把多分片文档缩成单片：changed/removed 是相对被点击片计算的，
    # 余下唯一一片不能再以旧第 1 片元数据为底（用户从第 2..N 片进入编辑
    # 时会被静默改回第 1 片的分类/标题），应以被点击片为底。
    shrinking = total == 1 and len(per_part_metas) > 1
    for index, document in enumerate(documents):
        if shrinking:
            base = dict(base_reference)
            base_old = dict(base_reference)
        else:
            base = dict(
                per_part_metas[index]
                if index < len(per_part_metas)
                else base_reference
            )
            base_old = dict(base)
        for key in removed:
            base.pop(key, None)
        base.update(changed)
        # 键数上限必须按「每个分片」复核：提交侧校验只针对被点击片的键集，
        # 广播 changed 到键集不同的兄弟分片时可能写出 11 键记录（历史 >10
        # 键记录不允许再新增键），该记录导出→导入会被 _bounded_metadata
        # 静默截断。值长度不在此复核：标题的「(Part N)」后缀重写可能让恰好
        # 200 字的标题变 201 字，按值长度重验会误拒合法编辑
        user_keys = [
            key for key in base if key not in _INTERNAL_META_KEYS
        ]
        if (
            len(user_keys) > _METADATA_MAX_KEYS
            and any(key not in base_old for key in user_keys)
        ):
            raise ValueError(
                f"元数据最多 {_METADATA_MAX_KEYS} 个键（当前 {len(user_keys)} 个），"
                "请合并或删除多余字段"
            )
        title = base.get("title")
        if isinstance(title, str) and total > 1:
            match = _PART_TITLE_RE.match(title)
            if match:
                base["title"] = (
                    f"{match.group(1)}{match.group(2)}(Part {index + 1})"
                )
        elif isinstance(title, str) and shrinking and "title" not in changed:
            # 缩成单片后不再有分片：剥掉旧标题的「(Part N)」后缀（用户
            # 显式改过标题时按 changed 的值保留）
            match = _PART_TITLE_RE.match(title)
            if match:
                base["title"] = match.group(1)
        # 派生键（group/part/parts 等）与编辑标记沿用本次重建的值
        preserved = {
            key: value
            for key, value in (document.get("metadata") or {}).items()
            if key in _DERIVED_CHUNK_KEYS or key == "user_edited"
        }
        document["metadata"] = {**base, **preserved}


def update_document(
    doc_id: int,
    content: str,
    metadata: dict[str, str] | None = None,
    *,
    expect_content: str | None = None,
    expect_parts: int | None = None,
    expect_group: str | None = None,
    expect_metadata: dict[str, str] | None = None,
) -> dict[str, Any]:
    """按 id 覆盖更新知识片段（重新嵌入）；长内容其余分片以新记录追加。

    ``expect_content`` / ``expect_parts`` / ``expect_group`` 为客户端进入
    编辑时载入的快照（乐观并发）：写锁内与服务端当前状态比对，不一致
    抛 :class:`DocumentConflictError`（Web 映射 409）——两个标签页同时
    编辑同一条目时，后保存者不会静默覆盖对方的修改，也不会在快照为
    单片、实际已被改成多分片时整组替换并删掉用户从未见过的分片。
    ``expect_metadata`` 是进入编辑时载入的逐片元数据快照：另一会话只改
    分类 / 标题时同样拒绝（否则旧快照会把对方的修改静默改回）。

    新拆分（带 group 元数据）的多分片记录按「整组替换」处理：先写新分片、
    再覆盖目标分片，最后删除同组的其余旧分片。顺序保证任一前缀失败时
    旧内容仍完整可恢复（覆盖目标放在新分片写入成功之后，失败时补偿删除
    已插入的新分片）。旧数据没有 group，单条编辑仍被拒绝（请整组删除后
    重新添加）。
    """
    text = content.strip()
    if not text or not has_visible_content(text):
        raise ValueError("知识内容不能为空")
    if len(text) > JOINED_MAX_CHARS:
        # 整份编辑提交的是分片空串拼接文本（与 get_document_group 同口径）：
        # 留 100 字余量给边界场景，实际入库大小由下方 stored_size 校验
        raise ValueError(
            f"知识内容超过上限（{DOC_MAX_CHARS} 字，整份编辑最多 "
            f"{JOINED_MAX_CHARS} 字），请拆分后重试"
        )
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    if not _collection_exists():
        # 库文件在但集合缺失（初始化的半初始化态）：后续 _get_agent 以
        # create_if_missing=True 构造，会静默建出空集合并冷加载嵌入模型，
        # 请求最终却 404——与 add_document 同口径在加载模型前明确拒绝
        raise FileNotFoundError("知识库集合不存在（请先重新初始化）")

    def _edit_unchanged(
        snapshot: tuple[str, dict[str, str]],
    ) -> bool:
        current_text, current_meta = snapshot
        if metadata is None:
            # 省略 metadata 与 Web / CLI 入口同口径：沿用库内现有用户元数据，
            # 原样保存判定不能把「只改正文」误判成元数据被清空而整组重建
            wanted_meta = dict(current_meta)
        else:
            wanted_meta = {
                str(key): str(value)
                for key, value in metadata.items()
                if key not in _INTERNAL_META_KEYS
            }
        return (
            _normalize_newlines(text).strip()
            == _normalize_newlines(current_text).strip()
            and wanted_meta == current_meta
        )

    # 原样保存在读锁内先行判定：命中直接返回，不为一次 no-op 保存加载
    # （冷加载可能联网下载数十秒的）嵌入模型；未命中再走完整写路径，
    # 锁内仍以权威快照复核，判定不依赖这次读取的时效性
    existing_user_keys: set[str] | None = None
    existing_user_meta: dict[str, str] | None = None
    try:
        with _read_lock():
            parts, pre_group = _document_info(client, int(doc_id))
            if parts == 0:
                # 死 id（另一标签页 / CLI / 清理重复已删除）：在加载嵌入
                # 模型前就按不存在返回——否则冷进程先卡在模型加载，离线 /
                # 下载失败时还会把 404 盖成 503，面板无法按「已删除」收尾。
                # 写锁内仍以权威快照复核
                raise LookupError("知识片段不存在")
            if parts == 1 or (parts > 1 and pre_group):
                pre_details = _locked_user_snapshot_details(
                    client, int(doc_id), pre_group
                )
                if pre_details is not None:
                    pre_snapshot = (pre_details[0], pre_details[1])
                    existing_user_keys = {
                        str(key)
                        for key in pre_snapshot[1]
                        if str(key) not in _INTERNAL_META_KEYS
                    }
                    # 原样保留的既有超长键值不按新写入上限拒绝：否则历史
                    # 超长分类 / 元数据让该片段在面板上永远无法保存
                    existing_user_meta = dict(pre_snapshot[1])
                    # 残缺组（声明 parts 大于实际成员）不能走原样保存捷径：
                    # 面板已让用户确认「保存会重建整组并清除缺片」，判定
                    # unchanged 直接返回会让缺片永远清不掉
                    if _edit_unchanged(pre_snapshot) and not _group_incomplete(
                        parts, pre_details[3]
                    ):
                        return {
                            "status": "success",
                            "id": int(doc_id),
                            "unchanged": True,
                        }
    except LookupError:
        raise
    except Exception:  # noqa: BLE001 - 预检失败走完整流程
        logger.debug("原样保存预检失败，按完整流程处理", exc_info=True)

    agent = _get_agent()

    def _build_documents(
        source_metadata: dict[str, str] | None,
        *,
        allowed_user_keys: set[str] | None,
        existing_user_meta: dict[str, str] | None,
    ) -> list[dict[str, Any]]:
        docs = _chunk_documents(
            text,
            source_metadata,
            allowed_user_keys=allowed_user_keys,
            existing_user_meta=existing_user_meta,
        )
        if (
            isinstance(source_metadata, dict)
            and source_metadata.get("source")
            and source_metadata.get("file_path")
        ):
            # 内置知识库文档（init 脚本写入，带 source + file_path）被面板 /
            # CLI 编辑：给新分片打上编辑标记，下一次 init 重建会保留编辑版并
            # 跳过对应源文件——否则「重建 = 源文件重新导入」会把用户的修改
            # 静默抹掉
            for document in docs:
                document["metadata"] = {
                    **document["metadata"],
                    "user_edited": "1",
                }
        return docs

    documents = _build_documents(
        metadata,
        allowed_user_keys=existing_user_keys,
        existing_user_meta=existing_user_meta,
    )
    stored_size = sum(len(document["content"]) for document in documents)
    if stored_size > DOC_MAX_CHARS:
        # 提交文本含分片分隔符时可能略超上限，但重新分片后的实际入库总长
        # 才是文档大小：原样保存一次不能再把文档撑过上限
        raise ValueError(
            f"重新分片后的文档大小超过上限（{stored_size} 字 > {DOC_MAX_CHARS}），"
            "请拆分后重试"
        )
    with _write_lock():
        existing_parts, group = _document_info(client, int(doc_id))
        if existing_parts == 0:
            raise LookupError("知识片段不存在")
        if existing_parts > 1 and not group:
            raise ValueError(
                f"该片段属于多分片知识内容（共 {existing_parts} 段），"
                "暂不支持单条编辑：请删除整组后重新添加，避免旧分片残留"
            )
        # 乐观并发（结构轴）：客户端快照与服务端当前分片结构不一致时拒绝。
        # 典型：另一标签页已把该片段改成多分片文档，本页仍按单片快照保存——
        # 服务端会按整组替换删掉本页从未看到的分片
        if expect_parts is not None and int(existing_parts) != int(expect_parts):
            raise DocumentConflictError(
                "知识片段已被其他会话修改（分片结构已变化），请刷新后重试"
            )
        if (
            expect_group is not None
            and str(expect_group).strip() != str(group or "").strip()
        ):
            raise DocumentConflictError(
                "知识片段已被其他会话修改（所属文档分组已变化），请刷新后重试"
            )
        # 原样保存（内容与回填完全一致、元数据未变）直接返回：重新切片会把
        # 空行 / 换行合并（排版逐渐劣化、分片边界变化），还白白重建分片与
        # 向量；面板「不做修改直接保存」应是 no-op
        # 组内成员在写锁内只扫描一次：快照读取与旧分片删除集复用同一列表
        # （此前每次多分片编辑要对全库做 3 次 _group_member_ids 全表扫描，
        # 其中 2 次在写锁内，数千片段时写锁持有数秒）
        members = _group_member_ids(client, group) if group else []
        snapshot_details = _locked_user_snapshot_details(
            client, int(doc_id), group, members=members
        )
        snapshot = (
            (snapshot_details[0], snapshot_details[1])
            if snapshot_details is not None
            else None
        )
        per_part_metas = (
            snapshot_details[2] if snapshot_details is not None else []
        )
        if snapshot is not None and _edit_unchanged(snapshot) and not (
            _group_incomplete(existing_parts, snapshot_details[3])
            if snapshot_details is not None
            else False
        ):
            return {
                "status": "success",
                "id": int(doc_id),
                "unchanged": True,
            }
        # 乐观并发（内容轴）：本页载入的正文已不是库内当前正文，说明别的
        # 会话改过——即使本页只改了分类，也不能用旧正文覆盖对方修改
        if (
            expect_content is not None
            and snapshot is not None
            and _normalize_newlines(expect_content).strip()
            != _normalize_newlines(snapshot[0]).strip()
        ):
            raise DocumentConflictError(
                "知识片段已在其他会话被修改，请刷新后重新编辑"
            )
        # 乐观并发（元数据轴）：另一会话只改了分类 / 标题时正文与结构
        # 都一致，旧快照会把对方的修改静默覆盖
        if expect_metadata is not None and snapshot is not None:
            expected_meta = {
                str(key): str(value)
                for key, value in expect_metadata.items()
                if key not in _INTERNAL_META_KEYS
            }
            if expected_meta != snapshot[1]:
                raise DocumentConflictError(
                    "知识片段已在其他会话被修改（元数据已变化），"
                    "请刷新后重新编辑"
                )
        effective_metadata = metadata
        if effective_metadata is None and snapshot_details is not None:
            # 省略 metadata = 沿用库内现有用户元数据（Web / CLI 入口同口径）。
            # 用写锁内的权威快照重建分片，而不是锁外预检快照：并发修改的
            # 元数据不能被一次「只改正文」的保存按旧值静默写回
            effective_metadata = dict(snapshot_details[1])
            documents = _build_documents(
                effective_metadata,
                allowed_user_keys=set(effective_metadata),
                existing_user_meta=dict(effective_metadata),
            )
        _apply_per_part_metadata(
            documents,
            effective_metadata,
            per_part_metas,
            snapshot_details[1] if snapshot_details is not None else None,
        )
        # 旧组成员在写入前扫描：扫描失败时还没有插入任何新分片，不会留下
        # 无法补偿的孤儿新 group（此前覆盖目标后才扫描，失败即残留）
        old_ids: list[int] = []
        if group:
            old_ids = [member for member in members if member != int(doc_id)]
        # 全局导出上限：整组替换先增后删，按「现有 − 被替换的旧分片 +
        # 本次新分片」在写入前预检——越限状态下不能经编辑长文继续推高
        # 行数（add_document / 导入已在同类预检处拒绝）
        current_rows = _collection_row_count()
        problem = _knowledge_row_limit_problem(
            max(0, current_rows - (1 + len(old_ids))), len(documents)
        )
        if problem:
            raise AccountCapacityError(problem)

        def _delete_ids(
            ids: list[int], log_label: str
        ) -> tuple[list[int], list[int]]:
            """逐条删除；共享客户端被并发 RAG 重连 reset 关闭时重取再试。"""
            nonlocal client
            removed: list[int] = []
            failed: list[int] = []
            for item_id in ids:
                for attempt in (1, 2):
                    try:
                        client.delete(
                            collection_name=COLLECTION_NAME, ids=[item_id]
                        )
                    except Exception as exc:  # noqa: BLE001 - 汇总后报告
                        if attempt == 1:
                            fresh = _client()
                            if fresh is not client:
                                client = fresh
                                continue
                        logger.warning(
                            "%s %s 失败：%s", log_label, item_id, exc
                        )
                        failed.append(item_id)
                        break
                    else:
                        removed.append(item_id)
                        break
            return removed, failed
        # 先写其余新分片：失败时目标分片与旧分片原样保留，可直接重试
        new_group = str((documents[0].get("metadata") or {}).get("group") or "")
        extra_ids: list[int] = []
        removed_ids: list[int] = []
        leftover_ids: list[int] = []
        upserted = False
        try:
            if len(documents) > 1:
                added = agent.add_documents(documents[1:])
                if added.get("status") != "success":
                    raise RuntimeError(
                        "新增分片失败，原内容未修改："
                        + str(added.get("message") or "未知错误")
                    )
                extra_ids = [int(item) for item in (added.get("ids") or [])]
            first = documents[0]
            result = agent.update_document(
                int(doc_id), first["content"], first["metadata"]
            )
            if result.get("status") != "success":
                raise RuntimeError(str(result.get("message") or "更新知识片段失败"))
            upserted = True
            # 目标已换成新内容后再删旧分片（旧组仅此时失去定位目标）。
            # 逐条删除：某一片失败不应连累其余旧分片，失败项在响应里报告，
            # 调用方可按 leftover_ids 重试清理
            if group:
                removed_ids, leftover_ids = _delete_ids(old_ids, "删除旧分片")
        except Exception as original:
            # 补偿：删除本次已插入的其余分片，保持原记录可重试。逐条删除，
            # 失败项随异常一起报出（只写日志会让孤儿分片参与检索且无主可查）
            _removed_extra, failed_compensation = _delete_ids(
                extra_ids, "更新失败后补偿删除分片"
            )
            # 补偿删除不 bump 缓存版本：失败窗口内按当前版本构建的 BM25
            # 索引会收录这些从未保存成功的分片，必须在抛出前再失效一次
            # （TTL 只兜底其它进程）
            _invalidate_hybrid_cache()
            if failed_compensation:
                from utils.skill_paths import cli_command_prefix

                raise RuntimeError(
                    "更新失败且补偿删除未完成，残留分片 "
                    f"{failed_compensation}：请稍后重试，或运行 "
                    f"`{cli_command_prefix()} kb-delete <id> --group` "
                    "删除整组后重新添加"
                    "（kb-dedupe 不处理组内分片）"
                ) from original
            raise
        except BaseException:
            # Ctrl-C / SystemExit 不会命中上面的 Exception 分支：整组替换是
            # 「先插新片 → upsert 首片 → 删旧片」，中断可能留下新旧两版同时
            # 可检索的中间态，且缺片的孤儿组不会被再次 kb-update 认领，只能
            # 手动 kb-delete。尽力收敛到「旧版完整」（首片未换）或「新版完整」
            # （首片已换即清旧片）；补偿失败只记日志，绝不掩盖原始中断
            try:
                if upserted:
                    # 新组已完整：清掉旧分片（已删 id 再删无害）
                    _delete_ids(old_ids, "中断后清理旧分片")
                else:
                    cleanup_ids = list(extra_ids)
                    if new_group:
                        cleanup_ids.extend(_group_member_ids(client, new_group))
                    unique_ids: list[int] = []
                    seen_ids: set[int] = set()
                    for item_id in cleanup_ids:
                        # extra_ids 之外的孤儿片（中断在 add_documents 内部、
                        # 返回值尚未拿到）也要按组清掉
                        if item_id not in seen_ids:
                            seen_ids.add(item_id)
                            unique_ids.append(item_id)
                    _delete_ids(unique_ids, "中断后补偿删除分片")
                _invalidate_hybrid_cache()
            except Exception as exc:  # noqa: BLE001 - 不掩盖原始中断
                logger.warning("更新中断后补偿失败：%s", exc)
            raise
    payload: dict[str, Any] = {"status": "success", "id": int(doc_id)}
    if len(documents) > 1:
        payload["parts"] = len(documents)
        payload["extra_ids"] = extra_ids
    if removed_ids:
        payload["removed_ids"] = removed_ids
    if leftover_ids:
        payload["leftover_ids"] = leftover_ids
    _invalidate_hybrid_cache()
    return payload


def export_documents(directory: str | Path | None = None) -> list[dict[str, Any]]:
    """导出全部知识片段（按 id 升序，便于备份 / 迁移；不含 id）。

    全量扫描（query_iterator），集合超过单页 16384 条时也不会截断。
    与写锁互斥：避免导到整组替换的中间状态（备份里分片缺失或新旧混杂）。

    ``directory`` 指定知识库目录（默认按 skill → 项目根的解析顺序）；
    初始化脚本重建旧部署位于项目根的库时必须显式传入，避免默认解析被
    刚建出的空 skill 库抢先。
    """
    # 集合加载放在写锁外（load_collection 会阻塞等待加载完成）
    client = _client_for(directory) if directory is not None else _client()
    _load_collection(client, COLLECTION_NAME)
    with _read_lock():
        return _export_documents(client)


def _export_documents(client: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = [
        {
            "id": int(row.get("id", 0) or 0),
            "content": str(row.get("content", "")),
            "metadata": _parse_metadata(row.get("metadata")),
        }
        for row in _iter_all_rows(client)
    ]
    items.sort(key=lambda item: item["id"])
    return [
        {"content": item["content"], "metadata": item["metadata"]} for item in items
    ]


def _merge_exported_group(
    key: str,
    pieces: list[tuple[int, dict[str, Any]]],
    existing_counts: Counter[str],
    existing_group_texts: "Callable[[], set[str] | None] | None" = None,
    existing_grouped_contents: "Callable[[], set[str] | None] | None" = None,
) -> tuple[dict[str, Any] | None, int]:
    """合并一个 group 的分片；返回 (合并后的记录, 因整组已存在而跳过的分片数)。

    ``None`` 表示整组已在库中（不导入）。结构非法的备份（parts 声明异常 /
    part 编号重复 / 分片不全）抛 ValueError，由调用方决定整体报错还是
    按组降级跳过。``existing_group_texts`` 提供库内各 group 的有序整篇
    文本：提供时「内容多重集已齐全」还要求顺序一致才算重复，顺序不同
    抛 ValueError（否则重排过的备份会被静默当成已存在）。
    """
    declared = 0
    contents: list[str] = []
    seen_parts: set[int] = set()
    part_numbers: list[int] = []
    base_meta: dict[str, Any] = {}
    piece_metas: list[dict[str, Any]] = []
    for index, (_, piece) in enumerate(pieces):
        metadata = piece.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        piece_metas.append(
            {
                meta_key: meta_value
                for meta_key, meta_value in metadata.items()
                if meta_key not in _DERIVED_CHUNK_KEYS
            }
        )
        try:
            part_no = _meta_int(metadata.get("part"), 0)
            declared = max(declared, _meta_int(metadata.get("parts"), 0))
        except (TypeError, ValueError, OverflowError):
            part_no = 0
        if declared > _GROUP_PARTS_MAX:
            raise ValueError(
                f"备份中的多分片文档 parts 声明异常（group={key}，"
                f"parts={declared}）：请检查备份来源"
            )
        part_numbers.append(part_no)
        if part_no:
            if part_no in seen_parts:
                # 重复 part 编号会把同一段内容叠进正文（内容变多、丢片）
                raise ValueError(
                    f"备份中的多分片文档 part 编号重复（group={key}，part={part_no}）："
                    "请检查导出源后重新导出"
                )
            seen_parts.add(part_no)
        content = piece.get("content")
        if isinstance(content, str):
            contents.append(content)
        if index == 0:
            base_meta = {
                meta_key: meta_value
                for meta_key, meta_value in metadata.items()
                if meta_key not in _DERIVED_CHUNK_KEYS
            }
    if not contents:
        return None, 0
    if declared:
        for part_no in part_numbers:
            if part_no < 1 or part_no > declared:
                # 缺少编号 / 负数 / 超出声明（part 0、-1 或 5/parts=2）会把
                # 多余分片当正文拼入并整体重排编号，与 user_import 的整组
                # 校验同口径
                raise ValueError(
                    f"备份中的多分片文档 part 编号非法（group={key}，"
                    f"part={part_no}，parts={declared}）：请检查导出源后重新导出"
                )
    if declared > 1:
        # 只统计缺失数量并给出少量样例：set(range(1, declared+1)) 与全量
        # join 在 parts=100000 的畸形组上会构造数十万项的集合 / 文本，
        # 多组叠加可让导入请求占满 CPU 与内存（一份 1.5MB 的备份即可）
        present = sum(1 for part_no in seen_parts if 1 <= part_no <= declared)
        missing_count = max(0, declared - present)
        if len(pieces) < declared or missing_count:
            detail = ""
            if missing_count:
                samples: list[str] = []
                candidate = 1
                while len(samples) < 10 and candidate <= declared:
                    if candidate not in seen_parts:
                        samples.append(str(candidate))
                    candidate += 1
                detail = (
                    f"，缺少 {missing_count} 片（如 part "
                    + "、".join(samples)
                    + "…）"
                )
            raise ValueError(
                f"备份中的多分片文档不完整（group={key}，收到 {len(pieces)}/{declared} 片{detail}）："
                "请整组一起导入"
            )
    stripped_contents = [content.strip() for content in contents]
    # 多重集判定：一组里两片同文时，库里只存在一份不能算「整组已存在」
    # （Counter 相减只保留正差值：组内多重集必须是库内容多重集的子集）
    if not (Counter(stripped_contents) - existing_counts):
        joined_text = "".join(stripped_contents)
        if existing_group_texts is not None:
            texts = existing_group_texts()
            if texts is not None and joined_text not in texts:
                # 内容齐全但 part 顺序与库内任何组都不同：静默跳过会让
                # 恢复后的文档仍是旧顺序，备份里的版本从未入库。
                # 例外：分片内容只以「无 group 独立片段」存在时没有组顺序
                # 可言（旧版库升级后重导新版备份），按已存在处理——否则
                # CLI 会把一次完整幂等的恢复报成「备份未能恢复」退出 1
                grouped: set[str] | None = None
                if existing_grouped_contents is not None:
                    grouped = existing_grouped_contents()
                if grouped is None or any(
                    content in grouped for content in stripped_contents
                ):
                    raise _GroupOrderConflict(
                        f"备份中的文档组内容与库内分片相同但顺序不同（group={key}）："
                        "请整份编辑后重新导入"
                    )
        # 整组已在库中（导出后原样恢复）：整组跳过，不重新拆分
        return None, len(contents)
    return (
        {
            # 沿用原组号：重试补齐残缺组时能按内容续写而不会产生第二份文档
            "__restored_group__": key,
            # 还原上限按 strip 后的分片长度之和判断：分片入库前会 strip，
            # 空白不会进入正文，按含空白长度计会误伤旧备份 / 被空白绕过
            "__restored_size__": sum(len(text) for text in stripped_contents),
            # 原始分片直接作为入库分片：避免「拼回整篇再重切」改变分片
            # 边界（会让残缺组补齐时按内容对不上、产生重复文档）
            "__restored_parts__": stripped_contents,
            # 逐片用户元数据（与分片一一对应）：导出时每片带自己的 title
            # （…(Part N)）等字段，还原时按片恢复，不再全部写成 part 1 的
            "__restored_metas__": piece_metas,
            # 空串拼接：分片是原文的连续片段，拼接即原文；用换行分隔会把
            # 分隔符写进正文（文档越还原越大、导出→导入不再闭合）
            "content": "".join(stripped_contents),
            "metadata": base_meta,
        },
        0,
    )


def _regroup_exported_documents(
    documents: list[Any],
    existing: Iterable[str],
    problems: "list[dict[str, Any]] | None" = None,
    existing_group_texts: "Callable[[], set[str] | None] | None" = None,
    existing_grouped_contents: "Callable[[], set[str] | None] | None" = None,
    conflict_out: list[int] | None = None,
) -> tuple[list[Any], int]:
    """把导出备份里同一 group 的分片按 part 顺序拼回整篇文档。

    导出文件包含 part/parts/group 元数据；逐条导入会把一篇文档拆成互不
    相关的单条记录（单条编辑、整组删除都无法识别）。这里先合并回整篇，
    再由 ``_chunk_documents`` 重新拆分并生成新的组标识。

    整组的每个分片都已存在于库中时整组跳过（重复导入同一备份保持幂等）；
    合并后的记录带 ``__restored_group__`` 标记，导入时使用更大的内容上限。
    返回 (合并后的文档列表, 因整组已存在而跳过的分片数)。

    ``problems`` 不为 None 时按组降级：结构非法的组（声明异常 / 重复
    part / 分片不全）跳过并记入 problems（含组号、原因与片数），其它组
    照常导入——一个坏组不能让整份备份永远无法恢复；为 None 时保持原
    语义直接抛 ValueError（供严格调用方使用）。
    """
    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    order: list[tuple[str, Any]] = []
    ordered_groups: set[str] = set()
    for item in documents:
        if not isinstance(item, dict):
            order.append(("single", item))
            continue
        metadata = item.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        group = _normalize_imported_group(metadata.get("group"))
        try:
            parts = _meta_int(metadata.get("parts"), 1)
        except (TypeError, ValueError, OverflowError):
            parts = 1
        if group and parts > 1:
            try:
                part_no = _meta_int(metadata.get("part"), 0)
            except (TypeError, ValueError, OverflowError):
                part_no = 0
            grouped.setdefault(group, []).append((part_no, item))
            if group not in ordered_groups:
                ordered_groups.add(group)
                order.append(("group", group))
        else:
            order.append(("single", item))

    merged: list[Any] = []
    skipped = 0
    # 库内容计数只建一次：原实现每组重建 Counter(existing)，导入成本
    # O(文档组数 × 库内容数)，大备份在写锁内会跑成分钟级
    existing_counts_base = Counter(existing)
    overflow_groups = 0
    overflow_parts = 0
    for kind, key in order:
        if kind == "single":
            merged.append(key)
            continue
        pieces = sorted(grouped.get(key, []), key=lambda pair: pair[0])
        try:
            entry, skipped_count = _merge_exported_group(
                key,
                pieces,
                existing_counts_base,
                existing_group_texts,
                existing_grouped_contents,
            )
        except ValueError as exc:
            if problems is None:
                raise
            # 顺序冲突是「可修复的布局问题」而非坏数据：单独计数，调用方
            # 计入 skipped_conflict（在 problems 上限判断之前累计，溢出
            # 组也要计入，保证与 problems 汇总的 parts 对齐）
            if conflict_out is not None and isinstance(
                exc, _GroupOrderConflict
            ):
                conflict_out.append(len(pieces))
            if len(problems) < _PROBLEMS_MAX:
                problems.append(
                    {"group": key, "reason": str(exc), "parts": len(pieces)}
                )
            else:
                overflow_groups += 1
                overflow_parts += len(pieces)
            continue
        if entry is None:
            skipped += skipped_count
            continue
        merged.append(entry)
    if overflow_groups and problems is not None:
        # 汇总条目沿用 parts 字段，调用方按 parts 求和统计坏片总数不受影响
        problems.append(
            {
                "group": "",
                "reason": (
                    f"另有 {overflow_groups} 个分片组结构非法，已跳过"
                    "（明细过多未逐条展开）"
                ),
                "parts": overflow_parts,
            }
        )
    return merged, skipped


def get_document_group(doc_id: int) -> dict[str, Any] | None:
    """返回片段所属整篇文档（多分片按 part 顺序拼接）与分片数。

    不存在返回 None；单条 / 无 group 的旧分片返回其自身内容。供面板
    「编辑整份文档」回填：整组保存时由 ``update_document`` 整组替换。

    拼接用空串（分片按 part 顺序原样拼接即原文，与导入还原同口径；用换行
    分隔会把分隔符带进编辑框，长文档超过提交上限后原样保存也会失败）。
    文档大小（``size``）即拼接文本长度，编辑回填与上限判断同一口径。读取在写锁内进行，避免读到整组
    替换过程中的中间状态；集合加载（可能阻塞等待）放在写锁外。
    """
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _read_lock():
        parts, group = _document_info(client, int(doc_id))
        if parts == 0:
            return None
        if not group:
            rows = client.query(
                collection_name=COLLECTION_NAME,
                filter=f"id == {int(doc_id)}",
                output_fields=["content", "metadata"],
                limit=1,
            )
            row = rows[0] if rows else {}
            content = str(row.get("content", ""))
            meta = _parse_metadata(row.get("metadata"))
            try:
                part_no = _meta_int(meta.get("part"), 0)
            except (TypeError, ValueError):
                part_no = 0
            return {
                "id": int(doc_id),
                "group": "",
                "parts": parts,
                # 旧版多分片记录没有 group：只能取到当前这一片，不能冒充整篇
                "part": part_no,
                "partial": parts > 1,
                "size": len(content),
                "content": content,
            }
        pieces: list[tuple[int, str]] = []
        members = _group_member_ids(client, group)
        rows_by_id = _rows_by_ids(client, members)
        for member in members:
            row = rows_by_id.get(int(member))
            if row is None:
                continue
            meta = _parse_metadata(row.get("metadata"))
            try:
                part_no = _meta_int(meta.get("part"), 0)
            except (TypeError, ValueError):
                part_no = 0
            pieces.append((part_no, str(row.get("content", ""))))
        pieces.sort(key=lambda pair: pair[0])
        # 空串拼接：分片是原文的连续片段（入库时 strip 后直接拼接），用换行
        # 分隔会把分隔符带进编辑框——文档越大越超提交上限，原样保存都失败
        joined = "".join(text for _, text in pieces)
        found_parts = {part for part, _ in pieces if part}
        present = sum(1 for part in found_parts if 1 <= part <= parts)
        missing_parts = max(0, parts - present) if parts > 1 else 0
        return {
            "id": int(doc_id),
            "group": group,
            "parts": parts or len(pieces),
            # 声明片数与实际成员不符时明确标出：不能把缺片当「整篇」
            "missing_parts": missing_parts,
            "partial": missing_parts > 0,
            "size": len(joined),
            "content": joined,
        }


def find_duplicate_contents() -> list[tuple[str, list[int]]]:
    """返回内容完全相同的**独立**片段组（按首次出现顺序），供人工清理。

    只统计可单删的独立片段：带 ``group`` 的新版多分片记录，以及旧版
    多分片记录（``parts > 1`` 但没有 group）内部出现相同段落都是正常的，
    必须通过整份编辑 / 整组删除维护，按单条重复删除会破坏整篇文档。
    全库扫描与写操作串行（读锁）：此前绕过读锁，会读到整组替换的中间态。
    """
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _read_lock():
        return _scan_duplicate_contents(client)


def _scan_duplicate_contents(client: Any) -> list[tuple[str, list[int]]]:
    """无锁版本：调用方必须已持有读锁或写锁。"""
    seen: dict[str, list[tuple[int, bool]]] = {}
    for row in _iter_all_rows(client):
        content = str(row.get("content", "")).strip()
        if not content:
            continue
        meta = _parse_metadata(row.get("metadata"))
        try:
            parts = _meta_int(meta.get("parts"), 1)
        except (TypeError, ValueError):
            parts = 1
        # 旧数据可能只有 parts 没有 group：同样是多分片文档，不能按单条处理
        grouped = bool(meta.get("group")) or parts > 1
        seen.setdefault(content, []).append(
            (int(row.get("id", 0) or 0), grouped)
        )
    duplicates: list[tuple[str, list[int]]] = []
    for content, entries in seen.items():
        standalone = [doc_id for doc_id, grouped in entries if not grouped]
        if len(standalone) < 2:
            continue
        duplicates.append((content, standalone))
    return duplicates


def _existing_contents() -> list[str]:
    """库中全部片段内容的多重集（全量扫描，不受单页 16384 条限制）。

    返回列表而不是集合：同内容的重复分片要逐条计数——用集合会让
    「组内两片同文且都已入库」的组被误判为缺片而重复补写。
    """
    client = _client()
    # CLI 新进程里 collection 默认可能是 released 状态，先加载再迭代
    _load_collection(client, COLLECTION_NAME)
    return [
        str(row.get("content", "")).strip() for row in _iter_all_rows(client)
    ]


def _knowledge_row_limit_problem(current_rows: int, adding: int) -> str | None:
    """全局知识库行数不得越过导出上限（与备份导入的条数上限同一口径）。

    知识管理导入（``/api/knowledge/import`` 可反复导入累积）与 CLI
    ``kb-import``（不限条数）不设全局上限时，知识库能被推到导出上限之
    外，此后 /api/export?with_knowledge 的备份只能省略知识段（降级），
    任何账号都拿不到含完整知识的备份。返回拒绝原因或 None。
    """
    try:
        from utils.user_import import _MAX_KNOWLEDGE
    except Exception:  # noqa: BLE001 - 上限模块不可用时保持旧行为
        return None
    total = int(current_rows) + max(0, int(adding))
    if total <= _MAX_KNOWLEDGE:
        return None
    return (
        f"全局知识库将达 {total} 条、超过导出上限 {_MAX_KNOWLEDGE} 条"
        f"（现有 {current_rows} + 本次 {adding}）：超出后所有用户的"
        "「备份（含知识库）」都只能省略知识段。请先删除部分旧片段"
        "（面板删除 / kb-delete）后重试"
    )


def _collection_row_count() -> int:
    """集合行数（get_collection_stats，毫秒级）；读取失败返回 0。

    ``add_document`` 的全局上限预检用：统计失败按 0 放行（导出端已有
    降级兜底，不能因为统计抖动阻断面板添加一条知识）。批量导入不用它
    ——写锁内已有全库内容快照（``len(existing)`` 即行数），不受统计
    快照延迟影响。
    """
    try:
        client = _client()
        _load_collection(client, COLLECTION_NAME)
        stats = client.get_collection_stats(COLLECTION_NAME)
        return int(stats.get("row_count", 0) or 0)
    except Exception as exc:  # noqa: BLE001 - 统计失败按旧行为放行
        logger.warning("读取知识库行数失败（%s），跳过全局上限预检", exc)
        return 0


def cleanup_duplicate_contents(dry_run: bool = True) -> dict[str, Any]:
    """扫描并（可选）删除内容完全相同的独立片段，每组保留最小 id。

    与 ``kb-duplicates`` / ``kb-dedupe`` 同一判定口径。真正删除时扫描与
    删除在同一把写锁内完成，并在删除前逐条复核「保留片段仍在、内容仍与
    计划一致、不是多分片记录」，避免按过期 id 删掉并发编辑后的新内容；
    并发下已消失 / 已变化的片段记入 ``skipped``，删除异常记入 ``failed``。
    删除开始后的存储查询故障逐条记入 ``failed`` 并照常返回结果——已删除
    的部分不可逆，不能把它变成异常让调用方丢失计划 / 计数（503 只留给
    尚未开始删除的阶段：扫描 / 加载）。
    """
    plan: list[dict[str, Any]] = []

    def _build_plan(client: Any) -> None:
        plan.clear()
        for content, ids in _scan_duplicate_contents(client):
            keep = min(ids)
            remove = sorted(doc_id for doc_id in ids if doc_id != keep)
            if not remove:
                continue
            plan.append(
                {
                    "preview": " ".join(content.split())[:60],
                    "content": content,
                    "keep": keep,
                    "remove": remove,
                }
            )

    if dry_run:
        # 预览同样走读锁：全库扫描不能绕过读串行化（并发时读到整组替换
        # 的中间态，也会打满共享线程池）
        client = _client()
        _load_collection(client, COLLECTION_NAME)
        with _read_lock():
            _build_plan(client)
        return {
            "dry_run": True,
            "groups": len(plan),
            "planned": sum(len(item["remove"]) for item in plan),
            "removed": 0,
            "skipped": [],
            "failed": [],
            "plan": plan,
        }

    # 集合加载（首次冷启动可能耗时数百毫秒到数秒）放在写锁外：
    # Milvus Lite 的 load_collection 会阻塞等待加载完成，不应占用写锁。
    # 真实清理同样先加载再进写锁：冷进程首个请求加载可达数秒，持写锁
    # 会把并发读全部顶到 0.5s 读锁预算之外（503「正在写入」）
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _write_lock():
        _build_plan(client)
        removed = 0
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        aborted: str | None = None
        for item in plan:
            if aborted is not None:
                # 删除开始后的存储故障：后续分组不再查询（每次查询都可能
                # 等满 socket 超时），逐条记入 failed，结果照常返回
                for doc_id in item["remove"]:
                    failed.append({"id": doc_id, "error": aborted})
                continue
            expected = item["content"].strip()
            # 组内各行一次批量取回（分块 ``id in [...]``）：此前保留项与
            # 每条待删项各发一次 query（实测约 3.5 RPC/删除行），万级重复
            # 行要在写锁内跑数十秒，期间全部知识库读按锁预算 503。写锁内
            # 的一次性快照与逐行「删除前瞬时复核」等价——锁内没有并发写者
            try:
                rows_by_id = _rows_by_ids(
                    client, [int(item["keep"]), *item["remove"]]
                )
            except Exception as exc:  # noqa: BLE001 - 查询失败按组记入 failed
                aborted = f"存储查询失败：{exc}"
                for doc_id in item["remove"]:
                    failed.append({"id": doc_id, "error": aborted})
                continue
            keep_row = rows_by_id.get(int(item["keep"]))
            keep_content = (
                None if keep_row is None else str(keep_row.get("content", ""))
            )
            if keep_content is None or keep_content.strip() != expected:
                for doc_id in item["remove"]:
                    skipped.append(
                        {"id": doc_id, "reason": "保留片段已不存在或内容已变化"}
                    )
                continue
            for doc_id in item["remove"]:
                if aborted is not None:
                    failed.append({"id": doc_id, "error": aborted})
                    continue
                row = rows_by_id.get(int(doc_id))
                current = None if row is None else str(row.get("content", ""))
                if current is None:
                    skipped.append({"id": doc_id, "reason": "片段不存在或已被删除"})
                    continue
                if current.strip() != expected:
                    skipped.append({"id": doc_id, "reason": "内容已被修改，已跳过"})
                    continue
                try:
                    parts, group = _document_info_from_row(row)
                    if group or parts > 1:
                        skipped.append(
                            {"id": doc_id, "reason": "已变为多分片记录，已跳过"}
                        )
                        continue
                    client.delete(collection_name=COLLECTION_NAME, ids=[int(doc_id)])
                except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它组
                    logger.warning("删除重复知识片段 %s 失败: %s", doc_id, exc)
                    failed.append({"id": doc_id, "error": str(exc)})
                    continue
                removed += 1
        if removed:
            _invalidate_hybrid_cache()
        return {
            "dry_run": False,
            "groups": len(plan),
            "planned": sum(len(item["remove"]) for item in plan),
            "removed": removed,
            "skipped": skipped,
            "failed": failed,
            "plan": plan,
        }


def _existing_group_layout() -> dict[str, list[tuple[str, int, int]]]:
    """内容 → [(group, part, parts), ...]：补齐残缺组前校验新旧分片布局一致。

    同一内容在库里可能对应多行（组内两片同文是支持的数据形态，独立重复
    副本也会产生同文行）：以内容为键只保留最后一行会让 occupied_parts 看
    不到其它已被占用的 part，补写时写出重复 part 的畸形组。
    """
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    layout: dict[str, list[tuple[str, int, int]]] = {}
    for row in _iter_all_rows(client):
        content = str(row.get("content", "")).strip()
        if not content:
            continue
        meta = _parse_metadata(row.get("metadata"))
        try:
            parts = _meta_int(meta.get("parts"), 1)
        except (TypeError, ValueError):
            parts = 1
        try:
            part = _meta_int(meta.get("part"), 0)
        except (TypeError, ValueError):
            part = 0
        layout.setdefault(content, []).append(
            (str(meta.get("group") or ""), part, parts)
        )
    return layout


def _group_texts_from_layout(
    layout: dict[str, list[tuple[str, int, int]]],
) -> set[str]:
    """库内每个 group 按 part 顺序拼接后的整篇文本（顺序感知判重用）。"""
    grouped: dict[str, list[tuple[int, str]]] = {}
    for content, entries in layout.items():
        for group, part, _parts in entries:
            if group:
                grouped.setdefault(group, []).append((part, content))
    return {
        "".join(text for _, text in sorted(items)) for items in grouped.values()
    }


def _grouped_contents_from_layout(
    layout: dict[str, list[tuple[str, int, int]]],
) -> set[str]:
    """库内属于任意 group 的片段内容（判「组顺序冲突」用的存在性集合）。"""
    contents: set[str] = set()
    for content, entries in layout.items():
        if any(group for group, _part, _parts in entries):
            contents.add(content)
    return contents


def _restored_group_order_ok(
    merged: list[Any],
    existing_texts: set[str] | None,
    grouped_contents: set[str] | None,
) -> bool:
    """备份里的组顺序是否与库内一致（快速判重 / 预览与写路径共用）。

    备份组整篇文本不在库内任何组时：若它的分片内容只以「无 group 独立
    片段」存在，就没有组顺序可言（旧版库升级后重导新版备份），按已存在
    处理；只有分片已属于某个组、整篇却对不上才是真正的重排冲突。
    """
    if existing_texts is None:
        return True
    for item in merged:
        if not isinstance(item, dict):
            continue
        group = str(item.get("__restored_group__") or "")
        parts = item.get("__restored_parts__")
        if not group or not isinstance(parts, list) or len(parts) < 2:
            continue
        pieces = [str(piece).strip() for piece in parts]
        if "".join(pieces) in existing_texts:
            continue
        if grouped_contents is not None and not any(
            piece in grouped_contents for piece in pieces
        ):
            continue
        return False
    return True


def _restored_group_texts(merged: list[Any]) -> set[str]:
    """备份中多分片组按 part 顺序拼接后的文本。

    「整组已存在」的快判只比较内容多重集，忽略 part 顺序：分片相同但
    顺序不同的备份会被静默跳过、恢复后的文档顺序仍是旧的。这里取出备份
    组的顺序文本供调用方与库内布局比较。
    """
    texts: set[str] = set()
    for item in merged:
        if not isinstance(item, dict):
            continue
        group = str(item.get("__restored_group__") or "")
        parts = item.get("__restored_parts__")
        if group and isinstance(parts, list) and len(parts) > 1:
            texts.add("".join(str(piece).strip() for piece in parts))
    return texts


def _normalize_newlines(text: str) -> str:
    """统一换行为 LF（与 text_chunker 的拆分口径一致）。

    面板 textarea 读取时会把 CRLF 归一为 LF：库内保留 CRLF 的片段
    （经导入 / 备份恢复写入）原样保存在面板永远对不上基线、每次保存
    都被误报「已在其他会话被修改」。
    """
    return str(text).replace("\r\n", "\n").replace("\r", "\n")


def _encoding_problem(value: str) -> str | None:
    """文本能否按 UTF-8 编码且不含 NUL。

    孤立代理项（``"\\ud800"``）能通过 JSON 解析，但嵌入模型 / Milvus
    序列化阶段会抛 UnicodeEncodeError，让整批导入失败；NUL 则被 Web
    写接口拒绝——导入 / CLI 若接受，这些片段在面板中永远无法保存。
    """
    if "\x00" in str(value):
        return "包含 NUL 字符"
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return "包含无法编码的字符（孤立代理项）"
    return None


def _metadata_encoding_problem(metadata: Any) -> str | None:
    """元数据键 / 字符串值同样参与序列化：任意一项不可编码即整条无效。"""
    if not isinstance(metadata, dict):
        return None
    for meta_key, meta_value in metadata.items():
        for candidate in (meta_key, meta_value):
            if isinstance(candidate, str):
                problem = _encoding_problem(candidate)
                if problem:
                    return f"元数据{problem}"
    return None


def _merged_piece_contents(merged: list[Any]) -> list[str]:
    """重组后每条记录最终会按哪些「片段内容」与库判重。"""
    pieces: list[str] = []
    for item in merged:
        if not isinstance(item, dict):
            pieces.append(str(item or "").strip())
            continue
        restored_parts = item.get("__restored_parts__")
        if isinstance(restored_parts, list):
            pieces.extend(str(piece).strip() for piece in restored_parts)
        else:
            pieces.append(str(item.get("content") or "").strip())
    return pieces


def _backup_fully_existing(merged: list[Any], existing: Iterable[str]) -> bool:
    """全部片段内容是否都已存在于库中（按重数比较，组内同文分片同样计数）。

    只用于「全重复导入跳过嵌入模型加载」的保守快判：返回 True 表示重复
    导入必然没有任何需要写入的内容；返回 False 不代表一定有新内容（长
    文档会重新切片，需完整规划才知道）。
    """
    for item in merged:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("__restored_parts__"), list):
            continue
        # 非还原内容超过切片阈值时实际写入的是重新切出的分片：未切分的
        # 原文命中（旧版 >400 字单条记录）不代表切片齐全，保守走完整流程
        # ——否则预览说「将导入 N 片」而正式导入直接判重 0 条
        if len(str(item.get("content") or "").strip()) > _MAX_CONTENT_CHARS:
            return False
    return not (Counter(_merged_piece_contents(merged)) - Counter(existing))


def _log_safe_group(value: object) -> str:
    """日志里的文档组名转义：group 来自备份 / 请求的 metadata，原样进日志
    可含换行 / ANSI 控制序列（伪造日志行、向运维终端注入），统一 json 转义。"""
    return json.dumps(str(value or ""), ensure_ascii=False)


def _raise_batch_failure(
    batch_no: int, imported: list[int], reason: object
) -> None:
    """批次失败统一出口：已写入批次如实计入``created``（部分提交口径）。

    此前的批次已真实入库，调用方（Web / CLI / 恢复流程）必须能区分
    「一条没写」与「写了一半」，因此已导入非空时抛 ``PartialImportError``，
    否则保持普通 RuntimeError（不制造「已导入 0 条」噪音）。
    """
    message = f"第 {batch_no} 批导入失败（已导入 {len(imported)} 条）：{reason}"
    if imported:
        raise PartialImportError(message, created=len(imported), updated=0)
    raise RuntimeError(message)


def import_documents(
    documents: list[dict[str, Any]],
    dry_run: bool = False,
    *,
    return_pieces: bool = False,
    ignore_existing: bool = False,
) -> dict[str, Any]:
    """批量导入知识片段；空内容 / 非法项跳过，超长字段按接口上限截断。

    导出备份中的多分片记录先按 group 拼回整篇再重新拆分；整组已完整存在
    于库中时整组跳过（重复导入同一备份保持幂等，不会因重新拆分产生重复）。
    ``dry_run`` 只做校验 / 去重并返回 ``would_import``，不加载嵌入模型、
    不写入任何内容；``return_pieces``（仅 dry-run 有意义）额外返回
    ``pieces``——本次真正会写入的分片行（分组还原 / 去重 / 切分后的
    最终形状），供合并体积预演与真实导入逐字节对齐。
    ``ignore_existing``（仅 dry-run）不与现有库去重、不扫描库内容，按
    「导入空库」返回全部分片：导出端自检不能用源库去重后的「新增分片」
    估算备份体积（整库导出行本就在源库中，pieces 会几乎为空）。

    全局行数不得越过导出上限（与备份导入的条数上限同一口径）：真实导入
    在写入前抛 :class:`ValueError`，dry-run 在返回值的
    ``export_limit_problem`` 字段说明原因（预览不拒绝，供调用方展示）。
    """
    items = list(documents)
    if ignore_existing and not dry_run:
        raise ValueError("ignore_existing 仅用于 dry_run 规划")
    if not items:
        empty: dict[str, Any] = {
            "imported": 0,
            "skipped": 0,
            "skipped_invalid": 0,
            "skipped_duplicate": 0,
            "skipped_conflict": 0,
        }
        if dry_run and return_pieces:
            empty["pieces"] = []
        return empty

    # 与数据库无关的校验先做：全部为空 / 非法时不需要知识库，直接返回
    valid: list[Any] = []
    invalid = 0
    # 组内出现无效成员（空内容 / 非字符串）时整组跳过：只剔除该成员会让
    # 分组校验看到「缺片」并拒绝整份备份，其它合法文档也一起导入失败
    invalid_groups: set[str] = set()
    # 逐条 WARNING 在 2 万条坏数据的单请求里会刷出 2 万行（面板按 200 条/
    # 批调用、CLI 可整份导入）：按原因累计，循环后打一条有界汇总
    problem_counts: Counter[str] = Counter()
    for item in items:
        if not isinstance(item, dict):
            invalid += 1
            continue
        raw_content = item.get("content")
        meta = item.get("metadata")
        group = str(meta.get("group") or "") if isinstance(meta, dict) else ""
        # 只接受字符串内容：JSON null / false / 0 不能变成 "None" / "False" / "0"；
        # 仅空白或不可见字符的条目与空内容同口径按无效跳过
        if (
            not isinstance(raw_content, str)
            or not raw_content.strip()
            or not has_visible_content(raw_content)
        ):
            if group:
                invalid_groups.add(group)
            invalid += 1
            continue
        # 内容 / 元数据必须能按 UTF-8 编码：孤立代理项能通过 JSON 解析与
        # 预览（dry-run 不编码），但正式导入在嵌入 / 序列化阶段整批失败
        # （503，且预览与导入结论相反）。单条坏数据不该让整批导入失败，
        # 这里与空内容同一口径按无效项跳过（组内成员整组跳过）。
        problem = _encoding_problem(raw_content) or _metadata_encoding_problem(meta)
        if problem:
            if group:
                invalid_groups.add(group)
            invalid += 1
            problem_counts[problem] += 1
            continue
        # 还原标记是内部记账字段：用户 JSON 自带同名键时一律剥离，
        # 否则可以伪造标记绕过单条 / 文档大小上限
        cleaned = {
            key: value
            for key, value in item.items()
            if key
            not in {
                "__restored_group__",
                "__restored_size__",
                "__restored_parts__",
                "__restored_metas__",
            }
        }
        valid.append(cleaned)
    if invalid_groups:
        kept: list[Any] = []
        removed = 0
        for entry in valid:
            meta = entry.get("metadata")
            group = str(meta.get("group") or "") if isinstance(meta, dict) else ""
            if group and group in invalid_groups:
                removed += 1
                continue
            kept.append(entry)
        if removed:
            invalid += removed
            logger.warning(
                "备份中有 %d 个分片组含无效分片（空内容 / 非字符串），整组跳过：%s",
                len(invalid_groups),
                sorted(invalid_groups)[:5],
            )
        valid = kept
    if problem_counts:
        logger.warning(
            "导入内容含编码问题，已跳过 %d 条：%s",
            sum(problem_counts.values()),
            "；".join(
                f"{reason} {count} 条"
                for reason, count in problem_counts.most_common()
            ),
        )
    if not valid:
        payload: dict[str, Any] = {
            "imported": 0,
            "skipped": invalid,
            "skipped_invalid": invalid,
            "skipped_duplicate": 0,
            "skipped_conflict": 0,
        }
        if dry_run:
            # 预览的返回结构保持稳定：没有可导入项时 would_import 为 0
            payload["would_import"] = 0
            if return_pieces:
                payload["pieces"] = []
        return payload
    if not ignore_existing and not knowledge_db_path().exists():
        raise FileNotFoundError("知识库未初始化")
    if not ignore_existing:
        # 冷加载（进程启动后的第一次导入可达数秒）放在判重读锁 / 规划写锁
        # 之外：此前在锁内触发，期间并发的检索 / 写入全部在 0.5s / 1s 锁
        # 预算内被判成「知识库正在写入」（实际只是集合在加载）。预加载失败
        # 不在这里报错：后续扫描 / 写入路径会给出权威错误
        try:
            _load_collection(_client(), COLLECTION_NAME)
        except Exception:  # noqa: BLE001 - 失败由后续路径统一处理
            logger.debug("导入前集合预加载失败", exc_info=True)

    # 先做与库内容无关的备份完整性校验，避免为坏备份加载嵌入模型（首次可能
    # 下载 bge-small-zh）；结构非法的分片组（声明异常 / 重复 part / 分片不全）
    # 按组降级跳过并计入 skipped_groups——一个坏组不能让整份备份永远无法
    # 恢复（与组内无效分片整组跳过同一口径）。库快照相关处理仍在锁内。
    pre_problems: list[dict[str, Any]] = []
    pre_merged, _ = _regroup_exported_documents(
        valid, set(), problems=pre_problems
    )
    if not pre_merged:
        dropped = sum(_meta_int(item.get("parts"), 0) for item in pre_problems)
        payload = {
            "imported": 0,
            "skipped": invalid + dropped,
            "skipped_invalid": invalid + dropped,
            "skipped_duplicate": 0,
            "skipped_conflict": 0,
        }
        if pre_problems:
            payload["skipped_groups"] = pre_problems
        if dry_run:
            payload["would_import"] = 0
            if return_pieces:
                payload["pieces"] = []
        return payload

    # 全部已存在的重复导入不需要嵌入模型：此前先加载模型再判重，模型不可用
    # （离线首启 / 文件损坏）时幂等重试直接 503，正常情况下也要白等首次加载
    # 数十秒。按当前快照快速判重，命中即返回幂等结果；未命中 / 扫描失败走
    # 完整流程（锁内仍以权威快照重算，不依赖这次快照的时效性）。
    if not dry_run:
        # 快速判重必须在读锁内：整组编辑（写锁）按「插入新分片 →
        # upsert → 删旧分片」多步提交，锁外扫描会读到中间态并把从未
        # 持久存在（随后被补偿删除）的瞬态分片当成「已存在」直接返回
        with _read_lock():
            try:
                snapshot = _existing_contents()
            except Exception as exc:  # noqa: BLE001 - 扫描失败按需要模型处理
                logger.warning("导入前判重扫描失败（%s），按完整流程处理", exc)
                snapshot = None
            if snapshot is not None and _backup_fully_existing(pre_merged, snapshot):
                # 内容多重集齐全不代表顺序一致：分片相同但重排过的备份必须
                # 走完整流程按布局冲突提示，不能被快判静默当成已存在
                order_ok = True
                restored_texts = _restored_group_texts(pre_merged)
                if restored_texts:
                    try:
                        layout_snapshot = _existing_group_layout()
                        existing_texts = _group_texts_from_layout(layout_snapshot)
                        grouped_contents = _grouped_contents_from_layout(
                            layout_snapshot
                        )
                    except Exception as exc:  # noqa: BLE001 - 扫描失败按已存在处理
                        logger.warning(
                            "导入前布局扫描失败（%s），按已存在处理", exc
                        )
                        existing_texts = None
                        grouped_contents = None
                    order_ok = _restored_group_order_ok(
                        pre_merged, existing_texts, grouped_contents
                    )
                if order_ok:
                    dropped = sum(_meta_int(item.get("parts"), 0) for item in pre_problems)
                    duplicate = len(_merged_piece_contents(pre_merged))
                    payload = {
                        "imported": 0,
                        "skipped": invalid + dropped + duplicate,
                        "skipped_invalid": invalid + dropped,
                        "skipped_duplicate": duplicate,
                        "skipped_conflict": 0,
                    }
                    if pre_problems:
                        payload["skipped_groups"] = pre_problems
                    return payload

    # 嵌入模型加载放在写锁外：导入期间其它知识库接口不应因为模型初始化
    # 而全部阻塞；dry-run 不加载模型
    agent = None if dry_run else _get_agent()

    imported: list[int] = []
    # dry-run 只做只读规划（不加载模型、不写入）：用共享读锁，预览的全库
    # 判重扫描不再阻塞检索 / 面板等读路径。ignore_existing 完全不碰库内容
    # （纯形状规划），不持锁：导出端自检不应因一次全库规划挡住写入
    if ignore_existing:
        planning_lock: contextlib.AbstractContextManager[Any] = (
            contextlib.nullcontext()
        )
    else:
        planning_lock = _read_lock() if dry_run else _write_lock()
    with planning_lock:
        # 去重判断放在锁内：并发导入（不同客户端 / 重试）不会都基于旧快照
        # 插入同一批内容；快照走全量扫描（多重集），超过单页规模或同文
        # 重复分片时判重都不会失真
        if ignore_existing:
            existing = []
        elif dry_run:
            try:
                existing = _existing_contents()
            except Exception:
                # 库文件存在但集合缺失：写路径经 create_if_missing 自动
                # 建集合后成功；dry-run 不建集合，按空快照规划同口径
                if _collection_exists():
                    raise
                existing = []
        else:
            existing = _existing_contents()
        # 内容可能在同一 group 内重复（两段完全相同的正文各占一个 part）：
        # 用多重集而不是集合计数，一份已存在只能抵消一个分片
        existing_counts: Counter[str] = Counter(existing)
        # 本次导入已写入的 group：备份里两篇文档共用一个 group 时只保留
        # 先写入的一篇，不能把第二套 part 1..N 塞进同一组
        planned_groups: set[str] = set()
        problems: list[dict[str, Any]] = []
        # 逐组明细与日志同样受 _PROBLEMS_MAX 约束：恶意 / 大量冲突备份不能
        # 让响应与日志随组数线性放大（片数仍完整累计在汇总行）
        overflow_groups = 0
        overflow_parts = 0

        def _append_problem(entry: dict[str, Any]) -> None:
            nonlocal overflow_groups, overflow_parts
            if len(problems) < _PROBLEMS_MAX:
                problems.append(entry)
            else:
                overflow_groups += 1
                try:
                    overflow_parts += int(entry.get("parts") or 0)
                except (TypeError, ValueError):
                    pass

        layout_cache: dict[str, Any] = {}
        if ignore_existing:
            # 空库规划：库内布局恒为空，不能触发对真实库的扫描
            layout_cache["layout"] = {}
            layout_cache["texts"] = set()
            layout_cache["part_contents"] = {}

        def _group_layout() -> dict[str, list[tuple[str, int, int]]] | None:
            # 整次导入只全量扫描一次库内布局：此前每个「部分命中」的组都
            # 重新扫描全库（O(备份组数 × 库行数)），2MB 备份即可把写锁
            # 占成分钟级 DoS
            if "layout" not in layout_cache:
                try:
                    layout_cache["layout"] = _existing_group_layout()
                except Exception as exc:  # noqa: BLE001 - 扫描失败按无法校验处理
                    if not _collection_exists():
                        # 与 existing 快照同一容错：库文件存在但集合缺失
                        # 时库内布局必为空（写路径会建集后台空布局导入），
                        # 不能把它当成「扫描失败」让多分片文档在预览里按
                        # 布局冲突跳过、与真实导入结论相反
                        layout_cache["layout"] = {}
                    else:
                        logger.warning("扫描库内分片布局失败（%s）", exc)
                        layout_cache["layout"] = None
            return layout_cache["layout"]

        def _existing_group_texts() -> set[str] | None:
            # 只在「整组内容多重集已齐全」时按需扫描：布局扫描失败
            # 按已存在处理（与旧行为一致，不因扫描问题阻断幂等重导）
            if "texts" not in layout_cache:
                layout = _group_layout()
                layout_cache["texts"] = (
                    None if layout is None else _group_texts_from_layout(layout)
                )
            return layout_cache["texts"]

        def _existing_grouped_contents() -> set[str] | None:
            # 与 _existing_group_texts 共用一次布局扫描；扫描失败返回 None
            if "grouped_contents" not in layout_cache:
                layout = _group_layout()
                layout_cache["grouped_contents"] = (
                    None
                    if layout is None
                    else _grouped_contents_from_layout(layout)
                )
            return layout_cache["grouped_contents"]

        def _group_part_contents() -> dict[str, dict[int, set[str]]] | None:
            """group → {part 号: 该 part 在库内的内容集合}（整次导入只扫一次）。

            布局扫描失败返回 None：调用方必须按「无法校验冲突」处理
            （fail-closed），不能把 None 当作空布局放行同号组的写入。
            """
            if "part_contents" not in layout_cache:
                layout = _group_layout()
                if layout is None:
                    layout_cache["part_contents"] = None
                else:
                    by_group: dict[str, dict[int, set[str]]] = {}
                    for content, candidates in layout.items():
                        for old_group, old_part, _parts in candidates:
                            if old_group and old_part:
                                by_group.setdefault(old_group, {}).setdefault(
                                    old_part, set()
                                ).add(content)
                    layout_cache["part_contents"] = by_group
            return layout_cache["part_contents"]

        # 预览模型的可用性判定：写层只有「内容齐全且分片顺序一致」的
        # 快速判重会跳过 _get_agent()，其它路径（含顺序重排、集合缺失）
        # 都会加载嵌入模型。dry-run 用同一谓词告诉调用方是否需要探测
        model_needed = True
        if dry_run:
            try:
                fully_existing = _backup_fully_existing(pre_merged, existing)
            except Exception:  # noqa: BLE001 - 判重失败按需要模型处理
                fully_existing = False
            order_ok = True
            if fully_existing:
                restored_texts = _restored_group_texts(pre_merged)
                if restored_texts:
                    # 布局扫描失败时写层按「已存在」快捷返回（同口径）
                    order_ok = _restored_group_order_ok(
                        pre_merged,
                        _existing_group_texts(),
                        _existing_grouped_contents(),
                    )
            model_needed = not (fully_existing and order_ok)
        order_conflict_parts: list[int] = []
        merged_items, group_skipped = _regroup_exported_documents(
            valid,
            existing,
            problems=problems,
            existing_group_texts=_existing_group_texts,
            existing_grouped_contents=_existing_grouped_contents,
            conflict_out=order_conflict_parts,
        )
        # 结构非法的组整组跳过：片数计入 skipped_invalid，明细给到调用方。
        # 顺序冲突（内容齐全、part 顺序与库内任何组不同）不是坏数据而是
        # 可修复的布局冲突：计入 skipped_conflict，默认文案给出修复指引
        order_conflict_total = sum(order_conflict_parts)
        invalid += (
            sum(_meta_int(item.get("parts"), 0) for item in problems)
            - order_conflict_total
        )
        duplicate = group_skipped
        # 布局冲突（缺失分片的 part 号被旧内容占用 / 布局校验失败 / 备份
        # 组顺序与库内不同）：内容没有导入，不能计成「已存在」——否则
        # 用户会把备份当作已恢复
        conflict = order_conflict_total
        document_chunks: list[list[dict[str, Any]]] = []
        # 与 document_chunks 平行的还原组号（非还原文档为空串），用于识别
        # 「备份组与库内片段部分重合」的布局冲突
        document_groups: list[str] = []
        # 逐条 WARNING 同上：按原因累计、循环后汇总（含最大字数便于定位）
        over_limit_skipped = 0
        empty_piece_skipped = 0
        oversize_segmented = 0
        oversize_max_chars = 0
        for item in merged_items:
            restored_group = str(item.pop("__restored_group__", "") or "")
            restored = bool(restored_group)
            restored_size = int(item.pop("__restored_size__", 0) or 0)
            raw_content = item.get("content")
            if not isinstance(raw_content, str):
                invalid += 1
                continue
            content = raw_content.strip()
            if not content or not has_visible_content(content):
                invalid += 1
                continue
            metadata = item.get("metadata")
            metadata = metadata if isinstance(metadata, dict) else {}
            sanitized_meta = _bounded_metadata(metadata)
            # 长内容拆成 ≤400 字的片段：每段都会被嵌入，尾部内容不再不可检索；
            # 备份还原的拼接长度等于 strip 后总长，交给下面的 DOC_MAX_CHARS 校验
            limit = _IMPORT_CONTENT_MAX_CHARS
            if not restored and len(content) > limit:
                # 超过单条导入上限：计入 skipped_invalid 并记录警告，而不是
                # 静默截断（截断会悄悄丢掉后半段、用户以为已完整入库）；
                # 单条坏数据也不该让整批导入失败
                invalid += 1
                over_limit_skipped += 1
                continue
            if restored:
                restored_parts = item.pop("__restored_parts__", None)
                restored_metas = item.pop("__restored_metas__", None)
                pieces_with_sources = _restore_pieces_with_sources(
                    restored_parts, content
                )
                pieces = [piece for piece, _ in pieces_with_sources]
                stored_size = sum(len(piece) for piece in pieces)
                if not pieces:
                    invalid += 1
                    empty_piece_skipped += 1
                    continue
                if stored_size > DOC_MAX_CHARS or (
                    restored_size and restored_size > DOC_MAX_CHARS
                ):
                    # 不再整篇按无效跳过：导出成功的备份在缺少该文档的目标库
                    # 恢复后整篇永久缺失（导出侧并不校验可还原性）。按
                    # DOC_MAX_CHARS 分段后照常切片入库，内容完整保留——分段
                    # 会改变分组边界，但备份恢复优先于分组保真
                    oversize = max(stored_size, restored_size)
                    oversize_segmented += 1
                    oversize_max_chars = max(oversize_max_chars, oversize)
                    for offset in range(0, len(content), DOC_MAX_CHARS):
                        segment = content[offset : offset + DOC_MAX_CHARS]
                        document_chunks.append(
                            _chunk_documents(segment, sanitized_meta)
                        )
                        document_groups.append("")
                    continue
                total_parts = len(pieces)
                chunks: list[dict[str, Any]] = []
                for index, (piece, source_index) in enumerate(
                    pieces_with_sources, start=1
                ):
                    # 逐片恢复各自的用户元数据（title 的 …(Part N) 等）：
                    # 按「来源分片下标」对齐——旧备份被重新切分 / 合并时
                    # 片数会变，不能因此整组回退成第一片的元数据
                    extra_meta = None
                    if isinstance(restored_metas, list) and source_index is not None:
                        candidate = restored_metas[source_index]
                        extra_meta = candidate if isinstance(candidate, dict) else None
                    if extra_meta is not None:
                        meta = _bounded_metadata(extra_meta)
                    else:
                        meta = dict(sanitized_meta)
                    if total_parts > 1:
                        meta["part"] = str(index)
                        meta["parts"] = str(total_parts)
                        meta["group"] = restored_group
                    chunks.append({"content": piece, "metadata": meta})
            else:
                chunks = _chunk_documents(content, sanitized_meta)
            document_chunks.append(chunks)
            document_groups.append(restored_group)

        if over_limit_skipped:
            logger.warning(
                "导入内容超过单条上限（%d 字），已跳过 %d 条",
                _IMPORT_CONTENT_MAX_CHARS,
                over_limit_skipped,
            )
        if empty_piece_skipped:
            logger.warning(
                "备份中的文档没有可还原的分片，已跳过 %d 条", empty_piece_skipped
            )
        if oversize_segmented:
            logger.warning(
                "备份中的 %d 篇文档超过单篇上限（最大 %d 字 > %d），已按 %d 字分段导入",
                oversize_segmented,
                oversize_max_chars,
                DOC_MAX_CHARS,
                DOC_MAX_CHARS,
            )

        unique: list[dict[str, Any]] = []
        for doc_chunks, restored_group in zip(document_chunks, document_groups):
            doc_group = restored_group
            if not doc_group and len(doc_chunks) > 1:
                # 普通导入的多分片文档同样带本次生成的 group：部分分片命中
                # 内容去重时必须校验布局，否则缺失分片会以「全新 group、
                # part=2/parts=2」单独入库——一个没有 part 1 的残缺组会让
                # 之后整份知识备份的导入 / 编辑永远失败
                doc_group = str(
                    (doc_chunks[0].get("metadata") or {}).get("group") or ""
                )
            # existing 存的是 strip 后的内容；分片内容可能带切分残留的
            # 换行，必须同样 strip 后比较，否则重复导入不幂等。组内重复
            # 内容按多重集消费：一份已存在只抵消一个分片，缺失的同文分片
            # 仍要补齐（整组跳过会让残缺组永久留在库里）。消费按「本篇」
            # 归还——库内内容对后续文档仍然可用来判重
            keys = [piece["content"].strip() for piece in doc_chunks]
            missing = []
            consumed: Counter[str] = Counter()
            for chunk, key in zip(doc_chunks, keys):
                if existing_counts[key] > 0:
                    existing_counts[key] -= 1
                    consumed[key] += 1
                    continue
                missing.append(chunk)
            duplicate += len(doc_chunks) - len(missing)
            if not missing:
                existing_counts.update(consumed)
                continue
            if doc_group and doc_group in planned_groups:
                existing_counts.update(consumed)
                conflict += len(missing)
                _append_problem(
                    {
                        "group": doc_group,
                        "reason": (
                            "备份中有多篇文档使用同一 group 标识，"
                            "已跳过重复组；请检查备份来源后重新导出"
                        ),
                        "parts": len(missing),
                    }
                )
                continue
            if doc_group and len(missing) == len(doc_chunks):
                # 整组内容与库内同号组完全不同（改写过的备份 / 残缺组重导）：
                # 直接沿用原 group 写入会在同一组里产生第二套 part 1..N——
                # 检索按 part 拼出乱序文档、整组编辑 / 删除波及两篇、导出后
                # 再导入因 part 编号重复被拒。只有「同组同 part 号的内容确实
                # 不同」才算冲突：库内该 part 已是同样内容时属于幂等重导
                part_contents = _group_part_contents()
                if part_contents is None:
                    # 无法校验库内同号组：按冲突跳过（fail-closed），绝不把
                    # 第二套 part 1..N 写进可能已存在的组
                    logger.warning(
                        "扫描库内分片布局失败，跳过同号组 %s 的导入",
                        _log_safe_group(doc_group),
                    )
                    existing_counts.update(consumed)
                    conflict += len(missing)
                    _append_problem(
                        {
                            "group": doc_group,
                            "reason": (
                                "无法校验库内分片布局（扫描失败），"
                                "已跳过该组；请稍后重试"
                            ),
                            "parts": len(missing),
                        }
                    )
                    continue
                occupied = part_contents.get(doc_group) or {}
                collide = False
                for chunk in missing:
                    chunk_meta = chunk.get("metadata") or {}
                    try:
                        want_part = _meta_int(chunk_meta.get("part"), 0)
                    except (TypeError, ValueError, OverflowError):
                        want_part = 0
                    if not want_part or want_part not in occupied:
                        continue
                    if chunk["content"].strip() not in occupied[want_part]:
                        collide = True
                        break
                if collide:
                    logger.warning(
                        "备份中的文档组 %s 与库内同号组内容不同，已跳过该组："
                        "请整份编辑或 kb-delete --group 后重新导入",
                        _log_safe_group(doc_group),
                    )
                    existing_counts.update(consumed)
                    conflict += len(missing)
                    _append_problem(
                        {
                            "group": doc_group,
                            "reason": (
                                "库中已存在同号分片组但内容不同，未导入；"
                                "请整份编辑或 kb-delete --group 后重新导入"
                            ),
                            "parts": len(missing),
                        }
                    )
                    continue
            missing_keys = {id(piece) for piece in missing}
            if len(missing) != len(doc_chunks) and doc_group:
                # 备份组与库内片段部分重合：库内旧分片的 group/part/parts
                # 必须与本次布局一致才能安全补齐（例如上次导入中途失败的
                # 同一篇文档）；编辑后重新导入的文档分片布局已变化，补写会
                # 留下 parts 声明与实际成员错位的半组，保守跳过并提示正确维护方式
                layout = _group_layout()
                conflicts = []
                cross_group = False
                if layout is None:
                    conflicts.append(doc_group)
                else:
                    for chunk, key in zip(doc_chunks, keys):
                        if id(chunk) in missing_keys:
                            # 缺失分片不参与布局比对（同文重复时第二片是
                            # 待补写项，不对应库里已有的那一行）
                            continue
                        candidates = layout.get(key, [])
                        chunk_meta = chunk.get("metadata")
                        want_part = _meta_int((chunk_meta or {}).get("part"), 0)
                        want_parts = _meta_int((chunk_meta or {}).get("parts"), 1)
                        # 同一内容可能对应库内多行（组内同文分片 / 独立副本）：
                        # 任一行与本篇布局一致即可按原布局补齐
                        if any(
                            old_group == doc_group
                            and old_parts == want_parts
                            and (not want_part or old_part == want_part)
                            for old_group, old_part, old_parts in candidates
                        ):
                            continue
                        if any(
                            old_group == doc_group
                            for old_group, _, _ in candidates
                        ):
                            conflicts.append(key[:20])
                        else:
                            # 命中的片段属于其它组（库内另一篇文档）或本批
                            # 前一文档尚未落库的同文分片：本组无法按原布局
                            # 补齐（补写会缺 part 1 / 与别人共享同一片）
                            cross_group = True
                        break
                if cross_group and not conflicts:
                    # 组结构无法成立，但独特分片不能静默丢失：去掉派生分片
                    # 标记，以独立片段入库（整篇编辑退化为逐片段维护，内容
                    # 仍可检索；共享片段已在库中 / 本批写入，不重复落库）
                    logger.warning(
                        "文档组 %s 的共享片段属于其它组，缺失分片将以独立片段入库",
                        # group 来自备份 / 请求的 metadata：原样进日志会让
                        # 换行 / ANSI 控制序列伪造日志行，与 1841/1873 同口径转义
                        _log_safe_group(doc_group),
                    )
                    for chunk in missing:
                        meta = dict(chunk.get("metadata") or {})
                        for derived in _DERIVED_CHUNK_KEYS:
                            meta.pop(derived, None)
                        unique.append(
                            {"content": chunk["content"], "metadata": meta}
                        )
                        existing_counts[chunk["content"].strip()] += 1
                    existing_counts.update(consumed)
                    # 命中片段的重复计数已在上面统一 +1（971 行），这里只
                    # 登记新入库的独立片段供后续文档判重
                    continue
                if conflicts:
                    logger.warning(
                        "备份中的文档组 %s 与库内已有片段布局不一致，已跳过该组："
                        "请整份编辑或 kb-delete --group 后重新导入",
                        _log_safe_group(doc_group),
                    )
                    existing_counts.update(consumed)
                    conflict += len(missing)
                    _append_problem(
                        {
                            "group": doc_group,
                            "reason": (
                                "布局校验失败，缺失分片未导入；请重试或整份编辑后重新导入"
                                if layout is None
                                else "布局冲突：缺失分片的布局与库内已有片段不一致，"
                                "未导入；请整份编辑或 kb-delete --group 后重新导入"
                            ),
                            "parts": len(missing),
                        }
                    )
                    continue
                # 缺失分片同样要校验组内 part 号是否已被其它内容占用：
                # 库里的同组旧分片内容被改过时其 part 号仍占着，直接补写
                # 同号分片会产生重复 part 的畸形组（之后整份备份再也导不进去）
                if layout is not None and doc_group:
                    # 整次导入只扫一次布局；此前每个缺失分片组都把全库布局
                    # 再遍历一遍（O(组数×库片段数)，5000 片段 × 2000 组可到
                    # 秒级，且发生在全局写锁内）。此分支 layout 非 None，
                    # 由同一缓存构建的 part_contents 必然可用。
                    part_contents = _group_part_contents()
                    occupied_parts = set(
                        (part_contents or {}).get(doc_group) or {}
                    )
                    missing_parts: set[int] = set()
                    for chunk in missing:
                        chunk_meta = chunk.get("metadata") or {}
                        try:
                            want_part = _meta_int(chunk_meta.get("part"), 0)
                        except (TypeError, ValueError, OverflowError):
                            want_part = 0
                        if want_part:
                            missing_parts.add(want_part)
                    if missing_parts & occupied_parts:
                        logger.warning(
                            "备份中的文档组 %s 缺失分片的 part 号已被库内其它内容"
                            "占用，已跳过该组：请整份编辑或 kb-delete --group 后重新导入",
                            _log_safe_group(doc_group),
                        )
                        existing_counts.update(consumed)
                        conflict += len(missing)
                        _append_problem(
                            {
                                "group": doc_group,
                                "reason": (
                                    "布局冲突：缺失分片的 part 号已被库内其它内容占用，"
                                    "未导入；请整份编辑或 kb-delete --group 后重新导入"
                                ),
                                "parts": len(missing),
                            }
                        )
                        continue
            # 部分分片已存在（上次导入中途失败 / 组内重复）：只补缺失分片，
            # 补写后组内成员按内容齐全——整组跳过会把残缺组永久留在库里
            if len(missing) != len(doc_chunks):
                total_parts = max(
                    _meta_int(piece["metadata"].get("parts"), 1)
                    for piece in doc_chunks
                )
                for missing_piece in missing:
                    missing_piece["metadata"]["parts"] = str(total_parts)
            if doc_group:
                planned_groups.add(doc_group)
            existing_counts.update(consumed)
            for missing_piece in missing:
                existing_counts[missing_piece["content"].strip()] += 1
            unique.extend(missing)
        if overflow_groups:
            problems.append(
                {
                    "group": "",
                    "reason": (
                        f"另有 {overflow_groups} 个分组因冲突被跳过"
                        "（明细过多未逐条展开）"
                    ),
                    "parts": overflow_parts,
                }
            )
        if not unique:
            result: dict[str, Any] = {
                "imported": 0,
                "skipped": invalid + duplicate + conflict,
                "skipped_invalid": invalid,
                "skipped_duplicate": duplicate,
                "skipped_conflict": conflict,
            }
            if problems:
                result["skipped_groups"] = problems
            if dry_run:
                # 预览的返回结构保持稳定：没有可导入项时 would_import 为 0
                result["would_import"] = 0
                result["needs_model"] = model_needed
                if return_pieces:
                    result["pieces"] = []
            return result
        # 全局导出上限：existing 是写锁内已扫描的全库内容快照（len 即库内
        # 片段数），unique 是本次真正写入的行。预览不拒绝（原因回填给
        # 调用方展示），真实导入在写入前拒绝——知识库越过导出上限后所有
        # 用户的 with_knowledge 备份只能省略知识段（降级）。
        export_limit_problem = _knowledge_row_limit_problem(
            len(existing), len(unique)
        )
        if export_limit_problem and not dry_run:
            raise AccountCapacityError(export_limit_problem)
        if dry_run:
            # 预览：只做校验 / 去重，不加载嵌入模型、不写入
            payload = {
                "imported": 0,
                "skipped": invalid + duplicate + conflict,
                "skipped_invalid": invalid,
                "skipped_duplicate": duplicate,
                "skipped_conflict": conflict,
                "would_import": len(unique),
                "needs_model": model_needed,
            }
            if return_pieces:
                # 真实写入的分片行（含分组派生元数据），预演据此计体积
                payload["pieces"] = [dict(entry) for entry in unique]
            if problems:
                payload["skipped_groups"] = problems
            if export_limit_problem:
                payload["export_limit_problem"] = export_limit_problem
            return payload

        # 按「文档」分批：同一 group 的分片必须落在同一批（批间失败会在库
        # 中留下 parts 声明大于实际成员的残缺组）。只在组起始处切批
        assert agent is not None  # dry-run 已在上面提前返回
        batches: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for entry in unique:
            meta = entry["metadata"]
            starts_group = str(meta.get("part") or "") == "1" or not str(
                meta.get("group") or ""
            )
            if starts_group and len(current) >= _IMPORT_CHUNK:
                batches.append(current)
                current = []
            current.append(entry)
        if current:
            batches.append(current)
        for batch_no, batch in enumerate(batches, start=1):
            try:
                result = agent.add_documents(batch)
            except Exception as exc:  # noqa: BLE001 - 保留已导入数量供上层展示
                _raise_batch_failure(batch_no, imported, exc)
            if result.get("status") != "success":
                _raise_batch_failure(
                    batch_no,
                    imported,
                    result.get("message") or "导入知识片段失败",
                )
            imported.extend(int(doc_id) for doc_id in (result.get("ids") or []))
        # 导入后 best-effort flush：Milvus Lite 只在 MemTable 128MB / WAL
        # 256MB 阈值自动落盘，2 万片段（约 41MB 向量）整轮导入都停留在
        # MemTable 态，长驻 Web 进程后续每次检索 / 统计 / 取号都走全量
        # 拼接慢路径（实测 20k 行检索约 1s vs flush 后约 0.06s）。flush
        # 放在写锁外，失败只记 debug，不影响已导入结果。
        if imported:
            flush_client = getattr(agent, "milvus_client", None)
            flush = getattr(flush_client, "flush", None)
            if callable(flush):
                try:
                    flush(COLLECTION_NAME)
                except Exception as exc:  # noqa: BLE001 - 落盘加速是增强项
                    logger.debug("导入后 flush 失败（%s）", type(exc).__name__)
    result = {
        "imported": len(imported),
        "skipped": invalid + duplicate + conflict,
        "skipped_invalid": invalid,
        "skipped_duplicate": duplicate,
        "skipped_conflict": conflict,
    }
    if problems:
        result["skipped_groups"] = problems
    return result


def get_document(doc_id: int) -> dict[str, Any] | None:
    """按 id 读取单个片段（含完整 metadata）；不存在返回 None。"""
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _read_lock():
        rows = client.query(
            collection_name=COLLECTION_NAME,
            filter=f"id == {int(doc_id)}",
            output_fields=["id", "content", "metadata"],
            limit=1,
        )
    if not rows:
        return None
    row = rows[0]
    return {
        "id": int(row.get("id", 0) or 0),
        "content": str(row.get("content", "")),
        "metadata": _parse_metadata(row.get("metadata")),
    }


def delete_document(doc_id: int, whole_group: bool = False) -> int:
    """按 id 删除知识片段；返回实际删除的分片数（不存在返回 0）。

    ``whole_group=True`` 时，如果该片段属于带 group 标识的多分片记录，
    同时删除同组的其余分片；旧版无 group 的多分片记录无法确定其余分片，
    拒绝整组删除并提示按 id 逐个删除。
    ``whole_group=False`` 时拒绝对带 group 的多分片记录单条删除（只删一片
    会留下「parts 声明大于实际成员」的残缺组）；旧版无 group 的分片没有
    整组可删，允许单条删除。

    Raises:
        ValueError: 对多分片记录做单条删除
        FileNotFoundError: 知识库未初始化
        Exception: Milvus 查询 / 删除失败（由上层映射为 503，不能误报为 404）
    """
    client = _client()
    _load_collection(client, COLLECTION_NAME)
    with _write_lock():
        if not _exists(client, int(doc_id)):
            return 0
        ids = [int(doc_id)]
        parts, group = _document_info(client, int(doc_id))
        if whole_group:
            if group:
                ids = sorted(set(_group_member_ids(client, group)) | {int(doc_id)})
            elif parts > 1:
                # 旧版多分片记录没有 group：无法确定其余分片，静默只删一片
                # 会让用户以为整篇已删除、残余分片继续参与检索
                raise ValueError(
                    f"该片段属于旧版多分片记录（共 {parts} 片，无 group 标识），"
                    "无法确定其余分片：请按 id 逐个删除（kb-list 可查看同标题分片）"
                )
        else:
            if group:
                raise ValueError(
                    "该片段属于多分片知识内容，不能单条删除：请整组删除"
                    "（CLI 加 --group / 接口加 group=1）"
                )
            if parts > 1:
                # 旧版无 group 的多分片记录没有「整组」可删：允许按 id 逐片
                # 清理（kb-show / kb-list 会标注旧数据状态）
                logger.warning(
                    "删除旧版多分片记录的单片 #%s（声明共 %s 片，无 group）",
                    doc_id,
                    parts,
                )
        client.delete(collection_name=COLLECTION_NAME, ids=ids)
        _invalidate_hybrid_cache()
        return len(ids)


def search_documents(query: str, top_k: int = 5) -> list[dict[str, Any]]:
    """语义检索知识片段（供 Web 维护面板、评测与集成测试验证检索链路）。

    Raises:
        FileNotFoundError: 知识库未初始化
        Exception: 嵌入 / Milvus 检索失败（由上层映射为 503，不能伪装成无结果）
    """
    # RAG Agent 构造时会「按需」新建空数据库：未初始化的知识库必须先拒绝，
    # 否则一次语义检索会把缺失的知识库悄悄建成空库并返回 200 无结果
    if not knowledge_db_path().exists():
        raise FileNotFoundError("知识库未初始化")
    agent = _get_read_agent()
    return agent.search_knowledge(query, top_k=top_k, strict=True)


def _exists(client: Any, doc_id: int) -> bool:
    rows = client.query(
        collection_name=COLLECTION_NAME,
        filter=f"id == {doc_id}",
        output_fields=["id"],
        limit=1,
    )
    return bool(rows)
