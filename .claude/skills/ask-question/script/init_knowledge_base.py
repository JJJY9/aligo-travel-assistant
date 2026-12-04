"""
初始化RAG知识库 (Plugin Version)
从 .claude/skills/ask-question/data/documents 目录加载商旅相关文档并导入到向量数据库中

退出码约定（供 cron / CI 检测）：
- 0：全部文档加载、写入成功且自检检索命中；
- 1：任一文档加载失败 / 无文档 / 初始化失败 / 写入失败 / 自检失败。
文档加载失败时不会触碰现有知识库（不删库、不重建）。
"""
import contextlib
import importlib.util
import json
import os
import shutil
import sys
import time
import uuid
from datetime import datetime
from typing import Any
from pathlib import Path

# 添加项目根目录到路径 (假设脚本在 .claude/skills/ask-question/script/)
current_dir = Path(__file__).parent


def _aligo_source_root(script_dir: Path) -> Path | None:
    """脚本位于 aligo 源码树内时返回仓库根，外部技能树返回 None。

    ``ALIGO_SKILLS_DIR`` 可指向仓库外的技能目录：盲目把第 4 层父目录
    插到 ``sys.path[0]`` 会把宿主项目的 utils / config 放到导入路径
    最前，遮蔽 aligo 自己的模块。
    """
    root = script_dir.parent.parent.parent.parent
    if (
        (root / "utils" / "paths.py").is_file()
        and (root / "config_agentscope.py").is_file()
    ):
        return root
    return None


_aligo_root = _aligo_source_root(current_dir)
if _aligo_root is not None and str(_aligo_root) not in sys.path:
    sys.path.insert(0, str(_aligo_root))

from config_agentscope import create_chat_model
from utils.atomic_write import write_text_atomic
from utils.console import configure_stdio
from utils.knowledge_paths import knowledge_path_encoding_hint
from utils.paths import clean_env_path, ensure_private_dir
from utils.text_chunker import split_text


def _clip_meta_value(text: Any, limit: int = 200) -> str:
    """元数据值限长（与 Web / 管理接口的 200 字上限同口径）。

    file_path / parent_doc 原样写入绝对路径：部署目录较深（OneDrive /
    长用户名）时超过 200 字，该文档在面板与 CLI 都会因元数据超长无法
    编辑。保留尾部以保住文件名。
    """
    value = str(text)
    if len(value) <= limit:
        return value
    return "…" + value[-(limit - 1):]


# 动态加载同目录下的 agent.py
def load_rag_agent_class():
    agent_script = current_dir / "agent.py"
    spec = importlib.util.spec_from_file_location("RAGKnowledgeAgentModule", agent_script)
    module = importlib.util.module_from_spec(spec)
    sys.modules["RAGKnowledgeAgentModule"] = module
    spec.loader.exec_module(module)
    return module.RAGKnowledgeAgent

configure_stdio()
RAGKnowledgeAgent = load_rag_agent_class()

COLLECTION_NAME = "business_travel_knowledge"


def load_documents_from_directory(directory_path: str) -> tuple[list[dict], list[str]]:
    """从指定目录加载并切分所有文档。

    Returns:
        (文档片段列表, 加载失败的文件描述列表)。任一文件读取 / 解码失败都会
        记录到失败列表——调用方据此在改动知识库之前中止（缺文件的半成品
        重建会把已入库内容清掉）。
    """
    documents: list[dict] = []
    failures: list[str] = []
    doc_dir = Path(directory_path)

    if not doc_dir.exists():
        print(f"❌ 文档目录不存在: {directory_path}")
        return documents, [directory_path]

    # 获取所有 .txt 文件并排序；扩展名按小写匹配：pathlib.glob 在 POSIX 上
    # 大小写敏感、在 Windows 上不敏感，同一目录在 Linux 部署会静默漏掉
    # FAQ.TXT（只有大写扩展名时还会误报「未找到任何文档文件」）。
    # 不用 glob(case_sensitive=...)：该参数 3.12 才加入，项目仍支持 3.10。
    if doc_dir.is_dir():
        doc_files = sorted(
            path
            for path in doc_dir.iterdir()
            if path.is_file() and path.suffix.lower() == ".txt"
        )
    else:
        doc_files = []

    if not doc_files:
        print("❌ 未找到任何文档文件 (.txt)")
        return documents, [str(doc_dir)]

    # 定义类别映射（根据文件名判断）
    category_mapping = {
        "travel_standards": "差旅规定",
        "reimbursement_policy": "报销规定",
        "booking_guide": "预订指南",
        "faq": "FAQ",
        "emergency_procedures": "应急指南",
        "platform_guide": "平台指南",
        "city_specific_tips": "城市指南",
        "environmental_initiatives": "环保倡议",
    }

    for file_path in doc_files:
        try:
            # 从文件名提取编号作为doc_id (如: 01_travel_standards.txt -> doc_001)
            filename_parts = file_path.stem.split("_", 1)
            if len(filename_parts) >= 2:
                doc_num = filename_parts[0]
                doc_key = filename_parts[1]
            else:
                doc_num = file_path.stem
                doc_key = ""

            base_doc_id = f"doc_{doc_num}"

            # 读取文件内容（utf-8-sig：Windows 记事本 / 导出工具默认带 BOM，
            # 原样入库会让正文与标题带上不可见字符，与 kb-add / loader 口径一致）
            with open(file_path, "r", encoding="utf-8-sig") as f:
                content = f.read().strip()

            if not content:
                print(f"   ⚠️  跳过空文件: {file_path.name}")
                continue

            # 提取标题（第一行）；元数据值有长度校验（Web PUT / 管理接口
            # 200 字）：超长首行会把整篇正文复制进每个分片的 title，导致
            # 该知识在面板 / CLI 编辑时被拒绝
            lines = content.split("\n")
            title = lines[0].strip() if lines else file_path.stem
            if len(title) > 180:
                title = title[:179] + "…"

            # 根据文件名确定类别
            category = "商旅知识"
            for key, cat in category_mapping.items():
                if key in doc_key:
                    category = cat
                    break

            # --- 文档切分逻辑 ---
            chunks = split_text(content)
            if not chunks:
                # split_text 过滤不含字母数字的分片：纯破折号 / emoji /
                # 标点文档会整体变空，此前被静默当作 0 片（✓ + 退出码 0）。
                # 与 knowledge_admin 导入路径同口径按 400 字硬切，避免整篇
                # 静默丢失
                chunks = [
                    content[index : index + 400]
                    for index in range(0, len(content), 400)
                    if content[index : index + 400].strip()
                ] or [content]
            # 多分片文档带 group / part / parts 元数据：与知识管理导入路径
            # 一致，整组删除 / 备份还原 / 检索拼装都依赖这些标记
            group_id = uuid.uuid4().hex[:12] if len(chunks) > 1 else ""

            for i, chunk_content in enumerate(chunks):
                doc_id = f"{base_doc_id}_{i+1}"
                metadata: dict[str, Any] = {
                    "category": category,
                    "title": f"{title} (Part {i+1})",
                    "source": "商旅知识库文档",
                    "file_path": _clip_meta_value(file_path),
                    "version": "2024版",
                    "parent_doc": _clip_meta_value(file_path.name),
                }
                if group_id:
                    metadata.update(
                        {
                            "group": f"{base_doc_id}-{group_id}",
                            "part": i + 1,
                            "parts": len(chunks),
                        }
                    )
                documents.append(
                    {"id": doc_id, "content": chunk_content, "metadata": metadata}
                )

            print(f"   ✓ 加载文档: {file_path.name} -> {len(chunks)} chunks")

        except Exception as e:  # noqa: BLE001 - 记录失败并在调用方中止
            print(f"   ❌ 加载文件失败 {file_path.name}: {e}")
            failures.append(f"{file_path.name}: {e}")

    return documents, failures


