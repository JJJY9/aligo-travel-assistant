"""请求级「当前时刻」口径。

服务器常以 UTC 部署（README 建议容器 TZ=UTC），而用户说的「今天 / 明天 /
下周一」按浏览器本地日期理解：提示词注入服务器日期会让东八区用户在
本地 00:00–08:00 的提问整体早一天，行程以错误日期落库。

请求入口按上报时区绑定一次后，提示词构建与相对日期归一都从同一口径取
「现在」；CLI / 未绑定时回退进程本地时间（既有行为不变）。同一回合的
意图识别与事项收集在不同阶段各取一次「现在」（中间隔着一次 LLM 调用与
编排调度），23:59 发起的回合跨过 00:00 后同一句「明天」会被解析成两个
日期——因此在绑定瞬间冻结请求时刻，回合内所有环节共用同一个「现在」。
用 contextvar 而不是改函数签名，避免把时区一路透传到每个技能。
"""
from __future__ import annotations

import contextvars
from datetime import date, datetime, tzinfo

# (请求时区, 绑定时冻结的「现在」)；未绑定时 (None, None)
_REQUEST_CLOCK: contextvars.ContextVar[
    tuple[tzinfo | None, datetime | None]
] = contextvars.ContextVar("aligo_request_clock", default=(None, None))


def use_timezone(zone: tzinfo | None) -> contextvars.Token:
    """绑定本次请求的时区，并冻结此刻为回合内统一的「现在」。

    ``zone=None``（旧客户端未上报）时冻结进程本地时刻：同一回合仍保持
    一个口径，未绑定前的行为（每次读系统时钟）不受影响。调用方结束时
    应 ``reset`` 归还。
    """
    frozen = datetime.now(zone) if zone is not None else datetime.now()
    return _REQUEST_CLOCK.set((zone, frozen))


def reset(token: contextvars.Token) -> None:
    """恢复绑定前的时区与时刻。"""
    _REQUEST_CLOCK.reset(token)


def current_timezone() -> tzinfo | None:
    """当前请求绑定的时区（未绑定返回 None）。"""
    return _REQUEST_CLOCK.get()[0]


def now() -> datetime:
    """当前时刻：已绑定请求时区用该时区的 aware 值，否则进程本地 naive。

    绑定时已冻结「现在」：同一请求内多次调用返回同一时刻，跨午夜的回合
    不会让各阶段对「明天」解析出不同日期；未绑定时每次读取系统时钟。
    """
    zone, frozen = _REQUEST_CLOCK.get()
    if frozen is not None:
        return frozen
    return datetime.now(zone) if zone is not None else datetime.now()


def today() -> date:
    """当前日期（与 :func:`now` 同一口径）。"""
    return now().date()
