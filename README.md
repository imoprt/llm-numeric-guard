# LLM Numeric Guard

通用 LLM 数字护栏内核 — 与业务数据结构无关的最小可复用件。

**解决问题**：LLM 在结构化数据分析中引入数字偏差（幻觉）——
数据库里 OEE 是 78.3%，LLM 写成 68.3%；换型次数实际 4 次，LLM 写成 14 次。

**设计原则**：内核不认识任何业务字段，只提供通用的数字比对 + 修复回路。
各业务域自带四个回调：`parse` / `verify` / `compute_confidence` / `build_repair`。

## 文件结构

| 文件路径 | 说明 |
|---|---|
| `llm_numeric_guard.py` | 核心内核（域无关） |
| `examples/oee_wip_adapter.py` | 制造业 OEE 域适配层（参照实现） |
| `examples/minimal_demo.py` | 最小可运行 Demo（mock LLM） |

## 快速开始

```bash
# 无外部依赖，Python 3.10+ 直接运行最小 Demo
python examples/minimal_demo.py
```

Demo 演示完整流程：Mock LLM 首次输出故意引入 3 处数字错误，
修复回路在第 1 轮全部修正 → `verification_status=PASS`。

## 核心概念

`finalize_with_repair` 的修复回路：

```
parse → [pre_verify] → verify → 有偏差则回喂 repair → 重发 → 再 verify（≤2 轮）
```

`confidence.verification_status` 取值（5 态）：

| 状态 | 含义 |
|---|---|
| `PASS` | 已覆盖范围内无偏差 |
| `FAIL` | 校验成功执行，仍存在偏差 |
| `NOT_VERIFIED` | 文本中无可匹配数字（compared==0） |
| `UNMEASURED` | 域未上报 `_verify_stats` 或格式不合法 |
| `ERROR` | parse/verify 回调抛异常，结果不可信 |

`verified_ok`（严格门控）：只有 `PASS` 才为 `True`；`FAIL`/`NOT_VERIFIED` 为 `False`；
`UNMEASURED`/`ERROR` 为 `None`（"不知道"）。

## 版本说明

| 版本 | commit | 说明 |
|---|---|---|
| V0.3.51 | faa6b01 | 片数容差 rel 0.30→0.05，时长类显式 rel=0.15 |
| V0.3.52 | df9160e | count_text_numbers+raw_number_count可观测性; large_corrections大幅修正追踪 |
| V0.3.53 | fc77383 | wip_analysis_prompt verify_numbers+compute_confidence接入_verify_stats |
| V0.3.54 | 60583cb | enforce_no_transfer_without_evidence+enforce_changeover_low_count_demotion红线闭环 |
| V0.3.55 | b02d1df | _off_all委托guard.off_by消除本地副本NaN/Inf防护漏洞 |
| V0.3.56 | 2d37867 | apply_numeric_overrides确定性字符串覆写兜底残留偏差 |
| V0.3.57 | 4b26b00 | finalize_with_repair新增pre_verify可选钩子 |
| V0.3.58 | 87a781a | 新增ai_numeric_guard_template.py新域接入参照模板 |
| V0.3.59 | 2f47a97 | Opus验收修复: enforce_no_transfer补PHO返工豁免+template补[F]+高级模式说明 |
| V0.3.60 | 9149c3f | UNMEASURED第5态+偏差计数initial/final/net_reduction语义修复+verified_ok=None |
| V0.3.61 | b6eadd1 | rds_fdc/rp_trend/workspace_digest补_verify_stats消灭3个域幽灵PASS |

## 已知局限

> 以下条目不是 bug，是设计边界或待解决的已知问题。下游不应假设框架覆盖了未列出的场景。

### P0-1：版本说明与容差实现不一致（发布前必须修正）

版本表（V0.3.51）声称片数 `rel=0.05`、时长 `rel=0.15`，**当前 OEE 适配器实际行为**：

| 指标 | abs_min | rel 实际值 | 版本表描述 |
|---|---|---|---|
| gap（超标量） | 5 | 0.05（显式传入） | ✓ 一致 |
| move（本工序产量） | 100 | **0.30（默认值）** | ✗ 不一致 |
| transfer（转产量） | 100 | **0.30（默认值）** | ✗ 不一致 |
| 时长类（down/pm/idle/setup） | 1.0 | **0.30（默认值）** | ✗ 不一致（表中称 0.15） |
| changeover_count | 0.5 | 0.0（显式） | ✓ 精确比对 |

**`abs_min` 严格大于（`>`）带来的边界盲区**：
- 真实值 600，模型写 500：diff=100，abs_min=100，`100 > 100` 为 **False** → 通过（Prompt 要求逐字引用，护栏却放行）
- 真实值 2.1h，模型写 3.0h：diff=0.9h，abs_min=1.0 → 通过

这与 Prompt 红线"数字必须逐字取自输入"直接冲突。建议为每类指标明确声明 `match_mode: exact | tolerance | rounded`，不依赖过宽默认值。

### P0-2：PASS 和 verified_ok=True 是部分验证，不是全量验证

进入 PASS 的条件（当前实现）：

1. `_verify_stats` 有效且 `detected > 0`
2. `compared > 0`（至少一个数字进入比对）
3. `len(discs) == 0`（已比较范围内无偏差）

**不要求**：`compared == detected`；全文所有数字均被识别；不存在未支持单位类型。

典型反例：
```
detected=10, compared=2, 两个数字正确 → PASS
文本里的 78%（无百分比扫描器）→ 不进入比对，不影响 PASS
注：_RAW_NUM_RE 排除 % 后缀数字，78% 可能连 raw_number_count 都无法统计到
```

**"严格门控" 的实际含义**：
> 至少比较过一个数字，且已比较范围内未发现错误。

这是**域正则覆盖范围内的部分严格**，不是全量验证。`verified_ok=True` 不宜作为生产强门控的唯一依据。

建议增加 `PARTIAL_PASS`（`compared < detected`）等中间态，避免把 `verified_ok=True` 过度解读为全量校验。

> `minimal_demo.py` 是演示，不等于测试。

---

*作者：王珏 · 生产落地项目：制造业智能分析平台 · 2026*

## 关于本仓库的复原说明

本项目由一份 `.docx`（脱敏版）整理而来。原文档在 Markdown → Word 转换时，
代码中部分 `<`/`>` 序列被当作 HTML 标签剥除，导致 4 处代码片段丢失。
已按上下文注释语义复原，并在对应位置标注 `# [重构]`：

| 位置 | 复原内容 |
|---|---|
| `llm_numeric_guard.py` | `_RAW_NUM_RE` 正则 + `count_text_numbers` |
| `llm_numeric_guard.py` | `finalize_with_repair` 修复回路主体 + `large_corrections` |
| `examples/oee_wip_adapter.py` | `parse_output` 尾部（confidence 采信） |
| `examples/oee_wip_adapter.py` | `_nearest_device_before` 函数体 |

复原已通过 `python examples/minimal_demo.py` 端到端运行验证。
如持有未被 Word 转换损坏的原始源码，建议以原始源码为准覆盖上述标记处。