_MANAGED_SOURCE = "商旅知识库文档"
_PRESERVED_BATCH = 200
# 分片声明上限（与 ask-question agent / knowledge_admin 同口径）：旧库 /
# 直调 add_documents 可能留下 parts=10^12 之类的脏声明，展开 set(range)
# 会直接打爆内存——超限组整体丢弃并告警
_GROUP_PARTS_MAX = 100000


def _is_managed_metadata(metadata: dict) -> bool:
    """是否由本脚本写入的受管文档片段（带 file_path 的商旅知识库来源）。"""
    return (
        str(metadata.get("source") or "") == _MANAGED_SOURCE
        and bool(metadata.get("file_path"))
    )


def _source_collection_missing(source_dir: Path) -> bool:
    """来源库 db 文件存在但集合缺失（初始化中断的半初始化旧库）。

    只复用导出路径已打开的共享客户端（peek，不新建）：导出失败但客户端
    都没打开说明打不开 / 被锁，探测不可靠，保持「导出失败即中止」的
    fail-closed 语义。
    """
    try:
        from utils.knowledge_paths import knowledge_db_path
        from utils.milvus_client import peek_milvus_client

        db = Path(knowledge_db_path(source_dir))
        if not db.exists():
            return False
        client = peek_milvus_client(str(db))
        if client is None:
            return False
        return not bool(client.has_collection(COLLECTION_NAME))
    except Exception:  # noqa: BLE001 - 探测不可靠时不改变原错误路径
        return False


