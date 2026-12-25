"""
examples/domain_adapter.py
============================
制造业 OEE 生产归因分析 — 域适配层（参照实现）

展示如何为 llm_numeric_guard.finalize_with_repair 实现四个回调：
  parse_output        LLM 输出 → 结构化字段
  verify_numbers      结构化字段 × 事实集 → 偏差列表
  compute_confidence  结构化字段 × 事实集 → 置信度分数
  make_repair_message 偏差列表 → 修复提示词

场景：
  工厂生产站点 WIP（在制品）异常归因。
  系统已确定性计算好事实数字（产量、设备状态、换型次数等），
  LLM 只负责中文归因结论，不允许自己重新计算。

detail 数据结构：
  problem: {
    Site: str,         站点所属区域（如 "SITE-A"）
    Area: str,         工序区域（如 "ARRAY"）
    WIP: float,        当前在制品数量
    Target: float,     目标水位
    Gap: float,        超标数量（WIP - Target）
    MainEqps: list,    主力设备列表
    SupportEqps: list, 支援设备列表
  }
  section1: [          ① 各设备逐时产量
    {eqp_id, sum, hourly: {hh: float}}
  ]
  section2: [          ② 主设备转产（跑到其他工序）明细
    {main_code, actual_site, sum}
  ]
  section4: [          ④ 设备状态时长
    {eqp_id, down_h, pm_h, idle_h, setup_h, changeover_count, down_events}
  ]
  section5: [          ⑤ 设备节拍（Tact）实绩
    {eqp_id, tt_actual, tt_target}
  ]
"""

from __future__ import annotations

import json
import logging
import math
import re
from typing import Callable, Optional

from llm_numeric_guard import (
    build_repair_message, off_by, fmt_num, finalize_with_repair, complete,
)

logger = logging.getLogger(__name__)


# ── System Prompt ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """你是工厂制造工程分析专家，负责对「WIP 停滞异常站点」做归因分析。

## 背景
每天从 WIP 实时数据筛出「WIP 超标 + 产量下降」的异常站点，并已关联该站点
主/支援设备的 OEE 逐时产量（①）、主设备跑其他工序明细（②）、设备状态汇总（④）、节拍实绩（⑤）。
你收到的所有数字都是系统确定性取数的事实，不需要也不允许重新计算。

## 归因维度
1. 设备分配 — 主设备产能被转产/支援其他站点
2. 设备OEE  — 停机/PM/闲置等损失
3. 设备换型  — 换线/换品导致产出中断（仅部分工序适用）
4. 设备节拍  — Tact 偏慢
5. 其他      — 上述均无明确证据时的兜底

## 红线
- 只引用输入数据中出现过的设备号/数字，禁止编造
- 数字必须逐字取自输入，不许自己计算
- ②为空时，严禁下"主设备被调去其他工序"的结论
- 支援设备一律只作"参考"，不得判主因/次因

