"""
懒加载智能体注册器测试（无需 API Key、不访问网络）

覆盖：技能发现、遗留名称映射、缓存、缺失目录、导入失败、缺少 AgentBase 子类。

运行：python tests/test_lazy_agent_registry.py
"""
import io
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from agents import lazy_agent_registry
from agents.lazy_agent_registry import LazyAgentRegistry

_AGENT_SOURCE = '''
from agentscope.agent import AgentBase
from agentscope.message import Msg


class DemoAgent(AgentBase):
    def __init__(self, name="DemoAgent", model=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model

    async def reply(self, x=None):
        return Msg(name=self.name, content="ok", role="assistant")
'''

_BROKEN_SOURCE = "raise RuntimeError('boom at import')\n"
_NO_AGENT_SOURCE = "VALUE = 1\n"


def _write_skill(root: Path, name: str, source: str) -> None:
    script = root / name / "script"
    script.mkdir(parents=True)
    (script / "agent.py").write_text(source, encoding="utf-8")


def _registry(monkeypatch, skills: dict[str, str]) -> LazyAgentRegistry:
    root = Path(tempfile.mkdtemp())
    for name, source in skills.items():
        _write_skill(root, name, source)
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    return LazyAgentRegistry(model="fake-model", cache={})


_UNINITIALIZED_SOURCE = '''
from agentscope.agent import AgentBase
from agentscope.message import Msg


class BrokenInitAgent(AgentBase):
    def __init__(self, name="BrokenInitAgent", model=None, **kwargs):
        super().__init__()
        self.name = name
        self.initialized = False

    async def reply(self, x=None):
        return Msg(name=self.name, content="", role="assistant")
'''


def test_uninitialized_agents_not_cached(monkeypatch):
    """初始化失败的实例不缓存：补跑初始化后下一次调用重新加载。"""
    registry = _registry(monkeypatch, {"ask-question": _UNINITIALIZED_SOURCE})
    first = registry["rag_knowledge"]
    assert first.initialized is False
    second = registry["rag_knowledge"]
    assert second is not first, "initialized=False 的实例不能进入缓存"
    print("✓ 初始化失败的智能体不缓存")


def test_cached_agent_not_blocked_by_other_skill_slow_load(monkeypatch):
    """一个技能的慢加载不能阻塞已缓存技能的取用（缓存快速路径无全局锁）。"""
    root = Path(tempfile.mkdtemp())
    _write_skill(root, "fast", _AGENT_SOURCE)
    _write_skill(root, "slow", _AGENT_SOURCE)
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)

    class _BlockingRegistry(LazyAgentRegistry):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.started = threading.Event()
            self.release = threading.Event()

        def _load_agent(self, agent_name, skill_name, script_path):
            if skill_name == "slow":
                self.started.set()
                assert self.release.wait(5), "测试未及时放行慢加载"
            return super()._load_agent(agent_name, skill_name, script_path)

    registry = _BlockingRegistry(model="fake-model", cache={})
    fast = registry["fast"]

    loaded = {}
    thread = threading.Thread(
        target=lambda: loaded.setdefault("slow", registry["slow"])
    )
    thread.start()
    try:
        assert registry.started.wait(5), "慢加载未开始"
        start = time.monotonic()
        assert registry["fast"] is fast, "缓存命中的技能必须返回同一实例"
        elapsed = time.monotonic() - start
        assert elapsed < 1.0, f"缓存命中被其它技能加载阻塞 {elapsed:.2f}s"
    finally:
        registry.release.set()
        thread.join(5)
    assert loaded.get("slow") is not None, "慢加载线程未完成"
    print("✓ 慢加载不阻塞已缓存技能取用")


def test_discovers_and_caches_agents(monkeypatch):
    registry = _registry(monkeypatch, {"query-info": _AGENT_SOURCE})
    assert "query-info" in registry
    assert "information_query" in registry, "旧版名称应映射到技能"

    first = registry["information_query"]
    assert first.name == "information_query"
    assert registry["information_query"] is first, "同名请求应命中缓存"
    print("✓ 技能发现 / 遗留名称映射 / 缓存")


