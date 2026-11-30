"""
知识库状态（Milvus Lite 集合统计）

用于 Web / CLI 展示当前 RAG 知识库是否就绪、集合名称与片段数量。
只读取集合统计，不加载 embedding 模型；客户端与知识库维护接口共享
（Milvus Lite 的 data-dir 锁在整个进程生命周期内保持，见 README 已知限制）。
"""
import contextlib
import logging
from pathlib import Path
from typing import Any

from utils.knowledge_paths import (
    COLLECTION_NAME,
    default_knowledge_dir,
    knowledge_path_encoding_hint,
)
from utils.milvus_client import get_milvus_client

logger = logging.getLogger(__name__)

DEFAULT_COLLECTION = COLLECTION_NAME


def default_db_path() -> Path:
    """返回默认知识库数据库路径（与 RAG Skill 使用同一解析逻辑）。"""
    return default_knowledge_dir() / "milvus_lite.db"


def _collection_dimension(client: Any, collection: str) -> int | None:
    """集合向量字段的维度；不可读取（旧客户端 / 异常）返回 None。"""
    try:
        description = client.describe_collection(collection)
        for field in description.get("fields") or []:
            params = field.get("params") or {}
            if "dim" in params:
                return int(params["dim"])
    except Exception as exc:  # noqa: BLE001 - 维度探测失败不影响状态主体
        logger.debug("读取集合维度失败: %s", exc)
    return None


def _loaded_embedding_dim() -> int | None:
    """当前进程已加载嵌入模型的维度（不触发加载）。"""
    try:
        from utils.embedding_model import peek_embedding_dim

        return peek_embedding_dim()
    except Exception:  # noqa: BLE001 - 可选依赖缺失时按未知处理
        return None


def _configured_embedding_dim() -> int | None:
    """按模型目录配置推断的嵌入维度（冷进程可用，不加载 torch）。"""
    try:
        from utils.embedding_model import (
            configured_model_dimension,
            default_embedding_model_dir,
        )

        return configured_model_dimension(default_embedding_model_dir())
    except Exception:  # noqa: BLE001 - 配置不可用时按未知处理
        return None


def _configured_embedding_problem() -> str | None:
    """显式配置的本地嵌入模型确定不可用时的原因（冷进程 / CLI / Web 共用）。"""
    try:
        from utils.embedding_model import configured_embedding_problem

        return configured_embedding_problem()
    except Exception:  # noqa: BLE001 - 旧版本无该 helper 时按未知处理
        return None


def configured_dimension_mismatch(dimension: int | None) -> int | None:
    """集合维度与当前配置的嵌入模型维度不一致时返回配置维度。

    独立 CLI 进程从不加载嵌入模型（``peek_embedding_dim`` 恒为 None），
    只能按模型目录的 ``1_Pooling/config.json`` 推断；换模型却未重建知识
    库时，`cli kb` 据此返回失败，才能充当脚本里的健康门禁。配置维度
    不可推断（HuggingFace ID 未下载 / 目录缺配置）时返回 None。
    """
    if dimension is None:
        return None
    configured = _configured_embedding_dim()
    if configured is None:
        return None
    return configured if int(configured) != int(dimension) else None


def configured_dimension_unverified(dimension: int | None) -> bool:
    """集合维度可读、但无法从嵌入模型配置推断维度时返回 True。

    供不加载嵌入模型的 CLI 健康门禁提示「维度未校验」，与 Web
    ``/api/knowledge`` 的 ``dimension_unverified`` 字段同口径：维度推不出
    不等于健康，也不等于不可用（HF 模型 ID 首次使用会联网下载）。
    """
    if dimension is None:
        return False
    if _configured_embedding_dim() is not None:
        return False
    return _configured_embedding_problem() is None


