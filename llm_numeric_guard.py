"""
llm_numeric_guard.py
====================
通用 LLM 数字护栏内核 — 与业务数据结构无关的最小可复用件。

解决问题：LLM 在结构化数据分析中引入数字偏差（幻觉）——
  数据库里 OEE 是 78.3%，LLM 写成 68.3%；换型次数实际 4 次，LLM 写成 14 次。

设计原则：
  内核不认识任何业务字段，只提供通用的数字比对 + 修复回路。
  各业务域自带四个回调: parse / verify / compute_confidence / build_repair。

函数一览:
  to_num / fmt_num          数字解析与格式化
  count_text_numbers        全文独立数字词计数（可观测性：衡量域正则覆盖面）
  off_by                    容差比对（缺参照不误伤；NaN/Inf 源头拦截）
  build_repair_message      通用修复消息骨架（可直接用，也可各域自建）
  finalize_with_repair      parse→[pre_verify]→verify→重发→再verify 修复回路（≤N轮）
                            + 置信度注入 + large_corrections 大幅修正追踪

V0.3.51-V0.3.61 新增 (2026-09):
  · off_by NaN/Inf 防护: claim 本身若为 NaN/Inf 直接放过，不误伤
  · count_text_numbers: 全文独立数字词计数，raw_number_count 字段注入 confidence
  · large_corrections: 被修复且变化>50% 的偏差列表，供下游判断归因 severity 是否需重评估
    （注：乐观估计——用 (kind,eqp,claimed) 标识，200→180 场景会误报"已修复"，精确版需 claim_id V0.4+）
  · pre_verify 可选钩子: verify 前对 parsed 做确定性清洗/归一化（如 RDS 的 sanitize_picks）
  · NOT_VERIFIED 态: 校验执行了但 0 个数字进入比对（域已上报 _verify_stats 且 compared==0）
  · UNMEASURED 态 (V0.3.60): 域未上报 _verify_stats / 空字典 / 格式不合法 / detected==0
    → 消灭幽灵 PASS（原来 _vstats 缺失时误判 PASS，V0.3.60 起归为 UNMEASURED）
  · 偏差计数语义 (V0.3.60): initial_discrepancy_count/final_discrepancy_count/net_reduction
    三字段取代含义模糊的 corrected；corrected 保留为兼容别名
  · 3 个域补 _verify_stats (V0.3.61): rds_fdc_prompt/rp_trend_prompt/workspace_digest_prompt
    verify_numbers 加 stats 参数，compute_confidence 补 _verify_stats 上报

⚠ 已知局限 (V0.4 优先改进 — 不影响现有 PASS/FAIL 判定，但影响覆盖率解读与状态精度):
  · 覆盖率口径不是"全文数字": numbers_detected = 域正则命中次数（片/枚/h/次等已定义单位），
    raw_number_count 才是全文独立数字估计值；二者不能直接做分子/分母比较。
    正确解读: verification_coverage = compared/detected，反映"有参照可比"占"已识别声明"的比例。
  · 修复轮次异常会覆盖为 ERROR: 修复轮 parse/verify 失败时 _parse_verify_ok=False，
    即使首轮已有有效结果（FAIL 态），最终 verification_status 仍变 ERROR；
    "修复尝试失败"与"初始解析失败"目前共用同一个 flag，V0.4 应拆分。
  · verified = 容差通过数，非逐字比对数: numbers_verified 代表"在 off_by 容差内"，
    与 Prompt 红线"数字必须逐字取自输入"存在语义差距；生产数字可能需要更严格的 exact_match 模式。
  · large_corrections 乐观估计（见正文注释）: A→错误值B 时A消失会被误报"已修复"；精确版需 claim_id (V0.4+)。
  · 同一错误声明多处出现时 detected/compared 计多次（不去重），覆盖率偏高。
"""

from __future__ import annotations

import logging
import math
import re
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# 修复回路最大轮数（实测 85%+ 错误在第 1 轮修复，第 2 轮处理边缘情况）
MAX_REPAIR_ROUNDS = 2


