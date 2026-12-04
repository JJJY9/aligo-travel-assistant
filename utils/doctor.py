"""
环境自检（doctor）

借鉴 MiQroForge 的 diagnose 脚本思路：一条命令检查项目运行所需的全部前置条件，
便于新环境排障（面试演示、换电脑、CI 之外的手工验证）。

用法：
    python cli.py doctor

检查项：
1. Python 版本
2. 核心依赖与 RAG 可选依赖
3. 大模型配置（API Key / 模型 / 接口地址）
4. 记忆存储后端（默认进程内 + JSON；配置后检查 Redis / PostgreSQL 连通性）
5. 本地嵌入模型文件完整性（modules.json 等元数据缺失会导致 SentenceTransformer
   回退 mean pooling 并打印警告）
6. RAG 知识库状态（是否已初始化 / 片段数）
7. LLM 服务连通性（有密钥时）
"""
from __future__ import annotations

import asyncio
import ast
import importlib
import importlib.util
import json
import logging
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR = PROJECT_ROOT / "data" / "models" / "bge-small-zh-v1.5"


def _default_local_model_name() -> str:
    """默认本地模型路径（与 RAG 技能 / 知识库状态同一来源）。"""
    try:
        from utils.embedding_model import DEFAULT_LOCAL_MODEL

        return DEFAULT_LOCAL_MODEL
    except Exception:  # noqa: BLE001 - 旧版本无该常量时回退字面量
        return "data/models/bge-small-zh-v1.5"


def _default_hf_model_name() -> str:
    """默认本地模型缺失时回退的 HuggingFace 模型 ID（与 RAG 技能同口径）。"""
    return "BAAI/" + _default_local_model_name().replace("\\", "/").rsplit("/", 1)[-1]


@dataclass
class CheckResult:
    """单项检查结果。"""

    name: str
    status: str  # ok / warn / fail / skip
    detail: str


def check_python() -> CheckResult:
    """检查 Python 版本（要求 >= 3.10）。"""
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    if sys.version_info >= (3, 10):
        return CheckResult("Python 版本", STATUS_OK, version)
    return CheckResult("Python 版本", STATUS_FAIL, f"{version}（需要 >= 3.10）")


def _dependency_install_command(force: bool = False) -> str:
    """依赖修复命令：源码 checkout 与 wheel 安装给出各自可执行的形式。

    wheel 安装不随包分发 requirements.txt，提示它只会让用户照着报错。
    """
    try:
        from utils.skill_paths import dependency_install_command

        return dependency_install_command(force=force)
    except Exception:  # noqa: BLE001 - 旧版本无该 helper 时沿用源码口径
        if force:
            return "pip install --force-reinstall -r requirements.txt"
        return "pip install -r requirements.txt"


def _milvus_lite_needs_faiss() -> bool:
    """已安装的 milvus-lite 是否要求 faiss。

    3.x（Windows 唯一可用分支）的元数据硬依赖 faiss-cpu；2.x 的合法安装
    不要求 faiss，按平台写死要求会把健康的 Linux 部署误报为 RAG 不可用。
    版本无法解析时按旧行为（要求）处理。
    """
    try:
        import importlib.metadata as metadata

        major = int(str(metadata.version("milvus-lite")).split(".", 1)[0])
    except Exception:  # noqa: BLE001 - 元数据缺失 / 损坏按保守要求
        return True
    return major >= 3


def _check_timezone_data() -> CheckResult:
    """功能探测时区数据库（zoneinfo / tzdata）。

    缺 tzdata 时 ICS 导入的 ``TZID`` 会被静默按浮动时间处理，行程可能
    记错一天；依赖已声明，这里给出可操作的安装提示而不是等用户发现。
    """
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo("UTC")
    except Exception as exc:  # noqa: BLE001 - 缺库本身就是检查结果
        return CheckResult(
            "时区数据",
            STATUS_WARN,
            f"时区数据库不可用（{str(exc)[:80]}）；ICS 导入的 TZID 会按浮动"
            "时间处理（pip install tzdata）",
        )
    return CheckResult("时区数据", STATUS_OK, "zoneinfo / tzdata 可用")


def check_dependencies() -> list[CheckResult]:
    """检查核心依赖、RAG 可选依赖与时区数据。"""
    core = {
        "agentscope": "agentscope",
        "rich": "rich",
        "yaml": "PyYAML",
        "ddgs": "ddgs",
        # Web 组件的硬依赖：装坏时 `python -m webapp.server` 直接 ImportError，
        # doctor 不能再报「核心依赖 ok」
        "fastapi": "fastapi",
        "uvicorn": "uvicorn",
    }
    rag = {
        "pymilvus": "pymilvus",
        "sentence_transformers": "sentence-transformers",
        "milvus_lite": "milvus-lite",
    }

    # find_spec 只能证明「找得到包」，装坏（缺子依赖 / 二进制不匹配）时 import
    # 会失败但 doctor 仍报「已安装」——核心依赖必须实际导入才算可用
    broken_core: list[str] = []
    for mod, pkg in core.items():
        try:
            importlib.import_module(mod)
        except Exception as exc:  # noqa: BLE001 - 断依赖包同样算不可用
            broken_core.append(f"{pkg}（{str(exc)[:60]}）")
    if broken_core:
        core_result = CheckResult(
            "核心依赖",
            STATUS_FAIL,
            "无法导入: "
            + "、".join(broken_core)
            + f"（{_dependency_install_command()}）",
        )
    else:
        core_result = CheckResult(
            "核心依赖",
            STATUS_OK,
            "agentscope / rich / PyYAML / ddgs / fastapi / uvicorn 已安装",
        )

    missing_rag = [pkg for mod, pkg in rag.items() if importlib.util.find_spec(mod) is None]
    if missing_rag:
        rag_result = CheckResult(
            "RAG 依赖",
            STATUS_WARN,
            "缺少: "
            + ", ".join(missing_rag)
            + f"（知识库功能不可用；{_dependency_install_command()}）",
        )
    else:
        # pymilvus / milvus-lite 本身导入只要不到 1 秒，实际 import 才能发现
        # grpc / 原生库版本不匹配这类 find_spec 看不出的损坏；重型子依赖
        # （torch / transformers / scikit-learn / scipy / faiss）仍只做
        # find_spec 级探测，不实际 import（torch 导入要数秒 / 数百 MB，
        # 且 /api/doctor 在线程池里会被反复调用）。
        broken_rag: list[str] = []
        for mod, pkg in rag.items():
            if mod in ("pymilvus", "milvus_lite"):
                try:
                    importlib.import_module(mod)
                except Exception as exc:  # noqa: BLE001 - 断依赖包同样算不可用
                    broken_rag.append(f"{pkg}（{str(exc)[:60]}）")
        sub_deps = {
            # sentence-transformers 6.x 的硬依赖含 scikit-learn / scipy
            # （import 链装载）。注意 find_spec 用模块名 sklearn，包名
            # scikit-learn 即使已安装也找不到。
            "sentence-transformers": (
                "torch",
                "transformers",
                "sklearn",
                "scipy",
            ),
            # faiss 只在已安装的 milvus-lite 3.x 里是硬依赖（见
            # _milvus_lite_needs_faiss），2.x 的合法安装不带也不缺
            "milvus-lite": (
                ("numpy", "faiss") if _milvus_lite_needs_faiss() else ("numpy",)
            ),
        }
        broken_rag.extend(
            f"{pkg}（缺少 {missing}）"
            for pkg, deps in sub_deps.items()
            for missing in [
                dep for dep in deps if importlib.util.find_spec(dep) is None
            ]
        )
        if broken_rag:
            rag_result = CheckResult(
                "RAG 依赖",
                STATUS_WARN,
                "已找到但无法加载: "
                + "、".join(broken_rag)
                + f"（RAG 功能不可用；{_dependency_install_command(force=True)}）",
            )
        else:
            probed = "torch / transformers / scikit-learn / scipy / numpy"
            if _milvus_lite_needs_faiss():
                probed += " / faiss"
            rag_result = CheckResult(
                "RAG 依赖",
                STATUS_OK,
                "pymilvus / sentence-transformers / milvus-lite 已找到"
                f"（子依赖 {probed} 探测通过）",
            )

    return [core_result, rag_result, _check_timezone_data()]


