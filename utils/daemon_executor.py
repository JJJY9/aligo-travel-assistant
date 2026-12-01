"""守护线程池：进程退出不被在途后台任务拖住。

``ThreadPoolExecutor`` 默认创建非守护 worker，并把它们登记进
``concurrent.futures.thread._threads_queues``：解释器退出时 atexit 的
``_python_exit`` 会对登记线程逐个 ``join()``（daemon 标记不豁免），
分钟级的导入 / 天气 / 搜索请求会让停服被拖到请求结束。

这里沿用 CPython 内部线程创建逻辑（3.10 起稳定），只把线程标记为
daemon 且跳过登记，进程退出时在途任务随守护线程直接结束。只在「结果
仅用于当轮响应、没有退出前必须刷盘的副作用」的后台任务上使用。

CPython 3.14 改了 ``_worker`` 的签名（4 参 → 3 参，初始化改用
``_create_worker_context()``）且 ``ThreadPoolExecutor.__init__`` 不再保存
``_initializer`` / ``_initargs``：硬编码 4 参会让首次 ``submit`` 抛
AttributeError（run_in_executor 在事件循环线程里同步触发，Web 会话构造 /
技能 / 天气 / 导入全部 500）。这里按运行时签名分派，签名不认识时退回基类
实现（功能可用，只是失去退出不 join 的优化）。
"""
from __future__ import annotations

import inspect
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures.thread import _worker
from typing import Any

_MISSING = object()


def _worker_arity() -> int | None:
    """``_worker`` 的形参个数（4=3.10–3.13，3=3.14+）；读不到返回 None。"""
    try:
        return len(inspect.signature(_worker).parameters)
    except (TypeError, ValueError):  # pragma: no cover - 解释器剥离签名时
        return None


# 模块导入时求值一次：签名只随解释器版本变化，submit 热路径不必重复反射
_WORKER_ARITY = _worker_arity()


def _build_worker_args(
    pool: Any, weakref_cb: Any, worker_arity: int | None
) -> tuple[Any, ...] | None:
    """按 ``_worker`` 签名构造线程参数；不认识 / 缺少属性时返回 None。"""
    queue = getattr(pool, "_work_queue", _MISSING)
    if queue is _MISSING:
        return None
    reference = weakref.ref(pool, weakref_cb)
    if worker_arity == 4:
        initializer = getattr(pool, "_initializer", _MISSING)
        initargs = getattr(pool, "_initargs", _MISSING)
        if initializer is _MISSING or initargs is _MISSING:
            return None
        return (reference, queue, initializer, initargs)
    if worker_arity == 3:
        create_context = getattr(pool, "_create_worker_context", None)
        if not callable(create_context):
            return None
        return (reference, create_context(), queue)
    return None


class DaemonThreadPoolExecutor(ThreadPoolExecutor):
    """worker 为守护线程且不登记 atexit join 的线程池。"""

    def _adjust_thread_count(self) -> None:  # type: ignore[override]
        if self._idle_semaphore.acquire(timeout=0):  # type: ignore[attr-defined]
            return

        def weakref_cb(_: Any, q: Any = self._work_queue) -> None:  # type: ignore[attr-defined]
            q.put(None)

        num_threads = len(self._threads)  # type: ignore[attr-defined]
        if num_threads < self._max_workers:  # type: ignore[attr-defined]
            args = _build_worker_args(self, weakref_cb, _WORKER_ARITY)
            if args is None:
                # 未来版本再次改签名：退回基类（线程非守护、会被 atexit
                # join），好过 submit 抛 AttributeError / 线程 TypeError 后
                # Future 永久挂住
                super()._adjust_thread_count()
                return
            thread = threading.Thread(
                name=f"{self._thread_name_prefix or self}_{num_threads}",
                target=_worker,
                args=args,
                daemon=True,
            )
            thread.start()
            self._threads.add(thread)  # type: ignore[attr-defined]
            # 刻意不登记到 concurrent.futures.thread._threads_queues：atexit
            # 的 _python_exit 会对登记过的线程逐个 join（daemon=True 不豁免）
