# Aligo 智能旅行助手

[![CI](https://github.com/JJJY9/aligo-travel-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/JJJY9/aligo-travel-assistant/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12-blue)
![License](https://img.shields.io/badge/license-MIT-green)

基于**大语言模型**（默认 DeepSeek，兼容任意 OpenAI 兼容接口）与 **AgentScope** 的多智能体差旅助手：
LLM 语义意图识别、两层记忆、Milvus Lite RAG 知识库、联网搜索、优先级并行调度，以及一个开箱即用的 Web 面板与 CLI。

> **English TL;DR** — A local-first, multi-agent travel-planning assistant built with **FastAPI + AgentScope** and any OpenAI-compatible LLM (DeepSeek by default). Two-tier memory (in-process/Redis short-term; JSON/PostgreSQL long-term), a Milvus Lite RAG knowledge base with web maintenance, parallel Plan-and-Execute agents with live SSE progress, and a dependency-free web UI (sessions, memory/usage panel, trip management with calendar/CSV/ICS export and import, JSON backup & idempotent restore, knowledge maintenance, self-diagnostics). A CLI covers maintenance (`preferences`, `trips`, `trip-calendar`, `trips-dedupe`, `trips-export`, `trips-import`, `sessions*`, `user-export` / `user-import`, `kb-*`, `eval`, `doctor`). Tests run without API keys; CI covers Python 3.10/3.12 with Redis and PostgreSQL.

> **实现现状**：本仓库是可直接运行的本地实现——短期记忆默认进程内滑动窗口，长期记忆默认 JSON 文件（`data/memory/`），RAG 使用 Milvus Lite 本地向量库；Redis / PostgreSQL 为可选生产存储后端（配置 `REDIS_URL` / `DATABASE_URL` 启用，未配置或连接失败自动回退）。「关键指标」为开发期实验口径，仓库不附带线上指标。

## 界面预览

| 对话与执行路线（浅色） | 深色模式 |
|---|---|
| ![对话与执行路线](docs/screenshots/webui-answer-light.jpg) | ![深色模式](docs/screenshots/webui-answer-dark.jpg) |
| **记忆与用量面板**（行程 / 统计 / 7 天趋势） | **欢迎页**（会话搜索 / 置顶） |
| ![记忆与用量面板](docs/screenshots/webui-memory.jpg) | ![欢迎页](docs/screenshots/webui-welcome.jpg) |
| **会话归档**（已归档视图 / 恢复） | **快捷键帮助**（按 `?` 打开） |
| ![会话归档](docs/screenshots/webui-archive.jpg) | ![快捷键帮助](docs/screenshots/webui-shortcuts.jpg) |

![知识库维护：查看 / 新增 / 编辑 / 删除知识片段](docs/screenshots/webui-knowledge.jpg)

界面为 **FastAPI + 无构建前端**（原生 HTML / CSS / JS，无需 Node），启动方式见「Web 界面」。

## 核心功能

### 智能意图识别
- LLM 语义理解（不使用关键词匹配），支持 6 大类意图：行程规划 `itinerary_planning`、记忆查询 `memory_query`、偏好管理 `preference`（识别「还喜欢」追加 / 「搬家到」覆盖）、知识问答 `rag_knowledge`、实时信息 `information_query`、事项收集 `event_collection`
- 意图阶段只暴露技能元数据（Progressive Disclosure），执行阶段按需懒加载

### 两层记忆
- **短期记忆**：默认进程内滑动窗口（最近 10 轮）；配置 `REDIS_URL` 后用 Redis（按用户 + 会话隔离，跨进程共享）
- **长期记忆**：默认 JSON 文件（`data/memory/{user_id}.json`）+ 异步总结；配置 `DATABASE_URL` 后用 PostgreSQL
- 滚动摘要（最近 10 轮 ≤200 字）、偏好追加 / 覆盖识别、行程历史与统计；PostgreSQL 偏好快照缓存 5 秒，配置 Redis 时按共享版本键跨进程即时失效
- 删除 / 导入 / 末轮删除等关键路径带防复活墓碑与会话纪元；故障与「真的没有记录」区分提示

### RAG 知识库与混合检索
- Milvus Lite 本地向量库 + BGE-small-zh-v1.5（本地部署，`RAG_EMBEDDING_MODEL` 可换其它本地模型，阈值 `RAG_MIN_SCORE` 默认 0.5），按小节切分（≤400 字），Top-K=5，附 Top 3 参考片段与来源
- **混合检索**：向量 + BM25（中文按字符二元组）双路召回、RRF 融合；可选 `RAG_RERANK_MODEL` cross-encoder 精排（默认关闭）。BM25 索引进程内缓存、写入即时失效，构建 / 重排失败自动回退纯向量（索引 TTL / 片段上限 / 锁等待等调优见 `.env.example` 的 `RAG_BM25_*`）
- 知识维护：面板与 CLI 增删改查、分类筛选、语义检索、查重 / 清理、JSON 导出导入；离线检索评测（`cli.py eval`，hit@1/3/5 + MRR，不调用大模型）
- 状态可观测：集合名 / 片段数 / 向量维度，空库、缺模型、维度不一致都按不可用判定，避免「健康徽标 + 问答全空」（`cli kb` 退出码可直接当健康门禁）

### 行程规划：约束求解与校验
- 需求提取（预算 / 必去项 / 天数，支持「两天半」「住3晚」「一个月」等时长写法）→ 确定性求解分配必去项到每日时间窗（运行环境装有 ortools 时优先 CP-SAT，否则贪心）→ 五项校验（天数、时间冲突、预算、必去项、费用复核）
- 校验未通过带原因重生成一次（`PLAN_REPAIR_ENABLED` 默认开、`PLAN_REPAIR_ATTEMPTS` 默认 1 次、上限 3），仍失败保留原行程并返回 `validation`，回复附「⚠️ 未通过行程校验」
- 中文日期 / 预算 / 必去项等解析口径与去重身份统一（`2026-1-5`、`2026/3/12`、`2026年3月12日`；「浙江省杭州市」「杭州市」≈「杭州」，繁体与汉字间空白同口径；9999-12-31 返程占位按单日）；金额支持「一万五 / 1万5千 / 1万2000」尾数，「每天预算」按分项而非整趟总额

### 调度与执行
- Plan-and-Execute：IntentionAgent → OrchestrationAgent → 技能子智能体；同优先级 asyncio 并行，固定 DAG 依赖只上调优先级不下调
- 持久化执行：执行检查点（`data/runtime/checkpoints`）失败重试复用已成功步骤；`/api/chat*` 支持 `idempotency_key` 幂等回放
- 稳定性：熔断器（半开单试探）、指数退避重试（尊重 `Retry-After`，整轮 300 秒预算）、健康检查（`cli.py health`）

### 技能一览（12 个）

| 技能 | 职责 |
|---|---|
| `plan-trip` 行程规划 | 每日时间表 / 住宿 / 餐饮 / 交通 / 注意事项，信息不完整也给出合理建议 |
| `event-collection` 事项收集 | 出发地 / 目的地 / 起止时间 / 目的，主动推断缺失信息 |
| `preference` 偏好管理 | 追加 / 覆盖识别，任意自定义偏好类型 |
| `memory-query` 记忆查询 | 行程 / 偏好 / 历史对话，区分「无记录」与「暂不可用」 |
| `query-info` 信息查询 | DuckDuckGo 搜索 + LLM 摘要 + 天气 |
| `ask-question` 知识库问答 | Milvus Lite RAG，返回参考来源 |
| `trip-budget` / `packing-list` / `travel-checklist` / `local-transport` / `safety-tips` / `trip-notes` | 预算 / 行李 / 行前检查 / 市内交通 / 安全 / 贴士六个扩展技能（v2.0） |

### Web 界面
流式执行路线（SSE，逐站耗时、可回看）、会话历史（搜索 / 重命名 / 置顶 / 归档 / 深链接分享）、记忆与用量面板（偏好、行程、统计、7 天 tokens 趋势、运行指标）、行程管理（补录 / 编辑 / 去重 / CSV / HTML / ICS 导出 / CSV / ICS 导入）、一键 JSON 备份与幂等恢复（可先预览）、知识库维护、深浅主题与移动端布局、打印 / 快捷键。细节见「Web 界面」。

### 工程保障
- 备份导入导出 50MB 可恢复性（原子写、隔离备份、跨进程锁、PG advisory lock、并发导入互斥）
- 回归测试无需 API Key；CI 覆盖 Python 3.10 / 3.12 + Redis / PostgreSQL 服务容器（ruff + mypy + pytest）
- 评测骨架：规则验收 + 可选 LLM-as-Judge，18 类场景确定性生成 500 条用例（`cli.py eval-cases` / `eval-agent`）

### 关键指标（开发期口径）

| 指标 | 值 |
|---|---|
| 意图识别准确率 | 90%+（对比关键词匹配 +25%） |
| 知识库问答 / 偏好记忆准确率 | 95% |
| 系统响应时间 | 30 秒 → 15 秒（优先级并行） |
| 偏好缓存命中 | `/api/metrics` 的 `preference_cache`（hits / misses / version_invalidations） |

## 系统架构

```
用户输入
   ↓
IntentionAgent  意图识别 / 实体抽取 / 调度计划 / 技能元数据
   ↓
OrchestrationAgent  优先级调度 / 同优先级并行 / 记忆集成 / 动态实例化技能
   ↓
优先级 1（并行）：MemoryQuery · EventCollection · Preference · InformationQuery · RAGKnowledge
   ↓
优先级 2（依赖上批）：ItineraryPlanning（+ trip-budget / local-transport 等扩展技能）
   ↓
结果聚合与记忆更新（偏好 / 行程 / 对话）
   ↓
用户看到结果
```

### 一次 Web 对话的请求流程（SSE）

```mermaid
sequenceDiagram
    participant U as 浏览器
    participant W as FastAPI /api/chat/stream
    participant C as ConversationRuntime
    participant I as IntentionAgent
    participant O as OrchestrationAgent
    participant A as 子智能体（Skill）
    participant M as 记忆（Redis / JSON / PostgreSQL）

    U->>W: POST 消息（user_id / session_id）
    W->>W: 限流 / 熔断检查
    W->>C: ask(on_event)
    C->>M: 重载长期记忆、组装上下文
    C->>I: 意图识别（带重试）
    I-->>C: intents / agent_schedule
    C-->>U: SSE phase / plan
    C->>M: 写入用户消息
    C->>O: reply(intention)
    O->>A: 按优先级并行执行
    A-->>O: 结果 + 耗时
    O->>M: 保存偏好 / 行程
    O-->>C: 聚合结果
    C-->>U: SSE agent_start / agent_done
    C->>M: 写入助手消息（含执行元数据）
    C-->>U: SSE done（回复 + 用量 + 耗时）
```

RAG 检索在技能内使用 Milvus Lite（与记忆读写分离，进程内共享客户端）；SSE 每 15 秒发送 `: keep-alive` 心跳，浏览器断开时服务端取消本轮任务。

流内错误以 `error` 事件返回（熔断 / 存储故障 / 解析失败分别有固定文案，存储类另带 `status` / `retryable`）；非流式接口对模型侧失败返回 502、重试预算耗尽 503 + `Retry-After`；维护类接口存储故障 503、容量上限 409、请求非法 400，导入互斥冲突带可行动原因。

## 快速开始

### 1. 安装依赖

```bash
# 使用 requirements.txt 安装所有依赖
pip install -r requirements.txt

# 或者手动安装核心依赖（Windows 用户注意下方向量数据库的平台差异）
pip install "setuptools>=69.0.0,<85"  # milvus_lite 依赖（上界与 requirements.txt 一致）
pip install agentscope==1.0.16        # 多智能体框架
# agentscope 1.0.16 的元数据未声明以下隐含依赖（缺失会导致 import 失败）：
# mcp 必须保持 <2（2.x 移除了 streamablehttp_client），greenlet 供 SQLAlchemy asyncio 使用
pip install mcp==1.30.0 tqdm==4.70.1 greenlet==3.5.6
pip install PyYAML==6.0.4             # 技能 frontmatter 解析（utils/skill_loader.py 顶层 import）
# 向量数据库（macOS / Linux）：pymilvus 的 milvus_lite extra 自动安装 milvus-lite
pip install "pymilvus[milvus_lite]==3.0.4"
# 向量数据库（Windows）：milvus-lite 无 Windows wheel，单独锁定 3.x（与 requirements.txt 一致）
pip install "pymilvus==3.0.4" "milvus-lite==3.2.2"
pip install sentence-transformers==6.3.0    # Embedding模型
pip install rich==15.0.0                    # CLI界面
pip install fastapi==0.162.0 uvicorn==0.54.0  # Web 界面
pip install tzdata==2026.6                  # Windows / 无系统时区库的容器：ICS 的 TZID 需要
pip install ddgs==9.16.1                    # 网络搜索
pip install redis==8.1.0 "psycopg[binary]==3.3.9"  # 生产存储后端（启用 REDIS_URL / DATABASE_URL 前安装）
```

也可以安装 [Releases](https://github.com/JJJY9/aligo-travel-assistant/releases) 中的 wheel（含 Web 静态资源与技能代码）。注意：Releases 上最新正式版仍是 v1.6.0（6 个技能），v2.0 能力（12 技能、固定 DAG、行程约束校验等）已合入 main、尚未发布新 wheel；需要时从源码安装或从 main 自建：

```bash
# 从 Releases 页面下载 wheel 后安装（文件名以页面实际文件为准）
pip install ./aligo_travel_assistant-<版本>-py3-none-any.whl
aligo-web        # 启动 Web 界面（也可用 python -m webapp.server）
aligo            # 启动交互式 CLI
```

从 main 构建的 wheel 版本号带 `.devN` 后缀（如 `aligo_travel_assistant-2.0.0.dev0-py3-none-any.whl`），与正式版可区分，请勿混用同一缓存 / 分发目录。wheel 安装后数据目录为平台用户目录（`%LOCALAPPDATA%/aligo/data` 或 `$XDG_DATA_HOME/aligo/data`），可用 `ALIGO_DATA_DIR` 指定；源码运行时为 `<仓库>/data`。从 v1.6.0 升级时旧数据不会自动搬移，`doctor` 的「数据目录」检查会给出 WARN。`config_local.py` 按当前运行目录加载，wheel 形态只读取 `API_KEY = "..."` 字面量。

> 落盘权限：POSIX 下应用新建的数据目录按 0700、记忆 / 备份 / 导出文件按 0600 创建，存量 0644 的记忆与备份会在加载 / 备份时收紧。Windows 的访问控制由目录 ACL 继承决定（`chmod` 不生效），共享主机上请把 `ALIGO_DATA_DIR` 与导出目录指向按用户隔离的位置（如 `%LOCALAPPDATA%`），并确认目录未对 `Authenticated Users` 授予读写权限；`doctor` 会提示 `config_local.py` 权限过宽的情况。

RAG 文档、嵌入模型与记忆数据属于运行时数据，不随安装包分发；技能目录可用 `ALIGO_SKILLS_DIR` 整目录替换（用 `aligo skills` / `aligo doctor` / `python cli.py skills` 确认技能数，源码 / 本仓库构建的 wheel 为 12 个）。

### 2. 配置模型

默认使用 **DeepSeek**（OpenAI 兼容接口），API 密钥二选一：

**方式一（推荐）：本地配置文件** —— 在项目根目录创建 `config_local.py`（已在 `.gitignore`）：

```python
API_KEY = "sk-你的密钥"
```

**POSIX 下请执行 `chmod 600 config_local.py`**：文件含 LLM API Key，且源码形态会执行其内容（组 / 其他用户可写时可被注入代码）；`doctor` 在权限对其他用户开放时会给出 WARN。Windows 请把该文件放在 `%USERPROFILE%` 等按用户隔离的目录（`config_local.py` 按当前运行目录加载）。

**方式二：环境变量**

```bash
# macOS / Linux
export LLM_API_KEY=你的API密钥

# Windows PowerShell
$env:LLM_API_KEY="你的API密钥"
```

- `LLM_API_KEY` 必填（[DeepSeek 开放平台](https://platform.deepseek.com)）；`LLM_MODEL_NAME`（默认 `deepseek-chat`）、`LLM_BASE_URL`（默认 `https://api.deepseek.com`）、`LLM_REQUEST_TIMEOUT_SEC`（单次 read 超时，默认 120 秒）可选；切换豆包 / OpenAI 等覆盖这几个变量即可
- 代理沿用标准 `HTTP(S)_PROXY` / `ALL_PROXY` / `NO_PROXY`；网络搜索额外支持 `DDGS_PROXY`
- 其它可调项（存储、限流、RAG、行程校验、数据目录等）见根目录 [`.env.example`](.env.example)；项目不会自动加载 `.env`，请自行 `export` / `$env:` 设置。`config_local.py` 仅用于提供 `API_KEY`

### 3. 初始化知识库

```bash
python .claude/skills/ask-question/script/init_knowledge_base.py
```

- 先加载后建库：任一文档读取失败即中止，不触碰现有知识库
- 重建保留面板 / `kb-add` 添加的额外片段（先写 `preserved_backup.json` 再补写，成功后清理）；面板编辑过的内置文档带 `user_edited` 标记，重建后不丢修改
- 维度不一致自动删旧集合按当前模型重建；分片带 `group / part / parts` 支持整组维护
- 末尾检索自检失败或全部未命中以退出码 1 结束（可直接用于 cron / CI）

### 4. 启动系统

```bash
python cli.py                     # 命令行界面
python cli.py --help              # 列出一次性命令（health / doctor / weather / kb / eval 等）
python cli.py --version           # 显示 CLI 版本后退出
python -m webapp.server           # Web 界面：http://127.0.0.1:8000
python -m webapp.server --version # 显示 Web 版本后退出
```

Web 默认只监听本机，可用 `--host` / `--port` 调整，或 `--uds /run/aligo.sock` 监听 Unix socket（仅 POSIX，供反向代理经 socket 转发；设置后忽略 `--host` / `--port`）。使用非环回地址启动会输出安全警告（请经反向代理提供认证与 HTTPS，见 [SECURITY.md](SECURITY.md)）。服务端默认只接受回环地址 / `*.localhost` / IP 字面量形式的 `Host`，经域名访问需设置 `ALIGO_ALLOWED_HOSTS=aligo.example.com,*.example.com`（未列入一律 400，防 DNS rebinding）。

---

## CLI 使用指南

### 启动

```bash
python cli.py
```

启动时仅扫描技能元数据（懒加载），首次调用某技能时才加载其代码。

### 内置命令

| 命令 | 说明 |
|------|------|
| `help` | 显示帮助信息 |
| `status` | 查看当前状态和记忆 |
| `health` | 检查 LLM 服务是否可用并显示熔断器状态 |
| `doctor` | 环境自检：Python / 依赖（含时区数据）/ API Key / 版本一致性 / 技能目录 / 数据目录 / 存储后端 / 嵌入模型 / 知识库 / LLM 连通性 |
| `clear` | 清空当前任务（保留长期记忆） |
| `history` | 查看历史行程 |
| `preferences` | 查看用户偏好 |
| `export` | 导出用户数据（偏好 / 行程 / 对话 / 统计）为 JSON + Markdown（`exports/`） |
| `exit` | 退出程序 |

### 一次性命令（不进入交互）

以下命令**大部分支持 `--json`**（退出码与文本模式一致），可直接接入脚本 / 监控；导出类命令（`kb-export` / `session-export` / `sessions-export` / `trips-export` / `trip-calendar` / `user-export`）与 `kb-add` / `kb-update` / `kb-delete` 不接受 `--json`，脚本请解析 stderr 或改用 Web 响应的 `X-Aligo-Export-*` / `X-Trips-Skipped` 等响应头：

- **健康与自检**：`python cli.py health` 返回 `OK` / `FAIL`（退出码 0/1，`--json` 输出 `{ok, message}`）；`python cli.py doctor [--json] [--offline|--no-network]` 逐项检查并给出修复提示，存在必须处理的问题时退出码 1（`--offline` 只跳过 LLM 连通性检查）；`python cli.py skills [--json]` 列出技能目录与可加载技能
- **知识库状态**：`python cli.py kb [--json]` 输出集合名 / 片段数 / 数据库路径，退出码 0/1；维度不一致、空库（0 片段）、显式配置的模型缺失都按不可用返回 1（`--json` 分别带 `dimension_mismatch` / `empty` / `model_unavailable`），无法推断维度时 stderr 警告且退出码 0
- **检索评测**：`python cli.py eval [--min-hit5 0..1] [--json]` 用 30 个问题离线计算 hit@1/3/5 与 MRR（纯向量口径，不调用大模型；默认阈值 0.8，低于时退出码 1；知识库未初始化时提示跳过）；`eval-cases [--count 500] [--seed 7] [--out cases.jsonl] [--force] [--json]` 确定性生成分层评测用例（目标已存在默认拒绝覆盖，`--force` 才覆盖）；`eval-agent [--count 20] [--seed 7] [--min-pass 0.0] [--json]` 调用真实意图模型按标准智能体集合计 Pass@1（默认 `--min-pass 0.0` 仅生成报告、不作为门禁；CI / 回归须显式设阈值，未配密钥或低于阈值退出码 1）
- **知识维护**：`kb-list [关键词]`、`kb-categories`、`kb-search <关键词> [--top-k N]`、`kb-show <id>`、`kb-add <file> [--category X] [--title Y]` / `kb-update <id> <file> [--category X] [--title Y]`（长内容自动拆分、整组替换；单篇上限 20000 字；`kb-update` 传 `--category ""` / `--title ""` 清除该元数据键，与面板清空输入框同口径）、`kb-delete <id> [--group]`、`kb-duplicates [limit]`（只读查重）、`kb-dedupe [--dry-run]`（每组保留最小 id）、`kb-export [path] [--stdout] [--force]`（默认 `exports/knowledge-export.json`） / `kb-import <file> [--dry-run] [--json]`（单次不限条数，但受全局 5 万条知识片段上限约束——知识管理导入 / `kb-import` / 面板添加写入前预检，越限拒绝；空库时导出失败与 `cli kb` 同口径）
- **偏好**：`preferences <user_id>`（列表值用「、」拼接）、`pref-set <user_id> <类型> <值> [--json-value]`（序列化上限 10000 字符，`--json-value` 写带类型值）、`pref-delete <user_id> <类型>`（只做精确删除，未设置返回 1）
- **行程**：`trips <user_id> [--query 关键词] [--status active|upcoming|past] [--today YYYY-MM-DD] [--json]` 按出发日期新→旧列出（带状态徽标与日期重叠提示）；`trip-add <user_id> --destination X --start YYYY-MM-DD [--origin X] [--end X] [--purpose X] [--json]`（日期严格 `YYYY-MM-DD`，与面板同一存储路径，自动去重）；`trip-update <user_id> <trip_id> [--origin X] [--destination X] [--start X] [--end X] [--purpose X] [--json]`（只改提供的字段，`--origin ""` / `--purpose ""` / `--end ""` 可清空，`--end ""` 把多日行程改回单日）；`trip-delete <user_id> <trip_id> [--json]`（同 id 多条时拒绝并提示先 `trips-dedupe`）
- **行程去重**：`trips-dedupe <user_id> [--dry-run] [--json]` 删除同路线 + 同起止日期的重复行程（保留最早一条；身份折叠首尾空白、大小写、行政后缀、省级前缀与繁简；歧义 id 拒绝并提示人工处理，`--dry-run` 与正式执行同样以退出码 1 结束）
- **行程导出**：`trips-export <user_id> [path] [--stdout] [--force] [--ics|--html] [--query 关键词] [--status ...] [--today ...]` 导出 CSV（UTF-8 BOM）/ iCalendar / 可打印 HTML 台账，与 Web 同一实现（默认 `exports/aligo_<用户>_trips.csv|.ics|.html`，已存在需 `--force`）；导出后用真实导入解析器做回导自检，提示会被跳过 / 按单日导出 / 重复 UID / 超过导入上限的条目（导出本身仍成功）。无法解析的原始返程日期经 `X-ALIGO-TRIP-END` 属性保真回导；日历 UID 为每条行程一次发放、永不改写（ICS 导入的行程复用文件里的完整 UID，换机 / 重建库后重导不产生新事件；升级前历史行程保持旧公式，直到下一次真正改动日期 / 路线）
- **行程导入**：`trips-import <user_id> <path> [--ics] [--dry-run] [--json]` 读取 CSV / iCalendar（自动识别；RFC 5545 折行 / 转义、排他 DTEND、`DURATION`、时区换算），同路线 + 同起止日期沿用去重；单次最多 5000 行，非法行 / 事件列出并跳过，未识别的 CSV 列以 `warnings` 提示而不是静默丢字段，`--json` 输出 `{ok, format, rows, created, updated, skipped, skipped_total, warnings, warnings_total}`；写入与备份恢复共用导入互斥并复核 50MB 导出体积；没有可导入项时退出码 1
- **单条行程日历**：`trip-calendar <user_id> <trip_id> [path] [--stdout] [--force]` 与 Web 同一渲染口径（含前一天提醒；默认 `exports/aligo_<用户>_<trip_id>.ics`）；同 id 多条时拒绝，缺出发日期返回 1
- **会话**：`sessions <user_id> [--archived|--all] [--query 关键词] [--json]` 列表（置顶优先、命中片段）；`session-show <user_id> <session_id> [--json]` / `session-title <user_id> <session_id> <标题|--reset> [--json]`（上限 60 字，`--reset` 恢复自动标题）/ `session-pin <user_id> <session_id> [--off] [--json]` / `session-archive <user_id> <session_id> [--restore] [--json]` / `session-delete <user_id> <session_id> [--json]`（删除消息与元数据、清理短期记忆与行程链接，不可恢复）/ `session-export <user_id> <session_id> [path] [--stdout] [--force] [--html]`（单会话 Markdown / 独立 HTML，默认 `exports/aligo_<用户>_<会话>.md`）；配置 PostgreSQL 但连接失败时拒绝执行
- **全量会话导出**：`sessions-export <user_id> [path] [--stdout] [--force] [--html]` 按最近更新导出全部会话（默认 `exports/aligo_sessions_<user>.md`，无会话返回 1）；无会话 ID 的历史消息不含在内（提示「另有 N 条无会话归属」，完整归档请用 `user-export`）
- **全量数据导出 / 恢复**：`user-export <user_id> [dir] [--with-knowledge]` 导出偏好 / 行程 / 会话元数据 / 统计 / 全部对话为 JSON + Markdown（默认 `exports/`；`--with-knowledge` 一体化备份知识库；不支持 `--json` 与 `--stdout`，脚本请解析 stderr 或改用 Web 响应头）；`user-import <user_id> <json_path> [--dry-run] [--skip-knowledge] [--json]` 幂等恢复（单份 50MB 上限、BOM 识别 UTF-8/16/32、时间戳归一、墓碑期会话跳过、重跑补齐；没有任何可恢复数据时退出码 1）；同一账号并发导入互斥
- **概览与天气**：`stats <user_id> [--json] [--today YYYY-MM-DD]` 汇总偏好 / 行程 / 会话统计（与面板同口径）；`weather <城市> [--json]` 当前天气与预报（Open-Meteo，无需 Key）

带 `--stdout` 的导出命令（`kb-export` / `session-export` / `sessions-export` / `trips-export` / `trip-calendar`）在 `--stdout` 模式下 stdout 只含导出内容、失败提示走 stderr；所有带 `[path]` 的导出命令省略路径时写入 `exports/`（默认名见各命令），已存在需 `--force` 覆盖；显式空路径按用法错误处理；选项可出现在位置参数前后、大小写不敏感；用户 / 会话 / 行程 ID 未通过字符集校验统一退出码 2；用法错误（含不支持的选项）统一退出码 2，运行期失败（数据不存在、无可导出 / 可恢复数据等）退出码 1。

### 脚本与监控示例

```bash
python cli.py health --json | jq -e '.ok'
python cli.py doctor --json | jq -e '.status == "ok"'
python cli.py skills --json | jq -e '(.skills | length) >= 6'
python cli.py kb --json | jq '{available, documents}'
python cli.py eval --json | jq -e '.skipped or .ok'
```

每次对话结束后显示 LLM 调用次数、token 用量与总耗时；`status` 查看累计用量；执行中实时显示各智能体耗时。

> **排障提示**：启动时出现 `No sentence-transformers model found ... mean pooling` 警告，说明本地模型目录缺少 `modules.json` / `1_Pooling/config.json` 等元数据（通常只复制了权重文件），从 HuggingFace 下载完整模型仓库即可；`doctor` 会检查并提示。
>
> Milvus Lite 3.x 在**非 ASCII 路径**（如用户名含中文）下可能无法写 Faiss 索引，请把项目放在纯英文路径后重新初始化；wheel 安装时知识库默认在 `%LOCALAPPDATA%\aligo\data\rag_knowledge`，同样请用 `ALIGO_DATA_DIR` 指向纯英文目录。初始化脚本会提前失败并给出提示。

---

## Web 界面

```bash
pip install -r requirements.txt   # 已包含 fastapi / uvicorn
python -m webapp.server            # 安装后也可直接执行 aligo-web
```

打开 <http://127.0.0.1:8000> 即可对话。

**界面能力**

- **执行路线**：SSE 推送 `phase` / `plan` / `agent_start` / `agent_done` / `done`，前端实时渲染路线图，每站单独耗时，生成中可停止；每轮助手消息随附 `_meta`（意图 / 调度 / 状态 / 耗时 / 用量），恢复历史会话时可回看
- **会话历史与搜索**：按日期分组（未来时间戳单独归入「未来」分组），点击恢复；标题与消息内容全文检索（命中片段高亮，归档会话匹配会提示切换）；大历史首屏只渲染最近 200 条，按批补入
- **会话管理**：重命名（内联编辑，清空恢复自动标题）、置顶、归档 / 恢复（「已归档（N）」视图）、删除、深链接分享（`?user=...&session=...`，非法值提示后忽略并从本地存储回退；顶栏「复制链接」）
- **即将出行**：侧栏按行程日期展示进行中 / 最近即将开始的行程（路线 / 日期 / 目的 + 目的地天气，3 天窗口内优先出发日预报），点击回到对应对话
- **记忆与用量面板**：在线编辑 / 删除 / 追加偏好（列表型原子追加、编辑带并发快照 409）、查看最近行程与统计（身份日期兼容点号 / 中文写法，带时间后缀按无日期处理）、补录 / 编辑 / 删除行程（日期重叠提示）、导入 CSV / ICS（先预览再确认）、按关键词 / 状态导出行程台账、一键清理重复行程（先预览）、存储后端与模型用量（调用数 / tokens / 平均耗时 / 近 7 天趋势）、运行指标（`/api/metrics`）、导出 JSON / Markdown、从备份恢复（可先预览）、知识库维护（见下）
- **知识库维护**：搜索 / 分页、分类筛选、新增 / 编辑（长内容自动拆分，可编辑整份或整组删除）、语义检索、查重 / 清理重复、检索评测、JSON 导出导入
- **消息操作**：复制、重新生成、编辑重发（`Ctrl/⌘ + Enter`）；停止 / 断流后前端对账约 12 秒，未确认时提示稍后刷新而不是断言未保存；超 4000 字提问发送前拦截；Markdown 支持表格 / 代码块 / 复制按钮
- **其它**：打印 / 导出 PDF（打印样式隐藏侧栏与操作区）、`Ctrl/Cmd + K` 或 `/` 聚焦搜索、`Esc` 清空 / 关闭、`?` 打开快捷键帮助；焦点管理、`role=status` 播报等键盘与读屏可达性；深浅主题与移动端抽屉布局

**接口观测与限流**

- 所有 `/api/` 响应带 `X-Request-ID`（透传清洗后的请求头值，缺失时自动生成）；访问日志默认单行文本，`LOG_FORMAT=json` 时输出合法 JSON；异常 traceback 统一脱敏压成单行
- gzip（≥1KB，SSE 不压缩）；`GET /api/metrics` 进程内请求指标（计数 / 状态 / Top 路径 / 平均、最大、P50、P95 / 熔断器 / 限流后端），`GET /metrics` 提供 Prometheus 文本端点（多实例分别采集）
- 限流：对话默认单用户 30 次 / 分 + 单 IP 120 次 / 分（`CHAT_RATE_LIMIT` / `CHAT_RATE_LIMIT_IP` / `CHAT_RATE_WINDOW_SEC`）；知识库操作 60 次 / 分（`KB_RATE_LIMIT`）、导入 1200 次 / 分（`KB_IMPORT_RATE_LIMIT`，行程导入共用）、天气 30 次 / 分（`WEATHER_RATE_LIMIT`）、面板读 600 次 / 分（`READ_RATE_LIMIT`）、写 240 次 / 分（`WRITE_RATE_LIMIT`）；配置 `REDIS_URL` 后多实例共享额度，故障自动回退并在 60 秒后重试。429 带 `Retry-After`（剩余秒数）与 `X-RateLimit-*` 头
- 高开销只读接口（`/api/doctor`、知识库搜索 / 评测、`/api/weather`）与全量读取 / 导出类接口要求**同源客户端标记**：面板自动携带 `X-Aligo-Client: web`，脚本调用同样需要携带该头（或提供 `Sec-Fetch-Site: same-origin`），否则返回 403
- 反向代理后设 `TRUST_PROXY_HEADERS=1` 按 `X-Forwarded-For` 最后一跳取客户端 IP（只信任 `TRUSTED_PROXY_CIDRS`，多层代理设 `TRUST_PROXY_HOPS`）；Unix socket 反代需另设 `TRUST_PROXY_UNIX_SOCKET=1` 才会采信 XFF（否则所有客户端合入同一 `unknown` 限流桶并告警）；IPv6 默认按 `/64` 聚合（`RATE_IPV6_PREFIX_LEN`）
- 安全响应头：CSP（仅同源脚本）、`nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、`Permissions-Policy`；`/docs` / `/redoc` / `/openapi.json` 默认关闭（`ALIGO_ENABLE_DOCS=1` 开启）；`/api/` 一律 `Cache-Control: no-store`
- 探活：`/`、`/api/health`、`/api/metrics`、`/metrics` 支持 `HEAD`；`/api/health` 的 **HTTP 状态恒为 200**，降级信息在 body 的 `status` 字段（`ok` / `degraded`）——就绪探针请只看 `skills.ok` / `has_api_key` 等静态条件，body 的 `status` 含熔断状态，直接当就绪探针会把 OPEN 实例推进 HALF_OPEN 后永久摘除；HSTS 由 TLS 反代下发（应用侧默认关闭，`ALIGO_HSTS_MAX_AGE` 可开）
- `SECURITY.md` 提供漏洞报告方式与对外部署注意事项（反向代理超时、请求体时限等）

**接口**

| 方法 | 路径 | 说明 |
|------|------|------|
| POST | `/api/chat` | 发送消息（一次性返回；`user_id` 必填，可选 `session_id` / `idempotency_key` / `timezone`；响应含 `persisted`） |
| POST | `/api/chat/stream` | SSE 流式执行进度，最后返回完整结果；`done` 事件同样带 `persisted`；同键重复提交只回放并标记 `idempotent_replay` |
| GET | `/api/health` | 版本 / 模型 / 技能数 / 存储与限流后端状态；`status=degraded` 仅在熔断 OPEN/HALF_OPEN、`skills.ok=false`（目录缺失或全部损坏）或 JSON 长期后端 `data_dir_ok=false` 时出现；存储 / 限流回退不改变 `status`，看 `storage.short_term_degraded` / `storage.long_term_degraded` / `rate_limit_degraded` 与 `/metrics` 的 `aligo_*_degraded` 指标（详见上节探活说明） |
| GET | `/api/doctor` | 环境自检（`network=true` 时含 LLM 连通性检查；熔断打开 / 半开时附加检查项；顶层 `degraded` 与 `/api/health` 的熔断降级判定同口径，技能 / 数据目录问题由 `status=fail` 反映） |
| GET | `/api/metrics` | 进程内 `/api` 请求指标（计数 / 状态分布 / Top 路径 / 平均、最大、P50、P95 / 熔断器 / 限流后端） |
| GET | `/metrics` | Prometheus 文本指标（请求 / 熔断 / 缓存会话 / 技能可用性与数量 / 限流与存储降级；多实例分别采集） |
| GET | `/api/status` | 用户数据概览（偏好 / 行程统计 / 对话数 / 用量与 7 天趋势；`tz` / `today` 可指定时区与「今天」） |
| GET | `/api/weather` | 目的地天气（Open-Meteo；成功缓存 10 分钟，失败沿用 1 小时内旧数据并标 `stale`） |
| PUT | `/api/preferences/{type}` | 新增 / 覆盖偏好（列表型 `append` 原子追加；编辑带 `expect` 快照，并发修改 409；两者可组合，条件追加同样校验快照） |
| DELETE | `/api/preferences/{type}` | 精确删除一条偏好（类型含首尾空白时不隐式回退） |
| GET | `/api/knowledge` | 知识库状态（集合名 / 片段数 / 是否可用 / 向量维度与 `dimension_mismatch` / `dimension_unreadable`） |
| GET | `/api/knowledge/documents` | 知识片段列表（`limit` / `offset` / `q` / `category`，按 id 倒序） |
| POST | `/api/knowledge/documents` | 新增知识片段（`content` / `metadata`；首次调用加载嵌入模型） |
| PUT | `/api/knowledge/documents/{id}` | 更新片段（多分片按整组替换，支持 `expect*` 并发快照；内容上限 20000 字；省略 `metadata` 沿用现有元数据，显式 `null` 返回 422，清空请传 `{}`） |
| GET | `/api/knowledge/documents/{id}/group` | 片段所属整篇文档（多分片按 `part` 拼接，供「编辑整份」回填） |
| DELETE | `/api/knowledge/documents/{id}` | 删除片段；`group=1` 整组删除（多分片不能单条删，返回 400） |
| GET | `/api/knowledge/categories` | 分类统计（面板筛选下拉框） |
| GET | `/api/knowledge/search` | 语义检索（`q` / `top_k`，返回相似度） |
| GET | `/api/knowledge/eval` | 离线检索评测（30 个问题，hit@1/3/5 与 MRR，不调用大模型） |
| GET | `/api/knowledge/duplicates` | 内容完全相同的独立片段组（与 `kb-duplicates` 同一实现；`limit=0` 最多返回 2000 组并带 `truncated` 标记，无上限审计请用 CLI `kb-duplicates 0`） |
| POST | `/api/knowledge/duplicates/cleanup` | 清理重复片段（默认 dry-run；必须 JSON body） |
| GET | `/api/knowledge/export` | 导出全部知识片段为 JSON（空库 503；超过 50MB 面板导入上限 413） |
| POST | `/api/knowledge/import` | 批量导入知识片段（单次 ≤20000 条；`dry_run=1` 预览；写锁忙快速 503） |
| POST | `/api/knowledge/import/preview` | 预览整个知识备份（校验 / 去重计数，不写库） |
| GET | `/api/sessions` | 会话列表（`limit` / `offset` 分页与 `total`；`q` 全文搜索带命中片段；`archived=true` 归档视图与 `archived_count`） |
| GET | `/api/sessions/{id}` | 会话详情（助手消息渲染为 Markdown 并附执行元数据；独立并发槽 4） |
| PUT | `/api/sessions/{id}/title` | 设置 / 清除会话标题（空字符串恢复自动标题） |
| PUT | `/api/sessions/{id}/pin` | 置顶 / 取消置顶 |
| PUT | `/api/sessions/{id}/archive` | 归档 / 恢复（只从列表隐藏，不删消息） |
| GET | `/api/sessions/{id}/export` | 单会话导出（默认 Markdown，`format=html` 独立 HTML；超 50MB 413） |
| GET | `/api/sessions/export` | 全部会话导出（Markdown / HTML；无会话归属消息经 `X-Aligo-Export-Skipped-Unassigned` 计数） |
| DELETE | `/api/sessions/{id}` | 删除会话与元数据（行程保留、链接清空） |
| DELETE | `/api/sessions/{id}/last-turn` | 删除最后一轮（`expect` / `turn_id` 精确匹配；长回合占用 409）；同路径 POST 走 JSON body |
| GET | `/api/export` | 导出长期记忆（JSON / MD；`with_knowledge=1` 带知识库，知识轴超限时省略知识段并带 `X-Knowledge-Omitted`；恢复时会被跳过的行经 `X-Trips-Skipped` / `X-Preferences-Skipped` / `X-Knowledge-Skipped` 计数头预先提示，CLI `user-export` 走 stderr） |
| POST | `/api/import?user_id=` | 从备份恢复（仅 JSON，body `{backup: <导出 JSON>}`；幂等；50MB 上限；`dry_run=1` 预览；墓碑期会话跳过；实际未恢复返回 200 + `ok:false`；共享墓碑通道不可用时响应带 `tombstone_check_unavailable` 与 `warnings` 提示） |
| POST | `/api/trips` | 手动添加行程（同路线 + 同日期自动去重，返回 `trip_id` / `created` / `conflicts`） |
| GET | `/api/trips` | 历史行程列表（分页 / `order` / `q` / `status` / `today`，附日期重叠信息） |
| PUT | `/api/trips/{id}` | 更新行程（只修改提供的字段；`origin` / `purpose` / `end_date` 可显式 `null` 清空，`destination` / `start_date` 不能为空；完全重复返回 409，成功响应附日期重叠的 `conflicts`） |
| DELETE | `/api/trips/{id}` | 删除行程（同步统计与常去目的地） |
| GET | `/api/trips/{id}/calendar` | 单条行程日历导出（含前一天提醒；`X-Aligo-Export-Truncated-End` / `Unimportable` 头） |
| GET | `/api/trips/calendar` | 全量行程日历导出（`X-Aligo-Export-Skipped` / `Truncated-End` / `Unimportable` / `Over-Limit` 头） |
| GET | `/api/trips/export` | 导出 CSV / HTML 台账 / ICS 合集（`format=ics` 或 `format=html`；`q` / `status` / `today` 过滤；回导自检 `X-Aligo-Export-*` 头） |
| POST | `/api/trips/dedupe` | 清理重复行程（JSON body `{user_id, dry_run}`，`dry_run` 默认 `true` 只预览；同 id 多行程列入 `ambiguous_ids`） |
| POST | `/api/trips/import` | 行程导入（JSON body `{content, timezone?, dry_run?}`；≤5000 行、50 万字符；`dry_run=1` 预览；与 `trips-import` 同一解析与去重语义） |

> 错误约定：4xx/5xx 响应体统一 `{"detail": "..."}`。`409` 通过 `X-Aligo-Error-Code` 区分 `capacity`（容量上限）与 `document_conflict`（并发编辑）；批量导入 / 恢复 / 去重部分完成时返回 `503` + `X-Aligo-Partial: 1` 与 `X-Aligo-Created` / `X-Aligo-Updated` / `X-Aligo-Removed` 计数头。可重试 `503` 带 `Retry-After: 5`，并发编辑 `409` 带 `Retry-After: 1`。

> 短期记忆进程内实现随重启清空（配置 Redis 后由 TTL 控制）；长期记忆与历史会话在 JSON 或 PostgreSQL 持久化。用户 / 会话 ID 限制为中文、字母、数字、下划线与短横线。服务默认只监听 `127.0.0.1`，按单机演示用途设计。

---

## 测试

### 回归测试（无需 API Key）

```bash
pytest tests/ -q
```

> Milvus Lite 是单文件数据库，同一时间只允许一个进程持有锁：不要同时跑两个 pytest 进程（或一边跑测试一边开着连知识库的 Web 服务），否则相关用例会因拿不到锁失败；等前一个进程结束后重跑即可。测试默认把运行时数据重定向到临时目录，不会改动仓库 `data/`。

主要覆盖：Web API / SSE / 会话 / 导出 / 知识库（`test_webapp.py`）、前端行为（Node `node:vm`，无 node 时跳过）、编排调度与记忆、存储一致性与回退（JSON / Redis / PostgreSQL）、知识库维护与评测、CLI 全部一次性命令与 JSON 输出、导出 / 导入 / 时区 / 限流等工具。

### 端到端测试（需要真实大模型）

```bash
python tests/test_cli_qa.py        # 完整跑通所有意图的 QA 测试
python tests/test_memory_system.py # 记忆系统（含 LLM 总结）
```

### 存储后端集成测试（需要 Redis / PostgreSQL）

```bash
docker compose up -d --wait
TEST_REDIS_URL=redis://localhost:6379/0 \
TEST_POSTGRES_DSN=postgresql://aligo:aligo@localhost:5432/aligo \
pytest tests/test_storage_integration.py -q
```

Windows PowerShell（没有 `VAR=... 命令` 前置赋值与反斜杠续行，需先设变量再执行）：

```powershell
docker compose up -d --wait
$env:TEST_REDIS_URL = "redis://localhost:6379/0"
$env:TEST_POSTGRES_DSN = "postgresql://aligo:aligo@localhost:5432/aligo"
pytest tests/test_storage_integration.py -q
```

CI 中通过 service 容器自动启用；未配置环境变量时相关用例自动跳过。

### 代码检查

```bash
ruff check .   # 代码风格
mypy .         # 类型检查
```

---

## 项目结构

```
aligo-travel-assistant/
├── agents/                          # 核心编排层
│   ├── intention_agent.py           # 意图识别（语义理解）
│   ├── orchestration_agent.py       # 协调器（优先级 + 并行调度）
│   ├── lazy_agent_registry.py       # 智能体插件注册器（懒加载）
│   └── conversation.py              # 对话运行时（Web 完整流水线）
├── .claude/skills/                  # Skill Plugins（12 个子智能体 / 技能）
│   ├── ask-question/                # RAG 知识库问答（含文档与向量库）
│   ├── event-collection/  plan-trip/  preference/  query-info/  memory-query/
│   └── trip-budget/  packing-list/  travel-checklist/  local-transport/  safety-tips/  trip-notes/
├── context/                         # 两层记忆（可插拔后端）
│   ├── memory_manager.py            # 记忆管理器（统一门面）
│   ├── storage.py                   # 存储工厂（Redis / PostgreSQL 自动启用与回退）
│   ├── short_term_memory.py         # 短期记忆（进程内 / Redis）
│   ├── long_term_memory.py          # 长期记忆（JSON 文件）
│   └── postgres_long_term_memory.py # 长期记忆（PostgreSQL）
├── utils/                           # 工具与稳定性（选列）
│   ├── circuit_breaker.py / llm_resilience.py   # 熔断 / 重试退避 / 健康检查
│   ├── exporter.py / stored_message.py          # 数据导出 / 历史消息渲染
│   ├── trip_export.py / trip_import.py / trip_conflicts.py  # 行程导出 / 导入 / 校验
│   ├── rate_limit.py / access_log.py            # 限流 / 访问日志
│   ├── milvus_client.py / knowledge_*.py / rag_eval.py / text_chunker.py  # 知识库
│   └── doctor.py / skill_loader.py              # 环境自检 / SKILL.md 加载
├── webapp/                          # Web 界面（FastAPI）
│   ├── server.py                    # API 服务（对话 / SSE / 会话 / 导出）
│   └── static/                      # 无构建前端（HTML / CSS / JS）
├── docs/screenshots/                # README 界面截图
├── tests/                           # 测试（多数无需 API Key）
├── data/                            # 运行数据（均不提交）
├── .github/workflows/               # CI（ruff + mypy + pytest）与 release
├── docker-compose.yml               # 本地启动 Redis + PostgreSQL（可选）
├── cli.py                           # CLI 主程序
├── config.py / config_local.py      # 配置 / 本地密钥（gitignored）
├── pyproject.toml                   # 打包与 ruff / mypy / pytest 配置
├── requirements.txt / requirements-ci.txt
├── CONTRIBUTING.md / SECURITY.md / CHANGELOG.md / .env.example
└── README.md                        # 本文件
```

---

## 技术栈

| 层 | 选型 |
|---|---|
| 框架 | AgentScope 1.0.16 · FastAPI / uvicorn · asyncio |
| 模型 | DeepSeek `deepseek-chat`（OpenAI 兼容，可切换豆包 / OpenAI 等） |
| 存储 | JSON 文件（默认）· PostgreSQL（可选）· Redis（短期记忆 / 共享限流，可选） |
| 检索 | Milvus Lite · BGE-small-zh-v1.5 · BM25 混合召回 · 可选 cross-encoder 精排 |
| 搜索 | DuckDuckGo（DDGS）· Open-Meteo 天气 |
| 界面 | 无构建 Web（原生 HTML / CSS / JS）· Rich CLI |

---

## 注意事项

### 模型配置
- 必须配置大模型 API 密钥（`LLM_API_KEY` 或 `config_local.py`）；默认 `deepseek-chat`，可切换服务商
- **兼容性说明**：agentscope 1.0.16 的流式解析在标准 OpenAI 兼容服务上有缺陷，项目统一使用**非流式**调用（进度经 SSE 展示）；`temperature` / `max_tokens` 通过 `generate_kwargs` 传入
- BGE 嵌入模型需下载到 `data/models/bge-small-zh-v1.5/`（仓库不含模型文件）：[HuggingFace](https://huggingface.co/BAAI/bge-small-zh-v1.5) / [ModelScope](https://modelscope.cn/models/BAAI/bge-small-zh-v1.5)

### 数据存储
- **默认（开箱即用）**：短期记忆进程内滑动窗口，长期记忆 JSON 文件
- **生产模式（可选）**：`REDIS_URL` 启用 Redis 短期记忆，`DATABASE_URL` 启用 PostgreSQL 长期记忆；未配置或连接失败自动回退（失败后 60 秒冷却重启用）。`requirements.txt` 已包含 `redis` / `psycopg`，按手动清单安装时也需补装，否则后端会静默回退
- **本地一键启动依赖**：`docker compose up -d --wait`（见 `docker-compose.yml`；`--wait` 要等健康检查通过才返回，否则首次 initdb 未就绪时应用会触发 JSON 回退、造成数据分叉），然后：

  ```bash
  export REDIS_URL=redis://localhost:6379/0
  export DATABASE_URL=postgresql://aligo:aligo@localhost:5432/aligo
  python cli.py        # 或 python -m webapp.server
  ```

  Windows PowerShell（`export` 在 PowerShell 里不存在，照抄会报错且变量没设上会静默回退）：

  ```powershell
  $env:REDIS_URL = "redis://localhost:6379/0"
  $env:DATABASE_URL = "postgresql://aligo:aligo@localhost:5432/aligo"
  python cli.py        # 或 python -m webapp.server
  ```

  cmd.exe（逐行执行）：

  ```bat
  set "REDIS_URL=redis://localhost:6379/0"
  set "DATABASE_URL=postgresql://aligo:aligo@localhost:5432/aligo"
  python cli.py
  ```

  `docker-compose.yml` 中 Redis 开启 AOF 并挂卷（删除墓碑 / 会话纪元跨重启仍有效，`docker compose down -v` 会清空）；PostgreSQL 的 `POSTGRES_*` 只在首次 initdb 生效，改过变量或复用旧卷后请 `docker compose down -v` 重新初始化，否则应用连不上并静默回退 JSON（回退期写入恢复后不合并）。

### 多实例部署（可选）

同一份代码可启动多个 Web 实例，共享 Redis / PostgreSQL 中的会话与限流额度：设置 `REDIS_URL` / `DATABASE_URL` 后以不同 `--port` 启动即可。要点：

- 限流、删除墓碑、会话纪元、知识库评测锁、会话版本键都在 Redis 中跨实例共享；`/api/health` 的 `rate_limit_degraded` 标记单进程回退
- 长期记忆、偏好、行程、会话元数据都在 PostgreSQL；多实例下**不要**使用默认 JSON 后端（文件在各实例本地，跨进程写会互相覆盖）
- 幂等缓存与按用户对话锁是进程内状态：丢失响应的重试若落到另一实例仍会重新执行，请配合会话粘滞（session affinity）
- 请求指标是进程内统计，需逐实例采集；Milvus Lite 是单进程文件锁，多实例不适合共享同一向量库文件
- 反向代理多实例时设 `TRUST_PROXY_HEADERS=1` 与 `TRUST_PROXY_HOPS`

### 知识库初始化
- 首次运行前必须初始化 RAG 知识库；文档位于 `.claude/skills/ask-question/data/documents/`
- 源码运行：`python .claude/skills/ask-question/script/init_knowledge_base.py`；wheel 安装：`aligo kb-init --documents <文档目录>`（或设 `ALIGO_KB_DOCS_DIR`）
- Milvus 数据库文件在 `.claude/skills/ask-question/data/rag_knowledge/milvus_lite.db`（wheel 安装为用户数据目录下）
- **Windows**：`requirements.txt` 按平台自动选择依赖（非 Windows 用 `pymilvus 3.0.4 + milvus-lite（extra 自动安装）`，Windows 用 `pymilvus 3.0.4 + milvus-lite 3.x`）；旧版 2.x 生成的 `milvus_lite.db` 需先删除再初始化（文件互不兼容，且可再生）

### 性能优化（已内置）
- 懒加载 + 并行调度 + 长期记忆总结缓存；存储连接复用、Web 会话缓存 LRU（上限 50，空闲 30 分钟回收）
- JSON 长期记忆按磁盘指纹跳过重复解析；批量写合并为一次原子写回
- PostgreSQL 自动补建消息索引（CONCURRENTLY）；知识库片段浏览按页取正文
- Web 前端按需渲染（面板关闭时每回合只刷新轻量部件）

---

## 已知限制

- **存储后端故障回退**：PostgreSQL 连接失败自动回退本地 JSON，故障期间的写入不会在恢复后自动合并（删除 / 元数据读写 / 偏好 / 行程 / 会话详情与列表读取等关键路径改为 503，不作用在回退库上）；多实例请勿使用 JSON 后端
- **Milvus Lite 单进程文件锁**：Web 服务打开知识库后，外部再跑 `init_knowledge_base.py` / `cli.py kb*` / `doctor` 会提示锁占用，请先停止 Web；非 ASCII 路径无法写 Faiss 索引
- **知识库目录在进程内固定**：切换 / 迁移知识库后需重启 Web 进程；半初始化（库在集合缺）按「集合不存在」提示
- **技能模块进程内缓存**：运行中修改技能脚本 / SKILL.md 不热更新，需重启；`ALIGO_SKILLS_DIR` 整目录替换
- **非流式回答**：受 agentscope 与 DeepSeek 流式解析限制，回答完成后一次性返回（进度仍实时展示）
- **CLI 管道输入编码**：管道模式逐行自动解码（UTF-8 优先、支持 BOM / UTF-16），GBK 与 UTF-8 歧义行提示设 `ALIGO_STDIN_ENCODING`；无回答的失败回合以退出码 1 结束，stdout 只保留命令输出
- **行程导入编码与上限**：面板识别 UTF-16 / UTF-8 / GB18030（Big5 等与 GB18030 重叠的编码请先另存为 UTF-8）；`content` ≤50 万字符、单次 ≤5000 行、请求体 2MB（按原始 UTF-8 字节）
- **备份恢复的边界**：50MB 逻辑上限；恢复按条目写入、非原子（失败可重跑补齐，残缺知识分片计入 `knowledge_skipped`）；本地优先去重（备份里重复问答的回答不追加）；跨后端迁移临近上限的备份可能在新后端 413，建议源端先清理；恢复期间导出返回 409
- **用户 ID 大小写 / Unicode 规范化**：大小写不敏感文件系统上仅大小写或规范形式不同的 ID 映射同一记忆文件，程序检测到不一致会拒绝访问并提示使用一致写法（PostgreSQL 后端是两个账号）；ID 另限 210 UTF-8 字节
- **限流与慢连接**：限流在请求体解析之后（schema 非法不消耗额度）；请求体读取有时限（普通 60 秒 / 导入 300 秒），但请求头阶段不设时限，对外部署必须由反向代理配置超时与连接数上限
- **幂等与断连**：幂等缓存是进程内状态（多实例需会话粘滞）；客户端断连按 499 记账，未确认落库的回合应先按会话历史对账再重试
- **天气**：上游并发与每分钟额度是进程内闸门（多实例按进程数放大，可用 `WEATHER_UPSTREAM_MAX_IN_FLIGHT` / `WEATHER_UPSTREAM_MAX_PER_MINUTE` 按进程数下调）；共享缓存需 Redis；境外中文小地名可能解析不准，建议改用英文城市名
- **限流键表上限**：进程内限流器有键表上限（`RATE_LIMIT_MAX_KEYS`，默认 10000），高基数部署请改用 Redis 后端
- **升级遗留**：隔离数据的大小写变体等边界与知识体积轴已按冻结策略只修崩溃 / 数据丢失级问题；旧版检查点目录（CWD 下 `data/runtime/checkpoints`）会在默认检查点存储初始化时（首次带回合号的编排回合，或删除会话 / 末轮）按 TTL 清理，可手动删除剩余目录

完整的历史细节与逐项修复记录见 [CHANGELOG.md](CHANGELOG.md)；安全报告与部署建议见 [SECURITY.md](SECURITY.md)。

---

## 未来规划

- [x] 完整实现 PostgreSQL 持久化存储（可选后端，`DATABASE_URL` 启用）
- [x] 完整实现 Redis 短期记忆（可选后端，`REDIS_URL` 启用）
- [x] Web 界面（SSE 流式执行进度、会话历史、深色模式；保持无构建前端）
- [x] 会话管理（搜索 / 重命名 / 置顶 / 归档、分页、编辑重发、Markdown / HTML 导出）
- [x] 知识库维护（Web / CLI 增删改查、分类筛选、导出导入、离线检索评测）
- [x] 行程管理（补录 / 编辑 / 去重、日历与 CSV / HTML 导出、CSV / ICS 导入）
- [x] 性能与可观测性（gzip、JSON 日志、请求 ID、限流、系统自检、请求指标）
- [x] 多实例部署（共享限流与跨进程会话存储；请求指标仍为进程内统计）
- [ ] 支持更多 LLM 服务商（当前任意 OpenAI 兼容接口可用）
- [ ] 回答逐 token 流式输出（依赖 agentscope 流式解析兼容性修复）

---

## 许可证

MIT License