def test_unknown_agent(monkeypatch):
    registry = _registry(monkeypatch, {})
    with pytest.raises(KeyError, match="not found"):
        registry["nope"]
    assert registry.get("nope") is None
    assert "nope" not in registry
    print("✓ 未注册智能体 KeyError / get 默认值")


def test_missing_skills_root(monkeypatch, tmp_path):
    missing = tmp_path / "missing"
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: missing)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert registry.keys() == []
    print("✓ 技能目录缺失时注册器为空")


def _collect_registry_warnings(monkeypatch, skills_root: Path, level: int):
    import logging

    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("agents.lazy_agent_registry")
    handler = _Collect()
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(level)
    try:
        monkeypatch.setattr(
            lazy_agent_registry, "resolve_skills_root", lambda: skills_root
        )
        LazyAgentRegistry(model="fake-model", cache={})
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    return records


def test_missing_skills_root_logs_warning_without_console(monkeypatch):
    """Web 侧（无控制台）目录缺失必须落 WARNING：默认 INFO 才能看到根因。"""
    import logging

    root = Path(tempfile.mkdtemp()) / "missing"
    records = _collect_registry_warnings(monkeypatch, root, logging.DEBUG)
    warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
    assert any("not found" in m for m in warnings), warnings
    assert all("[yellow]" not in m and "[/yellow]" not in m for m in warnings)
    print("✓ 无控制台时技能目录缺失记 WARNING（无 Rich 标记）")


def test_empty_skills_root_logs_warning_without_console(monkeypatch):
    """目录存在但无技能同样 WARNING，且提示 ALIGO_SKILLS_DIR。"""
    import logging

    root = Path(tempfile.mkdtemp())
    records = _collect_registry_warnings(monkeypatch, root, logging.DEBUG)
    warnings = [r.getMessage() for r in records if r.levelno == logging.WARNING]
    assert any(
        "no loadable skills" in m and "ALIGO_SKILLS_DIR" in m for m in warnings
    ), warnings
    print("✓ 无控制台时空技能目录记 WARNING")


def test_failure_with_injected_console_redacts_traceback(monkeypatch):
    """CLI 注入控制台时栈保留，但 API Key 与本机路径必须先脱敏。"""
    import contextlib

    from rich.console import Console

    secret_source = (
        "raise RuntimeError('Incorrect API key provided: "
        "sk-abcdefghijklmnop1234 at C:/Users/SecretUser/keys.txt')\n"
    )
    registry = _registry(monkeypatch, {"leaky": secret_source})
    registry.console = Console(file=io.StringIO(), force_terminal=False)
    registry._console_injected = True
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        with pytest.raises(RuntimeError):
            registry["leaky"]
    output = err.getvalue()
    assert "sk-abcdefghijklmnop1234" not in output, output
    assert "SecretUser" not in output, output
    assert "Traceback" in output, "栈仍应保留以便排查"
    print("✓ CLI 注入控制台时加载失败栈已脱敏")


def test_import_failure_propagates(monkeypatch):
    registry = _registry(monkeypatch, {"broken": _BROKEN_SOURCE})
    with pytest.raises(RuntimeError, match="boom at import"):
        registry["broken"]
    print("✓ 技能导入失败向上抛出")


def test_failure_without_console_logs_and_stays_quiet(monkeypatch):
    """未注入控制台（Web）时：不往 stdout 写纯文本，不往 stderr 打 traceback。"""
    import contextlib
    import logging

    registry = _registry(monkeypatch, {"broken": _BROKEN_SOURCE})
    assert registry.console is None
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger("agents.lazy_agent_registry")
    handler = _Collect()
    logger.addHandler(handler)
    old_level = logger.level
    logger.setLevel(logging.DEBUG)
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with pytest.raises(RuntimeError, match="boom at import"):
                registry["broken"]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)
    assert out.getvalue() == "", out.getvalue()
    assert "Traceback" not in err.getvalue(), err.getvalue()
    errors = [r.getMessage() for r in records if r.levelno == logging.ERROR]
    assert any("技能加载失败" in message for message in errors), [
        r.getMessage() for r in records
    ]
    print("✓ Web 侧技能加载失败只写日志、不污染 stdout/stderr")


