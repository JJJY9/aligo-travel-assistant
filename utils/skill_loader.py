import logging
import os
from collections import OrderedDict

import yaml

from utils.agent_names import SKILL_AGENT_NAMES
from utils.skill_paths import resolve_skills_root

logger = logging.getLogger(__name__)

# 技能 description / 正文来自可写目录（ALIGO_SKILLS_DIR 支持外部技能包），
# 原样注入会让每轮意图 prompt 或技能调用 prompt 无限膨胀：description 每轮
# 进意图 prompt（单条 500 / 合计 4000，与偏好注入预算同口径），正文进技能
# prompt（单份 20000 字符上限，超出截断并注明）。
MAX_SKILL_DESCRIPTION_CHARS = 500
MAX_SKILL_PROMPT_CHARS = 4000
MAX_SKILL_CONTENT_CHARS = 20000
# 技能 display_name 来自 frontmatter，外部技能包可以写任意长：清单预算
# 只限制 description 时，超长 name 仍能把每轮意图 prompt 撑大
MAX_SKILL_NAME_CHARS = 80
# frontmatter 只读前缀：SKILL.md 正文可以很大（误把数据写进文档 / 恶意
# 技能包），解析元数据与注入正文都不应把整文件读进内存。
MAX_SKILL_FRONTMATTER_CHARS = 262144
# 预算告警按技能目录去重：CLI / Web 都是长期进程，每轮重复刷屏没有价值
_WARNED_BUDGET_DIRS: set[str] = set()
# 结构性诊断（目录不可读 / 缺 SKILL.md / frontmatter 损坏）同样去重：
# Web 每个会话都会新建 SkillLoader，同一损坏技能会按会话数重复刷日志。
# 有界 OrderedDict 防止长期进程里自定义路径无限增长。
_WARNED_DIAGNOSTICS: OrderedDict[tuple[str, str], None] = OrderedDict()
_WARNED_DIAGNOSTICS_MAX = 4096


def _single_line(value: object) -> str:
    """异常文本压成单行：多行 YAML / 读取错误不能破坏逐行日志契约。"""
    return " ".join(str(value).split())


def _warn_once(
    kind: str, target: str, message: str, level: int = logging.WARNING
) -> None:
    """同一 (类别, 路径/技能) 只记一次的结构性告警。"""
    key = (kind, str(target))
    if key in _WARNED_DIAGNOSTICS:
        return
    _WARNED_DIAGNOSTICS[key] = None
    while len(_WARNED_DIAGNOSTICS) > _WARNED_DIAGNOSTICS_MAX:
        _WARNED_DIAGNOSTICS.popitem(last=False)
    logger.log(level, "%s", message)


def normalize_skill_name(value: str) -> str:
    """归一技能名：折叠换行 / 制表等内部空白，并按清单预算截断。

    名称同时是意图清单展示名、SkillLoader 字典键与注册器别名的来源：
    只在展示层截断会让模型按截断名调度时永远「未注册」，块标量
    ``name: |`` 里的换行则会把伪造行注入清单。解析入口统一归一后，所有
    消费方拿到同一个字符串。
    """
    text = " ".join(str(value).split())
    if len(text) > MAX_SKILL_NAME_CHARS:
        return text[: MAX_SKILL_NAME_CHARS - 1] + "…"
    return text


def skill_name_forms(name: str) -> set[str]:
    """名称的解析等价形态：casefold，以及连字符 ↔ 下划线互换。

    LazyAgentRegistry 解析时按这两种形态匹配，撞名判定必须同口径。
    """
    lowered = str(name or "").strip().casefold()
    if not lowered:
        return set()
    swapped = (
        lowered.replace("_", "-")
        if "_" in lowered
        else lowered.replace("-", "_")
    )
    return {lowered, swapped}


def reserved_name_forms(directory_names: list[str]) -> dict[str, str]:
    """保留名形态 → 所有者：目录名优先，其次存在的旧标准名。

    注册器先按目录名（含大小写 / 连字符变体）解析、后查 frontmatter
    别名；旧标准名（itinerary_planning 等）只在对应技能目录存在时才会
    命中。frontmatter name 撞上这些形态时，宣传它会让「清单描述来自 A、
    执行落到 B」。
    """
    reserved: dict[str, str] = {}
    for directory in directory_names:
        for form in skill_name_forms(directory):
            reserved.setdefault(form, directory)
    present = {str(name).strip().casefold() for name in directory_names}
    for directory, standard in SKILL_AGENT_NAMES.items():
        if directory.casefold() not in present:
            continue
        for form in skill_name_forms(standard):
            reserved.setdefault(form, standard)
    if "preference" in present:
        for form in skill_name_forms("preference"):
            reserved.setdefault(form, "preference")
    return reserved


