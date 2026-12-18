# WorkMate AI · 企知助手

**电脑用满三年就能自动换新吗？** 这份虚构制度把 36 个日历月列为申请条件，员工还需要说明设备对工作的影响，申请须经 IT 审核。企知助手把这条回答拆成可核对的条件，点击「最低年限」可以回到 DOCX 表格第 2 行第 2 列，查看原句。

[启动演示](#启动演示) · [工作流](#工作流) · [五个验证样例](#五个验证样例) · [浏览器测试](frontend/e2e/policy-agent.e2e.ts)

![制度分析助手展示工具调用顺序、候选条件与原文定位](docs/policy-agent.png)

## 启动演示

这是 V1.4 的**离线展示版**，附虚构企业资料。模型和向量服务通过内存 HTTP 模拟响应。LangGraph 调度、文档解析、Qdrant 检索、权限检查、引用核验和页面交互都在本机运行。无需 API Key。

推荐 macOS、Python 3.14、uv、Node.js 24 和 npm。首次安装依赖需要访问软件包仓库。克隆后在仓库根目录执行以下命令。

```sh
(cd backend && uv sync --frozen --group policy --group hybrid --group dev)
(cd frontend && npm ci)
WM_PROVIDER=mock backend/.venv/bin/python -IBu scripts/offline_demo.py --policy-agent
```

1. 打开 [本机演示页](http://127.0.0.1:18165)，点击「新建对话」→「制度分析助手」→「满三年自动批准？」。
2. 左侧查看工具调用和混合检索命中，右侧展开「最低年限」的原文定位。试试「月末满期日怎么算？」。
3. 点击「无依据问法」，观察没有差旅制度证据时流程如何停止。按 Ctrl+C 结束演示并清理临时数据库。

## 工作流

```mermaid
flowchart LR
    A[员工提问] --> B[权限与发布版本]
    B --> C{模型节点}
    C -->|调用工具| D[混合检索]
    D --> C
    C -->|读取证据| E[同版本原文与坐标]
    E --> C
    C -->|提交候选| F[Pydantic 结构检查]
    F --> G[核对七项条件与引用]
    G -->|核验通过| H[只读展示与原文定位]
    C -->|缺少依据| I[拒答]
    G -->|冲突或不匹配| I
```

| 设计问题 | 实现 |
| --- | --- |
| 工具由谁决定调用？ | [LangGraph 状态图](backend/src/workmate/intern_flow.py) 使用 LangChain Core 消息。模拟模型按工具协议提议操作，服务端限制工具名称、参数和次数。 |
| 如何找证据？ | [检索器](backend/src/workmate/intern_retrieval.py) 在授权版本内结合 Qdrant 内存向量检索与 BM25，通过 RRF 融合、前五项重排，显示前三项。 |
| 为何检索后还要读原文？ | 排名靠前的片段未必覆盖所有条件。取证工具读取同一版本原文，[解析器](backend/src/workmate/structured_documents.py) 保留 PDF 页码及 DOCX 段落、表格坐标。 |
| 如何发现错误？ | [服务端规则](backend/src/workmate/policy_rules.py) 校验适用对象、年限、性能影响、重复申请、借用例外、审批人和满期日计算，并检查版本、引文及字符区间。 |
| 用户看到什么？ | [FastAPI](backend/src/workmate/intern_api.py) 通过 SSE 发布进度，[React 和 TypeScript 界面](frontend/src/PolicyAgent.tsx) 展示步骤、模拟用量、核验结果和原文。 |

## 五个验证样例

[可见开发样例](evals/v13/cases.json) 采用同一份虚构设备制度，包含三种可答题、一种缺少依据的提问和一种制度冲突。离线复跑中，可答题的字段和引用均通过 3/3，拒答符合预期 2/2。三道可答题的 Recall@3 均为 1.0，仅衡量指定目标块的命中。七项条件来自同版本全文取证。

```sh
cd backend
.venv/bin/python -m pytest -q -c pyproject.toml ../tests/backend/test_policy_agent.py
.venv/bin/python -IB ../tests/backend/trial_policy_agent.py
```

样例结果默认写入本地 `.local/v14-policy-agent-eval/comparison.json`。要复现上图，先停止演示服务，安装好 Chrome，然后从仓库根目录运行以下命令。

```sh
. backend/.venv/bin/activate
(cd frontend && npm run e2e)
```

## 适用范围

- 单机、单进程、虚构身份和临时 SQLite。制度分析只读，不能据此认定员工个人资格或代为审批。
- 支持可解析的文字型 PDF、简单 DOCX 表格和 Markdown 等格式。扫描件、复杂结构及模板外的通用制度抽取不在展示范围内。
- 小样本用于复现流程。模拟向量、模拟用量和规则化候选无法衡量真实模型质量、费用或跨领域表现。
- 展示仓库从已归档的 V1.4 独立整理，移除了真实联调入口和本机运行记录。仅供项目展示，暂未授予开源许可。