def _redact_secret(text: object) -> str:
    """遮蔽连接串里的密码。

    psycopg / redis 的异常会回显完整 DSN，doctor 输出常被粘贴到工单或
    聊天里，凭据不能跟着带出去。覆盖 URI、缺 scheme 的 user:pass@ 粘贴
    与 password= 关键字形态（见 utils.log_redact）。
    """
    from utils.log_redact import redact_secret

    return redact_secret(text)


def _config_local_file_mode() -> int | None:
    """实际加载的 ``config_local.py`` 的 POSIX 权限位；读不到返回 None。

    ``config.py`` 只从当前工作目录读取该文件；源码形态会执行其内容
    （``from config_local import API_KEY``），因此组 / 其他用户可写时
    不仅是密钥泄露，还可能被注入代码。
    """
    module = sys.modules.get("config_local")
    file_path = getattr(module, "__file__", None) if module is not None else None
    path = Path(file_path) if file_path else Path.cwd() / "config_local.py"
    try:
        return stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return None


def check_config() -> CheckResult:
    """检查大模型配置（API Key 是否就绪）。"""
    from config import LLM_CONFIG

    api_key = LLM_CONFIG["api_key"]
    model_name = LLM_CONFIG["model_name"]
    base_url = LLM_CONFIG["base_url"]
    if api_key:
        # 空 / 纯空白（含仅 BOM）的环境变量在 config 里会回退
        # config_local.py：按与 config 完全相同的口径（去 BOM、成对引号后
        # strip）判断来源，避免「空格 + BOM」「成对引号空值」这类值两边
        # 结论不一致
        from utils.paths import clean_env_path

        env_key = clean_env_path("LLM_API_KEY")
        source = "环境变量" if env_key else "config_local.py"
        # 含空白的 base_url 无法用通用正则安全脱敏（空白是 token 边界，
        # 跨空白规则会吞掉 Connection refused 等排障关键词）：整段隐藏，
        # 防止未编码密码原样回显到 /api/doctor 与工单
        shown_url = (
            "<已隐藏：base_url 含空白字符，密码请做百分号编码>"
            if any(ch.isspace() for ch in str(base_url))
            else _redact_secret(base_url)
        )
        status = STATUS_OK
        detail = f"{model_name} @ {shown_url}（密钥来自 {source}）"
        if not env_key and os.name == "posix":
            # 只读提示，不自动改权限：用户可能有意共享该文件
            file_mode = _config_local_file_mode()
            if file_mode is not None and file_mode & 0o077:
                status = STATUS_WARN
                detail += (
                    f"；config_local.py 权限为 0{file_mode:o}，同机其他用户"
                    "可读（含 LLM API Key），建议 chmod 600 config_local.py"
                )
                if file_mode & 0o022:
                    detail += (
                        "；组/其他用户可写，源码形态会执行该文件（可注入代码）"
                    )
        return CheckResult("大模型配置", status, detail)
    return CheckResult(
        "大模型配置",
        STATUS_FAIL,
        "未配置 API Key：设置环境变量 LLM_API_KEY，或创建 config_local.py（API_KEY = \"sk-...\"）",
    )


def check_storage() -> CheckResult:
    """检查记忆存储：报告实际生效的后端，并测试配置后端的连通性。"""
    from config import STORAGE_CONFIG
    from context.storage import describe_backends

    redis_url = STORAGE_CONFIG.get("redis_url") or ""
    dsn = STORAGE_CONFIG.get("postgres_dsn") or ""
    # describe_backends 与应用启动时走同一套选择 / 冷却逻辑，报告才和实际一致
    backends = describe_backends()
    parts: list[str] = []
    failures: list[str] = []

    if backends["short_term"] == "redis":
        if backends.get("short_term_degraded"):
            failures.append(
                "Redis 运行中故障：短期记忆已暂时回退进程内（60 秒后自动重试）"
            )
        else:
            try:
                import redis

                client = redis.Redis.from_url(
                    redis_url, socket_connect_timeout=1.5, socket_timeout=1.5
                )
                client.ping()
                parts.append("短期记忆 · Redis 可用")
            except Exception as exc:  # noqa: BLE001 - 连通性检查失败属于检查结果
                failures.append(f"Redis 不可用：{_redact_secret(exc)[:120]}")
    else:
        parts.append("短期记忆 · 进程内")
        if redis_url:
            failures.append("Redis 已配置但当前不可用（已回退进程内）")

    if backends["long_term"] == "postgres":
        try:
            # 只读连通性探测：构造 PostgresLongTermMemory 会执行建表 / 建
            # 索引 DDL 并抢 advisory lock（doctor 不该改目标库，只读账号也
            # 应能通过自检）。这里只做一次 SELECT，表结构缺失只提示、
            # 由应用首次使用时自动创建。
            import psycopg

            conn = psycopg.connect(
                dsn,
                connect_timeout=3,
                options="-c statement_timeout=3000",
            )
            try:
                with conn.cursor() as cursor:
                    cursor.execute("SELECT to_regclass('aligo_trips')")
                    row = cursor.fetchone()
            finally:
                conn.close()
            schema_ready = bool(row and row[0] is not None)
            parts.append(
                "长期记忆 · PostgreSQL 可用"
                + ("" if schema_ready else "（表结构尚未创建，首次使用时自动建表）")
            )
        except Exception as exc:  # noqa: BLE001 - 连通性检查失败属于检查结果
            failures.append(f"PostgreSQL 不可用：{_redact_secret(exc)[:120]}")
    else:
        parts.append("长期记忆 · JSON 文件")
        if dsn:
            failures.append("PostgreSQL 已配置但当前不可用（已回退 JSON）")

    if failures:
        return CheckResult("记忆存储", STATUS_WARN, "；".join(parts + failures))
    return CheckResult("记忆存储", STATUS_OK, "；".join(parts))


