#!/usr/bin/env python
"""
懒加载智能体注册器
基于 .claude/skills 目录结构的插件化加载机制
"""
import inspect
import logging
import threading
from pathlib import Path
from typing import Any

from agentscope.agent import AgentBase
from rich.console import Console

from utils.log_redact import redact_paths
from utils.skill_module import (  # noqa: F401 - 保留模块级别名兼容既有引用
    _MODULE_CACHE,
    _module_lock,
    load_skill_module,
)
from utils.skill_paths import resolve_skills_root, skill_scripts

logger = logging.getLogger(__name__)


class LazyAgentRegistry:
    """
    懒加载智能体注册器 - 插件化版本
    
    自动扫描 .claude/skills 下的技能目录，动态加载 script/agent.py
    """

    def __init__(self, model, cache: dict, memory_manager=None, console: Console | None = None):
        """
        初始化懒加载注册器

        Args:
            model: 共享的 LLM 模型实例
            cache: 用于缓存已加载智能体的字典
            memory_manager: 记忆管理器 (可选，用于注入给需要它的 Agent)
            console: 调用方控制台（CLI 传入自己的 Live 状态区控制台）。自建
                Console 会在 Rich Live 状态行刷新期间直接写底层流，把
                「正在加载技能」提示拼到 spinner 行上并在状态结束后残留伪
                状态行；注入后写入走 Live 的渲染钩子，作为干净的行显示。
        """
        self.model = model
        self.cache = cache
        self.memory_manager = memory_manager
        # 未注入时不自建 Console：Web 进程的 stdout 不是日志通道，纯文本
        # 进度行会破坏 LOG_FORMAT=json 的「每行合法 JSON」契约
        self._console_injected = console is not None
        self.console = console
        # 同一注册器的「查缓存 → 加载 → 写缓存」串行化：并发请求同一技能
        # 不会各实例化一份、向不同调用方返回不同实例
        self._load_lock = threading.RLock()
        
        # 技能目录路径：源码 / 自定义目录 / wheel 安装位置（见 utils.skill_paths）
        self.skills_root = resolve_skills_root()
        
        # 技能映射表: skill_name -> agent_script_path
        self._skill_map: dict[str, Path] = {}
        # frontmatter name -> 技能目录名（意图 prompt 展示的是前者）
        self._name_aliases: dict[str, str] = {}
        
        # 发现技能
        self._discover_skills()
        
        # 旧版兼容映射 (name -> skill_folder_name)
        self._legacy_mapping = {
            "rag_knowledge": "ask-question",
            "memory_query": "memory-query",
            "preference": "preference",
            "information_query": "query-info",
            "itinerary_planning": "plan-trip",
            "event_collection": "event-collection"
        }

    def _say(
        self,
        text: str,
        *,
        log_level: int = logging.DEBUG,
        log_text: str | None = None,
    ) -> None:
        """装饰性输出：控制台编码不兼容 / 输出流异常时忽略，绝不能因此让技能加载失败。

        未注入控制台（Web / 后台）时改走日志：直接 print 会往 stdout 写
        纯文本，而 Web 进程的 stdout 只应承载服务本身的输出。装饰性消息
        默认 DEBUG；运维告警调用方传 log_level=WARNING 与纯文本 log_text
        （Rich 标记不能进日志）。
        """
        if self.console is None:
            logger.log(log_level, "%s", text if log_text is None else log_text)
            return
        try:
            self.console.print(text)
        except Exception:  # noqa: BLE001 - 日志输出不参与加载语义
            pass

    def _discover_skills(self):
        """扫描 .claude/skills 目录寻找可用的 Agent"""
        if not self.skills_root.exists():
            msg = f"Skills directory {self.skills_root} not found"
            self._say(
                f"[yellow]Warning: {msg}[/yellow]",
                log_level=logging.WARNING,
                log_text=f"Warning: {msg}",
            )
            return

        self._skill_map.update(skill_scripts(self.skills_root))
        if not self._skill_map:
            # 目录存在但没有可加载技能：多为 ALIGO_SKILLS_DIR 指向了空/错误目录。
            # 与「目录缺失」同口径给出告警，否则 Web / CLI 会静默变成 0 技能。
            msg = (
                f"skills directory {self.skills_root} exists but "
                "has no loadable skills (check ALIGO_SKILLS_DIR)"
            )
            self._say(
                f"[yellow]Warning: {msg}[/yellow]",
                log_level=logging.WARNING,
                log_text=f"Warning: {msg}",
            )
        # 意图 prompt 展示的是 SKILL.md frontmatter 的 name；注册器必须也能
        # 解析它，否则自定义技能（name != 目录名）被模型调度时永远「未注册」
        try:
            from utils.skill_loader import (
                SkillLoader,
                reserved_name_forms,
                skill_name_forms,
            )

            loader = SkillLoader(str(self.skills_root))
            # 保留名（其它目录名 / 存在对应目录的旧标准名）不能被本技能的
            # frontmatter name 冒名登记成别名：注册器先解析别名、后查 legacy
            # 映射，别名一旦抢走 itinerary_planning 等标准名，清单宣传的是
            # 内置技能、执行却落到自定义技能（与 SkillLoader.load_skills 的
            # 「被遮蔽时按目录名宣传」同口径）
            reserved = reserved_name_forms(list(self._skill_map))
            # 排序 + 首个胜出：重名技能的别名解析必须确定，与
            # SkillLoader.load_skills 的「排序后保留首个」同向
            for directory, script_path in sorted(self._skill_map.items()):
                skill_md = Path(script_path).parent.parent / "SKILL.md"
                # 缺 SKILL.md 是受支持配置（注册器按目录名直接调度）：
                # 不先判存在会让 _parse_skill_md 报一次误导性的读取失败
                if not skill_md.is_file():
                    continue
                info = loader._parse_skill_md(str(skill_md)) or {}
                name = info.get("name")
                if isinstance(name, str) and name and name != directory:
                    shadowed = any(
                        reserved.get(form) not in (None, directory)
                        for form in skill_name_forms(name)
                    )
                    if not shadowed:
                        self._name_aliases.setdefault(name, directory)
        except Exception as exc:  # noqa: BLE001 - 别名只是加分项，失败不影响发现
            self._say(f"[dim]读取技能 frontmatter 名称失败: {exc}[/dim]")

    def _resolve_agent_name(self, agent_name: str) -> str | None:
        """解析智能体名称到技能目录名（大小写不敏感）。

        模型偶尔输出 ``Plan-Trip`` / ``EVENT-COLLECTION``：精确匹配会当成
        未注册名称让整轮调度失败；目录名与别名都是 ASCII，casefold 足够。
        """
        # 1. 直接匹配技能名
        if agent_name in self._skill_map:
            return agent_name

        lowered = agent_name.casefold()
        for name in self._skill_map:
            if name.casefold() == lowered:
                return name
        # 连字符 ↔ 下划线变体（模型按 JSON snake_case 习惯输出 trip_budget /
        # plan_trip / packing_list）：目录名都是连字符形式，互换后也接受，
        # 否则意图过滤之外直接调用注册器的路径仍会「未注册」
        swapped = (
            lowered.replace("_", "-")
            if "_" in lowered
            else lowered.replace("-", "_")
        )
        for name in self._skill_map:
            if name.casefold() == swapped:
                return name

        # 2. SKILL.md frontmatter name（意图 prompt 展示的可调度名）
        alias = self._name_aliases.get(agent_name)
        if alias in self._skill_map:
            return alias
        for alias_name, directory in self._name_aliases.items():
            if alias_name.casefold() in (lowered, swapped) and directory in self._skill_map:
                return directory

        # 3. 尝试遗留映射（标准名，大小写不敏感）
        if agent_name in self._legacy_mapping:
            skill_name = self._legacy_mapping[agent_name]
            if skill_name in self._skill_map:
                return skill_name
        for legacy_name, skill_name in self._legacy_mapping.items():
            if legacy_name.casefold() in (lowered, swapped) and skill_name in self._skill_map:
                return skill_name

        return None

    def resolve_agent_name(self, agent_name: str) -> str | None:
        """把请求名（目录名 / 标准名 / frontmatter 别名，任意大小写）解析成
        技能目录名；未知名称返回 None。

        编排层用它对调度计划去重与依赖排序：别名与目录名指向同一技能时
        只执行一次；纯 dict 注册表没有该方法，按标准名处理。
        """
        return self._resolve_agent_name(str(agent_name or ""))

    def __getitem__(self, agent_name: str):
        """获取智能体 (懒加载)。

        缓存命中走无锁快速路径：其它技能的冷加载（RAG 首次加载可能数
        十秒）不能阻塞已加载技能的取用。同一技能的并发首载按脚本路径
        串行，不同技能各自持锁、互不阻塞。
        """
        cached = self.cache.get(agent_name)
        if cached is not None:
            return cached

        skill_name = self._resolve_agent_name(agent_name)
        if not skill_name:
            raise KeyError(f"Agent '{agent_name}' not found in skills directory")

        # 缓存统一按技能目录名存放：编排器固定用标准名（itinerary_planning）
        # 查找、调用方可能用目录名（plan-trip）注册 / 删除，两个入口必须
        # 命中同一实例，否则同一技能会被加载两次（按目录名 delete 也残留）
        with self._load_lock:
            cached = self.cache.get(skill_name)
            if cached is not None:
                return cached

        script_path = self._skill_map[skill_name]

        # 同一技能的并发首载串行化：加载锁按脚本路径隔离，不再用注册器
        # 级 _load_lock 包住整个导入 / 实例化过程
        with _module_lock(f"agent-load:{script_path}"):
            with self._load_lock:
                cached = self.cache.get(skill_name)
                if cached is not None:
                    return cached
            return self._load_agent(agent_name, skill_name, script_path)

    def _load_agent(self, agent_name: str, skill_name: str, script_path: Path):
        """加载并实例化单个技能。调用方须持有该技能的加载锁。"""
        self._say(f"[dim]🔄 正在加载 {agent_name} (from {skill_name})...[/dim]")

        try:
            # 1. 动态加载模块（同一脚本进程内只执行一次；并发首载按路径
            # 串行）。与 agents._skill_compat 共用 utils.skill_module 的
            # 缓存：聊天链路与知识管理 / 评测链路不再各 exec 一份模块。
            module = load_skill_module(script_path, skill_name)

            # 2. 查找 Agent 类：只看本技能模块里定义的类，避免选中它
            # import 进来的其它 AgentBase 子类 / 辅助类
            candidates = [
                obj
                for _name, obj in inspect.getmembers(module)
                if (
                    inspect.isclass(obj)
                    and issubclass(obj, AgentBase)
                    and obj is not AgentBase
                    and getattr(obj, "__module__", None) == module.__name__
                )
            ]
            # 同一模块内可能有本地中间基类 + 具体子类：按名字序取首个会
            # 实例化 BaseAgent 而不是真智能体，必须选最派生的本地子类。
            # 互不继承的兄弟类仍按名字序取第一个（与原行为一致）。
            agent_class = None
            for cls in sorted(candidates, key=lambda item: item.__name__):
                if not any(
                    other is not cls and cls in other.__mro__
                    for other in candidates
                ):
                    agent_class = cls
                    break

            if not agent_class:
                raise ValueError(f"No AgentBase subclass found in {script_path}")

            # 3. 实例化
            # 构造参数：name, model, memory_manager (如果需要), **kwargs
            init_params = {
                "name": agent_name, # 使用请求的名字，或者可以用 skill_name
                "model": self.model,
            }

            # 检查是否需要 memory_manager
            sig = inspect.signature(agent_class.__init__)
            if "memory_manager" in sig.parameters:
                init_params["memory_manager"] = self.memory_manager

            agent_instance = agent_class(**init_params)

            # 4. 缓存（初始化失败的实例不缓存）
            # 按技能目录名缓存：标准名 / 目录名 / 别名 / 大小写变体都
            # 解析到同一实例。知识库未初始化等场景会构造出
            # initialized=False 的实例：用户补跑初始化脚本后，下一次
            # 调用应重新加载，而不是在同一进程 / 会话里永远返回旧的
            # 「知识库尚未初始化」错误
            if getattr(agent_instance, "initialized", True) is not False:
                with self._load_lock:
                    self.cache[skill_name] = agent_instance
            self._say(f"[dim]✓ {agent_name} 加载完成[/dim]")

            return agent_instance

        except Exception as e:
            safe = redact_paths(e)
            if self._console_injected:
                self._say(f"[red]✗ 加载 {agent_name} 失败: {safe}[/red]")
                import sys
                import traceback

                # 栈保留诊断价值，但异常文本可能含上游回显的 API Key /
                # 本机路径：与 console 提示同口径（redact_paths）脱敏后再写
                # stderr，不能 print_exc 原样输出
                tb_text = "".join(
                    traceback.format_exception(type(e), e, e.__traceback__)
                )
                try:
                    sys.stderr.write(redact_paths(tb_text) + "\n")
                except Exception:  # noqa: BLE001 - 输出失败不影响加载语义
                    pass
            else:
                # Web / 无控制台：只写一条合法日志（单行、已脱敏），
                # 不把 traceback 直接打到 stderr（会夹在 JSON 日志行之间）
                logger.error(
                    "技能加载失败 %s: %s",
                    agent_name,
                    " ".join(str(safe).split())[:300],
                )
            raise

    def __setitem__(self, agent_name: str, agent: Any) -> None:
        """注册自定义智能体（与 dict 注册表同一语义）：写入缓存直接命中。"""
        # 与 __getitem__ / __delitem__ 同一键：标准名 / 目录名 / 别名 /
        # 大小写变体必须命中同一缓存项，否则同一技能会出现两个实例、
        # 注销后注册项残留
        skill_name = self._resolve_agent_name(agent_name) or str(agent_name)
        with self._load_lock:
            self.cache[skill_name] = agent

    def __delitem__(self, agent_name: str) -> None:
        """注销智能体：移除缓存实例；未加载过的技能从发现表里移除。"""
        with self._load_lock:
            if self.cache.pop(agent_name, None) is None:
                skill_name = self._resolve_agent_name(agent_name)
                if skill_name is not None:
                    self.cache.pop(skill_name, None)

    def __contains__(self, agent_name: str) -> bool:
        return self._resolve_agent_name(agent_name) is not None or agent_name in self.cache

    def get(self, agent_name: str, default=None):
        try:
            return self[agent_name]
        except KeyError:
            return default

    def keys(self):
        # 返回所有可能的 key（包括 legacy mapping 的 key，为了兼容 orchestrator）
        keys = set(self._skill_map.keys())
        for legacy_key, skill_val in self._legacy_mapping.items():
            if skill_val in self._skill_map:
                keys.add(legacy_key)
        return list(keys)

    def values(self):
        return self.cache.values()

    def items(self):
        return self.cache.items()
        
    def get_loaded_agents(self) -> list:
        return list(self.cache.keys())
