"""进程内共享的句子嵌入模型。

RAG 智能体会为每个会话构造一次；若每个实例都加载一份 BGE 模型
（约 92 MB），内存会随会话数增长。模型推理是只读的，可以安全地在
多个会话 / 线程之间共享同一实例。
"""
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_MODELS: dict[str, Any] = {}
# 加载失败短时记忆：模型未下载 / 网络不可达时，每个请求都重跑一次完整的
# 加载（含带内部重试的下载，数十秒到分钟级）会把请求线程持续钉住——
# 冷却窗口内直接按上次的失败快速报错
# 失败摘要只存文本：异常对象持有 traceback，会钉住构造过程中的局部变量
# （transformers 加载失败时可能是部分权重 / 分词器状态），实例被闩死后
# 冷却项可能保留到进程结束。第三项标记该失败是否为永久配置问题
# （transformers 对本地模型目录的 ValueError），冷却期内按同语义快速失败
_FAILURES: dict[str, tuple[float, str, bool]] = {}
_LOAD_FAILURE_COOLDOWN_SEC = 30.0
# 等待其它线程完成首次加载的上限：嵌入模型是 RAG 的必需依赖（不能像
# 重排模型那样降级继续），所以给足正常加载时间；但无界等锁会把请求线程
# 钉在分钟级下载上，超过该窗口按「加载中」快速失败（可重试的忙时 503）
_LOAD_WAIT_SEC = 60.0
_LOCK = threading.Lock()


class EmbeddingLoadingError(RuntimeError):
    """另一个线程正在加载同一嵌入模型，有限等待内未完成。

    瞬时状态：调用方按「知识库正在加载」快速失败即可，不应计入加载
    失败冷却，也不应让调用方永久放弃嵌入。
    """


class EmbeddingModelError(RuntimeError):
    """嵌入模型不可用（模型文件不完整 / 配置错误）：永久状态。

    与瞬时错误（加载中、网络抖动）区分：调用方不应引导用户无限重试，
    而应提示检查 ``RAG_CONFIG['embedding_model']`` 或重新下载模型。
    消息固定文案，绝不夹带本机绝对路径（transformers 的原始 ValueError
    会回显模型目录路径，不能外泄到 Web 响应 / 日志之外的界面）。
    """


_EMBEDDING_MODEL_UNAVAILABLE_MESSAGE = (
    "嵌入模型不可用（模型文件不完整或配置错误），"
    "请检查 RAG_CONFIG['embedding_model'] 或重新下载模型"
)


def embedding_dimension(model: Any) -> int | None:
    """嵌入模型的输出维度；不可探测（新旧接口均缺失或调用失败）返回 None。

    sentence-transformers 6.0 把 ``get_sentence_embedding_dimension`` 更名为
    ``get_embedding_dimension``（旧名暂时保留但会告警）：新名优先、旧名回退，
    升级依赖后不再产生 FutureWarning，也不依赖具体版本。
    """
    getter = getattr(model, "get_embedding_dimension", None)
    if not callable(getter):
        getter = getattr(model, "get_sentence_embedding_dimension", None)
    if not callable(getter):
        return None
    try:
        return int(getter())
    except Exception:  # noqa: BLE001 - 维度探测失败按未知处理
        return None


def peek_embedding_dim() -> int | None:
    """已加载（缓存中）嵌入模型的维度；未加载 / 正在加载 / 多个模型时返回 None。

    只读缓存、绝不触发模型加载、也绝不等锁：知识库状态接口据此 best-effort
    判断集合维度是否与当前进程的嵌入模型一致（换模型后状态不再假装健康）。
    首次加载持锁数十秒（含下载更久），探测必须用非阻塞获取，否则状态接口
    会跟着挂起。
    """
    if not _LOCK.acquire(blocking=False):
        return None
    try:
        models = list(_MODELS.values())
    finally:
        _LOCK.release()
    if len(models) != 1:
        return None
    return embedding_dimension(models[0])