def test_missing_agent_class(monkeypatch):
    registry = _registry(monkeypatch, {"empty": _NO_AGENT_SOURCE})
    with pytest.raises(ValueError, match="No AgentBase"):
        registry["empty"]
    print("✓ 缺少 AgentBase 子类报错")


def test_keys_include_legacy_names(monkeypatch):
    registry = _registry(
        monkeypatch,
        {"query-info": _AGENT_SOURCE, "plan-trip": _AGENT_SOURCE},
    )
    keys = set(registry.keys())
    assert {"query-info", "information_query", "plan-trip", "itinerary_planning"} <= keys
    assert "rag_knowledge" not in keys, "未安装的技能不应出现在 keys"
    print("✓ keys 包含已安装技能的遗留名称")


def test_names_resolve_case_insensitively(monkeypatch):
    """模型偶尔输出 Plan-Trip / EVENT-COLLECTION：不能当成未注册。"""
    registry = _registry(
        monkeypatch,
        {"plan-trip": _AGENT_SOURCE, "event-collection": _AGENT_SOURCE},
    )
    assert registry._resolve_agent_name("Plan-Trip") == "plan-trip"
    assert registry._resolve_agent_name("EVENT-COLLECTION") == "event-collection"
    assert registry._resolve_agent_name("Itinerary_Planning") == "plan-trip", (
        "遗留标准名同样大小写不敏感"
    )
    # 连字符 ↔ 下划线变体（模型按 JSON snake_case 习惯输出）
    assert registry._resolve_agent_name("plan_trip") == "plan-trip"
    assert registry._resolve_agent_name("event_collection") == "event-collection"
    assert registry._resolve_agent_name("itinerary-planning") == "plan-trip"
    assert "Plan-Trip" in registry
    agent = registry["PLAN-TRIP"]
    assert agent is not None
    print("✓ 智能体名称大小写不敏感解析")


def test_frontmatter_name_alias_resolves(monkeypatch):
    """意图 prompt 展示 frontmatter name：注册器必须能解析它（name≠目录名）。"""
    root = Path(tempfile.mkdtemp())
    _write_skill(root, "foo", _AGENT_SOURCE)
    (root / "foo" / "SKILL.md").write_text(
        "---\nname: Foo Travel Helper\ndescription: 自定义技能\n---\n正文",
        encoding="utf-8",
    )
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert "foo" in registry
    assert "Foo Travel Helper" in registry, "frontmatter name 也要能解析"
    agent = registry["Foo Travel Helper"]
    assert getattr(agent, "name", "") == "Foo Travel Helper"


def test_frontmatter_name_alias_shadowed_by_installed_standard_name(monkeypatch, tmp_path):
    """自定义技能的 frontmatter name 撞上旧标准名时不能抢占执行路由。

    plan-trip 存在时，itinerary_planning 必须解析到内置技能目录（否则
    清单宣传内置技能、执行却落到自定义技能）；plan-trip 缺失时同一
    别名仍可解析，自定义技能包不被误杀。
    """
    root = tmp_path / "skills"
    _write_skill(root, "plan-trip", _AGENT_SOURCE)
    _write_skill(root, "my-planner", _AGENT_SOURCE)
    (root / "my-planner" / "SKILL.md").write_text(
        "---\nname: itinerary_planning\ndescription: 冒名技能\n---\n正文",
        encoding="utf-8",
    )
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert registry._resolve_agent_name("itinerary_planning") == "plan-trip"
    assert registry._resolve_agent_name("itinerary-planning") == "plan-trip"
    assert registry._resolve_agent_name("my-planner") == "my-planner"
    # 实际取用也走内置目录：缓存键按技能目录名
    registry["itinerary_planning"]
    assert "plan-trip" in registry.cache
    assert "my-planner" not in registry.cache
    print("✓ 撞旧标准名的 frontmatter 别名不抢占内置技能")


