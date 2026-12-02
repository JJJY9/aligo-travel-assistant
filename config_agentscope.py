"""
AgentScope Configuration for Aligo Multi-Agent Travel Planning System
适配 AgentScope 1.0.16+
"""
import logging
import math

import agentscope

from typing import Any

from config import LLM_CONFIG

logger = logging.getLogger(__name__)


def init_agentscope():
    """
    初始化AgentScope

    注意：AgentScope 1.0.16+ 版本的API已改变：
    - init()函数不再接受model_configs参数
    - 模型配置改为直接在Agent初始化时指定
    """
    agentscope.init(
        project="Aligo-Travel-Planning",
        name="multi_agent_system",
        logging_level="INFO"
    )
    # agentscope 为 logging.getLogger("as") 安装了 plain 格式 handler 并设
    # propagate=False：LOG_FORMAT=json 时这些行不是合法 JSON，按行采集的
    # 管道会解析失败。JSON 模式下交还根日志统一格式化；文本模式保持库的
    # 默认输出，不影响 CLI 现有观感
    from utils.access_log import access_log_format

    if access_log_format() == "json":
        as_logger = logging.getLogger("as")
        as_logger.handlers.clear()
        as_logger.propagate = True

    status = f"AgentScope initialized (version: {agentscope.__version__})"
    if access_log_format() == "json":
        # JSON 模式 stdout 只应承载结构化日志：状态行走根 logger
        logger.info("%s", status)
        return
    try:
        print(f"✓ {status}")
    except UnicodeEncodeError:
        # Windows GBK 控制台不支持勾号：降级为 ASCII，不能因一行
        # 状态日志让整个初始化崩溃
        print(f"[OK] {status}")


class UsageTracker:
    """累计模型调用的次数、token 用量与调用耗时。"""

    def __init__(self) -> None:
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.time = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @staticmethod
    def _as_int(value, field: str) -> int:
        """usage 数字字段的防御性转换。

        部分网关把 token 数写成字符串 / 浮点 / null：``int("12.5")`` 抛
        ValueError 会让已经成功（且已计费）的模型调用整个失败，调用方
        拿不到响应、账目也丢。坏字段按 0 计并告警，模型调用本身不受影响。
        """
        try:
            return int(value or 0)
        except (TypeError, ValueError, OverflowError):
            logger.warning("模型 usage 字段 %s 非法（%r），按 0 计", field, value)
            return 0

    @staticmethod
    def _as_float(value, field: str) -> float:
        try:
            number = float(value or 0.0)
        except (TypeError, ValueError, OverflowError):
            logger.warning("模型 usage 字段 %s 非法（%r），按 0 计", field, value)
            return 0.0
        if not math.isfinite(number):
            # NaN / inf 会随 _meta.usage 落库并让面板 JSON 序列化失败
            logger.warning("模型 usage 字段 %s 非有限（%r），按 0 计", field, value)
            return 0.0
        return number

    def record_usage(self, usage) -> None:
        """累计一次调用的 usage（agentscope ChatUsage，dict 子类，可能为 None）。"""
        if not usage:
            return
        try:
            input_tokens = usage.get("input_tokens", 0)
            output_tokens = usage.get("output_tokens", 0)
            elapsed = usage.get("time", 0.0)
        except AttributeError:
            # 形状非法（如 list / 数字）：记一次告警后按无 usage 处理
            logger.warning("模型 usage 形状非法（%r），本次不记账", type(usage))
            return
        self.input_tokens += self._as_int(input_tokens, "input_tokens")
        self.output_tokens += self._as_int(output_tokens, "output_tokens")
        self.time += self._as_float(elapsed, "time")

    def snapshot(self) -> dict:
        """当前用量快照（用于计算单次查询的增量）。"""
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "time": self.time,
        }

    def summary_text(self) -> str:
        return (
            f"{self.calls} 次调用 · tokens {self.total_tokens}"
            f"（输入 {self.input_tokens} / 输出 {self.output_tokens}）"
        )


class UsageTrackingModel:
    """模型代理：透明转发调用，并累计每次调用的 token 用量。

    说明：agentscope 的非流式响应 ChatResponse 携带 usage（ChatUsage）；
    若底层模型没有返回 usage，则只统计调用次数、不累计 token。
    其余属性（stream / generate_kwargs 等）透明代理到底层模型。
    """

    def __init__(self, model) -> None:
        self._model = model
        self.usage = UsageTracker()

    async def __call__(self, messages, **kwargs):
        # 失败尝试同样计入调用次数：超时 / 5xx / 取消时上游可能已生成
        # 并计费，只在成功返回后累加会让故障与重试期的「调用次数」
        # 系统性少记
        self.usage.calls += 1
        response = await self._model(messages, **kwargs)
        usage = (
            response.get("usage")
            if isinstance(response, dict)
            else getattr(response, "usage", None)
        )
        self.usage.record_usage(usage)
        return response

    def __getattr__(self, item):
        # 仅在常规属性查找失败时触发；透明代理底层模型属性。
        # _model 尚未设置（copy / deepcopy / pickle 在 __init__ 之前探测
        # 属性）时必须直接抛 AttributeError，否则 self._model 再次进入
        # __getattr__ 无限递归（RecursionError）
        if item == "_model":
            raise AttributeError(item)
        return getattr(self._model, item)