def knowledge_status(
    db_path: str | Path | None = None,
    collection: str = DEFAULT_COLLECTION,
    include_path: bool = True,
    detail_errors: bool = True,
    lock_timeout: float | None = None,
    check_configured_dim: bool = False,
) -> dict[str, Any]:
    """返回知识库状态：是否可用、集合名、片段数与数据库路径。

    Web 调用方传 ``include_path=False``（不泄露本机绝对路径）、
    ``detail_errors=False``（错误只进日志）、``lock_timeout``（导入持写锁
    期间快速返回「正在写入」而不是把请求线程堆在锁上）。
    ``check_configured_dim=True`` 时，进程尚未加载嵌入模型（冷启动 / CLI）
    也按模型目录配置推断维度并标记不一致；默认关闭以保持既有
    best-effort 契约，供 Web 状态接口与 `cli kb` 显式启用。
    """
    db = Path(db_path) if db_path is not None else default_db_path()
    base: dict[str, Any] = {"collection": collection}
    if include_path:
        base["path"] = str(db)

    # Milvus Lite 2.x 为单文件，3.x 为目录，两者都视为已初始化
    if not db.exists():
        return {**base, "available": False, "reason": "知识库未初始化"}

    client = None
    # 只读快照用共享读锁：此前用独占写锁，纯读并发（面板 chip + 列表 +
    # 状态）会互相排队，且在写者优先下新读者会被判成「正在写入」。读锁
    # 仍与整组替换的多步写入互斥，读到中间行数的问题不受影响
    read_lock_factory: Any = None
    busy_error: type[Exception] = RuntimeError
    lock_ctx: Any = contextlib.nullcontext()
    try:
        from utils.knowledge_admin import (
            KnowledgeBusyError,
            _WRITE_LOCK,
            _read_lock,
        )

        lock_ctx = _WRITE_LOCK
        read_lock_factory = _read_lock
        busy_error = KnowledgeBusyError
    except Exception:  # noqa: BLE001 - 维护模块不可用时保持原行为
        lock_ctx = contextlib.nullcontext()
    def _load_probe(client: Any) -> dict[str, Any] | None:
        """加载探测（锁外调用）：不可用时返回状态 payload。

        元数据可读不代表集合可用：索引 sidecar 由旧版写入 / 文件损坏时，
        has_collection / get_collection_stats 仍正常而 load 必然失败，
        此前状态显示健康、所有数据面端点却 503（用户只能得到通用「暂时
        不可用」）。加载是幂等的，且 milvus-lite 自身按集合串行化——必须
        放在知识库读锁之外：冷加载可达数秒，持读锁会让并发的知识库写
        在 1 秒写锁预算内被判成「正在写入」（实际没有任何写者）。
        """
        loader = getattr(client, "load_collection", None)
        if not callable(loader):
            return None
        try:
            loader(collection)
        except Exception as exc:  # noqa: BLE001 - 加载失败即不可用
            logger.warning("知识库集合加载失败：%s", type(exc).__name__)
            reason = (
                "集合无法加载（索引损坏或版本不兼容），"
                "请重新运行初始化脚本"
            )
            # Windows 非 ASCII 路径下索引必然写盘失败，重跑初始化脚本
            # 只会再次「成功」并再次损坏——直接给出真实原因与规避方式
            hint = knowledge_path_encoding_hint(db)
            if hint:
                reason = f"{reason}；{hint}"
            return {**base, "available": False, "reason": reason}
        return None

    def _snapshot(client: Any) -> dict[str, Any]:
        # 集合可能在锁外探测后被其它路径删除：锁内复核一次，避免把
        # 「集合不存在」误报成「状态查询失败」
        if not client.has_collection(collection):
            return {**base, "available": False, "reason": "集合不存在"}
        stats = client.get_collection_stats(collection)
        dimension = _collection_dimension(client, collection)
        payload = {
            **base,
            "available": True,
            "documents": int(stats.get("row_count", 0) or 0),
        }
        if dimension is not None:
            payload["dimension"] = dimension
        else:
            # 集合维度读不到（describe_collection 失败 / 旧客户端）：doctor
            # 早已按 WARN 提示，Web / cli kb 此前静默判健康。只追加显式
            # 标记（available 与退出码不变），三个入口的「维度未校验」
            # 口径一致；dimension_unverified 仍只表示配置维度推不出
            payload["dimension_unreadable"] = True
        expected = _loaded_embedding_dim()
        if expected is None and check_configured_dim:
            # 冷进程 / 独立 CLI 没有已加载模型：按模型目录配置推断，
            # 换模型未重建知识库时不再显示健康（doctor 早已按此告警）
            expected = _configured_embedding_dim()
            if expected is None:
                # 维度推不出来不等于没问题：显式配置的本地模型缺失时
                # RAG 构造必失败，状态接口不能继续报 available=true
                problem = _configured_embedding_problem()
                if problem:
                    if not detail_errors:
                        # /api/knowledge 契约不返回本机绝对路径：完整原因
                        # （含配置路径）只给 CLI / doctor（detail_errors=True）
                        problem = (
                            "配置的本地嵌入模型不可用（路径不存在），请检查 "
                            "RAG_CONFIG['embedding_model'] 或下载对应模型"
                        )
                    return {**payload, "available": False, "reason": problem}
                if dimension is not None:
                    # HF 模型 ID 等无法从本地目录推断维度的合法配置：不判
                    # 不可用（首次使用会联网下载），但显式标记「维度未校验」，
                    # 冷进程健康门禁与 doctor 的 WARN 口径不再相反
                    payload["dimension_unverified"] = True
        if expected is not None and dimension is not None:
            payload["dimension_mismatch"] = int(dimension) != int(expected)
        return payload

    busy_payload = {
        **base,
        "available": False,
        "reason": "知识库正在写入（导入进行中），请稍后刷新",
    }
    try:
        client = get_milvus_client(str(db))
        # 集合缺失 / 冷加载都不进读锁：加载可达数秒，持读锁会把并发写请求
        # 顶到「知识库正在写入」的 1 秒写锁预算之外（实际没有写者）
        try:
            collection_missing = not client.has_collection(collection)
        except Exception:  # noqa: BLE001 - 精简客户端 / 探测失败交给外层统一映射
            collection_missing = False
        if collection_missing:
            return {**base, "available": False, "reason": "集合不存在"}
        unavailable = _load_probe(client)
        if unavailable is not None:
            return unavailable
        if read_lock_factory is not None:
            try:
                lock = (
                    read_lock_factory(lock_timeout)
                    if lock_timeout is not None
                    else read_lock_factory()
                )
                with lock:
                    return _snapshot(client)
            except busy_error:
                return busy_payload
        # 旧版本维护模块（无读锁）：退回独占加锁。维护模块导入失败时
        # lock_ctx 是 contextlib.nullcontext()（没有 acquire）：按「无锁」
        # 直接快照，不能在这里 AttributeError 被外层吞成「状态查询失败」
        if lock_timeout is not None and hasattr(lock_ctx, "acquire"):
            acquired = lock_ctx.acquire(timeout=lock_timeout)
            if not acquired:
                return busy_payload
            try:
                return _snapshot(client)
            finally:
                lock_ctx.release()
        with lock_ctx:
            return _snapshot(client)
    except Exception as exc:  # noqa: BLE001 - 状态查询失败不影响主流程
        logger.warning("获取知识库状态失败: %s", exc)
        reason = str(exc) if detail_errors else "状态查询失败，请稍后再试（详见服务端日志）"
        return {**base, "available": False, "reason": reason}