# ── 数字解析 / 格式化 ─────────────────────────────────────────────────────────

def to_num(v):
    """尽力转 float；转不了/NaN/Inf 返回 None（不抛异常）。
    P0-1 fix: float('nan')/float('inf') 进入 off_by 后比较运算全部返回 False，
    导致错误数字被静默放过；在源头拦截，不让 NaN/Inf 进入下游比对链路。"""
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def fmt_num(x) -> str:
    """整数去小数，否则保留 2 位；非数字/NaN/Inf 原样返回。"""
    try:
        f = float(x)
        if not math.isfinite(f):
            return str(x)
        return str(int(f)) if f == int(f) else str(round(f, 2))
    except (TypeError, ValueError):
        return str(x)


# 全文独立数字词计数 — 过滤设备码/日期前后缀，仅用于可观测性，不影响 PASS/FAIL 判定
# [重构] 原 pattern 在 Word 转换时被剥除，此处按注释语义重建：过滤设备码/日期前后缀、排除 % 后缀数字。
_RAW_NUM_RE = re.compile(r'(?<![\w.\-])\d+(?:\.\d+)?(?![\w.%])')


def count_text_numbers(text) -> int:
    """文本中独立数字词总数（过滤设备码/日期前后缀等非业务数字）。
    用于 raw_number_count 可观测性字段，帮助判断域正则的覆盖面是否足够。
    ratio = numbers_detected / raw_number_count 越接近 1.0，覆盖面越好。"""
    if not text:
        return 0
    return len(_RAW_NUM_RE.findall(text))


def off_by(claim: float, candidates: list, abs_min: float, rel: float = 0.30):
    """
    判断 claim 是否偏离所有候选值（视为错误）。返回 (is_off, nearest_actual)。

    无候选值 → (False, None)，不判（缺参照不误伤）。
    is_off = 与最接近候选的差 > abs_min 且 > actual * rel。

    双重阈值设计：
      abs_min 防止微小绝对差被放大（如 1 片 vs 2 片，rel 30% 超差但无意义）；
      rel     防止小数字被宽松放过（如 1h vs 10h，abs_min=1 勉强过但比例极大）。
    """
    # P0-1 ext: claim 本身若为 NaN/Inf 无法做有意义比较，直接放过不误伤
    if not math.isfinite(claim):
        return False, None
    cands = [c for c in candidates if c is not None and math.isfinite(c)]
    if not cands:
        return False, None
    best = min(cands, key=lambda c: abs(c - claim))
    diff = abs(claim - best)
    return (diff > abs_min and diff > rel * max(abs(best), 1e-9)), best


# ── 修复消息骨架 ──────────────────────────────────────────────────────────────

def build_repair_message(
    discs: list,
    label_of: Callable[[dict], str],
    unit_of: Callable[[dict], str],
    who_of: Optional[Callable[[dict], str]] = None,
    subject: str = "设备/维度",
) -> str:
    """
    把数字偏差回喂 LLM，要求只改数字不改归因方向。

    参数：
      discs     偏差列表，每项须含 claimed / actual
      label_of  d → 该数字的中文名（如"告警次数"/"转产量"）
      unit_of   d → 单位（如"次"/"片"/"h"/""/"%"）
      who_of    d → 归属主体（如"EQP-001"），可空
      subject   修复消息里"不要改动归因方向/XXX"中的占位词

    输出示例：
      你上一版结论里有数字与系统确定性数据不符。请【只修正下列数字】，
      不要改动归因方向/设备，不要新增或删除内容：
      · EQP-001 告警次数：你写的是 14 次，正确值是 4 次 — 必须改成 4 次。
      重新输出完整的中文结论正文 + ```json``` 代码块，所有数字务必逐字使用上面给的正确值。
    """
    lines = [
        f"你上一版结论里有数字与系统确定性数据不符。请【只修正下列数字】，"
        f"不要改动归因方向/{subject}，不要新增或删除内容："
    ]
    for d in discs:
        who = (who_of(d) if who_of else (d.get("eqp") or d.get("device") or "")) or ""
        who = f"{who} " if who else ""
        unit = unit_of(d)
        lines.append(
            f"· {who}{label_of(d)}：你写的是 {fmt_num(d['claimed'])}{unit}，"
            f"正确值是 {fmt_num(d['actual'])}{unit} — 必须改成 {fmt_num(d['actual'])}{unit}。"
        )
    lines.append(
        "重新输出完整的中文结论正文 + ```json``` 代码块，"
        "所有数字务必逐字使用上面给的正确值。"
    )
    return "\n".join(lines)