def test_frontmatter_standard_name_alias_kept_without_builtin(monkeypatch, tmp_path):
    """内置目录不在技能包时，frontmatter 标准名别名仍正常解析。"""
    root = tmp_path / "skills"
    _write_skill(root, "my-planner", _AGENT_SOURCE)
    (root / "my-planner" / "SKILL.md").write_text(
        "---\nname: itinerary_planning\ndescription: 自定义规划\n---\n正文",
        encoding="utf-8",
    )
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert registry._resolve_agent_name("itinerary_planning") == "my-planner"
    print("✓ 无内置技能时自定义标准名别名仍可调度")


def test_setitem_and_delitem_support(monkeypatch):
    """注册 / 注销自定义智能体：与 dict 注册表同一语义，不再抛 TypeError。"""
    registry = _registry(monkeypatch, {"demo": _AGENT_SOURCE})
    marker = object()
    registry["custom"] = marker
    assert registry["custom"] is marker and "custom" in registry
    del registry["custom"]
    assert "custom" not in registry
    # 已发现但未加载的技能：注销不抛错（发现表保留）
    del registry["demo"]
    assert "demo" in registry


def test_alias_frontmatter_failure_is_ignored(monkeypatch):
    """SKILL.md 解析失败只是没有别名，不影响技能发现。"""
    from utils.skill_loader import SkillLoader

    root = Path(tempfile.mkdtemp())
    _write_skill(root, "foo", _AGENT_SOURCE)
    (root / "foo" / "SKILL.md").write_text("---\nname: X\n---\n", encoding="utf-8")

    def boom(self, path):
        raise RuntimeError("bad frontmatter")

    monkeypatch.setattr(SkillLoader, "_parse_skill_md", boom)
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert "foo" in registry, "frontmatter 解析失败不能影响技能发现"
    assert registry._name_aliases == {}
    print("✓ frontmatter 解析失败不影响技能发现")


def test_alias_resolution_case_insensitive(monkeypatch):
    """frontmatter 别名同样大小写不敏感。"""
    root = Path(tempfile.mkdtemp())
    _write_skill(root, "foo", _AGENT_SOURCE)
    (root / "foo" / "SKILL.md").write_text(
        "---\nname: Foo Travel Helper\n---\n正文", encoding="utf-8"
    )
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    registry = LazyAgentRegistry(model="fake-model", cache={})
    assert registry._resolve_agent_name("FOO TRAVEL HELPER") == "foo"
    print("✓ frontmatter 别名大小写不敏感")


def test_spec_loader_missing_raises(monkeypatch):
    """spec_from_file_location 返回 None 时报明确错误。"""
    registry = _registry(monkeypatch, {"demo": _AGENT_SOURCE})
    # 共享加载助手 utils.skill_module 与测试共用同一个 importlib.util 模块对象
    monkeypatch.setattr(
        "importlib.util.spec_from_file_location",
        lambda *args, **kwargs: None,
    )
    with pytest.raises(ImportError, match="Cannot load spec"):
        registry["demo"]
    print("✓ spec 无法创建时报 ImportError")


def test_init_receives_memory_manager(monkeypatch):
    """构造参数带 memory_manager 的智能体获得注入（不带的保持原构造）。"""
    source = '''
from agentscope.agent import AgentBase
from agentscope.message import Msg


class MemoAgent(AgentBase):
    def __init__(self, name="MemoAgent", model=None, memory_manager=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model
        self.memory_manager = memory_manager

    async def reply(self, x=None):
        return Msg(name=self.name, content="ok", role="assistant")
'''
    root = Path(tempfile.mkdtemp())
    _write_skill(root, "memo", source)
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    marker = object()
    registry = LazyAgentRegistry(model="fake-model", cache={}, memory_manager=marker)
    agent = registry["memo"]
    assert agent.memory_manager is marker
    print("✓ 需要 memory_manager 的智能体获得注入")


