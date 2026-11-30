"""技能脚本模块的唯一加载助手。

聊天链路经 ``LazyAgentRegistry`` 加载 ``script/agent.py``，知识管理 /
检索评测经 ``agents._skill_compat`` 以兼容导入方式取同一文件。两条路径
各自 ``exec_module`` 会让同一技能在进程内出现两份模块：模块级缓存
（如 ask-question 的 BM25 索引缓存）与锁对象各持一份，内存翻倍且
「进程内只初始化一次」的互斥失效。本模块按脚本路径缓存模块，两条路径
共用同一份。
"""
import importlib.util
import sys
import threading
from pathlib import Path
from typing import Any

_MODULE_CACHE: dict[str, Any] = {}
_MODULE_LOCKS: dict[str, threading.Lock] = {}
_MODULE_LOCKS_GUARD = threading.Lock()


def _module_lock(key: str) -> threading.Lock:
    with _MODULE_LOCKS_GUARD:
        return _MODULE_LOCKS.setdefault(key, threading.Lock())


def load_skill_module(script_path: str | Path, skill_name: str) -> Any:
    """加载并缓存技能脚本模块（同一路径进程内只 exec 一次）。

    Raises:
        ImportError: 无法为脚本创建模块 spec（语法错误等 exec 异常原样
            上抛，且不缓存半初始化的模块）。
    """
    cache_key = str(script_path)
    with _module_lock(cache_key):
        module = _MODULE_CACHE.get(cache_key)
        if module is not None:
            return module

        module_name = f"skills.{skill_name}.agent"
        spec = importlib.util.spec_from_file_location(module_name, script_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load spec from {script_path}")

        module = importlib.util.module_from_spec(spec)
        # 关键：确保模块能找到项目根目录的包 (utils, config 等)
        project_root = str(Path(__file__).resolve().parent.parent)
        if project_root not in sys.path:
            sys.path.insert(0, project_root)

        previous = sys.modules.get(module_name)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            # 半初始化模块不能留在 sys.modules / 缓存里：下一次加载必须
            # 重新执行，否则拿到空模块被当成「缺少 AgentBase 子类」
            if previous is not None:
                sys.modules[module_name] = previous
            else:
                sys.modules.pop(module_name, None)
            raise
        _MODULE_CACHE[cache_key] = module
        return module
