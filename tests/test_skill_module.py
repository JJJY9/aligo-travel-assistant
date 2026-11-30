"""utils.skill_module 共享技能模块加载测试（无需 API Key / 网络）。

覆盖：兼容导入与注册器共用同一模块对象、并发首载只执行一次。
运行：python tests/test_skill_module.py
"""
import os
import sys
import tempfile
import threading
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from agents import _skill_compat, lazy_agent_registry
from agents.lazy_agent_registry import LazyAgentRegistry
from utils import skill_module

_AGENT_SOURCE = """
from agentscope.agent import AgentBase
from agentscope.message import Msg

EXEC_COUNT = globals().get("EXEC_COUNT", 0) + 1


class Demo(AgentBase):
    def __init__(self, name="Demo", model=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model

    async def reply(self, x=None):
        return Msg(name=self.name, content="ok", role="assistant")
"""


def _write_skill(root: Path, name: str) -> Path:
    script = root / name / "script"
    script.mkdir(parents=True)
    path = script / "agent.py"
    path.write_text(_AGENT_SOURCE, encoding="utf-8")
    return path


def test_compat_and_registry_share_one_module(monkeypatch):
    """两条加载路径共用模块：类对象同一、脚本只执行一次。"""
    root = Path(tempfile.mkdtemp())
    path = _write_skill(root, "demo")
    monkeypatch.setattr(_skill_compat, "resolve_skills_root", lambda: root)
    monkeypatch.setattr(
        lazy_agent_registry, "resolve_skills_root", lambda: root
    )

    registry = LazyAgentRegistry(model="fake-model", cache={})
    agent = registry["demo"]
    compat_class = _skill_compat.load_skill_agent("demo", "Demo")

    assert type(agent) is compat_class, "同一技能脚本出现两份模块"
    module = sys.modules["skills.demo.agent"]
    assert module.EXEC_COUNT == 1, module.EXEC_COUNT
    assert str(path) in skill_module._MODULE_CACHE
    assert skill_module._MODULE_CACHE[str(path)] is module
    print("✓ 兼容导入与注册器共用同一技能模块")


def test_concurrent_load_executes_once():
    """并发首载同一脚本只执行一次。"""
    root = Path(tempfile.mkdtemp())
    path = _write_skill(root, "race")

    results: list[object] = []
    barrier = threading.Barrier(4)

    def load() -> None:
        barrier.wait(5)
        results.append(skill_module.load_skill_module(path, "race"))

    threads = [threading.Thread(target=load) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert len(results) == 4
    assert all(module is results[0] for module in results), results
    assert results[0].EXEC_COUNT == 1, results[0].EXEC_COUNT
    print("✓ 并发首载只执行一次")


def test_failed_exec_not_cached(monkeypatch):
    """exec 失败不缓存半初始化模块，下一次加载重新执行。"""
    root = Path(tempfile.mkdtemp())
    script = root / "broken" / "script"
    script.mkdir(parents=True)
    path = script / "agent.py"
    path.write_text("raise RuntimeError('boom')\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="boom"):
        skill_module.load_skill_module(path, "broken")
    assert str(path) not in skill_module._MODULE_CACHE
    assert "skills.broken.agent" not in sys.modules

    path.write_text(_AGENT_SOURCE, encoding="utf-8")
    module = skill_module.load_skill_module(path, "broken")
    assert module.EXEC_COUNT == 1
    print("✓ 执行失败不缓存")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    mp = pytest.MonkeyPatch()
    try:
        test_compat_and_registry_share_one_module(mp)
    finally:
        mp.undo()
    test_concurrent_load_executes_once()
    mp = pytest.MonkeyPatch()
    try:
        test_failed_exec_not_cached(mp)
    finally:
        mp.undo()
    print("\n全部通过")
