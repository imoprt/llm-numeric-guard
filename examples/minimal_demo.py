"""
examples/minimal_demo.py
========================
最小可运行 Demo（mock LLM，不依赖任何真实 API）

运行方法：
  python examples/minimal_demo.py

场景：3 台设备的生产日报归因分析
  EQP-A：实际转产 600 枚
  EQP-B：实际换型 4 次
  EQP-C：实际停机 2.1h

Mock LLM 第一次故意引入 3 处数字错误，
修复回路在第 1 轮全部修正，演示完整的"发现→修复→校验通过"流程。
"""

import json
import logging
import re
import sys
import os

# 把项目根目录加到 sys.path，使 import llm_numeric_guard 可用
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import llm_numeric_guard as guard
from llm_numeric_guard import finalize_with_repair, build_repair_message, off_by

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


# ── 场景数据（等价于真实系统从数据库取出的事实）────────────────────────────────

GROUND_TRUTH = {
    "EQP-A": {"transfer": 600.0},          # 转产 600 枚
    "EQP-B": {"changeover_count": 4},       # 换型 4 次
    "EQP-C": {"down_h": 2.1},              # 停机 2.1h
}

MESSAGES = [
    {"role": "system", "content": "你是工厂生产分析专家，对设备产出与状态进行归因分析。"},
    {"role": "user",   "content": "请分析今日生产异常（EQP-A/B/C），输出结论正文 + ```json findings``` 代码块。"},
]

_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.S)


# ── 四个回调（极简版，仅校验 3 个已知指标）─────────────────────────────────────

def parse_output(text: str) -> dict:
    """从 LLM 全文提取 findings + 正文。"""
    findings = []
    for match in _JSON_RE.findall(text or ""):
        try:
            findings = json.loads(match).get("findings", [])
        except Exception:
            pass
    conclusion = _JSON_RE.sub("", text or "").strip()
    return {"conclusion": conclusion, "findings": findings}


def verify_numbers(parsed: dict, stats: dict | None = None) -> list:
    """
    对 3 个已知指标做精确比对。可选 stats 参数用于统计覆盖率。

    实际项目里，这个函数会遍历 LLM 输出里所有匹配到的数字，
    与从数据库查出的事实集逐一比对（见 domain_adapter.py）。
    这里为了 Demo 简洁，只硬写 3 个规则。

    stats 参数格式：{"detected": 0, "compared": 0, "matched": 0}
      detected = 正则命中的数字总数
      compared = 进入 off_by 比对的数字（有参照值）
      matched  = 比对后通过（未偏离）的数字
    上报 stats 后，finalize_with_repair 才能区分 PASS（有效比对无偏差）
    与 NOT_VERIFIED（没有数字进入比对）。
    """
    text = (parsed.get("conclusion") or "") + " " + " ".join(
        str(f.get("evidence") or "") for f in (parsed.get("findings") or [])
    )
    discs = []

    def _track(val, candidates, abs_min, rel=0.30):
        """比对并递增 stats 计数器。"""
        if stats is not None:
            stats["detected"] = stats.get("detected", 0) + 1
            stats["compared"] = stats.get("compared", 0) + 1
        is_off, actual = off_by(val, candidates, abs_min=abs_min, rel=rel)
        if stats is not None and not is_off:
            stats["matched"] = stats.get("matched", 0) + 1
        return is_off, actual

    # EQP-A 转产量（枚）
    for m in re.finditer(r"EQP-A\D{0,30}?(\d{1,5})\s*枚", text):
        val = float(m.group(1))
        ok, actual = _track(val, [GROUND_TRUTH["EQP-A"]["transfer"]], abs_min=50)
        if ok:
            discs.append({"kind": "转产量", "eqp": "EQP-A",
                          "claimed": val, "actual": actual, "unit": "枚"})

    # EQP-B 换型次数（次）
    for m in re.finditer(r"EQP-B\D{0,20}?(\d{1,3})\s*次", text):
        val = float(m.group(1))
        ok, actual = _track(val, [float(GROUND_TRUTH["EQP-B"]["changeover_count"])],
                            abs_min=0.5, rel=0.0)
        if ok:
            discs.append({"kind": "换型次数", "eqp": "EQP-B",
                          "claimed": val, "actual": actual, "unit": "次"})

    # EQP-C 停机时长（h）
    for m in re.finditer(r"EQP-C\D{0,20}?(\d+(?:\.\d+)?)\s*h", text):
        val = float(m.group(1))
        ok, actual = _track(val, [GROUND_TRUTH["EQP-C"]["down_h"]], abs_min=0.5)
        if ok:
            discs.append({"kind": "停机时长", "eqp": "EQP-C",
                          "claimed": val, "actual": actual, "unit": "h"})

    # 去重
    seen, uniq = set(), []
    for d in discs:
        key = (d["kind"], d["eqp"], d["claimed"])
        if key not in seen:
            seen.add(key)
            uniq.append(d)
    return uniq