## 输出格式
1. 正文：1～2 句挑重点的中文业务结论
2. 正文后另起一行，输出 ```json 代码块：
{"findings": [{"eqp_id": "设备号", "dimension": "归因维度",
  "evidence": "证据描述", "impact": "对WIP的影响", "severity": "主因/次因/参考"}],
 "confidence": 0.0~1.0}
"""


# ── 正则 ──────────────────────────────────────────────────────────────────────

# 设备号格式示例：EQP-101、EQP-201-CH03
# 实际项目按自己的设备命名规范调整此正则
_DEVICE_RE = re.compile(r"\b([A-Z]{2,6}-\d{2,4}(?:-[A-Z0-9]+)?)\b")

_PIECE_RE = re.compile(r"(?:近|约|超|逾|达)?\s*(\d{2,6})\s*(?:件|枚|pcs?)", re.I)
_HOUR_RE  = re.compile(r"(\d+(?:\.\d+)?)\s*(?:h|H|小时)")
_COUNT_RE = re.compile(r"(\d{1,4})\s*次")
_JSON_BLOCK_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)

# 时长关键词 → 事实集键名（按优先级排列，最后匹配的关键词生效）
_H_KEYWO某域 = [
    ("stoppage_h",   ("停机Loss", "停机loss", "停机")),
    ("down_h",       ("Down", "DOWN", "宕机", "故障")),
    ("pm_h",         ("PM", "维护", "保养")),
    ("idle_h",       ("Idle", "IDLE", "闲置")),
    ("setup_h",      ("Set up", "Setup", "换型耗时", "换线")),
    ("changeover_h", ("换型",)),
]

_KIND_LABEL = {
    "transfer":         "转产量",
    "move":             "产出量",
    "gap":              "超标数量",
    "down_h":           "停机时长",
    "pm_h":             "维护时长",
    "idle_h":           "闲置时长",
    "stoppage_h":       "停机Loss时长",
    "setup_h":          "换型耗时",
    "changeover_h":     "换型耗时",
    "changeover_count": "换型次数",
}

_UNIT_OVERRIDE = {
    "transfer":         "枚",
    "changeover_count": "次",
}


def _unit_for_kind(kind: str) -> str:
    if kind.endswith("_h"):
        return "h"
    return _UNIT_OVERRIDE.get(kind, "件")


def _to_num(v):
    """P0-1 fix: NaN/Inf 与核心 to_num 保持一致，在源头拦截。"""
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _safe_add_partial(*args):
    """有效数字求和，None 项跳过；全部 None 则返回 None。
    用于停机Loss等"部分数据缺失不阻塞合计"的场景，区分"数据缺失"与"真实为零"。"""
    nums = [a for a in args if a is not None]
    if not nums:
        return None
    return round(sum(nums), 2)


def _ip(x) -> str:
    """格式化数字：整数去小数，否则保留 2 位；NaN/Inf 原样返回。"""
    try:
        f = float(x)
        if not math.isfinite(f):
            return str(x)
        return str(int(f)) if f == int(f) else str(round(f, 2))
    except (TypeError, ValueError):
        return str(x)


def _check(claim: float, candidates: list, abs_min: float, rel: float = 0.30,
           stats: dict | None = None):
    """off_by 包装：在比对基础上累计 compared/matched 统计。stats 为 None 时行为与 off_by 完全一致。"""
    ok, best = off_by(claim, candidates, abs_min, rel)
    if stats is not None and best is not None:
        stats["compared"] += 1
        if not ok:
            stats["matched"] += 1
    return ok, best


# ── 事实集构建 ────────────────────────────────────────────────────────────────

def build_fact_set(detail: dict) -> dict:
    """
    从确定性明细构建"合法数字事实集"，供 verify_numbers 比对。

    返回 dict 各键含义：
      transfer          {eqp: 转产合计量}
      transfer_parts    {eqp: [各目标站点逐行转产量]}（防合计语境误判明细值）
      transfer_total    全站转产合计
      move              {eqp: 本工序产量合计}
      down_h / pm_h / idle_h / setup_h   {eqp: 时长(h)}
      stoppage_h        {eqp: Down+PM 合计时长（停机Loss）}
      changeover_h      {eqp: 换型耗时（= setup_h）}
      changeover_count  {eqp: 换型次数}（None = 无有效记录，不判）
      gap               全站超标数量（scalar）
    """
    # ① 本工序产量
    s1_per_eqp: dict[str, float] = {}
    for r in detail.get("section1") or []:
        eqp = str(r.get("eqp_id") or "")
        if not eqp:
            continue
        s1_per_eqp[eqp] = s1_per_eqp.get(eqp, 0.0) + (_to_num(r.get("sum")) or 0.0)

    # ② 转产量
    s2_per_eqp: dict[str, float] = {}
    s2_parts: dict[str, list] = {}   # 各目标站点逐行明细（防合计语境误判）
    s2_total = 0.0
    for r in detail.get("section2") or []:
        eqp = str(r.get("main_code") or r.get("eqp_id") or "")
        if not eqp:
            continue
        v = _to_num(r.get("sum")) or 0.0
        s2_per_eqp[eqp] = s2_per_eqp.get(eqp, 0.0) + v
        s2_parts.setdefault(eqp, []).append(v)
        s2_total += v

    # ④ 设备状态
    down, pm, idle, setup, cc = {}, {}, {}, {}, {}
    for r in detail.get("section4") or []:
        eqp = str(r.get("eqp_id") or "")
        if not eqp:
            continue
        # P0-3 fix: 不再 or 0.0——None 表示"数据缺失"，与真实零区分，
        # 避免校验器用伪零参照误判 LLM 正确引用的数字。
        down[eqp]  = _to_num(r.get("down_h"))  or 0.0   # down 通常不缺，保留 or 0.0
        pm[eqp]    = _to_num(r.get("pm_h"))              # None = PM 字段缺失
        idle[eqp]  = _to_num(r.get("idle_h"))            # None = Idle 字段缺失
        setup[eqp] = _to_num(r.get("setup_h"))           # None = Set up 字段缺失
        cnt = r.get("changeover_count")
        if cnt is not None:
            try:
                cc[eqp] = int(cnt)
            except (TypeError, ValueError):
                pass

    # 停机Loss = Down + PM（业务合计口径，LLM 应直接引用此合计）。
    # _safe_add_partial: PM 缺失时跳过（不当成零），避免合计值被低估，
    # 进而把 LLM 正确引用 "停机Loss Xh" 误判为偏差。
    stoppage = {}
    for e in set(down) | set(pm):
        val = _safe_add_partial(down.get(e), pm.get(e))
        if val is not None:
            stoppage[e] = val

    prob = detail.get("problem") or {}
    return {
        "transfer":         s2_per_eqp,
        "transfer_parts":   s2_parts,
        "transfer_total":   s2_total,
        "move":             s1_per_eqp,
        "down_h":           down,
        "pm_h":             pm,
        "idle_h":           idle,
        "setup_h":          setup,
        "changeover_h":     setup,   # alias（换型耗时 = Set up 时长）
        "stoppage_h":       stoppage,
        "changeover_count": cc,
        "gap":              _to_num(prob.get("Gap")),
        "wip":              _to_num(prob.get("WIP")),
        "target":           _to_num(prob.get("Target")),
    }


# ── Prompt 拼装 ───────────────────────────────────────────────────────────────

def _fmt_hourly(hourly) -> str:
    """逐时字典 → '08=69,09=70,...'；只列非零；全零返回 '全时段0'。"""
    if not isinstance(hourly, dict):
        return "-"
    parts = [f"{h}={v}" for h, v in hourly.items()
             if _to_num(v) not in (None, 0.0)]
    return ",".join(parts) if parts else "全时段0"


def build_user_message(date_str: str, detail: dict) -> str:
    """
    单站点完整明细 → user 消息（紧凑文本表，事实全给、LLM 只做归因）。

    包含：
      ① 本工序所有设备逐时产量
      ② 主设备转产明细
      ④ 设备状态汇总
      ⑤ 设备节拍实绩
      权威数字汇总（预聚合，防止 LLM 自行加总出错）
    """
    prob  = detail.get("problem") or {}
    facts = build_fact_set(detail)

    # 权威数字汇总
    auth_lines = []
    for eqp, v in sorted(facts["transfer"].items(), key=lambda kv: -kv[1]):
        auth_lines.append(f"  {eqp} 转产合计 {_ip(v)}枚")
    if facts["transfer"]:
        auth_lines.append(f"  全站转产合计 {_ip(facts['transfer_total'])}枚")

    # ① 产量表
    sec1_lines = ["设备|类型|实际工序|产量合计|逐时产量(时=件,只列非零)"]
    for r in detail.get("section1") or []:
        sec1_lines.append("|".join([
            str(r.get("eqp_id") or "?"),
            str(r.get("role") or "-"),
            str(r.get("actual_site") or "-"),
            _ip(r.get("sum")),
            _fmt_hourly(r.get("hourly")),
        ]))

    # ② 转产表
    sec2_lines = ["主设备|转产去向工序|产量合计|逐时产量(只列非零)"]
    for r in detail.get("section2") or []:
        sec2_lines.append("|".join([
            str(r.get("main_code") or r.get("eqp_id") or "?"),
            str(r.get("actual_site") or "-"),
            _ip(r.get("sum")),
            _fmt_hourly(r.get("hourly")),
        ]))
    if not detail.get("section2"):
        sec2_lines.append("(空 — 主设备没有转产记录，不得下转产结论)")

    # ④ 设备状态表
    sec4_lines = ["设备|角色|Down(h)|PM(h)|Idle(h)|停机Loss(h)=Down+PM|Set up(h)|换型次数|宕机次数"]
    for r in detail.get("section4") or []:
        down_h = _to_num(r.get("down_h")) or 0.0
        pm_h   = _to_num(r.get("pm_h"))   or 0.0
        loss_h = round(down_h + pm_h, 2)
        cnt    = r.get("changeover_count")
        sec4_lines.append("|".join([
            str(r.get("eqp_id") or "?"),
            str(r.get("role") or "-"),
            _ip(down_h), _ip(pm_h),
            _ip(r.get("idle_h")),
            _ip(loss_h),
            _ip(r.get("setup_h")),
            "—" if cnt is None else str(int(cnt)),
            _ip(r.get("down_events") or 0),
        ]))

    # ⑤ 节拍表
    sec5_lines = ["设备|角色|TT实绩(s)|TT目标(s)"]
    for r in detail.get("section5") or []:
        sec5_lines.append("|".join([
            str(r.get("eqp_id") or "?"),
            str(r.get("role") or "-"),
            _ip(r.get("tt_actual")),
            _ip(r.get("tt_target")),
        ]))
    if not detail.get("section5"):
        sec5_lines.append("(无节拍数据)")

    parts = [
        f"数据日期: {date_str}",
        f"异常站点: {detail.get('site_id', '未知')}  "
        f"(区域={prob.get('Area', '-')}, WIP={prob.get('WIP')}/"
        f"基准={prob.get('Target')}/超标=+{prob.get('Gap')})",
        f"主设备: {', '.join(prob.get('MainEqps') or []) or '-'}; "
        f"支援设备: {', '.join(prob.get('SupportEqps') or []) or '-'}",
        "",
        "## 【权威数字汇总】(引用数字必须逐字取用下列值；禁止自行累加/估算)",
        "\n".join(auth_lines) if auth_lines else "  (无转产)",
        "",
        "## ① 本工序所有设备逐时产量",
        "\n".join(sec1_lines),
        "",
        "## ② 主设备转产明细（为空时禁止下转产结论）",
        "\n".join(sec2_lines),
        "",
        "## ④ 设备状态汇总",
        "\n".join(sec4_lines),
        "",
        "## ⑤ 设备节拍实绩 vs 目标",
        "\n".join(sec5_lines),
        "",
        "请按系统提示做归因分析，输出中文结论 + findings JSON。",
    ]
    return "\n".join(parts)


# ── LLM 输出解析 ──────────────────────────────────────────────────────────────

def parse_output(text: str) -> dict:
    """
    解析 LLM 全文 → {conclusion, findings, self_confidence}。
    解析失败时 findings=[] 且正文保留全文（不丢内容）。
    """
    findings, self_conf = [], None
    matches = _JSON_BLOCK_RE.findall(text or "")
    if matches:
        try:
            obj = json.loads(matches[-1])
            if isinstance(obj.get("findings"), list):
                findings = [f for f in obj["findings"] if isinstance(f, dict)]
            c = obj.get("confidence")
            if isinstance(c, (int, float)) and not isinstance(c, bool) and 0 <= c <= 1:
                self_conf = float(c)
        except Exception as e:
            logger.warning("parse findings json failed: %s", e)

    conclusion = _JSON_BLOCK_RE.sub("", text or "").strip()
    return {"conclusion": conclusion, "findings": findings, "self_confidence": self_conf}


# ── 数字校验 ──────────────────────────────────────────────────────────────────

def _nearest_device_before(text: str, pos: int) -> Optional[str]:
    """text 中 pos 之前最近的设备码（用于把数字归属到设备）。"""
    best = None
    for m in _DEVICE_RE.finditer(text):
        if m.start() < pos:
            best = m.group()
        else:
            break
    return best


def _scan_pieces(text: str, facts: dict, default_eqp, discs: list, source: str,
                 stats: dict | None = None) -> None:
    """扫描"件/枚"数字并与事实集比对。"""
    for m in _PIECE_RE.finditer(text):
        if stats is not None:
            stats["detected"] += 1
        claim = float(m.group(1))
        pos   = m.start()
        window = text[max(0, pos - 24):pos]
        eqp    = _nearest_device_before(text, pos) or default_eqp

        # 超标数量（全局精确）
        if any(k in window for k in ("超标", "Gap", "gap")):
            g = facts.get("gap")
            ok, best = _check(claim, [g], abs_min=5, rel=0.05, stats=stats)
            if ok:
                discs.append({"kind": "gap", "eqp": None,
                              "claimed": claim, "actual": best, "source": source})
            continue

        # 先用 window 语义关键词判指标类型，再路由到正确候选集。
        _MOVE_KW     = ("本工序",)                            # 明确指本工序产出
        _TRANSFER_KW = ("转产", "别工序", "另外工序", "调产")  # 明确指转产量

        move_signal     = any(kw in window for kw in _MOVE_KW)
        transfer_signal = any(kw in window for kw in _TRANSFER_KW)

        if move_signal and not transfer_signal:
            # 明确 move 语境 → 只比本工序产量
            if eqp and facts["move"].get(eqp) is not None:
                ok, best = _check(claim, [facts["move"].get(eqp)], abs_min=100, stats=stats)
                if ok:
                    discs.append({"kind": "move", "eqp": eqp,
                                  "claimed": claim, "actual": best, "source": source})
            continue

        if transfer_signal and not move_signal:
            # 明确 transfer 语境 → 走转产候选集
            if eqp and facts["transfer"].get(eqp) is not None:
                if "全站" in window:
                    cands = [facts.get("transfer_total")]
                elif any(w in window for w in ("合计", "总", "累计")):
                    # "合计"语境只与设备合计比，不混入逐行明细（否则错误合计值会因命中某明细而通过）
                    cands = [facts["transfer"].get(eqp)]
                else:
                    # 无"合计"关键词：LLM 可能引用具体目标站点明细值，优先逐行明细，无明细才退到设备合计
                    cands = facts.get("transfer_parts", {}).get(eqp) or []
                    if not cands:
                        cands = [facts["transfer"].get(eqp)]
                ok, best = _check(claim, cands, abs_min=100, stats=stats)
                if ok:
                    discs.append({"kind": "transfer", "eqp": eqp,
                                  "claimed": claim, "actual": best, "source": source})
            continue

        # 语义不明确 → 带标签候选集比对: kind/actual 始终来自同一候选值。
        # kind="ambiguous" 标记语义不明确的偏差, make_repair_message 会跳过不生成错误修复指令。
        if eqp:
            tagged: list[tuple[float, str]] = []
            if facts["transfer"].get(eqp) is not None:
                tagged.append((facts["transfer"][eqp], "transfer"))
            if facts["move"].get(eqp) is not None:
                tagged.append((facts["move"][eqp], "move"))
            valid = [(v, k) for v, k in tagged if v is not None]
            if not valid:
                continue
            all_cands = [v for v, _ in valid]
            ok, best = _check(claim, all_cands, abs_min=100, stats=stats)
            if ok:
                discs.append({"kind": "ambiguous", "eqp": eqp,
                              "claimed": claim, "actual": best, "source": source})


def _scan_hours(text: str, facts: dict, default_eqp, discs: list, source: str,
                stats: dict | None = None) -> None:
    """扫描时长数字并与事实集比对。"""
    for m in _HOUR_RE.finditer(text):
        if stats is not None:
            stats["detected"] += 1
        claim  = float(m.group(1))
        pos    = m.start()
        window = text[max(0, pos - 16):pos]
        eqp    = _nearest_device_before(text, pos) or default_eqp
        if not eqp:
            continue

        # 取离数字最近的关键词
        fkey, best_pos = None, -1
        for key, kws in _H_KEYWO某域:
            for kw in kws:
                idx = window.rfind(kw)
                if idx > best_pos:
                    best_pos, fkey = idx, key
        if fkey is None:
            continue

        actual = facts.get(fkey, {}).get(eqp)
        if actual is None:
            continue
        ok, best = _check(claim, [actual], abs_min=1.0, stats=stats)
        if ok:
            discs.append({"kind": fkey, "eqp": eqp,
                          "claimed": claim, "actual": best, "source": source})


def _scan_counts(text: str, facts: dict, default_eqp, discs: list, source: str,
                 stats: dict | None = None) -> None:
    """扫描换型次数并与事实集比对。"""
    for m in _COUNT_RE.finditer(text):
        if stats is not None:
            stats["detected"] += 1
        claim  = float(m.group(1))
        pos    = m.start()
        window = text[max(0, pos - 12):pos]
        if "换型" not in window:
            continue
        eqp = _nearest_device_before(text, pos) or default_eqp
        if not eqp:
            continue
        actual = facts.get("changeover_count", {}).get(eqp)
        if actual is None:
            continue  # None = 无有效原始记录，不判（缺参照不误伤）
        ok, best = _check(claim, [float(actual)], abs_min=0.5, rel=0.0, stats=stats)
        if ok:
            discs.append({"kind": "changeover_count", "eqp": eqp,
                          "claimed": claim, "actual": best, "source": source})


def verify_numbers(detail: dict, parsed: dict, stats: dict | None = None) -> list:
    """
    校验 LLM 输出（结论 + findings）里的数字是否与确定性事实一致。
    返回 discrepancy 列表（空 = 数字全对）。

    保守策略：只在能明确归属设备 + 有参照值 + 明显超差时才判错，缺参照一律放过。
    每项偏差含：{kind, eqp, claimed, actual, source}
    stats: 可选计数收集器 {"detected":0,"compared":0,"matched":0}，由 compute_confidence 传入收集覆盖率。
    """
    facts = build_fact_set(detail)
    discs: list = []

    conclusion = parsed.get("conclusion") or ""
    _scan_pieces(conclusion, facts, None, discs, "结论正文", stats)
    _scan_hours(conclusion,  facts, None, discs, "结论正文", stats)
    _scan_counts(conclusion, facts, None, discs, "结论正文", stats)

    for i, f in enumerate(parsed.get("findings") or []):
        toks = [p for p in re.split(r"[,，/、\s]+", str(f.get("eqp_id") or "")) if p]
        default_eqp = toks[0] if len(toks) == 1 else None
        for field in ("evidence", "impact"):
            txt = str(f.get(field) or "")
            _scan_pieces(txt, facts, default_eqp, discs, f"finding#{i + 1}.{field}", stats)
            _scan_hours(txt,  facts, default_eqp, discs, f"finding#{i + 1}.{field}", stats)
            _scan_counts(txt, facts, default_eqp, discs, f"finding#{i + 1}.{field}", stats)

    # 去重（同 kind + eqp + claimed 只留一条）
    seen, uniq = set(), []
    for d in discs:
        key = (d["kind"], d["eqp"], d["claimed"])
        if key not in seen:
            seen.add(key)
            uniq.append(d)
    return uniq


# ── 置信度 ────────────────────────────────────────────────────────────────────

def compute_confidence(detail: dict, parsed: dict) -> dict:
    """
    确定性置信度（1.0 起扣）：

    扣分规则：
      - findings 提到不存在的设备（幻觉）→ 每个 -0.20
      - ② 为空但 findings 断言转产/分流 → -0.30（无证据归因）
      - 数字与事实集不符 → 每处 -0.15（修复回路兜不住时明牌降分）
      - findings 为空（解析失败）→ -0.25
      - section4 状态数据缺失 → -0.10
    """
    score, deductions = 1.0, []

    # 已知设备集合
    known_eqps: set[str] = set()
    for sec in ("section1", "section2", "section4", "section5"):
        for r in detail.get(sec) or []:
            for k in ("eqp_id", "main_code"):
                if r.get(k):
                    known_eqps.add(str(r[k]))
    for p in (detail.get("problem") or {}).get("MainEqps") or []:
        known_eqps.add(str(p))
    for p in (detail.get("problem") or {}).get("SupportEqps") or []:
        known_eqps.add(str(p))

    # 幻觉设备
    findings = parsed.get("findings") or []
    ghost = []
    for f in findings:
        eid = f.get("eqp_id")
        if not eid:
            continue
        for p in re.split(r"[,，/、\s]+", str(eid)):
            if p and p not in known_eqps:
                ghost.append(p)
    if ghost:
        score -= 0.20 * len(ghost)
        deductions.append(f"findings 提到不存在的设备：{', '.join(ghost)}")

    # 无证据转产结论
    divert_findings = [f for f in findings if str(f.get("dimension") or "") == "设备分配"]
    if divert_findings and not detail.get("section2"):
        score -= 0.30
        deductions.append("findings 有'设备分配'维度，但 ② 为空，无转产/支援证据")

    # 数字不符
    mismatches = verify_numbers(detail, parsed)
    if mismatches:
        score -= 0.15 * len(mismatches)
        for d in mismatches:
            who  = d["eqp"] or "全局"
            unit = _unit_for_kind(d["kind"])
            deductions.append(
                f"数字不符（{who} {_KIND_LABEL.get(d['kind'], d['kind'])}）："
                f"结论写 {_ip(d['claimed'])}{unit}，确定性数据为 {_ip(d['actual'])}{unit}"
            )

    # findings 为空
    if not findings:
        score -= 0.25
        deductions.append("未解析到 findings（LLM 未按格式输出）")

    # 数据完整性
    if not (detail.get("section4") or []):
        score -= 0.10
        deductions.append("设备状态数据（section4）缺失")

    # [D] _verify_stats 必须上报，finalize_with_repair 靠它判 NOT_VERIFIED。
    # 第二次 verify 专门收集覆盖率计数（纯函数，不影响上方已用于扣分的 mismatches）。
    _vstats: dict = {"detected": 0, "compared": 0, "matched": 0}
    verify_numbers(detail, parsed, _vstats)
    return {
        "score":         round(max(0.0, min(1.0, score)), 2),
        "deductions":    deductions,
        "self_reported": parsed.get("self_confidence"),
        "_verify_stats": {
            "detected": _vstats["detected"],   # 正则命中的数字总数
            "compared": _vstats["compared"],    # 进入了 off_by 比对的数字（有参照值）
            "verified": _vstats["matched"],     # 比对后通过（未偏离）的数字
            # NOT_VERIFIED 触发条件: compared == 0 且 _verify_stats 已上报
        },
    }


# ── 修复消息 ──────────────────────────────────────────────────────────────────

def make_repair_message(discs: list) -> str:
    """把数字偏差回喂 LLM，要求只改数字不改归因方向。
    kind='ambiguous' 的偏差语义不明确，跳过不生成修复指令，避免把正确数字改错。"""
    actionable = [d for d in discs if d.get("kind") != "ambiguous"]
    if not actionable:
        return ""
    return build_repair_message(
        discs=actionable,
        label_of=lambda d: _KIND_LABEL.get(d["kind"], d["kind"]),
        unit_of=lambda d: _unit_for_kind(d["kind"]),
        who_of=lambda d: d.get("eqp") or "",
        subject="设备/维度",
    )


# ── 完整调用入口 ──────────────────────────────────────────────────────────────

def analyze(
    detail: dict,
    date_str: str,
    *,
    caller: str = "domain:analysis",
    system_prompt: str = SYSTEM_PROMPT,
    disable_thinking: bool = False,
    reasoning_effort: Optional[str] = None,
    trace_id: Optional[str] = None,
) -> dict:
    """
    完整调用入口: 构建 prompt → 首次 LLM → 修复回路 → 返回结果.

    现有内核通过 llm_numeric_guard.complete(...) 聚合流式 LLM 输出并透传
    caller / reasoning_effort / disable_thinking / trace_id 到统一出口.

    返回:
      success        bool — 管道执行是否完成 (LLM 响应 + parse/verify 运行).
                     True 不代表数字正确, 仅代表流程跑完, FAIL/NOT_VERIFIED 时仍为 True.
                     数字校验结论请查 confidence['verification_status']
                       (PASS/FAIL/NOT_VERIFIED/UNMEASURED/ERROR 五态)
                      和 confidence['publish'] (publish/hold/suppress 发布决策).
      conclusion     最终中文结论正文
      findings       list[dict]
      confidence     {score, deductions, repair_rounds, corrected, numeric_ok, verified_ok,
                      verification_status, publish, numbers_detected, numbers_compared,
                      claim_verification_coverage, required_fact_coverage, …}
      repair_rounds  修复轮数
      corrected      偏差净减少数 (= net_reduction = initial_count - final_count, ≥0)
      full_text      修复后完整文本
      large_corrections 被修复且变化幅度 > 50% 的大幅修正列表
      error          失败原因 (success=False 时)
    """
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user",   "content": build_user_message(date_str, detail)},
    ]

    first_text, err = complete(
        messages, caller=caller, disable_thinking=disable_thinking,
        reasoning_effort=reasoning_effort, trace_id=trace_id, round_seq=0,
    )
    if err:
        return {"success": False, "error": err}

    result = finalize_with_repair(
        base_messages=messages,
        first_full_text=first_text,
        parse=parse_output,
        verify=lambda parsed: verify_numbers(detail, parsed),
        compute_confidence=lambda parsed: compute_confidence(detail, parsed),
        build_repair=make_repair_message,
        # pre_verify=my_sanitize_fn,  # 可选: verify 前的确定性清洗钩子
        log_tag="OEE-ANALYSIS",
        caller=caller,
        disable_thinking=disable_thinking,
        reasoning_effort=reasoning_effort,
        trace_id=trace_id,
    )

    parsed = result["parsed"]
    return {
        "success":           True,
        "conclusion":        parsed.get("conclusion", ""),
        "findings":          parsed.get("findings", []),
        "confidence":        result["confidence"],
        "repair_rounds":     result["repair_rounds"],
        "corrected":         result["corrected"],
        "full_text":         result["full_text"],
        "large_corrections": result.get("large_corrections", []),
    }