def _frontmatter_bounds(content: str) -> tuple[int, int] | None:
    """定位 markdown frontmatter 的 YAML 区间；没有 frontmatter 时返回 None。

    结束标记必须是独立的一行 ``---``（允许行尾空白）：描述值里出现
    ``---`` 时，裸 ``find('---', 3)`` 会在这里提前截断，把残余 frontmatter
    混进技能正文。
    """
    if not content.startswith("---"):
        return None
    first_newline = content.find("\n")
    if first_newline < 0:
        return None
    # 开头围栏必须精确为 `---`（允许行尾空白 / CR）：`----` / `---foo`
    # 这类行是普通正文（如 4 连横线的分隔线），当成围栏会把后面直到某个
    # 独立 --- 行的正文误解析成 frontmatter，登记伪技能并截断注入正文
    if content[:first_newline].rstrip() != "---":
        return None
    yaml_start = first_newline + 1
    index = yaml_start
    while index <= len(content):
        newline = content.find("\n", index)
        line = content[index:] if newline < 0 else content[index:newline]
        # 结束标记必须顶格（只允许行尾空白 / CR）：缩进的 `  ---` 是 YAML
        # 块标量内的内容，按 strip() 判断会提前截断 frontmatter
        if line.rstrip() == "---":
            return yaml_start, index
        if newline < 0:
            return None
        index = newline + 1
    return None


def read_skill_md_prefix(file_path: str) -> tuple[str, bool]:
    """有界读取 SKILL.md 的 frontmatter 前缀，返回 ``(content, truncated)``。

    content 最多 ``MAX_SKILL_FRONTMATTER_CHARS`` 个字符；读到上限时丢弃
    可能被截断的末行（``----`` / ``---x`` 截成 ``---`` 会被误判成结束
    围栏）。SkillLoader 与 doctor 的静态校验共用这一读取口径：超大正文
    不会整文件读入内存，也不会出现「doctor 判合法、loader 静默跳过」。
    """
    # utf-8-sig：带 BOM 的 SKILL.md 此前 content.startswith('---')
    # 失败而被静默跳过
    with open(file_path, 'r', encoding='utf-8-sig') as f:
        # frontmatter 只可能在文件开头：有界读取，超大正文不再整读
        content = f.read(MAX_SKILL_FRONTMATTER_CHARS)
    truncated = len(content) >= MAX_SKILL_FRONTMATTER_CHARS
    if truncated:
        # 丢掉可能被截断的末行：`----` / `---x` 截成 `---` 会被
        # 误判成结束围栏
        cut = content.rfind("\n")
        content = content[: cut + 1] if cut >= 0 else ""
    return content, truncated


def _strip_frontmatter(content: str) -> str:
    """去掉 frontmatter，返回技能正文（没有 frontmatter 时原样返回）。"""
    bounds = _frontmatter_bounds(content)
    if bounds is None:
        return content.strip()
    closing_start = bounds[1]
    newline = content.find("\n", closing_start)
    if newline < 0:
        return ""
    return content[newline + 1:].strip()