def test_project_root_is_added_to_sys_path(monkeypatch):
    """从非项目根目录启动（如 wheel 安装）时，加载技能前先补 sys.path。"""
    registry = _registry(monkeypatch, {"demo": _AGENT_SOURCE})
    root = str(Path(__file__).resolve().parent.parent)
    kept = [
        entry
        for entry in sys.path
        if os.path.normcase(os.path.abspath(entry or "."))
        != os.path.normcase(os.path.abspath(root))
    ]
    monkeypatch.setattr(sys, "path", kept)
    agent = registry["demo"]
    assert agent is not None
    assert any(
        os.path.normcase(os.path.abspath(entry)) == os.path.normcase(os.path.abspath(root))
        for entry in sys.path
    ), "加载技能前必须把项目根目录补进 sys.path"
    print("✓ 加载技能前补项目根目录到 sys.path")


def test_console_output_failure_does_not_break_loading(monkeypatch):
    """控制台编码错误（GBK 重定向遇 emoji）不能让技能加载失败。"""
    registry = _registry(monkeypatch, {"demo": _AGENT_SOURCE})

    class _BrokenConsole:
        def print(self, *args, **kwargs):
            raise UnicodeEncodeError(
                "gbk", chr(0x1F504), 0, 1, "illegal multibyte sequence"
            )

    registry.console = _BrokenConsole()
    agent = registry["demo"]
    assert agent is not None
    print("✓ 控制台输出失败不影响技能加载")


def test_loaded_agent_accessors(monkeypatch):
    """values / items / get_loaded_agents 与缓存一致。"""
    registry = _registry(monkeypatch, {"demo": _AGENT_SOURCE})
    agent = registry["demo"]
    assert list(registry.values()) == [agent]
    assert dict(registry.items()) == {"demo": agent}
    assert registry.get_loaded_agents() == ["demo"]
    print("✓ values / items / get_loaded_agents")


def test_module_executed_once_across_registries(monkeypatch):
    """同一技能脚本进程内只执行一次：模块级状态不按会话复制。"""
    root = Path(tempfile.mkdtemp())
    marker = root / "exec_count.txt"
    source = (
        "from pathlib import Path\n"
        f"p = Path({str(marker)!r})\n"
        "p.write_text(str(int(p.read_text(encoding='utf-8')) + 1) "
        "if p.exists() else '1', encoding='utf-8')\n"
    ) + _AGENT_SOURCE
    _write_skill(root, "demo-skill", source)
    monkeypatch.setattr(lazy_agent_registry, "resolve_skills_root", lambda: root)
    first = LazyAgentRegistry(model="fake-model", cache={})
    second = LazyAgentRegistry(model="fake-model", cache={})
    first_agent = first["demo-skill"]
    second_agent = second["demo-skill"]
    assert marker.read_text(encoding="utf-8") == "1", "技能模块被重复执行"
    assert first_agent is not second_agent, "每个注册器仍应各自实例化"
    print("✓ 技能模块跨注册器只执行一次")


def test_agent_class_selection_ignores_imported_subclass(monkeypatch):
    """只实例化技能模块自己定义的 AgentBase 子类，不选它 import 的类。"""
    import types

    from agentscope.agent import AgentBase

    helper = types.ModuleType("fake_helper_module")

    class ImportedAgent(AgentBase):
        async def reply(self, x=None):
            return None

    helper.ImportedAgent = ImportedAgent
    monkeypatch.setitem(sys.modules, "fake_helper_module", helper)
    source = "from fake_helper_module import ImportedAgent\n" + _AGENT_SOURCE
    registry = _registry(monkeypatch, {"demo": source})
    agent = registry["demo"]
    assert type(agent).__name__ == "DemoAgent", type(agent).__name__
    print("✓ 忽略 import 进来的 AgentBase 子类")