def _positive_int(value: object) -> int | None:
    """正整数才算维度（bool 是 int 子类，不能当维度）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    return None


def _read_json_object(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _modules_output_dimension(root: Path) -> int | None:
    """按 modules.json 的模块链推断输出维度（Dense 投影层优先）。

    SentenceTransformer.get_embedding_dimension() 反向遍历模块，取第一个
    可给出维度的模块：带 ``2_Dense``（维度投影 / 降维）的模型真实输出
    ``out_features``，只看 Pooling 的原始维度会把这类模型误判成不一致。
    """
    try:
        modules = json.loads((root / "modules.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(modules, list):
        return None
    for module in reversed(modules):
        if not isinstance(module, dict):
            continue
        relative = module.get("path")
        # "" 是模型根容器（SentenceTransformer 本体），没有自己的 config
        if not isinstance(relative, str) or not relative.strip():
            continue
        config = _read_json_object(root / relative / "config.json")
        if config is None:
            continue
        out_features = _positive_int(config.get("out_features"))
        if out_features is not None:
            return out_features
    return None


def _pooling_dimension(root: Path) -> int | None:
    """Pooling 配置里的维度（兼容旧键与新键）。"""
    config = _read_json_object(root / "1_Pooling" / "config.json")
    if config is None:
        return None
    for key in ("embedding_dimension", "word_embedding_dimension"):
        dimension = _positive_int(config.get(key))
        if dimension is not None:
            return dimension
    return None


def configured_model_dimension(model_path: str | Path) -> int | None:
    """从本地模型目录配置读取输出维度（不加载模型 / 不 import torch）。

    按 SentenceTransformer 的真实语义推断：先看 ``modules.json`` 模块链
    （``2_Dense`` 等投影层以 ``out_features`` 决定最终输出维度），再回退
    ``1_Pooling/config.json`` 的池化维度（兼容旧键 ``word_embedding_dimension``
    与 6.x 新键 ``embedding_dimension``）；``config_sentence_transformers.json``
    配置了 ``truncate_dim`` 时取较小值。换嵌入模型但未重建知识库时，
    doctor 在未加载模型的进程里也能发现维度不一致。HuggingFace 模型 ID
    （未下载到本地）或目录缺配置时返回 None。
    """
    try:
        root = Path(model_path).expanduser()
    except (TypeError, ValueError):
        return None
    if not root.is_dir():
        return None
    dimension = _modules_output_dimension(root)
    if dimension is None:
        dimension = _pooling_dimension(root)
    if dimension is None:
        return None
    truncate = _read_json_object(root / "config_sentence_transformers.json")
    if truncate is not None:
        truncate_dim = _positive_int(truncate.get("truncate_dim"))
        if truncate_dim is not None:
            dimension = min(dimension, truncate_dim)
    return dimension


def _strip_data_prefix(candidate: Path) -> Path | None:
    """去掉相对路径开头的 ``data/``（数据根目录本身已是 ``.../data``）。"""
    parts = candidate.parts
    if len(parts) > 1 and parts[0] == "data":
        return Path(*parts[1:])
    return None


def _model_dir_candidates(candidate: Path, anchor: Path) -> list[Path]:
    """相对嵌入模型路径的候选锚点（顺序与 RAG 技能一致）。"""
    candidates: list[Path] = []
    try:
        import config as _config

        candidates.append(Path(_config.__file__).resolve().parent / candidate)
    except Exception:  # noqa: BLE001 - 独立运行时没有 config
        pass
    try:
        from utils.paths import default_data_root

        # 默认配置写的是 data/models/...，而 default_data_root() 本身就是
        # 数据目录（ALIGO_DATA_DIR / wheel 用户目录）；直接拼接会得到
        # <数据根>/data/models，模型放在 <数据根>/models 时永远找不到
        candidates.append(default_data_root() / candidate)
        stripped = _strip_data_prefix(candidate)
        if stripped is not None:
            candidates.append(default_data_root() / stripped)
    except Exception:  # noqa: BLE001 - 旧版本无 utils.paths
        pass
    candidates.append(anchor / candidate)
    candidates.append(Path.cwd() / candidate)
    return candidates


def default_embedding_model_dir() -> Path:
    """按 RAG 技能的同一口径解析嵌入模型目录（不加载模型 / 不 import torch）。

    与 ``RAGKnowledgeAgent._model_path_candidates`` 保持同序：config 模块
    目录（源码仓库根）→ 运行期数据目录（wheel 用户目录 / ALIGO_DATA_DIR）
    → 技能安装根 → 当前目录。doctor 与知识库状态接口共用本函数，避免
    两边锚点漂移导致「doctor 告警、面板显示健康」的口径分裂。
    """
    from utils.skill_paths import resolve_skills_root

    anchor = Path(resolve_skills_root()).parent.parent
    configured = ""
    try:
        from config import RAG_CONFIG

        configured = str(RAG_CONFIG.get("embedding_model") or "")
    except Exception:  # noqa: BLE001 - 配置缺失时退回默认目录名
        configured = ""
    candidate = (
        Path(configured).expanduser()
        if configured
        else Path("data") / "models" / "bge-small-zh-v1.5"
    )
    if candidate.is_absolute():
        return candidate
    for resolved in _model_dir_candidates(candidate, anchor):
        if resolved.exists():
            return resolved
    # 都不存在：源码 checkout 且未覆盖数据根时返回技能安装根口径（历史
    # 行为，路径形如 <仓库>/data/models/...）；wheel 或显式 ALIGO_DATA_DIR
    # 时返回数据根口径 <数据根>/models/...（任意相对路径，不再只认 data/
    # 前缀——否则 ``./models/x`` 这类配置的「未下载」提示会指向安装前缀，
    # 用户把模型放进去后 pipx reinstall / 重建 venv 即丢失），与上面的
    # 搜索位置一致
    try:
        from utils.paths import (
            clean_env_abs_path,
            default_data_root,
            is_source_checkout,
        )

        if not is_source_checkout() or clean_env_abs_path("ALIGO_DATA_DIR") is not None:
            stripped = _strip_data_prefix(candidate)
            relative = stripped if stripped is not None else candidate
            return default_data_root() / relative
    except Exception:  # noqa: BLE001 - 旧版本无 utils.paths
        pass
    return anchor / candidate


# 默认配置的本地模型路径：未下载时 RAGKnowledgeAgent 会回退到同名 HF 模型
DEFAULT_LOCAL_MODEL = "data/models/bge-small-zh-v1.5"


def looks_like_filesystem_path(value: str) -> bool:
    """区分本地路径与 HuggingFace 模型 ID（与 RAGKnowledgeAgent 同口径）。

    路径：以 . / ~ / 盘符 / 斜杠开头、含反斜杠，或含多于一个 ``/``
    （例如默认的 ``data/models/bge-small-zh-v1.5``）；HF ID 恰好是
    ``组织/名称`` 两段。
    """
    if value.startswith((".", "/", "\\", "~")):
        return True
    if "\\" in value:
        return True
    if len(value) >= 2 and value[1] == ":" and value[0].isalpha():
        return True
    return value.count("/") >= 2


def configured_embedding_problem() -> str | None:
    """显式配置的本地嵌入模型确定不可用时返回原因（否则 None）。

    与 ``RAGKnowledgeAgent`` 的构造规则对齐：显式配置的本地路径缺失是
    硬失败（不会静默换成别的模型——同维模型查不出来、检索会静默失真）。
    ``default_embedding_model_dir()`` 能命中（模型已下载到任一候选位置）、
    HuggingFace 模型 ID（首次使用联网下载）以及默认模型的同名 HF 回退
    都返回 None，避免误伤 wheel / CI。
    """
    configured = ""
    try:
        from config import RAG_CONFIG

        configured = str(RAG_CONFIG.get("embedding_model") or "").strip()
    except Exception:  # noqa: BLE001 - 配置缺失按默认模型处理
        configured = ""
    if not configured:
        configured = DEFAULT_LOCAL_MODEL
    try:
        if default_embedding_model_dir().exists():
            return None
    except Exception:  # noqa: BLE001 - 路径解析失败时按「无法确认」放行
        return None
    if not looks_like_filesystem_path(configured):
        return None
    if configured == DEFAULT_LOCAL_MODEL:
        return None
    return (
        f"配置的本地嵌入模型路径不存在：{configured}"
        "（请下载该模型，或修改 RAG_CONFIG['embedding_model']）"
    )


def get_embedding_model(model_path: str, cache_key: str | None = None) -> Any:
    """返回共享的 SentenceTransformer（首次调用时加载并缓存）。

    ``cache_key`` 是「模型身份」（通常是 RAG_CONFIG 里的原始配置值）：同一
    配置在本地目录补下载前后会解析成 HF 模型 ID 或绝对路径，若按实际加载
    来源做键，会在运行期加载第二份相同权重（约 90 MB）。调用方传入配置
    身份即可始终命中同一缓存项；省略时沿用 ``str(model_path)``。

    加载失败在冷却窗口（30 秒）内直接按上次错误快速失败，避免每个请求
    都重跑一次完整的加载 / 下载。并发首载的其它线程最多排队
    ``_LOAD_WAIT_SEC`` 秒：超时抛 :class:`EmbeddingLoadingError`（瞬时
    「加载中」，不写失败冷却），避免把唯一 RAG 加载 worker 与请求线程
    无界钉在分钟级下载上。
    """
    key = str(cache_key) if cache_key is not None else str(model_path)
    model = _MODELS.get(key)
    if model is not None:
        return model
    if not _LOCK.acquire(timeout=_LOAD_WAIT_SEC):
        raise EmbeddingLoadingError(
            "知识库正在加载（首次使用需加载嵌入模型），请稍后重试"
        )
    try:
        model = _MODELS.get(key)
        if model is None:
            failed = _FAILURES.get(key)
            if failed is not None:
                failed_at, error_text, permanent = failed
                if time.monotonic() - failed_at < _LOAD_FAILURE_COOLDOWN_SEC:
                    if permanent:
                        raise EmbeddingModelError(
                            _EMBEDDING_MODEL_UNAVAILABLE_MESSAGE
                        )
                    raise RuntimeError(
                        f"嵌入模型加载失败（{error_text}），请稍后重试"
                    )
                del _FAILURES[key]
            from sentence_transformers import SentenceTransformer

            logger.info("Loading shared embedding model: %s", model_path)
            try:
                model = SentenceTransformer(str(model_path))
            except Exception as exc:
                # 本地模型目录存在但文件不完整 / 配置错误时，transformers
                # 抛 ValueError（消息含本机绝对路径）：这是永久配置问题，
                # 转成固定文案的 EmbeddingModelError，不当作「稍后重试」，
                # 也不让绝对路径随异常文本流向 Web 响应。OSError /
                # ConnectionError 等瞬时失败保持原样（可重试语义不变）
                if isinstance(exc, ValueError):
                    _FAILURES[key] = (time.monotonic(), str(exc), True)
                    logger.warning(
                        "嵌入模型配置错误（%s）：%s",
                        key,
                        str(exc).replace("\n", " ")[:500],
                    )
                    raise EmbeddingModelError(
                        _EMBEDDING_MODEL_UNAVAILABLE_MESSAGE
                    ) from exc
                _FAILURES[key] = (time.monotonic(), str(exc), False)
                raise
            _MODELS[key] = model
        return model
    finally:
        _LOCK.release()


def reset_embedding_models() -> None:
    """清空缓存（测试或运维需要时使用）。"""
    with _LOCK:
        _MODELS.clear()
        _FAILURES.clear()