def _skill_md_problem(script_path: Path) -> str | None:
    """校验技能的 SKILL.md；有问题返回原因，正常返回 None。

    SkillLoader.load_skills 会静默跳过缺文件 / frontmatter 无效的技能，
    意图提示里就看不到它们（模型无法按名调度）；doctor 只数 agent.py
    会给出「技能目录 ok」的假象，这里按同一解析口径补上校验。读取复用
    ``read_skill_md_prefix`` 的有界前缀：frontmatter 超过 256KiB 未闭合
    时 loader 会跳过，doctor 不能把它算作可调度（假绿）。
    """
    skill_md = script_path.parent.parent / "SKILL.md"
    if not skill_md.is_file():
        return "缺少 SKILL.md"
    from utils.skill_loader import _frontmatter_bounds, read_skill_md_prefix

    try:
        text, truncated = read_skill_md_prefix(str(skill_md))
    except (OSError, UnicodeDecodeError) as exc:
        return f"SKILL.md 无法读取（{str(exc)[:60]}）"

    bounds = _frontmatter_bounds(text)
    if bounds is None:
        if truncated and text.startswith("---"):
            # 与 SkillLoader 同口径：前缀窗口内没有闭合围栏 → 跳过该技能
            return (
                "SKILL.md frontmatter 未在 256KiB 内闭合"
                "（SkillLoader 会跳过该技能）"
            )
        return "SKILL.md 缺少 frontmatter"
    yaml_text = text[bounds[0]:bounds[1]].strip()
    if not yaml_text:
        return "SKILL.md frontmatter 为空"
    try:
        import yaml

        data = yaml.safe_load(yaml_text)
    except Exception:  # noqa: BLE001 - 解析失败本身就是检查结果
        return "SKILL.md frontmatter 不是合法 YAML"
    if not isinstance(data, dict) or not data:
        # 空映射 / 非映射在 SkillLoader 里同样是 falsy，会被静默跳过
        return "SKILL.md frontmatter 不是有效映射"
    return None


def _skill_md_name(script_path: Path) -> str:
    """技能在意图提示中的名字：SKILL.md frontmatter name，缺失退回目录名。

    读取与 SkillLoader 同一有界前缀口径：frontmatter 超窗未闭合时 loader
    根本不登记该技能，重名 / 遮蔽诊断按目录名处理，不整文件读入内存。
    """
    skill_dir = script_path.parent.parent
    fallback = skill_dir.name
    skill_md = skill_dir / "SKILL.md"
    from utils.skill_loader import (
        _frontmatter_bounds,
        normalize_skill_name,
        read_skill_md_prefix,
    )

    try:
        text, _truncated = read_skill_md_prefix(str(skill_md))
    except (OSError, UnicodeDecodeError):
        return fallback

    bounds = _frontmatter_bounds(text)
    if bounds is None:
        return fallback
    try:
        import yaml

        data = yaml.safe_load(text[bounds[0]:bounds[1]])
    except Exception:  # noqa: BLE001 - 解析失败按目录名处理
        return fallback
    if isinstance(data, dict):
        name = data.get("name")
        if isinstance(name, str):
            # 与 SkillLoader 解析入口同一归一：清单键、注册器别名与
            # doctor 的重名诊断必须看同一个字符串
            normalized = normalize_skill_name(name)
            if normalized:
                return normalized
    return fallback


_AGENT_BASE_NAMES = ("AgentBase", "SimplePromptSkill")
_AST_READ_CAP = 262144
_AST_MAX_DEPTH = 3


def _is_type_checking(test: ast.expr) -> bool:
    """``if TYPE_CHECKING:`` / ``if typing.TYPE_CHECKING:`` 分支判定。"""
    if isinstance(test, ast.Name):
        return test.id == "TYPE_CHECKING"
    if isinstance(test, ast.Attribute):
        return test.attr == "TYPE_CHECKING"
    return False


def _module_level_items(
    tree: ast.Module,
) -> tuple[list[ast.ClassDef], list[ast.stmt]]:
    """模块级（运行期会执行）的类定义与其它语句。

    LazyAgentRegistry 只认模块命名空间里的类：函数内嵌套类、``if
    TYPE_CHECKING`` 分支不会存在，不能算「可调度」；``if`` / ``try`` /
    ``with`` 等复合语句的执行体会进入模块命名空间，需要递归收集。
    """
    classes: list[ast.ClassDef] = []
    statements: list[ast.stmt] = []

    def _walk(body: list[ast.stmt]) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                classes.append(stmt)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                # 函数体里的类不会出现在模块命名空间
                continue
            elif isinstance(stmt, ast.If):
                if _is_type_checking(stmt.test):
                    # if TYPE_CHECKING 分支运行期不执行；else 分支会执行
                    _walk(stmt.orelse)
                else:
                    _walk(stmt.body)
                    _walk(stmt.orelse)
            elif isinstance(stmt, ast.Try):
                _walk(stmt.body)
                for handler in stmt.handlers:
                    _walk(handler.body)
                _walk(stmt.orelse)
                _walk(stmt.finalbody)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                _walk(stmt.body)
            else:
                statements.append(stmt)

    _walk(tree.body)
    return classes, statements