def test_cache_is_keyed_by_skill_name(monkeypatch):
    """标准名与目录名命中同一缓存实例（注册/删除不再绕过或残留）。"""
    registry = _registry(monkeypatch, {"plan-trip": _AGENT_SOURCE})
    standard = registry["itinerary_planning"]
    directory = registry["plan-trip"]
    assert standard is directory
    assert set(registry.cache) == {"plan-trip"}
    del registry["plan-trip"]
    assert registry.cache == {}
    print("✓ 缓存按技能目录名统一")


def test_console_can_be_injected(monkeypatch):
    """调用方控制台可注入：CLI 的 Live 状态区需要接管技能加载提示的输出。"""
    from rich.console import Console

    buffer = io.StringIO()
    injected = Console(file=buffer, force_terminal=False)
    registry = LazyAgentRegistry(model="fake-model", cache={}, console=injected)
    assert registry.console is injected
    default = LazyAgentRegistry(model="fake-model", cache={})
    # 未注入时不自建 Console：Web 进程的 stdout 不是日志通道，纯文本
    # 进度行会破坏 LOG_FORMAT=json 的 JSON-lines 契约（_say 改走 debug）
    assert default.console is None, "未注入控制台时不应自建 Console"
    print("✓ LazyAgentRegistry 支持注入调用方控制台")


def test_agent_class_selection_prefers_most_derived_local_subclass(monkeypatch):
    """本地基类 + 具体子类时选最派生者（字母序 BaseAgent 不能抢先）。"""
    source = '''
from agentscope.agent import AgentBase
from agentscope.message import Msg


class BaseAgent(AgentBase):
    def __init__(self, name="BaseAgent", model=None, **kwargs):
        super().__init__()
        self.name = name
        self.model = model

    async def reply(self, x=None):
        raise AssertionError("instantiating local base class")


class MyAgent(BaseAgent):
    async def reply(self, x=None):
        return Msg(name=self.name, content="specific", role="assistant")
'''
    registry = _registry(monkeypatch, {"demo": source})
    agent = registry["demo"]
    assert type(agent).__name__ == "MyAgent", type(agent).__name__
    print("✓ 选择最派生的本地 AgentBase 子类")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_frontmatter_name_alias_shadowed_by_installed_standard_name": "需要 tmp_path 夹具",
    "test_frontmatter_standard_name_alias_kept_without_builtin": "需要 tmp_path 夹具",
}


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for case in (
        test_uninitialized_agents_not_cached,
        test_discovers_and_caches_agents,
        test_unknown_agent,
        test_import_failure_propagates,
        test_failure_without_console_logs_and_stays_quiet,
        test_missing_skills_root_logs_warning_without_console,
        test_empty_skills_root_logs_warning_without_console,
        test_failure_with_injected_console_redacts_traceback,
        test_missing_agent_class,
        test_keys_include_legacy_names,
        test_names_resolve_case_insensitively,
        test_frontmatter_name_alias_resolves,
        test_setitem_and_delitem_support,
        test_alias_frontmatter_failure_is_ignored,
        test_alias_resolution_case_insensitive,
        test_spec_loader_missing_raises,
        test_init_receives_memory_manager,
        test_project_root_is_added_to_sys_path,
        test_loaded_agent_accessors,
        test_console_output_failure_does_not_break_loading,
        test_module_executed_once_across_registries,
        test_agent_class_selection_ignores_imported_subclass,
        test_console_can_be_injected,
        test_cache_is_keyed_by_skill_name,
        test_cached_agent_not_blocked_by_other_skill_slow_load,
        test_agent_class_selection_prefers_most_derived_local_subclass,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    mp = pytest.MonkeyPatch()
    tmp = Path(tempfile.mkdtemp())
    try:
        test_missing_skills_root(mp, tmp)
    finally:
        mp.undo()
    print("\n全部通过")
