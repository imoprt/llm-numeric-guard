# LLM Numeric Guard

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Snapshot](https://img.shields.io/badge/snapshot-2026--12-blue)
![Status](https://img.shields.io/badge/status-reference%20implementation-orange)

**面向结构化数据分析的 LLM 数字可靠性内核：发现模型转述生产数据时的数字偏差，回喂定向修复，并返回可解释、可门控的验证状态。**

它不负责让模型“更聪明”，也不替代确定性计算。它解决的是一个更窄、但在运营分析中很容易出错的问题：**事实已经由数据库或规则算对，模型在转述、汇总和归因时却把数字写错。**

例如：

- 设备 OEE 实际为 **78.3%**，模型写成 **68.3%**；
- 换型实际 **4 次**，模型写成 **14 次**；
- 实际转产 **600 枚**，模型写成 **60 枚**。

RAG / Grounding 解决“模型能否拿到正确上下文”，这个项目关注其后的一步：**模型输出的结论能否被逐项核对，在出错时被可控地修正，并把“能不能发布”交给确定性规则。**

> 本 README 对应 **2026-12-24 版现行代码快照**。相较早期三文件版本，核心从 391 行增加到 672 行，新增多信号五态聚合、发布决策、双覆盖率、统一词法层、流式完整聚合等能力；同时公开快照的依赖形态也有变化，见下方“运行前提”。

## 2026-12 更新摘要

- **修复回路统一走流式出口 `complete()`**：把 `llm_client.chat_stream` 聚合为完整文本；空流显式返回错误 `LLM 返回空内容`，不再把偶发 HTTP 200 空流当成功结论；透传 `caller / trace_id / round_seq`，使首调与修复轮共享调用轨迹。
- **统一数字词法层**：`normalize_num_text`（去千分位、过滤日期/时间）、`extract_number_tokens`、`separate_cjk_digits`（可选处理汉字紧贴数字）、`verify_legal_set`。
- **五态判定抽为可复用纯逻辑**：`compute_verification_fields`、`publish_decision`、`PUBLISH_BY_STATUS`、`SUPPRESS_STATUSES`，将验证状态映射到 `publish / hold / suppress`。
- **多信号五态聚合**：`aggregate_signals` 引入 `verification_method`（`DETERMINISTIC / RULE / LLM_JUDGE`）与 `AGGREGATION_POLICY_VERSION`；阻断信号的 `ERROR / FAIL` 优先，`LLM_JUDGE` 不能单独把整体抬成 `PASS`。
- **双覆盖率与防假通过信号**：`claim_verification_coverage` 衡量“说出的数字有多少进入比对”；`required_fact_coverage / required_findings_missing` 衡量是否漏掉必需事实，必需事实缺失时 `PASS` 降为 `NOT_VERIFIED`；另上报 `dropped_claims_after_repair`、`unsupported_claim_rate`。
- **统一输出解析与统计回填**：`parse_output_json`（取最后一个闭合 `json` 块、校验 `findings` 类型、bool 不当置信度、截掉未收尾 JSON 残片）与 `build_verify_stats`（`matched → verified`，透传必需事实计数）。
- **适配器与 Demo 同步**：`examples/domain_adapter.py`（由旧 `oee_wip_adapter.py` 更新而来）与 `examples/minimal_demo.py` 改为 mock `complete`；`finalize_with_repair` 不再接收外部 `llm_call`，新增 `caller / disable_thinking / reasoning_effort / trace_id`。

## 工作方式

```mermaid
flowchart LR
    A[首轮 LLM 输出] --> B[parse]
    B --> C[可选 pre_verify]
    C --> D[verify 对照业务真值]
    D -->|无偏差| E[compute_confidence / 五态与发布决策]
    D -->|有偏差| F[build_repair 定向修复消息]
    F --> G[内核 complete 聚合流式重生成]
    G --> B
    E --> H[带验证信息的最终结果]
```

核心入口是 `finalize_with_repair()`。业务域提供回调，内核不依赖具体表结构：

| 回调 | 作用 |
|---|---|
| `parse(full_text)` | 从 LLM 文本提取结构化结论与数字声明 |
| `verify(parsed)` | 用业务真值核对声明，返回偏差列表，并上报验证统计 |
| `compute_confidence(parsed)` | 返回业务置信度；内核继续原地补充标准验证字段 |
| `build_repair(discs)` | 将偏差转成回喂给模型的修复消息；返回空串时停止修复 |
| `pre_verify(parsed)` | 可选，在正式比对前做确定性归一化或清洗 |

修复轮由内核内部的 `complete()` 发起，不再接收外部 `llm_call`；新增关键字参数 `caller / disable_thinking / reasoning_effort / trace_id`。修复轮 `parse/verify` 抛异常时采用原子提交，保留上一轮文本与偏差状态，同时标记 `ERROR`；`build_repair` 返回空串（例如全部偏差语义不明确）直接停止。`MAX_REPAIR_ROUNDS=2`，`off_by()` 与 `build_repair_message()` 是配套小工具。

## 三个设计原则

- **业务无关。** 内核只提供通用数字词法、比对、修复回路、五态聚合与状态字段；哪些数字可信、如何归属、允许多大容差，全部由业务适配层声明。
- **定向修复，不重新归因。** 修复消息指出具体字段、错误值和正确值，要求模型只改数字、不改归因方向，默认最多回炉 2 轮。
- **不知道就说不知道。** `verified_ok` 是三态值；未上报覆盖率或统计无效时不会被当成验证通过，未知状态默认 `hold`。

## 运行前提与本次验证

> **公开快照的依赖边界：**2026-12 核心 `llm_numeric_guard.py` 在模块顶部导入部署环境的 `backend.services.llm_client.chat_stream` 与 `backend.services.ai_envelope` 三个发布决策常量。这两个内部模块不在本仓库中，因此**裸克隆不能直接成功运行**：即使 Demo 随后把 `guard.complete` 换成了 mock，也会先在导入阶段遇到 `ModuleNotFoundError: No module named 'backend'`。

- 在具备上述兼容模块的宿主项目里，从仓库根目录运行 `python examples/minimal_demo.py`；Demo 自身不访问真实 API，它把 `guard.complete` 替换为 `MockLLM`。
- 为核对本次快照，我们在临时环境中仅对缺失的两个模块做**内存占位**，未改动仓库源码：更新后的 Demo 成功跑通，首轮故意写错 3 处数字，1 轮修复后 3 处全部修正。

本次实际运行的关键输出：

```text
【Step 2】发现 3 处偏差：
  EQP-A 转产量：写了 60.0枚，实际应为 600.0枚
  EQP-B 换型次数：写了 14.0次，实际应为 4.0次
  EQP-C 停机时长：写了 0.1h，实际应为 2.1h

【结果汇总】
  修复轮数          : 1
  偏差净减少数      : 3
  剩余偏差数        : 0
  verification_status: PASS
  verified_ok       : True
  numeric_ok        : True
  覆盖率            : 100%  (6/6 个数字已比对)
  置信度分数        : 1.0
  LLM 总调用数      : 2（首次 1 次 + 修复 1 次）

✓ 已配置规则覆盖的所有数字偏差已在第 1 轮修复。
  注：覆盖范围外的数字（如 1.8h）未被本轮校验——这是已知局限，非 bug。
```

这是对流程的**最小演示，不是模型准确率基准或完整测试套件**。另外，三个文件均已通过 Python `compile()` 语法检查；`domain_adapter.py` 是制造 OEE 域的参照适配层，会导入核心，本次未做真实系统集成运行。

## 返回什么

`finalize_with_repair()` 返回 `parsed / full_text / confidence / repair_rounds / corrected / remaining / large_corrections`。其中 `corrected` 保留兼容，语义是偏差**净减少量**，不是实际改写次数。

`confidence` 中由内核计算的标准字段：

| 字段 | 含义 |
|---|---|
| `verification_status` | 五态：`PASS / FAIL / NOT_VERIFIED / UNMEASURED / ERROR` |
| `verified_ok` | 严格判断：仅 `PASS → True`；`FAIL / NOT_VERIFIED → False`；`UNMEASURED / ERROR → None` |
| `numeric_ok` | 宽松展示：未发现已知偏差；`ERROR` 为 `None`，不等同于已验证 |
| `publish` | 发布决策：`PASS → publish`；`FAIL / ERROR → suppress`；其余及未知态 `hold` |
| `verification_method` / `aggregation_policy_version` | 单信号域为 `DETERMINISTIC`；聚合域由多信号决定，策略版本默认 `v1` |
| `raw_number_count` | 全文独立数字词计数，仅作可观测性代理 |
| `numbers_detected / compared / verified / unverified` | 域上报的词法/验证统计 |
| `claim_verification_coverage` | 已比对声明覆盖率 `compared / detected`；兼容旧名 `verification_coverage` |
| `unsupported_claim_rate` | 未能进入比对的声明占比 |
| `required_fact_coverage` / `required_findings_missing` | 必需事实覆盖率与缺失数；有缺失时 `PASS → NOT_VERIFIED` |
| `dropped_claims_after_repair` | 修复后数字词减少的代理信号，防“删数字刷 PASS” |
| `initial_discrepancy_count / final_discrepancy_count / net_reduction` | 首轮偏差数、最终偏差数、净减少量 |
| `large_corrections` | 已消失且幅度超过 50% 的偏差列表，供复核归因强度；不是精确 resolved 账本 |

五态与发布决策的唯一权威映射是 `PUBLISH_BY_STATUS`：

| 状态 | 判定要点 | `publish_decision()` |
|---|---|---|
| `PASS` | 校验成功；`detected > 0` 且 `compared > 0`；已比较范围无偏差；若上报必需事实则无缺失 | `publish` |
| `FAIL` | 校验执行且最终仍存在偏差 | `suppress` |
| `NOT_VERIFIED` | 校验成功但没有可比声明，或必需事实缺失 | `hold` |
| `UNMEASURED` | 域未上报 `_verify_stats`、空字典或缺少 `detected` | `hold` |
| `ERROR` | `parse/verify` 抛异常，或 `_verify_stats` 格式不合法 | `suppress` |

多信号域使用 `aggregate_signals(signals, policy_version="v1")`，输出 `{status, method, aggregation_policy_version, counts, signals, warnings}`：任一阻断信号 `ERROR → ERROR`、`FAIL → FAIL`；必需信号 `NOT_VERIFIED` 会降级整体；全部 `UNMEASURED` 或无信号则 `UNMEASURED`；只有 `DETERMINISTIC/RULE` 且 `PASS` 的阻断信号能抬整体为 `PASS`。非阻断信号的 `FAIL/ERROR` 仅进 `warnings`。未知状态按 `UNMEASURED` 兜底。

## 仓库结构

```text
llm-numeric-guard/
├── llm_numeric_guard.py          # 域无关内核（本次 672 行，取自 2026-12 现行快照）
├── examples/
│   ├── domain_adapter.py         # 制造业 OEE 域适配层（参照实现，展示新 API）
│   └── minimal_demo.py           # mock complete 的最小闭环 Demo
├── .gitignore
└── README.md
```

原 `examples/oee_wip_adapter.py` 已由更新后的 `examples/domain_adapter.py` 取代。适配器演示业务侧如何由确定性规则算出产量、停机时长、换型次数等事实，再抽取 LLM 输出中的数字、按指标核对并构造修复消息。

## 已知局限（生产使用前请阅读）

- **这是参考实现，不是即插即用的生产组件。** 公开代码由脱敏设计文档整理，历史版本做过最小 Demo 验证；它不等同于生产源码，也不代表已完成完整单元测试、回归测试或线上评估。旧版 Demo 曾能在零依赖环境直接运行，本次现行快照因上方导入边界不再满足该条件。
- **`PASS` 和 `verified_ok=True` 是覆盖范围内的部分验证，不是全量正确性证明。** 未纳入域解析器的数字、无参照值、未支持单位可能不参与比对；`compared` 不要求等于 `detected`。不要将 `verified_ok=True` 作为生产强门控的唯一依据。
- **容差必须由业务显式定义。** `off_by()` 仅在误差同时超过绝对阈值与相对阈值时判偏，默认 `rel=0.30` 是有意放宽的示例默认值；适配器中 move / transfer / 时长类多数仍使用宽默认值，与“数字必须逐字取自输入”的 Prompt 红线存在差距。生产接入应按指标显式声明容差，`abs_min` 使用严格大于，边界值可能被放行。
- **数字正确不等于归因正确。** 内核不判断归因方向、业务因果或结论是否合理；这些仍由业务规则、评测与人工复核负责。
- **缺失值与零值未完全分离。** OEE 适配器在 PM / down 等缺失时存在按 0 或部分合计进入 Prompt 与事实集的路径，可能让模型合法引用部分合计后再被护栏误判；生产接入前应对缺失分量显式建模。
- **数字归属与全文重生成存在风险。** 示例适配器按文本邻近设备归属，可能跨句误归；逐时产量与全天合计可能混用；修复只校验数字后再次比对，无法证明 findings 数量、设备、严重度或归因方向未漂移，`large_corrections` 对 A→B 的另一错误值也可能乐观计为修复。
- **生产版包含但本三文件开源快照未包含：** 部分指标收紧后的 `rel=0.05/0.15` 配置、`enforce_no_transfer_without_evidence` 红线闭环函数、`apply_numeric_overrides` 确定性字符串覆写等。`verified_ok=True` 不等于业务红线全部通过。
- **下游存储与可观测性要求。** `confidence` JSON 会随字段增长，生产曾发生其超过 `VARCHAR(500)` 导致写入失败近一天才被发现的真实事故；持久化列应使用 `TEXT / MEDIUMTEXT` 并给写入失败建立告警链路，不能只写日志。

更完整的容差边界、状态语义、修复局限与路线图，见来源技术文档；本轮上传的 `domain_adapter.py` 仅作参照实现，不应未经业务验证直接用于生产强门控。

## 作者

王珏 · [@imoprt](https://github.com/imoprt)
