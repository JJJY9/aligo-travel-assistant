"""直跑清单的临时目录回收（pytest 侧由 tests/conftest.py 的 autouse 夹具处理）。

许多用例直接用 ``tempfile.mkdtemp()`` 自建记忆目录（里面是含用户数据
样本的 JSON），pytest 只回收 ``tmp_path`` 夹具目录，直跑清单也只清自己
注入的夹具目录——这些目录因此长期堆在系统临时目录。``install()`` 把
``tempfile.mkdtemp`` 包一层、登记所有自建目录，进程退出时统一删除。
"""
import atexit
import shutil
import tempfile
import time

_created: list[str] = []


def remove_tree_quiet(path: str, retries: int = 3, delay: float = 0.05) -> None:
    """删除目录，Windows 文件被短暂占用时有限重试（而非静默放弃）。

    ``shutil.rmtree(ignore_errors=True)`` 在 Windows 上遇到被杀进程 / 杀毒
    扫描短暂持有的句柄会整体失败，含用户 JSON 样本的目录因此永久残留。
    这里按递增退避重试，最终仍失败时退回 ignore_errors，绝不向 atexit
    抛异常。
    """
    for attempt in range(retries):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if attempt + 1 < retries:
                time.sleep(delay * (attempt + 1))
    shutil.rmtree(path, ignore_errors=True)


def install() -> None:
    """幂等安装跟踪器：登记本进程内 ``mkdtemp`` 创建的目录并在退出时清理。"""
    real = tempfile.mkdtemp
    if getattr(real, "_aligo_tracked", False):
        return

    def tracked_mkdtemp(*args, **kwargs):
        path = real(*args, **kwargs)
        _created.append(path)
        return path

    tracked_mkdtemp._aligo_tracked = True  # type: ignore[attr-defined]
    tempfile.mkdtemp = tracked_mkdtemp
    atexit.register(_cleanup)


def _cleanup() -> None:
    import os

    cwd = os.path.realpath(os.getcwd())
    while _created:
        path = _created.pop()
        real = os.path.realpath(path)
        try:
            inside = os.path.commonpath([cwd, real]) == real
        except ValueError:
            inside = False
        if inside:
            # 进程可能 chdir 进了自建目录：先离开，Windows 上目录非空时
            # rmtree 才能成功
            os.chdir(tempfile.gettempdir())
            cwd = os.path.realpath(os.getcwd())
        remove_tree_quiet(path)