def _collect_preserved_documents(
    source_dir: Path,
) -> tuple[list[dict], list[str], set[str]]:
    """导出重建前集合里「非受管」的已有片段（面板 / CLI 添加）。

    ``source_dir`` 是收集来源的知识库目录：初始化脚本第 3 步会在 skill
    目录建出空库、把默认解析翻转过去，必须由调用方在创建之前确定来源
    （旧部署可能仍在项目根 ``rag_knowledge/``），否则旧库内容导出成 0 条、
    重建后永久留在旧文件里。

    - 受管文档（本脚本写入，含 file_path）的旧分片一律丢弃：源文件已修改 /
      删除时它们是被替换的过期内容，不能当作面板知识补写回去；
    - 非受管的单条片段按 strip 后内容去重；
    - 带 group 的多分片文档整组保留且**不做内容去重**（组内相同内容合法），
      parts 声明与实际分片不齐的残缺组整体丢弃并告警。

    返回 ``(可补写片段, 告警列表, 需要跳过的源文件)``；导出失败抛
    RuntimeError，调用方必须在删库之前中止（否则面板 / CLI 添加的知识会
    永久丢失）。被面板 / CLI 编辑过的内置文档（分片带 ``user_edited`` 标记）
    原样保留（含受管标记），其源文件返回给调用方跳过导入——否则
    「重建 = 源文件重新导入」会把用户的编辑静默还原成原文。保留标记让
    之后每次重建都继续跳过源文件，直到用户在面板删除该文档。
    """
    missing_collection = False
    try:
        from utils.knowledge_admin import export_documents

        rows = export_documents(source_dir)
    except FileNotFoundError:
        # 来源库尚未初始化：没有可保留的内容，不视为失败
        rows = []
    except Exception as exc:  # noqa: BLE001 - 导出失败必须中止重建
        if _source_collection_missing(source_dir):
            # 半初始化旧库：db 文件在但没有集合，导出必然失败。按「无内容」
            # 继续才能在迁移时修好它（目标库会新建集合），而不是每次 init
            # 都中止、用户只能手工删库
            rows = []
            missing_collection = True
        else:
            raise RuntimeError(f"读取现有知识失败：{exc}") from exc
    groups: dict[str, list[dict]] = {}
    singles: list[dict] = []
    seen_singles: set[str] = set()
    edited_files: set[str] = set()
    for row in rows:
        content = str(row.get("content") or "")
        key = content.strip()
        if not key:
            continue
        metadata = row.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if _is_managed_metadata(metadata):
            if str(metadata.get("user_edited") or "") != "1":
                # 未编辑的受管文档旧切分（文件已改动 / 删除）不能补写：
                # 否则新旧两版长期共存，且旧分片会形成 parts 声明不符的残缺组
                continue
            # 用户在面板 / CLI 编辑过内置文档：编辑版作为普通知识保留并
            # 保留受管标记——下一次重建仍能识别为「被编辑的受管分片」，
            # 继续跳过源文件；剥掉标记会让第二次重建把内置原文重新导回，
            # 与编辑版并存（README 承诺的恢复方式是在面板删除该文档）
            file_path = str(metadata.get("file_path") or "")
            if file_path:
                edited_files.add(_source_identity(metadata))
        entry = {"content": content, "metadata": metadata}
        group = str(metadata.get("group") or "")
        if group:
            groups.setdefault(group, []).append(entry)
        elif key not in seen_singles:
            seen_singles.add(key)
            singles.append(entry)
    preserved: list[dict] = []
    dropped_groups = 0
    for pieces in groups.values():
        declared = 0
        parts: set[int] = set()
        for piece in pieces:
            meta = piece["metadata"]
            # part 与 parts 分开解析：metadata 可能带 Infinity（json.loads
            # 默认接受），int(inf) 抛 OverflowError——单个坏字段不能阻止
            # parts 声明继续参与完整性判定（否则残缺组会被误当完整组保留）
            try:
                parts.add(int(meta.get("part") or 0))
            except (TypeError, ValueError, OverflowError):
                parts.add(0)
            try:
                declared = max(declared, int(meta.get("parts") or 0))
            except (TypeError, ValueError, OverflowError):
                pass
        if declared > _GROUP_PARTS_MAX:
            dropped_groups += 1
            continue
        if declared > 1 and parts != set(range(1, declared + 1)):
            dropped_groups += 1
            continue
        preserved.extend(pieces)
    warnings: list[str] = []
    if missing_collection:
        warnings.append(
            "来源知识库缺少集合（初始化中断的半初始化库）：按无保留内容处理"
        )
    if dropped_groups:
        warnings.append(f"丢弃 {dropped_groups} 个残缺分片组（parts 声明与实际不符）")
    if edited_files:
        warnings.append(
            f"{len(edited_files)} 个内置文档存在手动编辑：本次保留编辑版并跳过"
            "源文件导入（如需恢复内置原文，请在面板删除该文档后重新运行本脚本）"
        )
    return preserved + singles, warnings, edited_files


_BACKUP_NAME = "preserved_backup.json"


def _preserved_backup_path(knowledge_base_path: Path) -> Path:
    """重建前的保留片段备份文件（与 milvus 目录同级，不随集合重建被清）。"""
    return Path(knowledge_base_path).with_name(
        Path(knowledge_base_path).name + "." + _BACKUP_NAME
    )


def _dedupe_preserved(docs: list[dict]) -> list[dict]:
    """保留片段去重：单条按 strip 内容、多分片组按（组, part, 内容）。"""
    seen_single: set[str] = set()
    seen_parts: set[tuple[str, str, str]] = set()
    merged: list[dict] = []
    for doc in docs:
        content = str(doc.get("content") or "")
        key = content.strip()
        if not key:
            continue
        metadata = doc.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        group = str(metadata.get("group") or "")
        if group:
            marker = (group, str(metadata.get("part") or ""), key)
            if marker in seen_parts:
                continue
            seen_parts.add(marker)
        else:
            if key in seen_single:
                continue
            seen_single.add(key)
        merged.append({"content": content, "metadata": metadata})
    return merged


def _edited_files_from_preserved(preserved: list[dict]) -> set[str]:
    """保留片段里「被用户编辑过的内置文档」的源文件集合。

    与 :func:`_collect_preserved_documents` 同一判定规则；上次运行中断后
    从备份续跑时，集合导不出这些标记，必须由备份补齐，否则内置原文会与
    编辑版同时入库。
    """
    files: set[str] = set()
    for doc in preserved:
        metadata = doc.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if (
            _is_managed_metadata(metadata)
            and str(metadata.get("user_edited") or "") == "1"
        ):
            file_path = str(metadata.get("file_path") or "")
            if file_path:
                files.add(_source_identity(metadata))
    return files


def _source_identity(metadata: dict) -> str:
    """受管片段的源文件稳定身份：优先 parent_doc 文件名，回退 file_path 尾名。

    不能直接用截断到 200 字的绝对 file_path 做键：仓库 / 文档目录移动、
    junction 或大小写变体都会让同一文件的两个字符串不相等，编辑版被保留
    而源文件重新导入。文件名在同一文档目录内稳定且唯一。
    """
    file_path = str(metadata.get("file_path") or "")
    name = str(metadata.get("parent_doc") or "").strip()
    if not name and file_path:
        name = Path(file_path).name
    return os.path.normcase(name) if name else ""


