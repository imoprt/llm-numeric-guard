"""
llm_numeric_guard.py
====================
通用 AI 数字护栏内核 — 与业务数据结构无关的最小可复用件.

各看板 (如预警域、多信号域等) 自带 build_fact_set + verify_numbers;
本模块只提供跨域通用件:
  - to_num / fmt_num       数字解析与格式化
  - off_by                 容差比对 (缺参照不误伤)
  - complete               聚合 llm_client.chat_stream 为完整文本 (非流式)
  - build_repair_message   把数字偏差回喂 LLM 的修复消息骨架
  - finalize_with_repair   parse→verify→重发→再verify 修复回路 (≤N轮) + 置信度注入

设计原则 (高内聚低耦合、不过度抽象):
  数字如何抽取/归属/比对是各域自己的事 (build_fact_set + verify_numbers),
  本模块不认识任何业务字段, 只做"给我偏差列表→我帮你回炉重生成"的通用流程.
  某生产看板域是本护栏的参照实现, 已独立在跑, 暂不回迁 (稳定性优先).
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Callable, Optional

from backend.services.llm_client import chat_stream
from backend.services.ai_envelope import (
    PUBLISH_PUBLISH, PUBLISH_HOLD, PUBLISH_SUPPRESS,
)

logger = logging.getLogger(__name__)

# 数字校验失败时自动修复回路的最大轮数 (默认 2)
MAX_REPAIR_ROUNDS = 2

# 5 态验证状态字面量 — 全站各域(内核自身 + 不走 finalize_with_repair 控制流的域,
# 如多信号契约域/存在性校验等手写等价逻辑) 统一 import 使用, 避免各自拼写字符串导致
# 状态值在跨域间不一致.
VSTATUS_PASS = "PASS"
VSTATUS_FAIL = "FAIL"
VSTATUS_NOT_VERIFIED = "NOT_VERIFIED"
VSTATUS_UNMEASURED = "UNMEASURED"
VSTATUS_ERROR = "ERROR"

# 验证方法 (评审纠偏: 五态聚合引入 verification_method, 区分确定性/规则/LLM 判定).
# 多信号聚合时, LLM_JUDGE 信号只能降级/告警, 不能单独把结果抬成 PASS.
VMETHOD_DETERMINISTIC = "DETERMINISTIC"
VMETHOD_RULE = "RULE"
VMETHOD_LLM_JUDGE = "LLM_JUDGE"

# 聚合策略版本 (评审: aggregation_policy_version). 五态聚合规则一旦修改必须递增,
# 让已发布结果的 verification_status 可追溯"当时用哪版聚合规则算的", 结果可复现.
AGGREGATION_POLICY_VERSION = "v1"


# ── 发布决策 (评审切片A后: 发布门控单一权威来源) ────────────────────────────────
# verification_status 五态 → 发布决策三态 (publish/hold/suppress) 的**唯一**映射:
#   PASS           → publish   已量化验证且覆盖范围内无偏差, 可正常发布
#   FAIL / ERROR   → suppress  确定性校验抓出偏差 / 契约异常, 压制不发布 (防算错数字进群)
#   NOT_VERIFIED   → hold      有上报但无可比声明, 待人工复核
#   UNMEASURED     → hold      域未上报 / 不可测, 待人工复核
#   未知态          → hold      兜底: 宁可人工复核, 不误放行
# 供 ai_runner._envelope 与 workspace_digest_prompt 门控共用. 派生子集从本 dict 反推,
# 避免"改状态机要同步改 dict + frozenset 两处"的漂移 (HOLD_STATUSES 死代码已删).
PUBLISH_BY_STATUS = {
    VSTATUS_PASS: PUBLISH_PUBLISH,
    VSTATUS_FAIL: PUBLISH_SUPPRESS,
    VSTATUS_ERROR: PUBLISH_SUPPRESS,
    VSTATUS_NOT_VERIFIED: PUBLISH_HOLD,
    VSTATUS_UNMEASURED: PUBLISH_HOLD,
}

# 从权威映射反推的派生子集 (单一来源; workspace_digest_prompt._suppressed 消费).
SUPPRESS_STATUSES = frozenset(k for k, v in PUBLISH_BY_STATUS.items() if v == PUBLISH_SUPPRESS)


def publish_decision(vstatus: str) -> str:
    """五态 → 发布决策. 未知态一律 hold (宁可人工复核, 不误放行).

    注: hold 的语义取决于消费方——人工在环处 hold=待复核; 自动外发处(fail-closed 门控)
    hold=不外发(只有 publish==PUBLISH_PUBLISH 才放行), 见各域外发哨兵门控."""
    return PUBLISH_BY_STATUS.get(vstatus, PUBLISH_HOLD)


# ── 数字解析 / 格式化 ─────────────────────────────────────────────────────────

def to_num(v):
    """尽力转 float; 转不了/NaN/Inf 返回 None (不抛异常).
    P0-1 fix: float('nan')/float('inf') 进入 off_by 后比较运算全部返回 False,
    导致错误数字被静默放过; 在源头拦截, 不让 NaN/Inf 进入下游比对链路."""
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def fmt_num(x) -> str:
    """整数去小数, 否则保留 2 位; 非数字/NaN/Inf 原样返回."""
    try:
        f = float(x)
        if not math.isfinite(f):
            return str(x)
        return str(int(f)) if f == int(f) else str(round(f, 2))
    except (TypeError, ValueError):
        return str(x)


# ── 词法层: 数字 token 抽取 (统一, 纠偏三 P0-2) ──────────────────────────────
# 全站"数字是否被识别"的口径原散落 portal_verify 四处 (collect_numbers/_nums_in/
# find_misattributions/verify_answer) 与 count_text_numbers 一处, 正则 + 清洗重复易漂移,
# 导致同一数字在不同护栏里识别结果可能不同. 这里收敛为单一词法层, 各调用点统一 delegate:
#   normalize_num_text    标准化文本清洗: 去千分位逗号 + 过滤日期/时间 (与 portal_verify 原口径一致)
#   extract_number_tokens 抽独立数字 token (支持小数)
# 域声明层 (数字属哪个指标 / 与哪个 fact 比 / 容差) 仍由各域 matcher 负责, 不在此统一.

_NUM_TOKEN_RE = re.compile(r'\b\d+(?:\.\d+)?\b')


def normalize_num_text(text: str) -> str:
    """词法层文本预清洗: 去千分位逗号, 过滤日期/时间 (避免日期被当业务数字识别)."""
    s = (text or "").replace(",", "")
    s = re.sub(r'\b\d{4}-\d{2}-\d{2}\b', ' ', s)
    s = re.sub(r'\b\d{2}:\d{2}(:\d{2})?\b', ' ', s)
    return s


def extract_number_tokens(text: str) -> list[str]:
    """词法层: 抽取独立数字 token (支持小数), 先做标准化文本清洗."""
    return _NUM_TOKEN_RE.findall(normalize_num_text(text))


# CJK 与数字紧邻分隔 (可选, 默认不启用).
# Python re 的 \b 把汉字也算 \w, 于是「告警5次」「占比15.3%」「转产量1,200件」这类紧贴汉字
# 的数字在 extract_number_tokens 里抽不到 (或只抽出后半截, 如「15.3%」错抽成 '3').
# 本函数只在「汉字 ↔ 数字」的紧邻处补一个空格, 让 \b 成立; 不碰字母 (设备码 EQP-001/EQP-201
# 不受影响), 也不拆数字内部 (小数 15.3 与紧随的百分号 15.3% 保持完整).
_CJK_BEFORE_DIGIT_RE = re.compile(r"(?<=[㐀-鿿豈-﫿])(?=\d)")
_DIGIT_BEFORE_CJK_RE = re.compile(r"(?<=\d)(?=[㐀-鿿豈-﫿])")


def separate_cjk_digits(text: str) -> str:
    """在「汉字↔数字」紧邻处补空格, 使 extract_number_tokens 能正确抽出数字.

    只处理 CJK (㐀-鿿 豈-﫿) 与数字的边界, 两个方向各补一个空格; 字母紧邻数字 (设备码)
    不处理; 数字内部的小数点与紧随的百分号不被拆开. 空串原样返回.
    """
    if not text:
        return text
    text = _CJK_BEFORE_DIGIT_RE.sub(" ", text)
    text = _DIGIT_BEFORE_CJK_RE.sub(" ", text)
    return text


# 全文独立数字词计数 — 过滤设备码/日期前后缀, 仅用于可观测性, 不影响 PASS/FAIL 判定.
# 注意: 这是"可观测性独立计数", 口径有意区别于上面的词法层 extract_number_tokens:
# 排除百分号后缀、限 7 位、不剥日期分隔, 只为给 raw_number_count/dropped_claims 一个
# 稳定的"文本里数字词个数"代理; "哪些数字被识别"的权威口径统一走 extract_number_tokens.
_RAW_NUM_RE = re.compile(r'(?<![A-Za-z0-9_])(\d{1,7}(?:\.\d{1,3})?)(?![A-Za-z0-9_%])')


def count_text_numbers(text: str) -> int:
    """文本中独立数字词总数 (过滤设备码/日期前后缀等非业务数字).
    用于 raw_number_count 可观测性字段, 帮助判断域正则的覆盖面是否足够."""
    if not text:
        return 0
    return len(_RAW_NUM_RE.findall(text))


def off_by(claim: float, candidates: list, abs_min: float, rel: float = 0.30):
    """
    claim 是否偏离所有候选值 (视为错误). 返回 (is_off, nearest_actual).
    无候选值 → (False, None) 不判 (缺参照不误伤).
    is_off = 与最接近候选的差 > abs_min 且 > actual*rel.
    """
    # P0-1 ext: claim 本身若为 NaN/Inf 无法做有意义比较, 直接放过不误伤
    if not math.isfinite(claim):
        return False, None
    cands = [c for c in candidates if c is not None and math.isfinite(c)]
    if not cands:
        return False, None
    best = min(cands, key=lambda c: abs(c - claim))
    diff = abs(claim - best)
    return (diff > abs_min and diff > rel * max(abs(best), 1e-9)), best


def verify_legal_set(texts: list, facts: set, num_re, group_idx: int, kind: str,
                     stats: Optional[dict] = None,
                     abs_min: float = 5.0, rel: float = 0.05) -> list:
    """合法数字集合校验器 (域无关): 扫描 texts 里出现的数字, 与 facts 集合比对.

    语义: 适用于"答案只允许引用上游已给出的合法数字"的域 (workspace_digest),
    数字来源 = num_re 命中后取 group(group_idx); 偏离判定复用 off_by(abs_min, rel).
    返回 discrepancy 列表(为空=数字全对), 每项 {kind, claimed, actual, source}.
    stats: 可选 {"detected","compared","matched"} 计数收集器, 由各域 compute_confidence 传入.
    """
    discs: list = []
    seen: set = set()
    for source, txt in texts:
        for m in num_re.finditer(txt):
            claimed = float(m.group(group_idx))
            if stats is not None:
                stats["detected"] = stats.get("detected", 0) + 1
            is_off, actual = off_by(claimed, list(facts), abs_min=abs_min, rel=rel)
            if stats is not None and actual is not None:
                stats["compared"] = stats.get("compared", 0) + 1
                if not is_off:
                    stats["matched"] = stats.get("matched", 0) + 1
            if not is_off:
                continue
            key = (claimed, actual)
            if key in seen:
                continue
            seen.add(key)
            discs.append({"kind": kind, "claimed": claimed, "actual": actual, "source": source})
    return discs


# ── 流式聚合 ─────────────────────────────────────────────────────────────────

def complete(messages: list, caller: str = "unknown",
            disable_thinking: bool = False,
            reasoning_effort: Optional[str] = None,
            trace_id: Optional[str] = None,
            round_seq: int = 0) -> tuple[str, Optional[str]]:
    """聚合 chat_stream 为完整文本 (非流式). 返回 (full_text, error).
    caller = "域:调用点" 标签 (如 "board:ai_gen"), 落 llm_usage_log 用于按域归因.
    disable_thinking: 见 llm_client.chat_stream 说明 (关闭推理模型思考模式省无用 reasoning token).
    reasoning_effort: 思考强度档位("low"/"high"/"max", 见 llm_client.chat_stream), 与
    disable_thinking 互斥(disable_thinking=True 时优先生效).
    trace_id/round_seq: 调用级 trace 闭环 (切片B) —— 透传 chat_stream, 让同一次 run 的
    首调 + 各修复轮共享 trace_id、按 round_seq 排序 (join llm_usage_log/llm_trajectory/ai_run)."""
    full = ""
    try:
        for ev in chat_stream(messages, caller=caller, disable_thinking=disable_thinking,
                              reasoning_effort=reasoning_effort,
                              trace_id=trace_id, round_seq=round_seq):
            if ev["type"] == "delta":
                full += ev["text"]
            elif ev["type"] == "error":
                return full, ev["message"]
    except Exception as exc:
        logger.exception("[guard.complete] chat_stream raised (%s)", caller)
        return full, f"LLM exception: {exc}"
    if not full.strip():
        # 2026-11-03: 网关偶发返回空流(HTTP 200 / 无 error 事件 / 0 token), 此前被当成成功
        # 落库空结论且不重试; 这里显式报错, 让上层重试/补跑逻辑生效。
        return full, "LLM 返回空内容"
    return full, None


# ── 修复消息骨架 ─────────────────────────────────────────────────────────────

def build_repair_message(discs: list,
                         label_of: Callable[[dict], str],
                         unit_of: Callable[[dict], str],
                         who_of: Optional[Callable[[dict], str]] = None,
                         subject: str = "设备/维度") -> str:
    """
    把数字偏差回喂 LLM, 要求只改数字不改归因方向.
    discs 每项须含 claimed / actual; label_of/unit_of/who_of 由各域提供:
      label_of(d) → 该数字的中文名 (如"告警次数"/"转产量")
      unit_of(d)  → 单位 (如"次"/"件"/"h"/""/"%")
      who_of(d)   → 归属主体 (如"EQP-001"/"SITE-A"), 可空
    """
    lines = [f"你上一版结论里有数字与系统确定性数据不符. 请【只修正下列数字】, "
             f"不要改动归因方向/{subject}, 不要新增或删除内容:"]
    for d in discs:
        who = who_of(d) if who_of else (d.get("eqp") or d.get("robotsn") or "")
        who = f"{who} " if who else ""
        unit = unit_of(d)
        lines.append(
            f"· {who}{label_of(d)}: 你写的是 {fmt_num(d['claimed'])}{unit}, "
            f"正确值是 {fmt_num(d['actual'])}{unit} — 必须改成 {fmt_num(d['actual'])}{unit}."
        )
    lines.append("重新输出完整的中文结论正文 + ```json``` 代码块, "
                 "所有数字务必逐字使用上面给的正确值.")
    return "\n".join(lines)


# ── 标准字段计算 (供 finalize_with_repair 内部用, 也供不走其控制流的域直接复用) ──────────

def compute_verification_fields(confidence: dict, *, initial_discs: list, final_discs: list,
                                rounds: int, full_text: str,
                                parse_verify_ok: bool = True,
                                initial_full_text: Optional[str] = None) -> list:
    """
    通用"discs + confidence['_verify_stats'] + rounds → 标准字段"计算, 从 finalize_with_repair
    抽出. 也供多信号契约域(信号不吻合, 不走 finalize_with_repair 的 parse→verify→repair 控制流)、
    存在性校验类接入方(data shape 不同) 这类域直接复用这段纯计算逻辑——调用方只需自己拼好
    initial_discs/final_discs(每项含 claimed/actual) + 可选 confidence["_verify_stats"]
    ({"detected","compared","verified"} + 可选 {"required_facts","covered_required_facts"}),
    本函数原地增强 confidence(pop 掉 _verify_stats, 写入 repair_rounds/raw_number_count/
    numbers_*/claim_verification_coverage(旧名 verification_coverage)/required_fact_coverage/
    required_findings_missing/unsupported_claim_rate/dropped_claims_after_repair(需 initial_full_text)/
    5态/discrepancy 计数等), 返回 large_corrections 列表(与 finalize_with_repair 返回形状一致).
    """
    confidence["repair_rounds"] = rounds
    # 全文独立数字词总数 (可观测性: detected/raw_number_count 反映域正则覆盖面)
    confidence["raw_number_count"] = count_text_numbers(full_text)
    # 大幅修正列表: 被修复且变化幅度 > 50% 的偏差 (纯数据, 供下游判断归因 severity 是否需重评估)
    remaining_keys = {(d.get("kind"), d.get("eqp"), d.get("claimed")) for d in final_discs}
    large_corrections = [
        {
            "kind": d.get("kind"), "eqp": d.get("eqp"),
            "old": d["claimed"], "new": d["actual"],
            "change_pct": round(abs(d["claimed"] - d["actual"]) / max(abs(d["actual"]), 1e-9), 2),
        }
        for d in initial_discs
        if (d.get("kind"), d.get("eqp"), d.get("claimed")) not in remaining_keys
        and d.get("actual") is not None
        and abs(d["claimed"] - d["actual"]) / max(abs(d["actual"]), 1e-9) > 0.5
    ]
    # 展开 _verify_stats (评审纠偏: UNMEASURED 拆三义, 不再一个布尔混装):
    #   absent    域未上报 (None / 空字典 / 缺 detected 键) → 无量化覆盖率 → UNMEASURED
    #   malformed 上报了但格式不合法 (非 dict / detected 非数字) → 契约异常 → ERROR
    #   present   合法 dict 且 detected 是数字 (可为 0), 继续看 compared/discs 定态
    _vstats = confidence.get("_verify_stats")
    confidence.pop("_verify_stats", None)  # 中间态读后即移除(不落持久化); 本函数原地增强且非幂等, 勿对同一 dict 二次调用
    _stats_state = "absent"
    if isinstance(_vstats, dict) and "detected" in _vstats:
        _stats_state = ("present" if isinstance(_vstats["detected"], (int, float))
                        else "malformed")
    elif _vstats is not None and not isinstance(_vstats, dict):
        _stats_state = "malformed"

    _compared = None
    if _stats_state == "present":
        det = int(_vstats["detected"])
        _compared = int(_vstats.get("compared") or 0)
        ver = int(_vstats.get("verified") or 0)
        confidence["numbers_detected"] = det
        confidence["numbers_compared"] = _compared
        confidence["numbers_verified"] = ver
        confidence["numbers_unverified"] = max(0, det - _compared)
        if det > 0:
            _cov = round(_compared / det, 2)
            confidence["claim_verification_coverage"] = _cov
            confidence["verification_coverage"] = _cov   # 旧名兼容 (历史版本下游读这个)
            confidence["unsupported_claim_rate"] = round(max(0, det - _compared) / det, 2)
    # 双 coverage 之二: 必需事实覆盖率 (正交于 claim_verification_coverage).
    #   claim_verification_coverage = compared/detected  度量"说出口的数字里有参照可比的占比"
    #   required_fact_coverage      = covered/required   度量"域要求说全的必需事实覆盖了多少"
    # 两者正交: 只报一个安全数字可拿 100% claim coverage, 却可能漏 9 个必需事实 → required 兜底.
    if isinstance(_vstats, dict):
        _req = _vstats.get("required_facts")
        _cov_req = _vstats.get("covered_required_facts")
        if isinstance(_req, (int, float)) and isinstance(_cov_req, (int, float)) and int(_req) > 0:
            confidence["required_fact_coverage"] = round(int(_cov_req) / int(_req), 2)
            confidence["required_findings_missing"] = max(0, int(_req) - int(_cov_req))
    # dropped_claims_after_repair: 修复轮是否靠"删数字/减内容"刷 PASS (全文独立数字词数代理,
    # 非域 detected 数——内核拿不到各域首轮 detected, 用 count_text_numbers 作诚实近似).
    if initial_full_text:
        _drop = count_text_numbers(initial_full_text) - count_text_numbers(full_text)
        confidence["dropped_claims_after_repair"] = max(0, _drop)
    # 5 态验证状态 (本版按评审收紧 UNMEASURED 三义, 见模块头):
    #   PASS         校验执行成功, detected>0 且 compared>0, 覆盖范围内无偏差
    #   FAIL         校验执行, 仍存在偏差
    #   NOT_VERIFIED 校验执行成功但无可比声明 (detected==0 或 compared==0)
    #   UNMEASURED   域未上报 / 空字典 / 缺 detected 键 (域明确不适用, 无量化覆盖率)
    #   ERROR        parse/verify 抛异常, 或 _verify_stats 格式不合法 (契约异常)
    if not parse_verify_ok or _stats_state == "malformed":
        vstatus = VSTATUS_ERROR
    elif len(final_discs) > 0:
        vstatus = VSTATUS_FAIL
    elif _stats_state == "absent":
        vstatus = VSTATUS_UNMEASURED
    elif _compared == 0:
        vstatus = VSTATUS_NOT_VERIFIED
    else:
        vstatus = VSTATUS_PASS
    confidence["verification_status"] = vstatus
    # required_fact_coverage 兜底 (双 coverage 之二, 防"删数字刷 PASS"): 域上报了必需事实
    # (required_facts>0) 但 AI 覆盖不全 (required_findings_missing>0) → 即便 claim coverage
    # 全对也不得 PASS, 降为 NOT_VERIFIED (hold: 哨兵不外发, 人工在环处待复核). 未上报的域不受影响.
    if vstatus == VSTATUS_PASS and confidence.get("required_findings_missing", 0) > 0:
        vstatus = VSTATUS_NOT_VERIFIED
        confidence["verification_status"] = vstatus
    # 发布决策 (单一权威来源): 与 verification_status 一并落库, 让每个出口的持久化结果
    # 都带 publish (publish/hold/suppress), 供外发门控/前端展示统一消费.
    confidence["publish"] = publish_decision(vstatus)
    # 单信号域的验证方法固定为 DETERMINISTIC (确定性比对); 多信号域由
    # aggregate_signals 按信号各自的 method 聚合. 聚合策略版本供结果复现追溯.
    confidence["verification_method"] = VMETHOD_DETERMINISTIC
    confidence["aggregation_policy_version"] = AGGREGATION_POLICY_VERSION
    # numeric_ok: 未发现已知偏差 (discs 为空=True; ERROR=None).
    # verified_ok: PASS→True; FAIL/NOT_VERIFIED→False; ERROR/UNMEASURED→None("不知道").
    # 下游严格门控: if confidence.get("verified_ok") is True
    # 下游宽松展示: if confidence.get("numeric_ok")
    confidence["numeric_ok"] = None if vstatus == VSTATUS_ERROR else (len(final_discs) == 0)
    confidence["verified_ok"] = {
        VSTATUS_PASS:         True,
        VSTATUS_FAIL:         False,
        VSTATUS_NOT_VERIFIED: False,
        VSTATUS_UNMEASURED:   None,
        VSTATUS_ERROR:        None,
    }[vstatus]
    # 偏差计数语义: 新增语义明确的三字段; corrected 保留兼容 = net_reduction
    initial_count = len(initial_discs)
    final_count   = len(final_discs)
    net_reduction = max(0, initial_count - final_count)
    confidence["initial_discrepancy_count"] = initial_count
    confidence["final_discrepancy_count"]   = final_count
    confidence["net_reduction"]             = net_reduction
    confidence["corrected"] = net_reduction   # 兼容旧字段, 含义=净减少量(非实际修复数)
    return large_corrections


# ── 多信号五态聚合 ───────────────────────────────────────────────────────────

def aggregate_signals(signals: list, *, policy_version: str = AGGREGATION_POLICY_VERSION) -> dict:
    """多信号五态聚合 (评审: 单信号五态收紧后, 多信号域需要明确聚合矩阵).

    每个 signal 为 dict:
      name     信号名 (可观测性, 可空)
      status   该信号五态, 必须是 VSTATUS_* 之一 (非法值按 UNMEASURED 兜底)
      method   验证方法 VMETHOD_* (默认 DETERMINISTIC)
      blocking 是否阻断性信号 (默认 True; False=仅告警, 不参与 FAIL/ERROR 抬升)
      required 是否必需信号 (默认 False; required=True 且 NOT_VERIFIED 时整体降 NOT_VERIFIED)

    聚合规则 (policy v1, 修改必须递增 AGGREGATION_POLICY_VERSION 保证已发布结果可复现):
      1. 任一阻断信号 ERROR          → ERROR         (契约异常, 结果不可信)
      2. 任一阻断信号 FAIL           → FAIL          (确定性校验抓出偏差; LLM_JUDGE 的 FAIL 同样降级)
      3. 任一必需信号 NOT_VERIFIED   → NOT_VERIFIED  (有可比声明但没校验到, 不能放行)
      4. 全部信号 UNMEASURED (或空)  → UNMEASURED    (域整体未上报, 无量化覆盖率)
      5. 其余: 只有至少一个 DETERMINISTIC/RULE 且状态 PASS 的阻断信号能抬整体 PASS;
         LLM_JUDGE 即使 PASS 也只能作证, 不能单独把整体抬成 PASS (没有确定性/规则
         证据佐证时, 整体顶多 UNMEASURED, 不虚报 PASS).

    返回 {status, method, aggregation_policy_version, counts, signals, warnings}:
      status   整体五态
      method   参与定态的阻断信号里"最强"验证方法 (DETERMINISTIC > RULE > LLM_JUDGE; 无→None)
      counts   各五态信号计数 {status: n}
      signals  归一化后的信号列表 (补全默认 method/blocking/required), 供审计/可观测性
      warnings 非阻断信号里的 FAIL/ERROR (仅告警, 不改变整体 status, 供下游记录)
    """
    _order = {VMETHOD_DETERMINISTIC: 0, VMETHOD_RULE: 1, VMETHOD_LLM_JUDGE: 2}
    norm: list = []
    counts = {s: 0 for s in (VSTATUS_PASS, VSTATUS_FAIL, VSTATUS_NOT_VERIFIED,
                             VSTATUS_UNMEASURED, VSTATUS_ERROR)}
    for sig in signals or []:
        if not isinstance(sig, dict):
            continue
        status = sig.get("status", VSTATUS_UNMEASURED)
        if status not in counts:
            status = VSTATUS_UNMEASURED
        norm.append({
            "name": sig.get("name"),
            "status": status,
            "method": sig.get("method", VMETHOD_DETERMINISTIC),
            "blocking": sig.get("blocking", True) is not False,
            "required": bool(sig.get("required")),
        })
        counts[status] += 1

    if not norm:
        return {
            "status": VSTATUS_UNMEASURED, "method": None,
            "aggregation_policy_version": policy_version,
            "counts": counts, "signals": norm, "warnings": [],
        }

    blocking = [s for s in norm if s["blocking"]]
    if any(s["status"] == VSTATUS_ERROR for s in blocking):          # 规则 1
        overall = VSTATUS_ERROR
    elif any(s["status"] == VSTATUS_FAIL for s in blocking):         # 规则 2
        overall = VSTATUS_FAIL
    elif any(s["status"] == VSTATUS_NOT_VERIFIED and s["required"] for s in norm):  # 规则 3
        overall = VSTATUS_NOT_VERIFIED
    elif all(s["status"] == VSTATUS_UNMEASURED for s in norm):       # 规则 4
        overall = VSTATUS_UNMEASURED
    else:                                                             # 规则 5
        promote = any(
            s["blocking"] and s["status"] == VSTATUS_PASS
            and s["method"] in (VMETHOD_DETERMINISTIC, VMETHOD_RULE)
            for s in norm
        )
        overall = VSTATUS_PASS if promote else VSTATUS_UNMEASURED

    decisive = [s for s in blocking if s["status"] != VSTATUS_UNMEASURED]
    method = None
    if decisive:
        method = min(decisive, key=lambda s: _order.get(s["method"], 9))["method"]

    warnings = [
        {"name": s["name"], "status": s["status"]}
        for s in norm
        if not s["blocking"] and s["status"] in (VSTATUS_FAIL, VSTATUS_ERROR)
    ]

    return {
        "status": overall, "method": method,
        "aggregation_policy_version": policy_version,
        "counts": counts, "signals": norm, "warnings": warnings,
    }


# ── LLM 输出解析 + 置信度骨架 (统一, P1-2/P1-3 骨架迁入正式模块) ────────────────
# 各域 *_prompt 的 _JSON_BLOCK_RE / parse_output / _verify_stats 三键回填原逐字复制,
# 漂移会导致"同一 JSON 块在 A 域解析成功、B 域解析失败"或 bool 被当 1.0 置信度等口径不一.
# 这里收敛为正式通用件; 模板 ai_numeric_guard_template.py 只当新域接入脚手架/检查清单,
# 不再作为运行时依赖.

JSON_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)
_OPEN_JSON_FENCE_RE = re.compile(r"```json.*$", re.S)


def parse_output_json(full_text: str, body_key: str = "conclusion",
                      log_tag: str = "AI-PARSE", findings_dict_filter: bool = False,
                      with_self_confidence: bool = True) -> dict:
    """通用 LLM 输出解析: 取最后一个 ```json 代码块 → findings + (可选)self_confidence;
    正文 = 去掉 json 块后的剩余文本. 解析失败 findings=[]/self_confidence=None, 不丢正文.

    findings_dict_filter=True 时只保留 dict 元素 (wip/oee 口径; 其余域透传原 list).
    self_confidence 用 not isinstance(c, bool) 兜底 (bool 是 int 子类, 防 "confidence": true 被当 1.0).
    返回 {body_key: 正文, "findings": list[, "self_confidence": float|None]}.
    """
    findings, self_conf = [], None
    matches = JSON_BLOCK_RE.findall(full_text or "")
    if matches:
        try:
            obj = json.loads(matches[-1])
            if isinstance(obj.get("findings"), list):
                findings = ([f for f in obj["findings"] if isinstance(f, dict)]
                            if findings_dict_filter else obj["findings"])
            if with_self_confidence:
                c = obj.get("confidence")
                if isinstance(c, (int, float)) and not isinstance(c, bool) and 0 <= c <= 1:
                    self_conf = float(c)
        except Exception as e:
            logger.warning("[%s] parse findings json failed: %s", log_tag, e)
    body_src = full_text or ""
    if not matches:
        # 一个闭合完整的 ```json块 都没匹配到(大概率是截断/未收尾), 不能把这坨
        # 解析失败的半成品 json 原样露给用户 —— 贪婪匹配, 从第一个 "```json" 处截断到文末
        # (输出契约只允许一个 json 块, 不处理多个未闭合标记混杂的罕见场景).
        body_src = _OPEN_JSON_FENCE_RE.sub("", body_src)
    body = JSON_BLOCK_RE.sub("", body_src).strip()
    out = {body_key: body, "findings": findings}
    if with_self_confidence:
        out["self_confidence"] = self_conf
    return out