def _base_name(expr: ast.expr, aliases: dict[str, str]) -> str:
    if isinstance(expr, ast.Name):
        return aliases.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _collect_aliases(
    tree: ast.Module, statements: list[ast.stmt]
) -> dict[str, str]:
    """本地名 → 原始类名：import 别名 + 模块级赋值别名（迭代到稳定）。

    兼容 ``from agentscope.agent import AgentBase as Base`` 与
    ``Base = AgentBase`` / ``Sub = Base`` 这类模块级赋值：运行期两者都
    是同一个类，静态判定必须同口径。
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                tail = alias.name.rsplit(".", 1)[-1]
                aliases[alias.asname or tail] = tail
    assignments: dict[str, str] = {}
    for stmt in statements:
        target = value = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            target, value = stmt.target, stmt.value
        if isinstance(target, ast.Name) and isinstance(
            value, (ast.Name, ast.Attribute)
        ):
            assignments[target.id] = _base_name(value, aliases)
    for _ in range(5):
        changed = False
        for local, base in assignments.items():
            resolved = aliases.get(base, base)
            if aliases.get(local) != resolved:
                aliases[local] = resolved
                changed = True
        if not changed:
            break
    return aliases


def _module_agent_subclass(
    tree: ast.Module,
    script_path: Path,
    *,
    depth: int = 0,
    visited: set[Path] | None = None,
) -> bool:
    """模块（含经同目录辅助模块间接）是否定义了 AgentBase 子类。

    运行期 LazyAgentRegistry 用 ``issubclass`` 判定，接受任意间接继承
    （如 agent.py ``from base import LocalBase``、base.py 再继承
    AgentBase）。这里只解析同目录单段模块名的 AST，不 import / 不执行；
    深度、读取大小与 visited 集合都有界，损坏 / 成环的模块按未解析处理。
    """
    if visited is None:
        visited = set()
    try:
        key = script_path.resolve()
    except OSError:
        key = script_path
    if key in visited or depth > _AST_MAX_DEPTH:
        return False
    visited.add(key)
    classes, statements = _module_level_items(tree)
    if not classes:
        return False
    aliases = _collect_aliases(tree, statements)
    class_bases: dict[str, list[str]] = {}
    for cls in classes:
        bases = [_base_name(base, aliases) for base in cls.bases]
        class_bases[cls.name] = bases
        if any(name in _AGENT_BASE_NAMES for name in bases):
            return True
    # 本地名 → 同目录辅助模块（仅单段模块名，不跟随安装在 site-packages
    # 的第三方模块）
    imported_modules: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module
            and "." not in node.module
        ):
            for alias in node.names:
                if alias.name == "*":
                    continue
                imported_modules[alias.asname or alias.name] = node.module
    for bases in class_bases.values():
        for base in bases:
            module = imported_modules.get(base)
            if not module:
                continue
            sibling = script_path.parent / f"{module}.py"
            try:
                source = sibling.read_bytes()[:_AST_READ_CAP]
                sibling_tree = ast.parse(source, filename=str(sibling))
            except (OSError, SyntaxError, ValueError):
                continue
            if _module_agent_subclass(
                sibling_tree, sibling, depth=depth + 1, visited=visited
            ):
                return True
    return False


def _agent_script_problem(script_path: Path) -> str | None:
    """静态校验技能脚本：可编译且定义了运行期必需的 Agent 子类。

    LazyAgentRegistry 会 exec_module 并要求模块命名空间里存在 AgentBase
    子类（含经同目录辅助模块的间接继承）；doctor 只数 ``script/agent.py``
    会让语法错误、空文件、缺少子类的技能通过自检，故障推迟到首次调度。
    这里只做 AST 解析（不执行、不导入重型依赖）。
    残余静态局限：``Base = make_base()`` 这类运行期工厂无法静态得知，
    不判失败（避免修复引入新的假失败）。
    """
    try:
        # 按 bytes 交给 ast.parse：compile 自带 PEP 263 处理（UTF-8 BOM 与
        # ``# -*- coding: gbk -*-`` 声明），与运行期 importlib 源码加载器
        # 同口径；先按 UTF-8 解成 str 会把合法的 GBK+cookie 技能误判为损坏
        source = script_path.read_bytes()
    except OSError as exc:
        return f"agent.py 无法读取（{str(exc)[:60]}）"
    try:
        tree = ast.parse(source, filename=str(script_path))
    except SyntaxError as exc:
        # 编码声明错误（无行号）不拼「第 None 行」
        where = f"，第 {exc.lineno} 行" if exc.lineno else ""
        return f"agent.py 语法错误（{exc.msg}{where}）"
    classes, _statements = _module_level_items(tree)
    if not classes:
        return "agent.py 未定义任何类（缺少 AgentBase 子类）"
    if _module_agent_subclass(tree, script_path):
        return None
    return "agent.py 未找到 AgentBase / SimplePromptSkill 子类"


def skill_loadable_count(scripts: dict[str, Path] | None = None) -> int:
    """可调度技能数：SKILL.md 与 agent.py 都通过静态校验的技能。

    ``check_skills`` 与 Web /api/health、Prometheus 指标共用同一口径：
    只数 ``script/agent.py`` 存在会把「全部技能损坏」误报为健康。
    """
    if scripts is None:
        from utils.skill_paths import resolve_skills_root, skill_scripts

        scripts = skill_scripts(resolve_skills_root())
    loadable = 0
    for name in scripts:
        script_path = Path(scripts[name])
        if _skill_md_problem(script_path) or _agent_script_problem(script_path):
            continue
        loadable += 1
    return loadable


def check_skills() -> CheckResult:
    """检查技能目录：源码运行 / wheel 安装后都应能发现技能脚本。"""
    from utils.skill_paths import resolve_skills_root, skill_scripts

    root = resolve_skills_root()
    scripts = skill_scripts(root)
    if scripts:
        # PyYAML 等核心依赖缺失时 utils.skill_loader 无法导入：诊断命令
        # 必须如实报告而不是以 traceback 退出（doctor/skills 是唯一可达的
        # 诊断入口，Web 进程此时根本起不来）
        try:
            from utils.skill_loader import reserved_name_forms, skill_name_forms
        except Exception as exc:  # noqa: BLE001 - 导入失败本身就是检查结果
            return CheckResult(
                "技能目录",
                STATUS_FAIL,
                "无法加载技能解析器"
                f"（{type(exc).__name__}: {_redact_secret(str(exc))[:120]}）；"
                f"请安装核心依赖：{_dependency_install_command()}",
            )
        # 两类问题的后果不同：SKILL.md 缺失 / frontmatter 非法会让技能根本
        # 不被登记（意图提示里看不到）；agent.py 有问题时 SKILL.md 仍合
        # 法、技能照常被宣传，只是首次调度必然失败——不能套同一句“不会
        # 出现在意图提示中”，否则误导排障方向。
        md_problems: list[str] = []
        agent_problems: list[str] = []
        loadable = 0
        for name in sorted(scripts):
            script_path = Path(scripts[name])
            md_problem = _skill_md_problem(script_path)
            agent_problem = _agent_script_problem(script_path)
            if md_problem:
                md_problems.append(f"{name}（{md_problem}）")
            elif agent_problem:
                agent_problems.append(f"{name}（{agent_problem}）")
            if not md_problem and not agent_problem:
                loadable += 1
        # frontmatter name 是 SkillLoader 的字典键：两个技能写同名时后
        # 加载者覆盖前者，其中一个永远不会出现在意图提示里，doctor 必须
        # 报出来（目录名不同名也一样）。分组按加载器实际宣传的最终名：
        # frontmatter name 撞上其它目录名 / 旧标准名时 loader 会退回目录
        # 名宣传，这类技能不应再触发「同名只剩一个」的假重名告警。
        try:
            all_dirs = sorted(
                entry.name for entry in root.iterdir() if entry.is_dir()
            )
        except OSError:
            all_dirs = sorted(scripts)
        reserved = reserved_name_forms(all_dirs)
        name_owners: dict[str, list[str]] = {}
        shadowed: list[str] = []
        for directory in sorted(scripts):
            skill_name = _skill_md_name(Path(scripts[directory]))
            advertised = skill_name
            if skill_name != directory:
                for form in skill_name_forms(skill_name):
                    owner = reserved.get(form)
                    if owner is not None and owner != directory:
                        advertised = directory
                        shadowed.append(
                            f"{directory}（frontmatter name {skill_name} 被 "
                            f"{owner} 遮蔽，按目录名宣传）"
                        )
                        break
            name_owners.setdefault(advertised, []).append(directory)
        duplicates = {
            skill_name: dirs
            for skill_name, dirs in name_owners.items()
            if len(dirs) > 1
        }
        details: list[str] = []
        if md_problems:
            details.append(
                "、".join(md_problems)
                + "：这些技能不会出现在意图提示中，模型可能无法调度"
            )
        if agent_problems:
            details.append(
                "、".join(agent_problems)
                + "：这些技能仍会出现在意图提示中，首次调度会失败"
                "（语法错误 / 缺少 AgentBase 子类）"
            )
        if duplicates:
            details.append(
                "frontmatter name 重复："
                + "、".join(
                    f"{skill_name}（{', '.join(dirs)}）"
                    for skill_name, dirs in sorted(duplicates.items())
                )
                + "：同名技能只保留一个，其余目录的同名技能被遮蔽"
            )
        if shadowed:
            details.append(
                "frontmatter name 与其它技能目录/标准名冲突："
                + "、".join(shadowed)
                + "：按目录名宣传，避免清单描述与执行技能不一致"
            )
        if loadable == 0:
            # 与「目录下没有脚本」同口径：全部损坏 = 没有可调度技能，
            # 门禁（cli.py doctor --json | jq '.status == "ok"'）必须失败
            return CheckResult(
                "技能目录",
                STATUS_FAIL,
                f"{len(scripts)} 个技能全部损坏，无可调度技能（{root}）；"
                + "；".join(details),
            )
        if details:
            return CheckResult(
                "技能目录",
                STATUS_WARN,
                f"{len(scripts)} 个技能（{root}，{loadable} 个可调度）；"
                + "；".join(details),
            )
        return CheckResult("技能目录", STATUS_OK, f"{len(scripts)} 个技能（{root}）")
    if not root.is_dir():
        return CheckResult(
            "技能目录",
            STATUS_FAIL,
            f"未找到 {root}；请检查安装，或用 ALIGO_SKILLS_DIR 指定技能目录",
        )
    return CheckResult(
        "技能目录",
        STATUS_FAIL,
        f"{root} 下没有可加载的技能（缺少 */script/agent.py）；"
        "若设置了 ALIGO_SKILLS_DIR，请确认它指向包含 */script/agent.py 的目录",
    )


def _versions_equal(left: str, right: str) -> bool:
    """按 PEP 440 规范化比较版本：1.6.0-rc1 与 1.6.0rc1 视为同一版本。

    版本号本身不是合法 PEP 440（如带后缀的自定义字符串）时退回严格字符串
    比较，避免规范化异常把「一致的版本」误报成不一致。
    """
    if left == right:
        return True
    try:
        from packaging.version import Version

        return Version(left) == Version(right)
    except Exception:  # noqa: BLE001 - 非法版本号退回字符串比较
        return False


def check_version_consistency() -> CheckResult:
    """检查 pyproject/安装元数据、静态资源版本与 ``APP_VERSION`` 是否一致。"""
    from utils.version import APP_VERSION

    problems: list[str] = []
    checked: list[str] = []

    pyproject = PROJECT_ROOT / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"无法读取 pyproject.toml：{exc}")
        else:
            match = re.search(r'^version\s*=\s*"([^"]+)"', text, re.MULTILINE)
            if match:
                checked.append("pyproject")
                if not _versions_equal(match.group(1), APP_VERSION):
                    problems.append(f"pyproject.toml 为 {match.group(1)}")
            else:
                problems.append("pyproject.toml 中未找到 version")
    # 已安装元数据在两种形态下都要检查：wheel 安装没有源码 pyproject.toml；
    # 更常见的混合形态是 venv 里装过旧 wheel 后又从 main 源码运行——控制台
    # 脚本（aligo / aligo-web）仍执行 site-packages 中的旧代码与旧数据目录，
    # 源码与安装产物的版本漂移不能静默。
    try:
        from importlib.metadata import PackageNotFoundError, version

        installed = version("aligo-travel-assistant")
    except PackageNotFoundError:
        installed = None
    except Exception:  # noqa: BLE001 - 元数据损坏时按未安装处理
        installed = None
    if installed:
        checked.append("wheel 元数据")
        if not _versions_equal(installed, APP_VERSION):
            problems.append(f"已安装 wheel 元数据为 {installed}")

    index_html = PROJECT_ROOT / "webapp" / "static" / "index.html"
    if index_html.is_file():
        try:
            html = index_html.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"无法读取 index.html：{exc}")
        else:
            versions = set(re.findall(r"\?v=([0-9][0-9A-Za-z.\-]*)", html))
            if versions:
                checked.append("静态资源")
                mismatched = sorted(
                    version
                    for version in versions
                    if not _versions_equal(version, APP_VERSION)
                )
                if mismatched:
                    problems.append(f"index.html 静态资源为 {', '.join(mismatched)}")
            else:
                problems.append("index.html 未找到 ?v= 静态资源版本")
    elif checked:
        # 有其它版本来源可核对（pyproject / wheel 元数据）却缺静态外壳：
        # 部署漏拷 webapp/static 时 Web 端整体不可用（/ 返回 503），
        # 不能报「版本一致」把问题掩盖过去
        problems.append("webapp/static/index.html 缺失（Web 前端不可用）")

    if problems:
        return CheckResult(
            "版本一致性",
            STATUS_WARN,
            f"utils/version.py 为 {APP_VERSION}；" + "；".join(problems),
        )
    if not checked:
        return CheckResult(
            "版本一致性", STATUS_SKIP, "未找到 pyproject.toml / 安装元数据 / 静态资源版本，跳过"
        )
    return CheckResult(
        "版本一致性",
        STATUS_OK,
        f"{APP_VERSION}（{' / '.join(checked)} 一致）",
    )


def _default_model_dir() -> Path:
    """嵌入模型目录（与 RAG 技能、知识库状态接口同一解析口径）。

    解析逻辑已抽到 ``utils.embedding_model.default_embedding_model_dir``：
    知识库状态接口在冷进程里也要按同一目录推断配置维度，两处各自维护
    锚点会让 doctor 告警与面板健康状态分裂。
    """
    from utils.embedding_model import default_embedding_model_dir

    return default_embedding_model_dir()


_HF_MODEL_ID_RE = re.compile(r"^[\w.-]+/[\w.-]+$")

_WEIGHT_FILES = ("model.safetensors", "pytorch_model.bin")
_SHARD_INDEXES = ("model.safetensors.index.json", "pytorch_model.bin.index.json")


def _has_content(path: Path) -> bool:
    """文件存在且非空：0 字节常见于下载 / 复制中断或磁盘写满。"""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def _sharded_weights_state(model_path: Path) -> tuple[bool, str | None]:
    """分片权重索引状态：``(是否存在索引, 问题描述或 None)``。

    SentenceTransformer / HF 导出的分片模型没有单文件权重，只有
    ``*.index.json`` + 多个分片文件；旧判定把这类健康模型报成「缺少
    关键文件」并让 doctor 以失败退出。
    """
    for index_name in _SHARD_INDEXES:
        index_path = model_path / index_name
        if not index_path.is_file():
            continue
        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return True, f"{index_name} 无法解析（下载可能不完整）"
        weight_map = data.get("weight_map") if isinstance(data, dict) else None
        if not isinstance(weight_map, dict) or not weight_map:
            return True, f"{index_name} 缺少 weight_map"
        shards: list[str] = []
        for value in weight_map.values():
            name = str(value or "").strip()
            if name and name not in shards:
                shards.append(name)
        # 分片名必须落在模型目录内：索引引用上级/绝对路径时不能跟随
        if any("/" in name or "\\" in name for name in shards):
            return True, f"{index_name} 的分片名包含路径分隔符"
        broken = sorted(name for name in shards if not _has_content(model_path / name))
        if broken:
            return True, "缺少或为空的分片权重: " + ", ".join(broken[:5])
        return True, None
    return False, None


def check_model_files(model_dir: Path | str | None = None) -> CheckResult:
    """检查本地嵌入模型文件完整性。"""
    configured = ""
    try:
        from config import RAG_CONFIG

        configured = str(RAG_CONFIG.get("embedding_model") or "")
    except Exception:  # noqa: BLE001 - 配置缺失按默认目录处理
        configured = ""
    model_path = Path(model_dir) if model_dir else _default_model_dir()
    if (
        model_dir is None
        and configured
        and not model_path.exists()
        and configured.count("/") == 1
        and not configured.startswith((".", "/"))
        and _HF_MODEL_ID_RE.match(configured)
    ):
        # RAG 技能支持 HuggingFace 模型 ID：本地无缓存是首次下载，不是缺文件
        return CheckResult(
            "嵌入模型文件",
            STATUS_OK,
            f"使用 HuggingFace 模型 {configured}（本地无缓存时首次运行自动下载）",
        )
    # 权重 / 分词器有多种合法形态：SentenceTransformer 可加载
    # pytorch_model.bin，慢分词器模型可能只有 vocab.txt / spiece.model，
    # 硬编码 safetensors + tokenizer.json 会把可用的模型误报为缺失；
    # 分片权重（*.index.json + 多个 shard）同样合法，单独校验。
    required_groups = (
        ("config.json",),
        _WEIGHT_FILES,
        (
            "tokenizer.json",
            "vocab.txt",
            "spiece.model",
            "sentencepiece.bpe.model",
            "tokenizer.model",
        ),
    )
    # mean pooling 回退警告只由 sentence-transformers 的元数据缺失引起；
    # vocab.txt 不在推荐列表：fast tokenizer（tokenizer.json）模型本就不需要它，
    # required_groups 也已按多种等价形态判定分词器满足
    recommended = ["modules.json", "1_Pooling/config.json"]

    if not model_path.exists():
        # 默认模型缺失时 RAGKnowledgeAgent 会回退同名 HuggingFace 模型
        # （configured_embedding_problem 也显式豁免），断言「RAG 功能不可用」
        # 与真实行为相反；只有显式配置的其它本地路径缺失才是硬失败
        default_missing = False
        if model_dir is None and (
            not configured or configured == _default_local_model_name()
        ):
            default_missing = True
        if default_missing:
            return CheckResult(
                "嵌入模型文件",
                STATUS_WARN,
                f"未下载: {model_path}（将回退同名 HuggingFace 模型 "
                f"{_default_hf_model_name()}，首次使用需联网下载；"
                "离线部署请按 README 下载到该目录）",
            )
        return CheckResult(
            "嵌入模型文件",
            STATUS_WARN,
            f"未下载: {model_path}（RAG 功能不可用；下载方式见 README）",
        )

    missing_required: list[str] = []
    empty_required: list[str] = []
    shard_problem: str | None = None
    for group in required_groups:
        present = [
            model_path / name for name in group if (model_path / name).exists()
        ]
        if present:
            if not any(_has_content(path) for path in present):
                empty_required.append(" / ".join(group))
            continue
        if group == _WEIGHT_FILES:
            found, problem = _sharded_weights_state(model_path)
            if found:
                shard_problem = problem
                continue
        missing_required.append(" / ".join(group))
    if missing_required:
        return CheckResult(
            "嵌入模型文件",
            STATUS_FAIL,
            "缺少关键文件: " + ", ".join(missing_required),
        )
    if empty_required:
        return CheckResult(
            "嵌入模型文件",
            STATUS_FAIL,
            "关键文件为空（下载 / 复制可能中断，请重新下载模型）: "
            + ", ".join(empty_required),
        )
    if shard_problem:
        return CheckResult(
            "嵌入模型文件",
            STATUS_FAIL,
            f"分片权重不完整：{shard_problem}（请重新下载模型）",
        )

    missing_recommended = [
        f for f in recommended if not _has_content(model_path / f)
    ]
    if missing_recommended:
        return CheckResult(
            "嵌入模型文件",
            STATUS_WARN,
            "缺少或为空的 " + ", ".join(missing_recommended)
            + "（可运行，但会出现 mean pooling 回退警告；请从 HuggingFace 下载完整模型仓库文件）",
        )

    return CheckResult("嵌入模型文件", STATUS_OK, str(model_path))


def check_knowledge_base(db_path: Path | str | None = None) -> CheckResult:
    """检查 RAG 知识库是否已初始化（复用 knowledge_status，避免重复实现）。"""
    from utils.knowledge_stats import knowledge_status
    from utils.skill_paths import knowledge_init_command

    # 写锁有界等待：导入进行中时快速返回「正在写入」而不是让探针线程
    # 无限期挂在写锁上（Web /api/doctor 会并发触发本检查）
    status = knowledge_status(db_path, lock_timeout=0.5)
    if not status["available"]:
        reason = str(status.get("reason", "未知原因"))
        if reason == "知识库未初始化":
            return CheckResult(
                "RAG 知识库",
                STATUS_WARN,
                f"未初始化：{knowledge_init_command()}",
            )
        if reason == "集合不存在":
            return CheckResult(
                "RAG 知识库",
                STATUS_WARN,
                f"数据库存在，但缺少知识集合（请重新初始化）：{knowledge_init_command()}",
            )
        return CheckResult("RAG 知识库", STATUS_WARN, f"无法读取知识库: {reason[:120]}")

    count = int(status.get("documents", 0))
    if count <= 0:
        return CheckResult(
            "RAG 知识库",
            STATUS_WARN,
            "知识集合为空（请运行初始化脚本写入内置知识）："
            f"{knowledge_init_command()}",
        )
    if "dimension_mismatch" in status:
        # 该键「存在」本身就是已校验信号：knowledge_stats 只在进程内已加载
        # 嵌入模型与集合维度都已知时写入（False 也写）。键存在且为 False
        # 时直接判 ok，不能再走下面的目录推断——否则暖进程已用实际模型
        # 校验一致，doctor 仍报「尚未下载 / 无法校验」，与 /api/knowledge
        # 的口径相反；键缺失（冷进程 / 独立 CLI）才需要目录推断
        if not status.get("dimension_mismatch"):
            return CheckResult("RAG 知识库", STATUS_OK, f"已初始化，{count} 个知识片段")
        # 换嵌入模型后集合维度与当前模型不一致：检索会静默返回空，比未初始化更隐蔽
        return CheckResult(
            "RAG 知识库",
            STATUS_WARN,
            f"已初始化 {count} 个片段，但集合维度（{status.get('dimension')}）"
            "与当前嵌入模型不一致，请重新初始化知识库",
        )
    collection_dim = status.get("dimension")
    if collection_dim is None:
        # 维度读不到（describe_collection 失败 / 旧客户端）同样不能判 ok：
        # 否则换模型未重建、模型缺失等维度问题在该环境下完全不可见（假绿）
        return CheckResult(
            "RAG 知识库",
            STATUS_WARN,
            f"已初始化 {count} 个片段；无法读取集合维度"
            "（describe_collection 失败或客户端不支持），无法校验向量维度"
            "（换模型未重建时检索会失败）",
        )
    if collection_dim:
        # 全新 CLI 进程没有已加载的嵌入模型（peek 恒为 None）：改读模型
        # 目录的配置推断维度（不加载 torch），换模型后 doctor 不再假绿
        try:
            from utils.embedding_model import configured_model_dimension

            configured_dim = configured_model_dimension(_default_model_dir())
        except Exception:  # noqa: BLE001 - 可选依赖缺失按未知处理
            configured_dim = None
        if configured_dim is not None and configured_dim != int(collection_dim):
            return CheckResult(
                "RAG 知识库",
                STATUS_WARN,
                f"已初始化 {count} 个片段，但集合维度（{collection_dim}）"
                f"与当前嵌入模型配置（{configured_dim}）不一致，请重新初始化知识库",
            )
        if configured_dim is None:
            # 显式配置的本地模型确定不可用（RAG 构造必失败）：与「嵌入
            # 模型文件」检查同口径告警，而非笼统的「无法校验」
            try:
                from utils.embedding_model import configured_embedding_problem

                problem = configured_embedding_problem()
            except Exception:  # noqa: BLE001 - 可选依赖缺失按未知处理
                problem = None
            if problem:
                return CheckResult(
                    "RAG 知识库",
                    STATUS_WARN,
                    f"已初始化 {count} 个片段；{problem}",
                )
            # HuggingFace 模型 ID 未下载到本地缓存时无法推断维度：此时
            # 不能对维度一致性给出 ok（假绿），明确提示未校验
            try:
                from config import RAG_CONFIG

                configured_model = str(
                    RAG_CONFIG.get("embedding_model") or ""
                )
            except Exception:  # noqa: BLE001 - 配置缺失按未知处理
                configured_model = ""
            try:
                local_model_exists = _default_model_dir().exists()
            except Exception:  # noqa: BLE001 - 目录解析失败按未下载处理
                local_model_exists = False
            if (
                configured_model
                and _HF_MODEL_ID_RE.match(configured_model)
                and not local_model_exists
            ):
                return CheckResult(
                    "RAG 知识库",
                    STATUS_WARN,
                    f"已初始化 {count} 个片段；嵌入模型 {configured_model} "
                    "尚未下载到本地缓存，无法校验向量维度"
                    "（首次检索下载后若维度不一致会失败）",
                )
            # 其余无法推断维度的形态（本地路径 / 目录在但缺 1_Pooling/
            # config.json / 目录不存在）同样不能判 ok，否则是假绿
            return CheckResult(
                "RAG 知识库",
                STATUS_WARN,
                f"已初始化 {count} 个片段；无法从嵌入模型目录推断维度"
                "（缺少 1_Pooling/config.json 或模型路径不存在），"
                "无法校验向量维度（首次检索维度不一致会失败）",
            )
    return CheckResult("RAG 知识库", STATUS_OK, f"已初始化，{count} 个知识片段")


async def check_llm_connectivity() -> CheckResult:
    """检查 LLM 服务连通性（未配置密钥时跳过）。"""
    from config import LLM_CONFIG, RESILIENCE_CONFIG
    from utils.llm_resilience import run_health_check

    if not LLM_CONFIG["api_key"]:
        return CheckResult("LLM 连通性", STATUS_SKIP, "未配置 API Key，已跳过")

    ok, message = await run_health_check(
        base_url=LLM_CONFIG["base_url"],
        api_key=LLM_CONFIG["api_key"],
        model_name=LLM_CONFIG["model_name"],
        # 与配置文件同一口径：此前硬编码 10s，RESILIENCE_CONFIG 在这个
        # 调用点被忽略（同键不同行为）
        timeout_sec=float(
            RESILIENCE_CONFIG.get("health_check_timeout_sec", 10.0)
        ),
    )
    if ok:
        return CheckResult("LLM 连通性", STATUS_OK, f"{LLM_CONFIG['model_name']} 可用")
    return CheckResult("LLM 连通性", STATUS_FAIL, _redact_secret(message)[:150])


def probe_data_dir(target: Path | None = None) -> str | None:
    """探测数据根可写；可写返回 ``None``，否则返回脱敏后的原因。

    与 :func:`check_data_dir` 共用同一探测口径（mkdir + 临时文件真实写），
    ``/api/health`` 用它把「ALIGO_DATA_DIR 不可用但监控全绿」变成可见的
    降级状态。失败原因只含脱敏后的路径与异常，不含用户数据。
    """
    import tempfile

    from utils.access_log import _safe_log_text
    from utils.paths import clean_env_path, default_data_root

    probe_target = Path(target) if target is not None else default_data_root() / "memory"
    try:
        probe_target.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=probe_target, prefix=".doctor-", delete=True
        ):
            pass
    except Exception as exc:  # noqa: BLE001 - 可写性检查失败属于检查结果
        # 回显清洗后的生效值（与 default_data_root 同一口径）：原始 env 的
        # BOM / 成对引号 / 换行会让显示值与实际路径不一致，换行还会把
        # 单行日志 / doctor 输出切断
        configured = clean_env_path("ALIGO_DATA_DIR") or "未设置"
        configured = " ".join(_safe_log_text(configured).split())[:200]
        return (
            f"不可写：{probe_target}（ALIGO_DATA_DIR={configured}）："
            f"{_redact_secret(exc)[:120]}"
        )
    return None


def check_data_dir() -> CheckResult:
    """检查运行期数据根可写（长期记忆 / 检查点 / wheel 知识库都在这里）。

    ALIGO_DATA_DIR 指向普通文件 / 无权限目录 / 错误盘符时，所有读写长期
    记忆的 Web 接口统一 503，而 doctor 与 /api/health 此前全绿。mkdir
    成功不代表可写（只读挂载 / ACL），用临时文件做一次真实写探测并自动
    删除。
    """
    from utils.paths import default_data_root, is_source_checkout, package_root

    target = default_data_root() / "memory"
    problem = probe_data_dir(target)
    if problem is not None:
        return CheckResult("数据目录", STATUS_FAIL, problem)
    # v1.6.0 wheel 把长期记忆写在 site-packages/data/memory（安装前缀），
    # 新版本改用用户数据目录：升级后旧账号不会自动迁移，面板与 CLI 静默
    # 为空，重建 venv / 重装还会把安装前缀里的旧数据整体删除。只读提示、
    # 不自动搬移（旧进程可能仍在写旧目录）。
    if not is_source_checkout():
        legacy = package_root() / "data" / "memory"
        try:
            legacy_accounts = {
                entry.name
                for entry in legacy.iterdir()
                if entry.is_file() and entry.name.endswith(".json")
            }
        except OSError:
            legacy_accounts = set()
        if legacy_accounts:
            try:
                current_accounts = {
                    entry.name
                    for entry in target.iterdir()
                    if entry.is_file() and entry.name.endswith(".json")
                }
            except OSError:
                current_accounts = set()
            only_legacy = legacy_accounts - current_accounts
            if only_legacy:
                return CheckResult(
                    "数据目录",
                    STATUS_WARN,
                    f"检测到旧安装目录 {legacy} 中有 {len(only_legacy)} 个"
                    f"账号记忆未被当前数据根 {target} 识别；"
                    "请把这些 JSON 复制到新数据根或设置 ALIGO_DATA_DIR 指向"
                    "旧目录（重建 venv / 重装会删除安装前缀中的旧数据）",
                )
    return CheckResult("数据目录", STATUS_OK, str(target))


def _failed_check(name: str, exc: BaseException) -> CheckResult:
    """单检查异常 → FAIL 结果（异常类型与消息进详情，便于排障）。"""
    return CheckResult(
        name,
        STATUS_FAIL,
        f"检查执行失败（{type(exc).__name__}: {_redact_secret(str(exc))[:120]}）",
    )


def _run_check(name: str, func) -> CheckResult:
    """执行单项检查：异常转为 FAIL 结果，其余检查照常输出。

    诊断命令在依赖损坏 / 配置异常时仍要给出可解析的报告（--json 契约），
    不能以 traceback 结束；异常类型写进详情，回归测试仍可直接调用检查
    函数看到真实失败。
    """
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 - 单检查失败本身就是检查结果
        # 异常文本可能携带 DSN / API Key（详情已按 _redact_secret 处理）：
        # 日志侧同样脱敏，且不传 exc_info 避免 Formatter 重排原始 traceback
        from utils.log_redact import redacted_exc_text

        logger.warning("doctor 检查「%s」失败：%s", name, redacted_exc_text(exc))
        return _failed_check(name, exc)


def run_doctor_offline() -> list[CheckResult]:
    """执行同步检查项（供线程池调用，避免阻塞事件循环）。

    配置了 Redis / PostgreSQL 时，``check_storage`` 仍会做短超时连通性
    探测——本函数名中的 offline 指「不请求 LLM」，不是完全无网络 I/O；
    ``--offline`` 同样只跳过 LLM 连通性检查。

    每项检查单独隔离：任何一项抛异常（典型如缺 PyYAML 时导入技能解析器
    失败）都只把该项标为 fail，其余检查与报告照常输出。
    """
    results: list[CheckResult] = [_run_check("Python 版本", check_python)]
    try:
        results.extend(check_dependencies())
    except Exception as exc:  # noqa: BLE001 - 单检查失败本身就是检查结果
        from utils.log_redact import redacted_exc_text

        logger.warning("doctor 检查「核心依赖」失败：%s", redacted_exc_text(exc))
        results.append(_failed_check("核心依赖", exc))
    results.append(_run_check("大模型配置", check_config))
    results.append(_run_check("版本一致性", check_version_consistency))
    results.append(_run_check("技能目录", check_skills))
    results.append(_run_check("数据目录", check_data_dir))
    results.append(_run_check("记忆存储", check_storage))
    results.append(_run_check("嵌入模型文件", check_model_files))
    results.append(_run_check("RAG 知识库", check_knowledge_base))
    return results


async def run_doctor(
    include_network: bool = True, executor=None
) -> list[CheckResult]:
    """执行全部自检项。

    同步检查（含冷启动打开 Milvus）放到线程池，避免在 Web 事件循环上
    阻塞对话 SSE 与其它接口。

    Args:
        include_network: 是否包含 LLM 连通性检查（测试中可关闭，避免真实请求）
        executor: 可选专用执行器；Web 传独立小池，避免并发自检挤占
            asyncio 默认执行器（对话入口也在用）
    """
    if executor is None:
        results = await asyncio.to_thread(run_doctor_offline)
    else:
        loop = asyncio.get_running_loop()
        results = await loop.run_in_executor(executor, run_doctor_offline)
    if include_network:
        results.append(await check_llm_connectivity())
    else:
        results.append(CheckResult("LLM 连通性", STATUS_SKIP, "已跳过（未请求网络）"))
    return results


def has_failures(results: list[CheckResult]) -> bool:
    """是否存在必须处理的问题（fail）。"""
    return any(r.status == STATUS_FAIL for r in results)


def build_report_table(results: list[CheckResult]):
    """构建自检结果表格（rich.Table）。"""
    from rich.markup import escape
    from rich.table import Table

    from utils.console import strip_display_format_controls

    def _safe(value: object) -> str:
        # 详情常含上游错误原文 / base_url / 本机路径：方括号标记会让整张表
        # 渲染时抛 MarkupError，ESC 序列会直接送达终端；双向 / 零宽格式符
        # 可做视觉欺骗（把一行伪装成另一行），与 CLI 显示层同口径剥除。
        # 显示路径还要单行化：上游多行错误（反代 502 HTML、psycopg 多行
        # FATAL）保留换行会在纯文本回退 / 表格里伪造出额外的状态行
        return escape(" ".join(strip_display_format_controls(value).split()))

    icons = {
        STATUS_OK: ("✓", "green"),
        STATUS_WARN: ("⚠", "yellow"),
        STATUS_FAIL: ("✗", "red"),
        STATUS_SKIP: ("—", "dim"),
    }
    table = Table(title="环境自检 (doctor)", show_header=True, header_style="bold magenta")
    table.add_column("检查项", style="cyan", width=16)
    table.add_column("状态", width=6)
    table.add_column("详情", style="white")

    for result in results:
        icon, color = icons.get(result.status, ("?", "white"))
        table.add_row(_safe(result.name), f"[{color}]{icon}[/{color}]", _safe(result.detail))
    return table


def summarize(results: list[CheckResult]) -> tuple[str, str]:
    """返回结论文本与 rich 样式。"""
    if has_failures(results):
        return "✗ 存在必须处理的问题，请根据上表修复", "red"
    if any(r.status == STATUS_WARN for r in results):
        return "⚠ 环境可用，但存在建议修复的警告", "yellow"
    skipped = sum(1 for r in results if r.status == STATUS_SKIP)
    if skipped:
        # 有跳过项（如 --offline 的 LLM 连通性）时不能说「全部通过」
        return f"✓ 检查通过（{skipped} 项跳过，未验证）", "green"
    return "✓ 环境检查全部通过", "green"
