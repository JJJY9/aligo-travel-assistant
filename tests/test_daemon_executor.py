"""守护线程池的跨版本构造：按 ``_worker`` 签名分派参数。

CPython 3.14 把 ``concurrent.futures.thread._worker`` 从 4 参改成 3 参
（初始化改用 ``_create_worker_context()``），``ThreadPoolExecutor.__init__``
也不再保存 ``_initializer`` / ``_initargs``。硬编码 4 参会让首次 ``submit``
抛 AttributeError，或把 4 个参数传给 3 参 worker 让线程立即 TypeError、
Future 永久挂起。
"""
import threading

from utils import daemon_executor


class _FakePool:
    def __init__(self):
        self._work_queue = object()
        self._initializer = None
        self._initargs = ()
        self.context = object()

    def _create_worker_context(self):
        return self.context


def _callback(_):
    pass


def test_build_worker_args_legacy_four_params():
    pool = _FakePool()
    args = daemon_executor._build_worker_args(pool, _callback, 4)
    assert args is not None
    reference, queue, initializer, initargs = args
    assert reference() is pool
    assert queue is pool._work_queue
    assert initializer is None
    assert initargs == ()


def test_build_worker_args_py314_three_params():
    pool = _FakePool()
    args = daemon_executor._build_worker_args(pool, _callback, 3)
    assert args is not None
    reference, context, queue = args
    assert reference() is pool
    assert context is pool.context
    assert queue is pool._work_queue


def test_build_worker_args_unknown_signature_returns_none():
    pool = _FakePool()
    assert daemon_executor._build_worker_args(pool, _callback, 5) is None
    assert daemon_executor._build_worker_args(pool, _callback, None) is None


def test_build_worker_args_missing_attrs_returns_none():
    # 3.14 的 __init__ 不再保存 _initializer / _initargs：4 参分支必须拒绝，
    # 不能拿默认值拼出「线程 TypeError、Future 永不完成」的参数
    class _NoInitAttrs:
        def __init__(self):
            self._work_queue = object()

    assert daemon_executor._build_worker_args(_NoInitAttrs(), _callback, 4) is None

    class _NoContext:
        def __init__(self):
            self._work_queue = object()

    assert daemon_executor._build_worker_args(_NoContext(), _callback, 3) is None

    class _NoQueue:
        pass

    assert daemon_executor._build_worker_args(_NoQueue(), _callback, 4) is None


def test_current_interpreter_creates_daemon_workers():
    """当前解释器（3.10–3.13 的 4 参路径）仍是守护线程且不登记 atexit join。"""
    from concurrent.futures.thread import _threads_queues

    with daemon_executor.DaemonThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(lambda: "ok").result(timeout=10) == "ok"
        worker = next(iter(pool._threads))
        assert worker.daemon is True
        assert worker not in _threads_queues


def test_unknown_worker_arity_falls_back_to_base_executor(monkeypatch):
    """签名不认识时退回基类实现：功能可用（线程会被 atexit join）。"""
    monkeypatch.setattr(daemon_executor, "_WORKER_ARITY", None)
    with daemon_executor.DaemonThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(lambda: 42).result(timeout=10) == 42
        worker = next(iter(pool._threads))
        assert worker.daemon is False
        assert isinstance(worker, threading.Thread)