# ── 修复回路 ──────────────────────────────────────────────────────────────────

def finalize_with_repair(
    base_messages: list,
    first_full_text: str,
    *,
    parse: Callable[[str], dict],
    verify: Callable[[dict], list],
    compute_confidence: Callable[[dict], dict],
    build_repair: Callable[[list], str],
    llm_call: Callable[[list], tuple[str, Optional[str]]],
    pre_verify: Optional[Callable[[dict], dict]] = None,
    max_rounds: int = MAX_REPAIR_ROUNDS,
    log_tag: str = "AI-GUARD",
) -> dict:
    """
    通用数字修复回路：parse → [pre_verify] → verify；有偏差则回喂 repair → 重发 → 再 verify，最多 max_rounds 轮。

    回调接口（各域自带，通常用 lambda 绑定业务数据）：
      parse(full_text: str) → dict
        从 LLM 文本提取结构化字段（含 conclusion / findings 等）

      pre_verify(parsed: dict) → dict   [可选，Phase3.2 新增]
        verify 前对 parsed 做确定性清洗/归一化（如去重、规范化 findings、剔除明显幻觉条目）。
        抛异常时 logger.exception 后原样返回 parsed，不中断主流程。

      verify(parsed: dict) → list[discrepancy]
        与真值比对，返回偏差列表（空 = 数字全对）
        偏差项建议含：{kind, eqp, claimed, actual}

      compute_confidence(parsed: dict) → dict
        计算置信度分数。本函数会往返回 dict 里追加：
          repair_rounds / corrected / numeric_ok / verified_ok
          若 dict 含 _verify_stats，进一步展开为覆盖率字段（见注释）

      build_repair(discs: list) → str
        把偏差列表转为回喂 LLM 的修复 user 消息。
        返回空串表示"全部偏差语义不明确，无可执行修复指令"，修复回路会直接 break。

      llm_call(messages: list[dict]) → (full_text: str, error: str | None)
        调用 LLM 并返回完整文本；error 非 None 表示调用失败。
        建议实现永不抛异常（内部捕获网络/SDK 异常后返回 (partial_text, error_str)）。

    返回 dict：
      parsed               最终解析结果
      confidence           置信度（含 repair_rounds / corrected / numeric_ok /
                           verification_status / raw_number_count）
      full_text            最终文本（经修复或原始首次输出）
      repair_rounds        经历了几轮修复（0 = 首次输出即正确）
      corrected            本次修复了几处数字（净减少量）
      remaining            修复后仍剩余的偏差数（0 = 全部修复）
      large_corrections    被修复且变化>50% 的偏差列表：[{kind, eqp, old, new, change_pct}]
                           供下游判断归因 severity 是否需重评估（纯数据，零 LLM 成本）

    confidence.verification_status 取值（5 态，V0.3.60 新增 UNMEASURED）：
      "PASS"          _stats_valid=True, compared>0，已覆盖范围内无偏差
      "FAIL"          校验成功执行，仍存在偏差
      "NOT_VERIFIED"  _stats_valid=True, compared==0（文本无可匹配数字）
      "UNMEASURED"    域未上报 _verify_stats / 空字典 / 格式不合法 / detected==0
                      → 没有量化覆盖率，不等于"全文无数字偏差"（消灭幽灵 PASS）
      "ERROR"         parse/verify 回调抛了异常，结果不可信

    _stats_valid 精确定义（V0.3.60）：
      isinstance(_vstats, dict)
      and isinstance(_vstats.get("detected"), (int, float))
      and _vstats["detected"] > 0

    numeric_ok vs verified_ok 语义区分（V0.3.60 更新）：
      numeric_ok  — 未发现已知偏差（discs 为空即 True；ERROR=None）
      verified_ok — PASS→True; FAIL/NOT_VERIFIED→False; UNMEASURED/ERROR→None（"不知道"）
      UNMEASURED 时：numeric_ok=True（无已知偏差）但 verified_ok=None（没量化比较过）
      ERROR 时：两者均为 None，fail-closed
    下游严格门控: `if confidence.get("verified_ok") is True`
    下游宽松展示: `if confidence.get("numeric_ok")`

    confidence 新增字段（V0.3.60）：
      initial_discrepancy_count   修复回路开始前的偏差数
      final_discrepancy_count     修复回路结束后的偏差数（= remaining）
      net_reduction               max(0, initial - final)，净减少量
      corrected                   兼容别名 = net_reduction（语义=净减少量，非实际修复条数）

    ⚠ numbers_detected 的精确语义（V0.3.60 扩充字段说明）：
      numbers_detected  = 域正则命中的数字声明次数（不去重）
                          ≠ 全文独立数字总数（那是 raw_number_count）
                          ≠ 已语义理解的 claim 数（同一声明多处出现会计多次）
      numbers_compared  = 其中有参照值可供比对的次数
      numbers_verified  = 比对后通过（在容差内）的次数
      verification_coverage = compared / detected，反映"有参照"的占比
      → 不能把 coverage=1.0 解读为"全文所有数字均已校验"
      → raw_number_count / numbers_detected 的差值可辅助估计域正则覆盖面
    """
    def _pre_verify_safe(p: dict) -> dict:
        """安全调用 pre_verify：抛异常时记录并原样返回，不中断主流程。"""
        if not pre_verify:
            return p
        try:
            return pre_verify(p) or p
        except Exception:
            logger.exception("[%s] pre_verify hook raised, skipping", log_tag)
            return p

    # _parse_verify_ok: 任意 parse/verify 回调抛异常时置 False，用于区分 ERROR vs PASS/FAIL
    _parse_verify_ok = True
    try:
        parsed = _pre_verify_safe(parse(first_full_text))
        discs = verify(parsed)
    except Exception:
        logger.exception("[%s] initial parse/verify failed, skipping repair", log_tag)
        parsed = {"conclusion": first_full_text, "findings": []}
        discs = []
        _parse_verify_ok = False
    initial_discs = list(discs)  # 保存初始偏差列表，用于 large_corrections 追踪
    initial = len(discs)
    full_text = first_full_text
    messages = list(base_messages)
    rounds = 0

    # [重构] 修复回路主体：原代码在 Word 转换时被剥除，按 docstring 语义重建。
    # 每轮：build_repair → 回喂 LLM → parse/verify；最多 max_rounds 轮。
    while discs and rounds < max_rounds:
        rounds += 1
        repair_msg = build_repair(discs)
        if not repair_msg:
            logger.warning("[%s] build_repair 返回空串，中止修复", log_tag)
            break
        messages = base_messages + [{"role": "user", "content": repair_msg}]
        new_text, err = llm_call(messages)
        if err:
            logger.warning("[%s] 修复轮 LLM 调用失败: %s", log_tag, err)
            break
        try:
            parsed = _pre_verify_safe(parse(new_text))
            discs = verify(parsed)
        except Exception:
            logger.exception("[%s] 修复轮 parse/verify 失败，保留上一轮结果", log_tag)
            break
        full_text = new_text

    confidence = compute_confidence(parsed)
    confidence["raw_number_count"] = count_text_numbers(full_text)

    # [重构] large_corrections：修复后消失且偏差幅度 >50% 的项（乐观估计，见模块 docstring 局限）。
    large_corrections = []
    remaining_keys = {(d.get("kind"), d.get("eqp"), d.get("claimed")) for d in discs}
    for d in initial_discs:
        key = (d.get("kind"), d.get("eqp"), d.get("claimed"))
        if key in remaining_keys:
            continue
        old = to_num(d.get("claimed"))
        new = to_num(d.get("actual"))
        if old is None or new is None or old == 0:
            continue
        change_pct = abs(new - old) / abs(old)
        if change_pct > 0.5:
            large_corrections.append({
                "kind": d.get("kind"),
                "eqp": d.get("eqp"),
                "old": old,
                "new": new,
                "change_pct": round(change_pct, 4),
            })

    # 展开 _verify_stats (V0.3.60): 有效 = dict 且 detected 为正数
    # detected==0 / 空字典 / 类型错误 / 缺字段 → 视为未上报，不得进入 PASS
    _vstats = confidence.pop("_verify_stats", None)
    _stats_valid = (
        isinstance(_vstats, dict)
        and isinstance(_vstats.get("detected"), (int, float))
        and _vstats["detected"] > 0
    )
    _compared = None
    if _stats_valid:
        det = int(_vstats["detected"])
        _compared = int(_vstats.get("compared") or 0)
        ver = int(_vstats.get("verified") or 0)
        confidence["numbers_detected"] = det
        confidence["numbers_compared"] = _compared
        confidence["numbers_verified"] = ver
        confidence["numbers_unverified"] = max(0, det - _compared)
        confidence["verification_coverage"] = round(_compared / det, 2)
    # 5 态验证状态 (V0.3.60 新增 UNMEASURED):
    #   PASS         _stats_valid=True, compared>0, 已覆盖范围内无偏差
    #   FAIL         校验执行, 仍存在偏差
    #   NOT_VERIFIED _stats_valid=True, compared==0 (文本无可匹配数字)
    #   UNMEASURED   域未上报 _verify_stats / 空字典 / 格式不合法 / detected==0
    #                → 没有量化覆盖率, 不等于"全文无数字偏差"
    #   ERROR        parse/verify 回调抛异常, 结果不可信
    if not _parse_verify_ok:
        vstatus = "ERROR"
    elif len(discs) > 0:
        vstatus = "FAIL"
    elif not _stats_valid:
        vstatus = "UNMEASURED"
    elif _compared == 0:
        vstatus = "NOT_VERIFIED"
    else:
        vstatus = "PASS"
    confidence["verification_status"] = vstatus
    # numeric_ok: 未发现已知偏差 (discs 为空=True; ERROR=None)
    # verified_ok: PASS→True; FAIL/NOT_VERIFIED→False; UNMEASURED/ERROR→None("不知道")
    # 下游严格门控: if confidence.get("verified_ok") is True
    # 下游宽松展示: if confidence.get("numeric_ok")
    confidence["numeric_ok"] = None if vstatus == "ERROR" else (len(discs) == 0)
    confidence["verified_ok"] = {
        "PASS":         True,
        "FAIL":         False,
        "NOT_VERIFIED": False,
        "UNMEASURED":   None,
        "ERROR":        None,
    }[vstatus]
    # 偏差计数语义 (V0.3.60): 新增语义明确的三字段; corrected 保留兼容 = net_reduction
    initial_count = len(initial_discs)
    final_count   = len(discs)
    net_reduction = max(0, initial_count - final_count)
    confidence["initial_discrepancy_count"] = initial_count
    confidence["final_discrepancy_count"]   = final_count
    confidence["net_reduction"]             = net_reduction
    confidence["corrected"] = net_reduction   # 兼容旧字段, 含义=净减少量(非实际修复数)

    if rounds:
        logger.info("[%s] numeric repair: initial=%d rounds=%d net_reduction=%d remaining=%d",
                    log_tag, initial_count, rounds, net_reduction, final_count)
    return {
        "parsed": parsed, "confidence": confidence, "full_text": full_text,
        "repair_rounds": rounds, "corrected": net_reduction, "remaining": final_count,
        "large_corrections": large_corrections,
    }