def _quarantine_unreadable_backup(path: Path) -> Path | None:
    """把不可读的保留片段备份原样另存，避免随后的新备份覆盖掉它。

    备份要保住的是「当前集合已不含、只在旧备份里的片段」；直接跳过再
    写新备份等于把它永久覆盖。命名与重试风格对齐 :func:`_rename_unreadable_db`。
    """
    target = path.with_name(
        path.name + ".unreadable-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    for _ in range(3):
        try:
            os.replace(path, target)
            return target
        except OSError:
            time.sleep(0.3)
    return None


def _merge_preserved_backup(
    knowledge_base_path: Path, preserved: list[dict]
) -> tuple[list[dict], list[str]]:
    """把上次中断留下的备份并入本次保留片段（重跑即可补齐丢失部分）。"""
    path = _preserved_backup_path(knowledge_base_path)
    if not path.exists():
        return preserved, []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        kept = _quarantine_unreadable_backup(path)
        note = f"上次重建的保留片段备份不可读（{exc}）：{path}"
        note += (
            f"；已原样另存为 {kept}"
            if kept is not None
            else "；未能另存，重跑前请手动备份该文件"
        )
        return preserved, [note]
    docs = payload.get("documents") if isinstance(payload, dict) else None
    if not isinstance(docs, list):
        kept = _quarantine_unreadable_backup(path)
        note = f"上次重建的保留片段备份格式异常：{path}"
        note += (
            f"；已原样另存为 {kept}"
            if kept is not None
            else "；未能另存，重跑前请手动备份该文件"
        )
        return preserved, [note]
    previous = [
        {
            "content": str(item.get("content") or ""),
            "metadata": item.get("metadata")
            if isinstance(item.get("metadata"), dict)
            else {},
        }
        for item in docs
        if isinstance(item, dict)
    ]
    return _dedupe_preserved(previous + preserved), [
        f"已并入上次未完成重建留下的 {len(previous)} 个片段（{path}）"
    ]


def _write_preserved_backup(
    knowledge_base_path: Path, preserved: list[dict]
) -> Path | None:
    """删库前把保留片段落盘：写入阶段被中断 / 失败也能在重跑时找回。

    原子写：失败（磁盘满 / os.replace 被占用）时自行清理临时文件，不会
    留下含用户知识的固定名 .tmp；调用方按 OSError 中止并保持知识库原样。
    """
    if not preserved:
        return None
    path = _preserved_backup_path(knowledge_base_path)
    payload = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "documents": preserved,
    }
    # 旧实现遗留的固定名 tmp（<名>.preserved_backup.json.tmp）顺手清掉
    legacy_tmp = path.with_suffix(path.suffix + ".tmp")
    with contextlib.suppress(OSError):
        legacy_tmp.unlink(missing_ok=True)
    return write_text_atomic(
        path, json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def _cleanup_preserved_backup(backup_path: Path | None) -> None:
    """写入全部成功后立即清理备份：此后集合本身是权威来源。

    备份只兜底「写入尚未完成」的窗口；保留到自检之后，自检失败（如检索
    后端瞬时故障）时的重跑会把两次运行之间用户在面板删除的片段从旧快照
    复活。
    """
    if backup_path is None or not backup_path.exists():
        return
    try:
        backup_path.unlink()
    except OSError as exc:
        print(f"   ⚠️  清理保留片段备份失败：{exc}")


def _batch_by_group(rows: list[dict], size: int) -> list[list[dict]]:
    """按组分界切批：多分片文档整组进同一批（与 knowledge_admin 同口径）。"""
    batches: list[list[dict]] = []
    current: list[dict] = []
    current_group = ""
    for row in rows:
        metadata = row.get("metadata")
        group = str(metadata.get("group") or "") if isinstance(metadata, dict) else ""
        same_group = group == current_group and group != ""
        # 达到批上限后，只有在「不是同一个多分片组」时才真正切批
        if current and len(current) >= size and not same_group:
            batches.append(current)
            current = []
        current.append(row)
        current_group = group
    if current:
        batches.append(current)
    return batches


def _add_in_batches(rag_agent, rows: list[dict], label: str) -> None:
    """分批写入（每批失败重试一次）；失败抛 RuntimeError 并带进度。"""
    written = 0
    for index, batch in enumerate(_batch_by_group(rows, _PRESERVED_BATCH), 1):
        last_error: Exception | None = None
        for _ in range(2):
            try:
                result = rag_agent.add_documents(batch)
                if result.get("status") == "success":
                    last_error = None
                    break
                last_error = RuntimeError(
                    str(result.get("message") or f"{label}失败")
                )
            except Exception as exc:  # noqa: BLE001 - 记录后重试一次
                last_error = exc
        if last_error is not None:
            raise RuntimeError(
                f"{label}失败（第 {index} 批，已补 {written} 条）：{last_error}"
            )
        written += len(batch)
        print(f"   ✓ {label}进度 {written}/{len(rows)}")


def _build_agent(model, knowledge_base_path: Path):
    return RAGKnowledgeAgent(
        name="RAGKnowledgeAgent",
        model=model,
        knowledge_base_path=str(knowledge_base_path),
        collection_name=COLLECTION_NAME,
        top_k=5,
        create_if_missing=True,
    )


def _discard_created_library(knowledge_base_path: Path) -> None:
    """导出失败中止时移除本次运行新建的库目录。

    留着刚建出的空 skill 库会让下一次运行的 ``default_knowledge_dir`` 把它
    当作优先来源：旧部署项目根 ``rag_knowledge/`` 里的用户知识永远不会再
    被迁移，面板看起来「知识库被清空」。先关共享客户端再删数据库文件——
    Milvus Lite 句柄在 Windows 上可能删不掉整个目录，但目录里没有
    ``milvus_lite.db`` 就不会再被 default_knowledge_dir 认作已初始化。
    """
    try:
        from utils.milvus_client import shutdown_milvus_clients

        shutdown_milvus_clients()
    except Exception:  # noqa: BLE001 - 清理尽力而为，不改变退出码语义
        pass
    # milvus-lite 3.x 的本地句柄在 Windows 上可能延迟释放：unlink/rmtree
    # 一次失败不代表目录删不掉，短暂重试（gc 触发句柄回收）后再放弃。
    # 3.x 的 milvus_lite.db 是「数据目录」而不是文件：Path.unlink 会抛
    # IsADirectoryError，被当成占用吞掉、rmtree 永远不执行（实测残留）
    import gc
    import time

    db_path = knowledge_base_path / "milvus_lite.db"
    for attempt in range(3):
        gc.collect()
        try:
            if db_path.is_dir():
                shutil.rmtree(db_path)
            else:
                db_path.unlink(missing_ok=True)
            shutil.rmtree(knowledge_base_path)
            return
        except FileNotFoundError:
            return
        except OSError:
            if not knowledge_base_path.exists():
                return
            if attempt < 2:
                time.sleep(0.2)
    # 仍删不掉（进程内 milvus-lite server 可能持有目录句柄到进程退出）：
    # 写「待清理」标记，让 default_knowledge_dir 不再把这个空库当作已
    # 初始化的来源——否则下次初始化会把旧部署的知识库当成已被迁移而跳过
    try:
        ensure_private_dir(knowledge_base_path, tighten_existing=True)
        (knowledge_base_path / ".discard-pending").write_text(
            "discard-pending", encoding="utf-8"
        )
    except OSError:
        pass
    print(
        "⚠️  无法立即删除本次新建的知识库（文件被占用，已标记待清理），"
        f"请退出后手动删除目录：{knowledge_base_path}"
    )


def _drop_collection_for_rebuild(knowledge_base_path: Path) -> None:
    """维度不一致等导致 Agent 构造失败时，先删除旧集合再重建。"""
    from utils.milvus_client import get_milvus_client

    db_path = str(knowledge_base_path / "milvus_lite.db")
    client = get_milvus_client(db_path)
    with contextlib.suppress(Exception):
        client.drop_collection(COLLECTION_NAME)


_UNREADABLE_MARKERS = (
    # milvus-lite 3.x 索引 sidecar 缺失 / 损坏后 query 必报的错误
    "in state",
    "released",
    # 旧 numpy pickle 在允许 pickle 关闭时无法加载
    "allow_pickle",
    # faiss 索引文件无法打开（Windows 非 ASCII 路径 / 索引损坏）
    "fileiowriter",
    "index build failed",
)


def _unreadable_collection_error(exc: BaseException) -> bool:
    """导出失败是否由「集合确定不可加载」引起（而非锁 / 连接等瞬时问题）。

    只有确定性不可读才允许走「移走旧库、重建」的恢复路径；锁 / 连接错误
    通常意味着 Web 服务正在使用知识库，必须保持原有中止语义。
    """
    message = str(exc).lower()
    if (
        "lock" in message
        or "connection" in message
        or "open local milvus failed" in message
    ):
        return False
    return any(marker in message for marker in _UNREADABLE_MARKERS)


def _rename_unreadable_db(knowledge_base_path: Path) -> tuple[Path | None, str]:
    """把无法加载的 ``milvus_lite.db`` 重命名为带时间戳的备份目录。

    返回 ``(新路径, 错误信息)``；失败时新路径为 None。重命名前关闭共享
    客户端，尽量释放 Windows 下会阻止目录改名的文件句柄。
    """
    db_path = knowledge_base_path / "milvus_lite.db"
    if not db_path.exists():
        return None, "milvus_lite.db 不存在"
    target = db_path.with_name(
        db_path.name + ".unreadable-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    try:
        from utils.knowledge_admin import reset_knowledge_agent
        from utils.milvus_client import shutdown_milvus_clients

        shutdown_milvus_clients()
        reset_knowledge_agent()
    except Exception:  # noqa: BLE001 - 独立运行 / 旧版本无该 API
        pass
    last_error = ""
    for _ in range(3):
        try:
            os.rename(db_path, target)
            return target, ""
        except OSError as exc:
            last_error = str(exc)
            time.sleep(0.3)
    return None, last_error


def _resolve_knowledge_base_path(skill_root: Path) -> Path:
    """初始化目标知识库目录。

    必须与运行时 ``default_knowledge_dir()`` 一致：ALIGO_SKILLS_DIR 指向
    外部技能目录或 wheel 安装时，脚本自身所在技能目录与运行期解析出的
    目录不同——写进脚本目录的库应用永远看不到（初始化「成功」、退出码
    0，但面板与问答恒报未初始化）。

    纯源码 checkout（技能目录就是脚本所在目录、未覆盖 ALIGO_SKILLS_DIR）
    仍返回脚本本地目录：保持旧行为与既有迁移语义（来源库由
    :func:`_resolve_knowledge_source_dir` 解析，legacy 库仍会被迁移）。
    """
    script_local = skill_root / "data" / "rag_knowledge"
    try:
        from utils.knowledge_paths import default_knowledge_dir
        from utils.paths import is_source_checkout

        runtime = default_knowledge_dir()
    except Exception:  # noqa: BLE001 - 独立运行（无 utils）
        return script_local
    if runtime == script_local:
        return script_local
    import os

    if is_source_checkout() and not os.environ.get("ALIGO_SKILLS_DIR", "").strip():
        return script_local
    return runtime


def _resolve_knowledge_source_dir(knowledge_base_path: Path) -> Path:
    """重建前的来源库：运行时的默认解析（legacy 迁移来源可能不同于目标）。"""
    try:
        from utils.knowledge_paths import default_knowledge_dir

        return default_knowledge_dir()
    except Exception:  # noqa: BLE001 - 独立运行
        return knowledge_base_path


def main(documents_dir: str | None = None) -> int:
    """初始化知识库。

    ``documents_dir`` 指定要导入的文档目录（优先于 ``ALIGO_KB_DOCS_DIR``
    环境变量与技能目录下的 ``data/documents``）：wheel 安装后内置文档目录
    不会随包分发，用户需用 ``aligo kb-init --documents <目录>`` 指向自己的
    文档；源码 checkout 不传参时行为与历史一致。
    """
    print("=" * 70)
    print("初始化RAG知识库 (Plugin Version) - With Chunking")
    print("=" * 70)
    print()

    rag_agent = None
    try:
        # 定义路径
        skill_root = current_dir.parent
        # 环境变量按 clean_env_path 清洗（BOM / 成对引号 / 空白）：K8s
        # ConfigMap 与 docker --env-file 注入的引号会让合法目录被判不存在
        override = documents_dir or clean_env_path("ALIGO_KB_DOCS_DIR")
        documents_dir = (
            Path(override).expanduser() if override else skill_root / "data" / "documents"
        )
        if not documents_dir.is_dir():
            # 默认目录也可能不存在：wheel 安装后内置文档不随包分发，
            # 直接提示可执行入口，而不是笼统的「未加载到任何文档」
            print(f"❌ 文档目录不存在：{documents_dir}")
            print("   请用 --documents <目录> 或 ALIGO_KB_DOCS_DIR 指向存放 .txt 文档的目录")
            return 1
        # 目标 / 来源统一规范化为同一真实绝对路径：两者物理上是同一目录时
        # （源码 checkout 直接运行脚本、cwd 大小写与磁盘不一致、junction /
        # 符号链接），字符串不同会让共享客户端按两个键各建一个 Milvus Lite
        # server，同进程自锁成「知识库正被另一个进程使用」
        knowledge_base_path = _resolve_knowledge_base_path(skill_root).resolve()
        source_knowledge_dir = _resolve_knowledge_source_dir(knowledge_base_path).resolve()

        # Windows 非 ASCII 路径：milvus-lite 的索引写盘会失败，但同进程的
        # 自检检索走内存索引、仍然「全部命中」——退出码 0 的库在重启后
        # 不可加载。提前失败，保证 0 仍意味知识库跨进程可用
        encoding_hint = knowledge_path_encoding_hint(knowledge_base_path)
        if encoding_hint:
            print(f"❌ {encoding_hint}")
            return 1

        # 1. 先加载文档：任一文件失败在触碰知识库之前中止
        print(f"1. 从 {documents_dir} 加载文档...")
        documents, failures = load_documents_from_directory(str(documents_dir))
        if failures:
            print()
            print("❌ 有文档加载失败，已中止（知识库保持原样）：")
            for item in failures:
                print(f"   - {item}")
            return 1
        if not documents:
            print("❌ 未加载到任何文档")
            return 1
        print(f"✓ 成功切分并加载 {len(documents)} 个片段")
        print()

        # 2. 创建模型（知识库导入阶段不会调用模型，仅保持 Agent 接口一致）
        #    无密钥 / 离线环境同样要能初始化：模型创建失败按 None 继续，
        #    问答阶段另行报「缺少 API Key」即可
        print("2. 创建模型...")
        try:
            model = create_chat_model()
            print("✓ 模型创建成功")
        except Exception as exc:  # noqa: BLE001 - 导入与自检不需要模型
            model = None
            print(f"⚠️ 模型不可用（{exc}），导入与自检继续（问答阶段需配置 API Key）")
        print()

        # 本次运行是否新建了库目录：在导出旧库失败等中止路径上要把它删掉，
        # 否则空 skill 库会在下一次运行抢在旧部署来源之前（见 discard 注释）
        created_knowledge_dir = not knowledge_base_path.exists()
        # 知识库内含导入的组织内部文档与问答依据：应用自有目录，新建时
        # POSIX 0700；存量部署同样 best-effort 收紧，避免同机其他用户经
        # milvus-lite 生成的 0644 parquet / wal 直接读取
        ensure_private_dir(knowledge_base_path, tighten_existing=True)
        # 上一次清理失败留下的「待清理」标记：本次重新使用该目录建库，
        # 清掉标记（本 run 若中止，discard 会重新写入）。标记存在说明该
        # 目录是上次中止后未清理干净的空库，本 run 中止时同样要清理，
        # 否则空库会被 default_knowledge_dir 当作已初始化来源、永久遮蔽
        # 旧部署知识库
        resuming_discard_pending = (knowledge_base_path / ".discard-pending").exists()
        with contextlib.suppress(OSError):
            (knowledge_base_path / ".discard-pending").unlink(missing_ok=True)
        discard_on_abort = created_knowledge_dir or resuming_discard_pending

        # 3. 创建 RAG Agent：旧集合维度不一致时先「导出保留片段」再删旧集合
        print("3. 初始化RAG Agent...")
        print(f"   知识库路径: {knowledge_base_path}")
        preserved: list[dict] = []
        edited_files: set[str] = set()
        preserved_ready = False
        backup_path: Path | None = None
        try:
            rag_agent = _build_agent(model, knowledge_base_path)
        except Exception as exc:  # noqa: BLE001 - pymilvus 的锁/连接异常类型不统一
            # 只对「集合向量维度与嵌入模型不一致」做自愈：模型维度探测失败
            # 抛出的「无法读取嵌入模型维度」同样包含「维度」，误判会先删
            # 集合、重试仍抛同一错误，把可用的知识库删成未初始化状态
            if "不一致" not in str(exc):
                hint = ""
                lowered = str(exc).lower()
                if "connection" in lowered or "lock" in lowered or "config" in lowered:
                    hint = "；若 Web 服务正在运行，请先停止服务后重试"
                print(f"❌ 初始化失败：{exc}（知识库保持原样）{hint}")
                # 本次运行新建的空库要清掉（或标记待清理）：否则下次运行
                # 它会被 default_knowledge_dir 当成已初始化的来源
                if discard_on_abort:
                    _discard_created_library(knowledge_base_path)
                return 1
            print(f"   ⚠️  {exc}")
            # 顺序关键：先导出面板 / CLI 添加的片段，导出失败即中止——
            # 先删集合后导出会让这些知识在换嵌入模型时永久丢失
            print("   正在导出库内已有片段（维度重建前保留）...")
            try:
                preserved, warnings, edited_files = _collect_preserved_documents(
                    source_knowledge_dir
                )
            except RuntimeError as export_error:
                print(f"❌ {export_error}，已中止（知识库保持原样）")
                if discard_on_abort:
                    _discard_created_library(knowledge_base_path)
                return 1
            for warning in warnings:
                print(f"   ⚠️  {warning}")
            preserved, backup_notes = _merge_preserved_backup(
                knowledge_base_path, preserved
            )
            # 备份里可能带 user_edited 的受管片段：它们对应的源文件必须
            # 继续跳过，否则续跑会把内置原文与用户的编辑版一起写入
            edited_files |= _edited_files_from_preserved(preserved)
            for note in backup_notes:
                print(f"   ⚠️  {note}")
            try:
                backup_path = _write_preserved_backup(
                    knowledge_base_path, preserved
                )
            except OSError as backup_error:
                # 旧集合尚未删除：中止即可，知识库保持原样
                print(
                    f"❌ 保留片段备份写入失败：{backup_error}，"
                    "已中止（知识库保持原样）"
                )
                if discard_on_abort:
                    _discard_created_library(knowledge_base_path)
                return 1
            print(
                f"   已导出 {len(preserved)} 个片段，删除旧集合并按当前嵌入模型重建..."
            )
            preserved_ready = True
            _drop_collection_for_rebuild(knowledge_base_path)
            try:
                rag_agent = _build_agent(model, knowledge_base_path)
            except Exception as rebuild_exc:  # noqa: BLE001 - 已保留备份
                print(
                    f"❌ 按当前嵌入模型重建失败：{rebuild_exc}"
                    f"（已导出备份：{backup_path or '无'}）"
                )
                return 1

        if not rag_agent.initialized:
            # agent 的 init_error 区分「缺依赖 / 原生库损坏 / 空集合」等原因，
            # 只报笼统的「初始化失败」会让用户无从下手
            from utils.log_redact import redact_secret

            init_error = getattr(rag_agent, "init_error", "") or "未知原因"
            print(f"❌ RAG Agent初始化失败：{redact_secret(str(init_error))[:300]}")
            if discard_on_abort:
                _discard_created_library(knowledge_base_path)
            return 1
        print("✓ RAG Agent初始化成功")
        print()

        # 4. 重建集合（先导出库中已有、文件之外添加的片段用于补写）
        print("4. 重建知识集合...")
        if preserved_ready:
            print("   旧集合已在维度自愈时重建，直接进入写入")
        else:
            collection_exists = rag_agent.milvus_client.has_collection(
                rag_agent.collection_name
            )
            if collection_exists:
                # 导出失败必须在删库之前中止：库内面板 / CLI 添加的片段
                # 只存在于 Milvus，先删后导会永久丢失。唯一的例外是集合
                # 本身已无法加载（索引损坏 / 版本不兼容 / Windows 非 ASCII
                # 路径）：此时导出必然失败，而状态接口会提示用户「重新运行
                # 初始化脚本」——不恢复就永远卡死。把旧库改名保留后重建，
                # 不删除任何可抢救的数据
                collection_recovered = False
                try:
                    preserved, warnings, edited_files = _collect_preserved_documents(
                        source_knowledge_dir
                    )
                except RuntimeError as export_error:
                    if _unreadable_collection_error(export_error):
                        print(f"   ⚠️  {export_error}")
                        # 不可读的是「来源」库（迁移场景 source != target）：
                        # 改名对象必须是实际打不开的那个库，改错目标库会
                        # 把刚新建的空库移走、旧库原封不动继续遮蔽
                        rename_dir = (
                            source_knowledge_dir
                            if source_knowledge_dir != knowledge_base_path
                            else knowledge_base_path
                        )
                        renamed, rename_error = _rename_unreadable_db(rename_dir)
                        if renamed is None:
                            print(
                                f"❌ 旧库无法自动移走（{rename_error}）；请停止占用它的"
                                f"进程后手动把 {rename_dir / 'milvus_lite.db'}"
                                " 重命名或删除，再重新运行本脚本"
                            )
                            return 1
                        print(
                            f"   旧库已重命名为 {renamed}（保留备查），"
                            "按当前嵌入模型重建..."
                        )
                        try:
                            rag_agent = _build_agent(model, knowledge_base_path)
                        except Exception as rebuild_exc:  # noqa: BLE001
                            print(
                                f"❌ 重建失败：{rebuild_exc}（旧库已备份为 {renamed}）"
                            )
                            return 1
                        collection_recovered = True
                    else:
                        print(f"❌ {export_error}，已中止（知识库保持原样）")
                        if discard_on_abort:
                            _discard_created_library(knowledge_base_path)
                        return 1
                if not collection_recovered:
                    for warning in warnings:
                        print(f"   ⚠️  {warning}")
                    preserved, backup_notes = _merge_preserved_backup(
                        knowledge_base_path, preserved
                    )
                    edited_files |= _edited_files_from_preserved(preserved)
                    for note in backup_notes:
                        print(f"   ⚠️  {note}")
                    try:
                        backup_path = _write_preserved_backup(
                            knowledge_base_path, preserved
                        )
                    except OSError as backup_error:
                        # 旧集合尚未删除：中止即可，知识库保持原样
                        print(
                            f"❌ 保留片段备份写入失败：{backup_error}，"
                            "已中止（知识库保持原样）"
                        )
                        if discard_on_abort:
                            _discard_created_library(knowledge_base_path)
                        return 1
                    if preserved:
                        print(
                            f"   已导出 {len(preserved)} 个库内已有片段（重建后补写）"
                        )
                    print("   ⚠️  正在删除旧 Collection 并重建...")
                    rag_agent.milvus_client.drop_collection(
                        rag_agent.collection_name
                    )
                    rag_agent.milvus_client.create_collection(
                        collection_name=rag_agent.collection_name,
                        dimension=rag_agent.embedding_dim,
                        metric_type="COSINE",
                        auto_id=False,
                    )
                    print("   ✓ Collection 重建完成")
                if collection_recovered:
                    # 恢复路径导不出旧库内容，但上次中断留下的备份独立于
                    # 该库、仍然可读：不并入就既不补写也不清理，脚本却以
                    # 0 退出，备份里的面板 / CLI 片段永远丢失
                    preserved, backup_notes = _merge_preserved_backup(
                        knowledge_base_path, preserved
                    )
                    edited_files |= _edited_files_from_preserved(preserved)
                    for note in backup_notes:
                        print(f"   ⚠️  {note}")
                    try:
                        backup_path = _write_preserved_backup(
                            knowledge_base_path, preserved
                        )
                    except OSError as backup_error:
                        print(
                            f"❌ 保留片段备份写入失败：{backup_error}，已中止"
                        )
                        return 1
                    if preserved:
                        print(
                            f"   已并入上次中断留下的 {len(preserved)} 个片段"
                            "（重建后补写）"
                        )

        # 5. 写入文档（内置文件 + 重建前导出的已有片段）
        if edited_files:
            documents = [
                doc
                for doc in documents
                if _source_identity(
                    (doc.get("metadata") or {})
                    if isinstance(doc.get("metadata"), dict)
                    else {}
                )
                not in edited_files
            ]
        print("5. 将文档添加到RAG知识库...")
        try:
            # 分批写入（每批 200 条、失败重试一次）：一次性巨型调用在补写
            # 失败时无法定位进度，失败即丢失面板 / CLI 添加的知识
            _add_in_batches(rag_agent, documents, "内置文档写入")
            if preserved:
                _add_in_batches(rag_agent, preserved, "库内已有片段补写")
        except Exception as exc:  # noqa: BLE001 - 写入失败反映在退出码
            print(f"❌ 添加文档失败: {exc}")
            if preserved:
                hint = (
                    f"已备份到 {backup_path}，" if backup_path is not None else ""
                )
                print(
                    "   面板 / CLI 添加的片段本次未能全部补写，"
                    f"{hint}重跑脚本会自动并入并补齐"
                )
            return 1
        # 写入已全部成功：备份完成使命，立即清理（自检失败重跑时集合导出
        # 已包含这些片段，旧备份只会把期间删除的片段复活）
        _cleanup_preserved_backup(backup_path)
        print(f"✓ 成功写入 {len(documents)} 个内置片段")
        if preserved:
            print(f"✓ 成功补写 {len(preserved)} 个库内已有片段")
        print()

        # 6. 统计信息
        print("6. 知识库统计信息:")
        stats = rag_agent.get_stats()
        if stats.get("status") == "success":
            print(f"   - Collection: {stats.get('collection_name')}")
            print(f"   - 文档数量: {stats.get('total_documents')}")
            print(f"   - 存储路径: {stats.get('knowledge_base_path')}")
        print()

        # 7. 自检检索（strict：后端故障不能被吞成「未命中」）
        print("7. 测试知识检索...")
        test_queries = [
            "出差住宿标准是多少？",
            "航班延误了怎么办？",
            "机票应该提前多久预订？",
        ]
        hits = 0
        try:
            for query in test_queries:
                print(f"\n   查询: {query}")
                results = rag_agent.search_knowledge(query, top_k=2, strict=True)
                if results:
                    hits += len(results)
                    for i, doc in enumerate(results, 1):
                        metadata = doc.get("metadata") or {}
                        if isinstance(metadata, str):
                            import json

                            try:
                                metadata = json.loads(metadata)
                            except Exception:  # noqa: BLE001 - 元数据损坏时只影响展示
                                metadata = {}
                        title = (
                            metadata.get("title", "Unknown")
                            if isinstance(metadata, dict)
                            else "Unknown"
                        )
                        distance = doc.get("distance", 0.0)
                        print(f"      [{i}] {title} (相似度: {distance:.3f})")
                else:
                    print("   ⚠️  未找到相关文档")
        except Exception as exc:  # noqa: BLE001 - 自检失败要反映在退出码
            print(f"❌ 自检检索失败: {exc}")
            return 1
        if not hits:
            print("❌ 自检检索全部未命中，知识库可能不可用")
            return 1

        print()
        print("=" * 70)
        print("知识库初始化完成！")
        print("=" * 70)
        return 0

    finally:
        # 确保资源被正确清理
        if rag_agent:
            print("\n正在清理资源...")
            try:
                rag_agent.close()
            except Exception:
                pass
            print("✓ 资源清理完成")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="初始化 RAG 知识库（Milvus Lite）")
    parser.add_argument(
        "--documents",
        default=None,
        help="要导入的文档目录（默认 <技能目录>/data/documents；也可用 ALIGO_KB_DOCS_DIR）",
    )
    args = parser.parse_args()
    sys.exit(main(documents_dir=args.documents))
