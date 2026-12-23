# LLM Numeric Guard

![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/core%20%26%20demo-zero%20dependencies-2EA44F)
![Status](https://img.shields.io/badge/status-reference%20implementation-orange)

**面向结构化数据分析的 LLM 数字可靠性内核：发现模型引用生产数据时的数字偏差，回喂定向修复，并返回可解释的验证状态。**

它不负责让模型“更聪明”，也不替代确定性计算。它解决的是一个更窄、但在运营分析中很容易出错的问题：**事实已经由数据库或规则算对，模型在转述、汇总和归因时却把数字写错。**

例如：

- 设备 OEE 实际为 **78.3%**，模型写成 **68.3%**；
- 换型实际 **4 次**，模型写成 **14 次**；
- 实际转产 **600 枚**，模型写成 **60 枚**。

RAG / Grounding 解决“模型能否拿到正确上下文”，这个项目关注其后的一步：**模型输出的结论能否被逐项核对，并在出错时被可控地修正。**

## 工作方式

```mermaid
flowchart LR
    A[首轮 LLM 输出] --> B[parse]
    B --> C[可选 pre_verify]
    C --> D[verify 对照业务真值]
    D -->|无偏差| E[compute_confidence / 状态标记]
    D -->|有偏差| F[build_repair 定向修复消息]
    F --> G[llm_call 重新生成]
    G --> B
    E --> H[带验证信息的最终结果]
```

核心入口是 `finalize_with_repair()`。业务域提供回调，内核不依赖任何具体表结构或业务字段：

| 回调 | 作用 |
|---|---|
| `parse(full_text)` | 从 LLM 文本提取结构化结论与数字声明 |
| `verify(parsed)` | 用业务真值核对声明，返回偏差列表 |
| `compute_confidence(parsed)` | 计算置信度并上报可选的验证统计 |
| `build_repair(discs)` | 将偏差转成回喂给模型的修复消息 |
| `llm_call(messages)` | 重新调用模型，返回文本与错误信息 |

也可以补充可选的 `pre_verify(parsed)`，在正式比对前做确定性归一化或清洗。`off_by()` 与 `build_repair_message()` 是可复用的小工具，但不强制使用。

## 三个设计原则

- **业务无关。** 内核只提供通用数字比对、修复回路与状态字段；哪些数字可信、如何解析、允许多大容差，全部由业务适配层声明。
- **定向修复，不重新归因。** 修复消息指出具体字段、错误值和正确值，要求模型只改数字、不改归因方向，默认最多回炉 2 轮。
- **不知道就说不知道。** `verified_ok` 是三态值；未上报覆盖率或统计无效时不会被当成验证通过。

## 快速开始

核心与最小 Demo 不依赖第三方库，Python 3.10+ 可直接运行：

```bash
git clone https://github.com/imoprt/llm-numeric-guard.git
cd llm-numeric-guard
python examples/minimal_demo.py
```

Demo 使用 mock LLM 离线演示完整闭环：首轮故意写入 3 处错误，修复回路在第 1 轮全部修正。本次实际运行的关键输出：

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
  覆盖率            : 100%  (6/6 个数字已比对)
  LLM 总调用数      : 2（首次 1 次 + 修复 1 次）
```

这是对流程的**最小演示，不是模型准确率基准或完整测试套件**。

## 返回什么

`finalize_with_repair()` 返回：

| 字段 | 含义 |
|---|---|
| `parsed` / `full_text` | 最终结构化结果与原始文本 |
| `confidence` | 置信度、修复轮次、修正统计与验证状态 |
| `repair_rounds` | 实际经历了几轮修复 |
| `corrected` | 偏差净减少量（不是“实际改写次数”） |
| `remaining` | 修复后仍有几处偏差 |
| `large_corrections` | 已修正且变化幅度超过 50% 的数字，供下游复核对归因强度的影响 |

`confidence.verification_status` 有五种取值：

| 状态 | 含义 |
|---|---|
| `PASS` | 验证统计有效、至少比较过一个数字，已比较范围内无偏差 |
| `FAIL` | 校验成功执行，修复后仍存在偏差 |
| `NOT_VERIFIED` | 验证统计有效，但没有数字进入可比对范围 |
| `UNMEASURED` | 业务域未上报有效统计，无法判断覆盖率 |
| `ERROR` | `parse` / `verify` 回调抛异常，结果不可信 |

- `verified_ok`：只有 `PASS` 为 `True`；`FAIL` / `NOT_VERIFIED` 为 `False`；`UNMEASURED` / `ERROR` 为 `None`。
- `numeric_ok`：未发现已知偏差；用于宽松展示，不等同于已验证。

## 仓库结构

```text
llm-numeric-guard/
├── llm_numeric_guard.py          # 域无关内核
├── examples/
│   ├── minimal_demo.py           # 无外部依赖的 mock LLM 闭环演示
│   └── oee_wip_adapter.py        # OEE / 在制品异常归因的域适配示例
└── README.md
```

`examples/oee_wip_adapter.py` 展示了真实域适配的形态：业务侧先用确定性规则算出产量、停机时长、换型次数等事实，再由 LLM 生成中文归因；适配层负责抽取数字、按指标容差核对并构造修复消息。

## 已知边界（生产使用前请阅读）

- **这是参考实现，不是即插即用的生产组件。** 公开代码由脱敏设计文档整理与复原而来，最小 Demo 已验证；它不等同于生产源码，也不代表已完成完整单元测试、回归测试或线上评估。
- **`PASS` 是覆盖范围内的通过，不是全量正确性证明。** 未纳入域解析器的数字、无参照值的数字以及未支持的单位可能不参与比对；`verified_ok=True` 不宜作为生产强门控的唯一依据。
- **容差必须由业务显式定义。** `off_by()` 仅在误差同时超过绝对阈值和相对阈值时判偏；宽松默认值可能放过应逐字引用的数字。仓库中的适配器是示例，其注释/版本说明与部分默认参数并不完全一致，接入前应按指标配置并验证容差。
- **数字正确不等于归因正确。** 本内核不判断归因方向、业务因果或结论是否合理；这些仍由业务规则、评测与人工复核负责。

## 作者

王珏 · [@imoprt](https://github.com/imoprt)