def _resolved_timeout_seconds(timeout: Any | None) -> float:
    """模型请求超时的最终取值：接受显式参数或系统配置。

    非法值（超长整数 OverflowError、非数字、0 / 负数——httpx 里 0
    表示立即截止而不是「无超时」）统一告警并回退 120 秒。
    """
    from config import SYSTEM_CONFIG

    raw = (
        timeout if timeout is not None else SYSTEM_CONFIG.get("timeout", 60)
    )
    try:
        value = float(raw)
    except (OverflowError, TypeError, ValueError):
        logger.warning("模型超时参数非法（%r），回退 120 秒", raw)
        return 120.0
    if value <= 0:
        logger.warning(
            "模型超时参数 %r 非正数（会导致每次请求立即超时），回退 120 秒",
            raw,
        )
        return 120.0
    if not math.isfinite(value):
        # NaN 与 +inf：NaN 能绕过 <= 0 检查，传给 httpx 后行为未定义
        # （既非「无超时」也非「立即截止」）；与非法值同口径回退
        logger.warning(
            "模型超时参数 %r 不是有限数值，回退 120 秒", raw
        )
        return 120.0
    return value


def unwrap_usage_model(model):
    """返回用量跟踪包装下的底层模型；非包装模型原样返回。"""
    return model._model if isinstance(model, UsageTrackingModel) else model


def wrap_usage_tracking(model):
    """为单个会话创建独立的用量跟踪包装。

    底层模型（HTTP 客户端 / 连接池）仍共享，只把计数分开，避免多会话并发时
    各自的 token 增量互相污染（甚至出现负数）。
    """
    return UsageTrackingModel(unwrap_usage_model(model))


def create_chat_model(
    api_key: str | None = None,
    model_name: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    max_retries: int | None = None,
):
    """
    创建 OpenAI 兼容的聊天模型实例（默认 DeepSeek）。

    针对 agentscope 1.0.16 的两个注意点：
    1. `temperature` / `max_tokens` 必须通过 `generate_kwargs` 传入，
       作为构造函数顶层参数会被静默忽略（只打印 Unknown keyword arguments 警告）；
    2. 其流式解析在 DeepSeek 等标准 OpenAI 兼容服务上会崩溃
       （delta.audio 为 None 时仍执行 `"data" in None`），因此统一使用
       非流式（stream=False）。非流式响应为 ChatResponse（dict 子类，
       content 为文本块列表），解析统一走 utils.json_parser.extract_response_text。
    """
    from agentscope.model import OpenAIChatModel


    return UsageTrackingModel(
        OpenAIChatModel(
            model_name=model_name or LLM_CONFIG["model_name"],
            api_key=LLM_CONFIG["api_key"] if api_key is None else api_key,
            stream=False,
            client_kwargs={
                "base_url": base_url or LLM_CONFIG["base_url"],
                "timeout": _resolved_timeout_seconds(timeout),
                # OpenAI SDK 自带重试默认 max_retries=2：与应用层
                # retry_with_backoff（4 次尝试）叠加后一次逻辑调用最坏会
                # 发出 12 个完整 prompt 请求，单轮可阻塞十分钟级；SDK 内部
                # 重试对用量统计不可见，超时重试在上游已生成时仍会计费。
                # 默认关闭，由应用层统一重试；不经过 retry_with_backoff
                # 的裸调用可在调用处显式传值。
                "max_retries": int(
                    0 if max_retries is None else max_retries
                ),
            },
            generate_kwargs={
                "temperature": (
                    LLM_CONFIG.get("temperature", 0.7) if temperature is None else temperature
                ),
                "max_tokens": (
                    LLM_CONFIG.get("max_tokens", 8192) if max_tokens is None else max_tokens
                ),
            },
        )
    )


def get_model_config():
    """
    获取模型配置（用于Agent初始化）

    Returns:
        dict: 模型配置字典
    """
    return {
        "model_type": "openai_chat",  # 使用OpenAI兼容接口
        "config_name": "doubao_api",
        "model_name": LLM_CONFIG["model_name"],
        "api_key": LLM_CONFIG["api_key"],
        "base_url": LLM_CONFIG["base_url"],
        "temperature": LLM_CONFIG.get("temperature", 0.7),
        "max_tokens": LLM_CONFIG.get("max_tokens", 2000),
    }