class SkillLoader:
    """加载 .claude/skills 下的技能描述"""

    def __init__(self, skills_dir: str | None = None, dispatchable_only: bool = False):
        # 默认按源码 / 环境变量 / wheel 安装位置解析；显式传入时以传入为准
        if skills_dir:
            current_file_path = os.path.abspath(__file__)
            project_root = os.path.dirname(os.path.dirname(current_file_path))
            self.skills_dir = os.path.join(project_root, skills_dir)
        else:
            self.skills_dir = str(resolve_skills_root())
        # 只列出可被 LazyAgentRegistry 真正调度的技能（含 script/agent.py）：
        # 意图 prompt 若宣传纯文档技能，模型调度时会永远「未注册」
        self.dispatchable_only = dispatchable_only
        self.skills: dict[str, dict] = {}
        # key → 技能目录名 / SKILL.md 路径：宣传（load_skills）与注入
        # （get_skill_content）必须解析到同一份文件，否则重名技能会出现
        # 「宣传 B、注入 A」
        self._skill_dirs: dict[str, str] = {}
        self._skill_md_paths: dict[str, str] = {}
        
    def load_skills(self) -> dict[str, dict]:
        """
        读取所有 SKILL.md 文件并解析 frontmatter
        返回格式: { "skill-name": { "name": "...", "description": "..." } }
        """
        if not os.path.exists(self.skills_dir):
            _warn_once(
                "missing_dir",
                self.skills_dir,
                f"Warning: Skills directory {self.skills_dir} not found.",
            )
            return {}

        try:
            entries = os.listdir(self.skills_dir)
        except OSError as exc:
            # 目录不可读（权限 / 磁盘故障）：技能清单为空而不是抛 PermissionError
            _warn_once(
                "listdir",
                self.skills_dir,
                f"Warning: cannot list skills directory {self.skills_dir}: "
                f"{_single_line(exc)}",
            )
            return {}

        # 全量重扫：先清空上次结果，保证重复调用幂等（否则每一步都会把
        # 自己上次登记的名字当成目录间重名反复告警）
        self.skills = {}
        self._skill_dirs = {}
        self._skill_md_paths = {}

        directory_names = [
            entry
            for entry in entries
            if os.path.isdir(os.path.join(self.skills_dir, entry))
        ]
        # 保留名必须在遍历前一次性构造：排序遍历时「撞名的目录」可能排在
        # 当前技能之后（custom-mem 排在 memory-query 之前），只看已登记项
        # 会漏判。
        reserved_forms = reserved_name_forms(directory_names)

        # 排序遍历：重名技能保留谁必须确定（os.listdir 顺序随文件系统变化，
        # 同一目录两次启动可能宣传不同技能）
        for skill_name in sorted(entries):
            skill_path = os.path.join(self.skills_dir, skill_name)
            if not os.path.isdir(skill_path):
                continue
            if self.dispatchable_only and not os.path.isfile(
                os.path.join(skill_path, "script", "agent.py")
            ):
                continue
            md_file = os.path.join(skill_path, "SKILL.md")
            if not os.path.exists(md_file):
                _warn_once(
                    "missing_manifest",
                    skill_path,
                    f"Warning: missing SKILL.md in {skill_path}, skipped.",
                )
                continue
            skill_info = self._parse_skill_md(md_file)
            if not skill_info:
                _warn_once(
                    "bad_frontmatter",
                    md_file,
                    f"Warning: SKILL.md of {skill_name} has no valid "
                    "frontmatter, skipped.",
                )
                continue
            # name 必须是字符串：frontmatter 写错类型时退回目录名，
            # 不能拿列表等不可哈希值当字典键
            info_name = skill_info.get("name")
            key = (
                info_name
                if isinstance(info_name, str) and info_name
                else skill_name
            )
            if key != skill_name:
                # frontmatter name 撞上其它目录名 / 旧标准名（含大小写与
                # 连字符变体）时，注册器与 get_skill_content 都会先命中
                # 那个目录：继续宣传 frontmatter 名会造成「清单描述来自
                # 本技能、执行落到另一技能」。退回目录名，保证宣传名、
                # 字典键与解析结果指向同一份 SKILL.md。
                shadow = None
                for form in skill_name_forms(key):
                    owner = reserved_forms.get(form)
                    if owner is not None and owner != skill_name:
                        shadow = owner
                        break
                if shadow is not None:
                    _warn_once(
                        "name_shadow",
                        f"{self.skills_dir}|{skill_name}",
                        f"Warning: skill name {key!r} of directory "
                        f"{skill_name!r} is shadowed by {shadow!r}; "
                        f"advertising directory name instead.",
                    )
                    key = skill_name
            existing_dir = self._skill_dirs.get(key)
            if existing_dir is not None:
                if key == skill_name and existing_dir != key:
                    # 目录名与 frontmatter name 相同：与 get_skill_content
                    # 的目录直配同向，让该目录自己的 SKILL.md 胜出
                    _warn_once(
                        "duplicate_name",
                        f"{self.skills_dir}|{key}",
                        f"Warning: duplicate skill name {key!r}: "
                        f"preferring directory {skill_name!r} over "
                        f"{existing_dir!r}.",
                    )
                else:
                    _warn_once(
                        "duplicate_name",
                        f"{self.skills_dir}|{key}|{existing_dir}|{skill_name}",
                        f"Warning: duplicate skill name {key!r} in "
                        f"{existing_dir!r} and {skill_name!r}, "
                        f"keeping {existing_dir!r}.",
                    )
                    continue
            self.skills[key] = skill_info
            self._skill_dirs[key] = skill_name
            self._skill_md_paths[key] = md_file

        return self.skills

    def _parse_skill_md(self, file_path: str) -> dict | None:
        """解析 markdown 文件的 yaml frontmatter"""
        try:
            content, truncated = read_skill_md_prefix(file_path)

            bounds = _frontmatter_bounds(content)
            if bounds is not None:
                yaml_content = content[bounds[0]:bounds[1]]
                try:
                    data = yaml.safe_load(yaml_content)
                except yaml.YAMLError as e:
                    _warn_once(
                        "yaml_error",
                        file_path,
                        f"Error parsing YAML in {file_path}: "
                        f"{_single_line(e)}",
                        level=logging.ERROR,
                    )
                    return None
                # frontmatter 不是映射（如整段是字符串 / 列表）时跳过，
                # 否则后续 .get() 会抛 AttributeError 让所有技能加载失败
                if not isinstance(data, dict):
                    _warn_once(
                        "not_mapping",
                        file_path,
                        f"Warning: frontmatter of {file_path} is not a "
                        "mapping, skipped.",
                    )
                    return None
                # name 是意图 prompt / 注册器别名共用的键：换行 / 块标量
                # 会在清单里注入伪造行，超长会把 prompt 撑大；意图清单展示
                # 的截断名又调度不到——在解析入口统一归一，键与展示一致
                name_value = data.get("name")
                if isinstance(name_value, str):
                    data["name"] = normalize_skill_name(name_value)
                return data
            if truncated and content.startswith("---"):
                # 前缀内找不到闭合围栏：frontmatter 异常庞大或未闭合，
                # 不能把截断内容当正文注入（与 load_skills 跳过同口径）
                _warn_once(
                    "frontmatter_too_large",
                    file_path,
                    f"Warning: frontmatter of {file_path} is not closed "
                    f"within {MAX_SKILL_FRONTMATTER_CHARS} characters, "
                    "skipped.",
                )
            return None
        except Exception as e:
            _warn_once(
                "read_error",
                file_path,
                f"Error reading {file_path}: {_single_line(e)}",
                level=logging.ERROR,
            )
            return None

    def effective_display_name(
        self, name: str, skill_mapping: dict[str, str] | None = None
    ) -> str:
        """技能在意图清单 / 优先级块里的展示名。

        ``skill_mapping`` 把目录名映射成旧标准名（plan-trip →
        itinerary_planning）；但技能根里可能存在直接以该标准名命名的
        自定义目录 / frontmatter 名，此时映射会让清单出现两个同名条目：
        注册器按目录名优先把该名字解析到自定义技能，「描述来自内置技能、
        执行落到自定义技能」。映射目标已被其它技能占用时退回目录名
        （下游 canonical_agent_name 仍会把目录名归一），与 load_skills
        的「被遮蔽时按目录名宣传」同口径。默认安装下行为不变。
        """
        name = str(name or "")
        mapped = skill_mapping.get(name) if skill_mapping else None
        if not mapped:
            return name
        occupied: dict[str, str] = {}
        for key in self.skills:
            for form in skill_name_forms(str(key)):
                occupied.setdefault(form, str(key))
        for form in skill_name_forms(str(mapped)):
            owner = occupied.get(form)
            if owner is not None and owner != name:
                return name
        return str(mapped)

    def get_skill_prompt(self, skill_mapping: dict[str, str] | None = None) -> str:
        """
        生成用于 Prompt 的技能描述字符串
        
        Args:
            skill_mapping: 可选，将 skill name 映射为系统内部的 intent name
                          例如: {"plan-trip": "itinerary_planning"}
        """
        if not self.skills:
            self.load_skills()
            
        prompt_lines = []
        index = 1
        used = 0
        clipped = False

        # 排序以保证确定性
        sorted_skills = sorted(self.skills.items())

        for name, info in sorted_skills:
            display_name = self.effective_display_name(name, skill_mapping)
            display_name = normalize_skill_name(display_name)
            if not display_name:
                display_name = name
            if len(display_name) > MAX_SKILL_NAME_CHARS:
                display_name = display_name[:MAX_SKILL_NAME_CHARS] + "…"
                clipped = True

            desc = str(info.get("description") or "")
            desc = desc.replace(chr(10), " ")
            # description 来自 SKILL.md 元数据，每轮意图 prompt 都会注入：
            # 单条与总量都要设上限，否则外部技能包可把 prompt 撑爆
            if len(desc) > MAX_SKILL_DESCRIPTION_CHARS:
                desc = desc[:MAX_SKILL_DESCRIPTION_CHARS] + "…"
                clipped = True
            line = f"{index}. {display_name} - {desc}"
            if used + len(line) + 2 > MAX_SKILL_PROMPT_CHARS:
                # 只省略描述，保留序号与技能名：整条省略会让该技能从
                # 意图清单里消失、永远不被调度
                shortened = f"{index}. {display_name} - （描述已省略）"
                if shortened != line:
                    line = shortened
                    clipped = True
            used += len(line) + 2
            prompt_lines.append(line)
            index += 1

        if clipped and self.skills_dir not in _WARNED_BUDGET_DIRS:
            _WARNED_BUDGET_DIRS.add(self.skills_dir)
            logger.warning(
                "Warning: skill descriptions exceed prompt budget in %s; "
                "truncated.",
                self.skills_dir,
            )

        return "\n\n".join(prompt_lines)

    def get_skill_content(self, skill_name: str) -> str | None:
        """
        获取指定 Skill 的完整 markdown 内容（去除 frontmatter）
        用于执行阶段的 Prompt 注入
        """
        target_path = None

        # 1. 优先尝试直接按目录名匹配 (最快)：六个简单技能的 skill_name
        #    就是目录名，命中即读，不必先做一次全量技能扫描（扫描是同步
        #    I/O，会在事件循环上串行执行；frontmatter-name 技能走回退）
        test_dir_path = os.path.join(self.skills_dir, skill_name, "SKILL.md")
        if os.path.exists(test_dir_path):
            target_path = test_dir_path

        if not target_path:
            if not self.skills:
                self.load_skills()
            # 2. 否则按 metadata name 查找：使用 load_skills 记录的同一份
            #    路径映射，不再按 os.listdir 顺序重新扫描（重名技能时宣传与
            #    注入必须指向同一份正文）
            target_path = self._skill_md_paths.get(str(skill_name))

        if not target_path:
            return None

        try:
            # utf-8-sig：BOM 既不能让技能被跳过，也不能原样混进注入的正文
            with open(target_path, 'r', encoding='utf-8-sig') as f:
                # frontmatter 前缀 + 注入预算 + 1：既能在超大文件上定位
                # frontmatter，又保证正文截断标记仍能触发
                read_cap = (
                    MAX_SKILL_FRONTMATTER_CHARS
                    + MAX_SKILL_CONTENT_CHARS
                    + 1
                )
                content = f.read(read_cap)
            truncated_read = len(content) >= read_cap
            if truncated_read:
                cut = content.rfind("\n")
                content = content[: cut + 1] if cut >= 0 else ""
            if (
                truncated_read
                and content.startswith("---")
                and _frontmatter_bounds(content) is None
            ):
                # 读窗口内没有闭合围栏：与 load_skills 一致按无效处理，
                # 不能把原始 YAML 前缀当正文注入
                _warn_once(
                    "frontmatter_too_large",
                    target_path,
                    f"Warning: frontmatter of {target_path} is not closed "
                    f"within {MAX_SKILL_FRONTMATTER_CHARS} characters, "
                    "skipped.",
                )
                return None
            content = _strip_frontmatter(content)
            if len(content) > MAX_SKILL_CONTENT_CHARS:
                # 只截断注入正文，load_skills / get_skill_prompt 行为不变
                content = (
                    content[:MAX_SKILL_CONTENT_CHARS]
                    + "\n…（技能正文过长已截断）"
                )
            return content
        except Exception as e:
            _warn_once(
                "content_read_error",
                target_path,
                f"Error reading skill content {target_path}: "
                f"{_single_line(e)}",
                level=logging.ERROR,
            )
            return None