def build_verify_stats(stats: dict) -> dict:
    """把 verify_numbers 计数收集器 {"detected","compared","matched"} 回填为 _verify_stats 三键
    (matched → verified), 供 compute_verification_fields 消费. 统一各域逐字重复的三键回填.
    若域额外上报必需事实覆盖 {"required_facts","covered_required_facts"}, 一并透传
    (供 required_fact_coverage 双 coverage 兜底, 防删数字刷 PASS)."""
    out = {
        "detected": stats.get("detected") or 0,
        "compared": stats.get("compared") or 0,
        "verified": stats.get("matched") or 0,
    }
    _req = stats.get("required_facts")
    _cov = stats.get("covered_required_facts")
    if isinstance(_req, (int, float)):
        out["required_facts"] = int(_req)
    if isinstance(_cov, (int, float)):
        out["covered_required_facts"] = int(_cov)
    return out


# ── 修复回路 ─────────────────────────────────────────────────────────────────

def finalize_with_repair(base_messages: list, first_full_text: str, *,
                         parse: Callable[[str], dict],
                         verify: Callable[[dict], list],
                         compute_confidence: Callable[[dict], dict],
                         build_repair: Callable[[list], str],
                         pre_verify: Optional[Callable[[dict], dict]] = None,
                         max_rounds: int = MAX_REPAIR_ROUNDS,
                         log_tag: str = "AI-GUARD",
                         caller: str = "unknown",
                         disable_thinking: bool = False,
                         reasoning_effort: Optional[str] = None,
                         trace_id: Optional[str] = None) -> dict:
    """
    通用数字修复回路: parse→[pre_verify]→verify; 有偏差则回喂 repair→重发→再 verify, 最多 max_rounds 轮.
    回调 (各域自带, 通常用 lambda 绑定 detail/overview_rows):
      parse(full_text) → parsed dict (含 conclusion/findings 等)
      pre_verify(parsed) → parsed dict (Phase3.2 可选钩子: verify 前对 parsed 做确定性清洗/归一化,
                           如某域的数据清洗函数; 不传则跳过; 抛异常则 logger.exception 后跳过此轮)
      verify(parsed)   → discrepancy 列表 (空=数字全对)
      compute_confidence(parsed) → confidence dict (本函数会往里塞 repair_rounds/corrected/numeric_ok)
      build_repair(discs) → 回喂 LLM 的修复 user 消息
    返回 {parsed, confidence, full_text, repair_rounds, corrected, remaining}.
    """
    def _pre_verify_safe(p: dict) -> dict:
        """安全调用 pre_verify: 抛异常时记录并原样返回, 不中断主流程."""
        if not pre_verify:
            return p
        try:
            return pre_verify(p) or p
        except Exception:
            logger.exception("[%s] pre_verify hook raised, skipping", log_tag)
            return p

    # _parse_verify_ok: 任意 parse/verify 回调抛异常时置 False.
    # 只用来区分 ERROR 态 vs PASS/FAIL, 不吞原始异常 (logger.exception 已记录).
    _parse_verify_ok = True
    try:
        parsed = _pre_verify_safe(parse(first_full_text))
        discs = verify(parsed)
    except Exception:
        logger.exception("[%s] initial parse/verify failed, skipping repair", log_tag)
        parsed = {"conclusion": first_full_text, "findings": []}
        discs = []
        _parse_verify_ok = False
    initial_discs = list(discs)  # 保存初始偏差列表, 用于 large_corrections 追踪
    initial = len(discs)
    full_text = first_full_text
    messages = list(base_messages)
    rounds = 0
    while discs and rounds < max_rounds:
        try:
            repair_msg = build_repair(discs)
        except Exception:
            logger.exception("[%s] build_repair failed at round %d", log_tag, rounds + 1)
            break
        if not repair_msg:
            # build_repair 返回空串 = 全部偏差语义不明确(如 kind="ambiguous"), 无可执行修复指令
            break
        messages = messages + [
            {"role": "assistant", "content": full_text},
            {"role": "user", "content": repair_msg},
        ]
        new_full, err = complete(messages, caller=caller, disable_thinking=disable_thinking,
                                 reasoning_effort=reasoning_effort,
                                 trace_id=trace_id, round_seq=rounds + 1)
        if err or not (new_full or "").strip():
            logger.warning("[%s] repair round %d aborted: %s", log_tag, rounds + 1, err)
            break
        # 原子提交: 只有 parse+verify 全部成功后才覆盖当前三元组.
        # 若解析失败则保留上一轮 full_text/parsed/discs, 三者始终一致.
        try:
            new_parsed = _pre_verify_safe(parse(new_full))
            new_discs = verify(new_parsed)
        except Exception:
            logger.exception("[%s] parse/verify failed at round %d, keeping previous state",
                             log_tag, rounds + 1)
            _parse_verify_ok = False
            break
        full_text = new_full
        parsed = new_parsed
        discs = new_discs
        rounds += 1

    try:
        confidence = compute_confidence(parsed)
    except Exception:
        logger.exception("[%s] compute_confidence failed, returning empty confidence", log_tag)
        confidence = {}
    # large_corrections 乐观估计: 用 (kind,eqp,claimed) 判断初始偏差是否消失.
    # 若 LLM 把错误值A改成另一错误值B, A消失→B出现, 此处会误报A已修复.
    # 精确的 resolved/introduced 需要 claim_id (后续规划, 需各域 verify 返回 metric 字段).
    large_corrections = compute_verification_fields(
        confidence, initial_discs=initial_discs, final_discs=discs, rounds=rounds,
        full_text=full_text, parse_verify_ok=_parse_verify_ok,
        initial_full_text=first_full_text)
    if rounds:
        logger.info("[%s] numeric repair: initial=%d rounds=%d net_reduction=%d remaining=%d",
                    log_tag, confidence["initial_discrepancy_count"], rounds,
                    confidence["net_reduction"], confidence["final_discrepancy_count"])
    return {
        "parsed": parsed, "confidence": confidence, "full_text": full_text,
        "repair_rounds": rounds, "corrected": confidence["net_reduction"],
        "remaining": confidence["final_discrepancy_count"],
        "large_corrections": large_corrections,
    }