def compute_confidence(parsed: dict) -> dict:
    """
    置信度：数字全对为 1.0，否则按偏差数扣分。同时上报 _verify_stats 供覆盖率统计。
    finalize_with_repair 会自动追加 repair_rounds / corrected / numeric_ok / verified_ok。
    """
    _vstats: dict = {"detected": 0, "compared": 0, "matched": 0}
    discs = verify_numbers(parsed, _vstats)
    score = round(max(0.0, 1.0 - 0.15 * len(discs)), 2)
    return {
        "score": score,
        "_verify_stats": {
            "detected": _vstats["detected"],
            "compared": _vstats["compared"],
            "verified": _vstats["matched"],
        },
    }


def make_repair(discs: list) -> str:
    """把偏差列表转为修复提示词。"""
    return build_repair_message(
        discs=discs,
        label_of=lambda d: d["kind"],
        unit_of=lambda d: d["unit"],
        who_of=lambda d: d["eqp"],
    )


# ── Mock LLM ─────────────────────────────────────────────────────────────────

class MockLLM:
    """
    模拟 LLM 客户端。

    第一次调用：故意引入 3 处数字错误
      EQP-A 转产 60枚   ← 应为 600
      EQP-B 换型 14次   ← 应为 4
      EQP-C 停机 0.1h   ← 应为 2.1

    修复回路回喂修复消息后（第二次调用）：返回正确版本
    """

    def __init__(self):
        self.calls = 0

    def __call__(self, messages: list, **kwargs) -> tuple:
        self.calls += 1
        last_content = (messages[-1].get("content") or "") if messages else ""

        if "只修正下列数字" in last_content:
            # 修复回路回喂：输出正确版本
            return (
                "EQP-A 转产至外部站点共 600枚，产能被分流为主因；"
                "EQP-B 换型 4次，换型耗时 1.8h；"
                "EQP-C 停机 2.1h，为产量下降次因。\n\n"
                '```json\n'
                '{"findings": ['
                '{"eqp_id": "EQP-A", "dimension": "设备分配", '
                '"evidence": "EQP-A 转产至外部站点 600枚", '
                '"impact": "本站产量缺口 600枚", "severity": "主因"}, '
                '{"eqp_id": "EQP-B", "dimension": "设备换型", '
                '"evidence": "EQP-B 换型 4次，耗时 1.8h", '
                '"impact": "换型期间产出中断", "severity": "次因"}, '
                '{"eqp_id": "EQP-C", "dimension": "设备OEE", '
                '"evidence": "EQP-C 停机 2.1h", '
                '"impact": "停机造成约 2h 产能损失", "severity": "次因"}'
                '], "confidence": 0.93}\n```',
                None,
            )
        else:
            # 首次调用：故意引入 3 处错误
            return (
                "EQP-A 转产至外部站点共 60枚，产能被分流为主因；"
                "EQP-B 换型 14次，换型耗时 1.8h；"
                "EQP-C 停机 0.1h，为产量下降次因。\n\n"
                '```json\n'
                '{"findings": ['
                '{"eqp_id": "EQP-A", "dimension": "设备分配", '
                '"evidence": "EQP-A 转产至外部站点 60枚", '
                '"impact": "本站产量缺口 60枚", "severity": "主因"}, '
                '{"eqp_id": "EQP-B", "dimension": "设备换型", '
                '"evidence": "EQP-B 换型 14次，耗时 1.8h", '
                '"impact": "换型期间产出中断", "severity": "次因"}, '
                '{"eqp_id": "EQP-C", "dimension": "设备OEE", '
                '"evidence": "EQP-C 停机 0.1h", '
                '"impact": "停机造成约 0.1h 产能损失", "severity": "次因"}'
                '], "confidence": 0.85}\n```',
                None,
            )


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    llm = MockLLM()
    # 用 MockLLM 替换内核的流式调用出口：修复回路内部走 guard.complete(...)
    guard.complete = lambda messages, **kwargs: llm(messages, **kwargs)

    # 首次调用 LLM（含 3 处错误）
    first_text, err = guard.complete(MESSAGES, caller="demo:first")
    assert not err, f"LLM 调用失败: {err}"

    print("=" * 70)
    print("【Step 1】首次 LLM 输出（故意含 3 处数字错误）")
    print("=" * 70)
    print(first_text)

    # 展示发现的偏差
    first_parsed = parse_output(first_text)
    initial_discs = verify_numbers(first_parsed)
    print(f"\n【Step 2】发现 {len(initial_discs)} 处偏差：")
    for d in initial_discs:
        print(f"  {d['eqp']} {d['kind']}：写了 {d['claimed']}{d['unit']}，"
              f"实际应为 {d['actual']}{d['unit']}")

    # 进入修复回路
    print("\n【Step 3】启动修复回路...")
    result = finalize_with_repair(
        base_messages=MESSAGES,
        first_full_text=first_text,
        parse=parse_output,
        verify=verify_numbers,
        compute_confidence=compute_confidence,
        build_repair=make_repair,
        caller="demo:analysis",
        log_tag="DEMO",
    )

    print("\n" + "=" * 70)
    print("【Step 4】修复后最终输出")
    print("=" * 70)
    print(result["full_text"])

    print("\n" + "=" * 70)
    print("【结果汇总】")
    print("=" * 70)
    conf = result["confidence"]
    print(f"  修复轮数          : {result['repair_rounds']}")
    print(f"  偏差净减少数      : {result['corrected']}  # net_reduction = initial - final，非实际修复条数")
    print(f"  剩余偏差数        : {result['remaining']}")
    print(f"  verification_status: {conf['verification_status']}")
    print(f"  verified_ok       : {conf['verified_ok']}  # True=有效比对且无偏差; NOT_VERIFIED=False; ERROR=None")
    print(f"  numeric_ok        : {conf['numeric_ok']}   # True=无已知偏差（不代表真正比较过; NOT_VERIFIED时=True)")
    cov = conf.get("verification_coverage")
    if cov is not None:
        print(f"  覆盖率            : {cov:.0%}  ({conf.get('numbers_compared')}/{conf.get('numbers_detected')} 个数字已比对)")
    print(f"  置信度分数        : {conf['score']}")
    print(f"  LLM 总调用数      : {llm.calls}（首次 1 次 + 修复 {result['repair_rounds']} 次）")

    if result["remaining"] == 0:
        print("\n✓ 已配置规则覆盖的所有数字偏差已在第 1 轮修复。")
        print("  注：覆盖范围外的数字（如 1.8h）未被本轮校验——这是已知局限，非 bug。")
    else:
        print(f"\n⚠ 仍有 {result['remaining']} 处偏差未能修复（超过最大轮数）。")


if __name__ == "__main__":
    main()
