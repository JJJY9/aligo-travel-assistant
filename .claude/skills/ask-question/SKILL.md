---
name: ask-question
description: Use this skill when the user asks questions about travel policies, reimbursement, booking guides, city information, or any travel-related questions. Triggers when user asks "XX标准是多少", "如何XX", "XX怎么办", or any question format. This skill uses RAGKnowledgeAgent to retrieve answers from the knowledge base.
---

# Ask Travel Question (RAG 知识库问答)

回答用户关于差旅政策、报销、预订、城市指南等的问题，使用 **RAGKnowledgeAgent** 从本地知识库检索并生成答案。

## When to Use

- 用户问「XX标准是多少」「如何报销」「航班延误怎么办」等
- 需要基于企业/项目知识文档回答时

## Agent

- **RAGKnowledgeAgent** (`agents/rag_knowledge_agent.py`)
- 所有子 Agent 均使用 **model 对象**（非 model_config_name），需先创建模型（推荐 `create_chat_model()`，见下方示例）
- **异步**：`reply()` 为 `async`，需 `await`

## 初始化与调用

```python
import asyncio
from agentscope.message import Msg
from config_agentscope import create_chat_model, init_agentscope
from agents.rag_knowledge_agent import RAGKnowledgeAgent
import json

async def ask_question(user_query: str):
    init_agentscope()
    # 与 Web / CLI 同一工厂：非流式（stream=False）+ generate_kwargs；
    # 直接构造 OpenAIChatModel 时顶层 temperature/max_tokens 会被
    # agentscope 1.0.16 静默忽略，默认 stream=True 在当前依赖组合下会崩
    model = create_chat_model()
    # 嵌入模型路径从 config.RAG_CONFIG 读取，默认 data/models/bge-small-zh-v1.5
    # 知识库目录由 utils.knowledge_paths.default_knowledge_dir 解析（Web / CLI /
    # doctor 共用）：源码 checkout 默认 .claude/skills/ask-question/data/rag_knowledge，
    # wheel 安装默认 <用户数据目录>/rag_knowledge（Windows 为
    # %LOCALAPPDATA%\aligo\data\rag_knowledge，ALIGO_DATA_DIR 可覆盖）；
    # 设置 ALIGO_SKILLS_DIR 时跟随外部技能根。只有需要自定义位置时才显式传
    # knowledge_base_path
    rag_agent = RAGKnowledgeAgent(
        name="RAGKnowledgeAgent",
        model=model,
        collection_name="business_travel_knowledge",
        top_k=3,
    )
    user_msg = Msg(name="user", content=user_query, role="user")
    result = await rag_agent.reply(user_msg)
    return json.loads(result.content) if isinstance(result.content, str) else result.content

# 使用
data = asyncio.run(ask_question("北京的住宿标准是多少？"))
# data: {"status": "success"|"no_knowledge"|"error", "answer": "...", "retrieved_documents": [...], "query": "..."}
# error 时另带 message（依赖缺失 / 原生库加载失败 / 知识库未初始化，各自给出可执行提示）；
# 生成答案失败时 status=error 但可能仍带 answer，检索失败时无 retrieved_documents
```

## 返回格式

- `status`: `"success"` / `"no_knowledge"` / `"error"`
- `message`: 仅 `error` 时给出原因（缺依赖 / 原生库加载失败 / 知识库未初始化分型提示，直接来自 `init_error`）
- `answer`: 自然语言答案（生成答案失败时 status=error 但可能仍带 answer）
- `retrieved_documents`: 列表，每项含 `id`, `content`, `metadata`（检索失败时无此字段）
- `query`: 用户问题

## 知识库

- 路径：由 `utils.knowledge_paths.default_knowledge_dir` 统一解析——源码 checkout 默认 `.claude/skills/ask-question/data/rag_knowledge/`，wheel 安装默认 `<用户数据目录>/rag_knowledge/`（Windows `%LOCALAPPDATA%\aligo\data\rag_knowledge`，`ALIGO_DATA_DIR` 可覆盖；设置 `ALIGO_SKILLS_DIR` 时跟随外部技能根）；旧部署的 `rag_knowledge/` 仍作为回退
- 源文档：`data/documents/`，共 8 类（差旅标准、报销、预订、FAQ、紧急处理、平台指南、城市指南、环保）
- 首次使用前需执行：`python .claude/skills/ask-question/script/init_knowledge_base.py`（wheel 安装：`aligo kb-init --documents <文档目录>`）


## 回答生成指南

【回答要求】
1. 必须严格基于知识库中的信息进行回答，严禁编造。
2. 如果检索到的知识库信息与问题无关，或者信息不足以回答问题，请直接回答“知识库中没有相关信息”。
3. 回答要准确、简洁、有条理。
4. 如果有多个相关信息，可以分点说明。

请直接给出答案。
