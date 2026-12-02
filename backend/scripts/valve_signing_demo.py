"""End-to-end demonstration of the valve-zone signing reconciliation workflow.

Runs the exact handoff narrative from the shift specification without any
database or Redis dependency:

1. fit a monotone calibrator on held-out labelled samples;
2. calibrate the pending batch and sum probabilities -> leak count estimate;
3. issue valve-zone batches in priority order, freezing their probabilities;
4. post a late spot-check whole-batch estimate and rebalance only unsigned
   lines so the batch sum matches, preserving score order and tie equality;
5. post an impossible estimate -> signing stops;
6. post a corrected estimate -> recompute and reopen signing;
7. exercise concurrent post/issue and read back old sign batches.

Run from ``backend/`` with::

    python -m scripts.valve_signing_demo

or directly::

    python scripts/valve_signing_demo
"""
from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

# Allow direct execution (``python scripts/valve_signing_demo.py``).
_BACKEND = Path(__file__).resolve().parents[1]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from src.domain.valve_signing import ValveLedger, ValveSigningError  # noqa: E402


HELDOUT = [
    {"score": 1.0, "confirmed_loss": 0},
    {"score": 2.0, "confirmed_loss": 0},
    {"score": 3.0, "confirmed_loss": 0},
    {"score": 4.0, "confirmed_loss": 1},
    {"score": 4.5, "confirmed_loss": 0},   # pooled violator
    {"score": 5.0, "confirmed_loss": 1},
    {"score": 5.5, "confirmed_loss": 1},
    {"score": 6.0, "confirmed_loss": 1},
    {"score": 7.0, "confirmed_loss": 1},
    {"score": 8.0, "confirmed_loss": 1},
    {"score": 9.0, "confirmed_loss": 1},
    {"score": 9.5, "confirmed_loss": 1},
    {"score": 10.0, "confirmed_loss": 1},
]

LINES = [
    {"id": "greenway-w32-A01", "score": 9.0},
    {"id": "greenway-w32-A02", "score": 9.0},   # same score as A01
    {"id": "greenway-w32-B01", "score": 7.0},
    {"id": "greenway-w32-C01", "score": 5.0},
    {"id": "greenway-w32-C02", "score": 5.0},   # same score as C01
    {"id": "greenway-w32-D01", "score": 3.0},
    {"id": "greenway-w32-E01", "score": 1.0},
]


def line_probs(ledger: ValveLedger) -> dict[str, float]:
    return {line["id"]: round(line["probability"], 4) for line in ledger.lines_view()}


def main() -> int:
    ledger = ValveLedger(
        name="greenway-valves-w32.csv",
        lines=LINES,
        heldout=HELDOUT,
        clock=lambda: "2026-12-02T08:30:00+08:00",
    )

    print("== 1. 留出样本校准 + 概率之和估数 ==")
    print("校准块:", [
        {"score": [b.start_score, b.end_score], "p": round(b.probability, 3)}
        for b in ledger._calibrator.blocks  # noqa: SLF001 - demo inspection
    ])
    print("初始概率:", json.dumps(line_probs(ledger), ensure_ascii=False))
    print("概率之和估漏损支线数:", ledger.totals()["sum_probability"])

    print("\n== 2. 第一批签发（最高分优先 3 条），概率冻结 ==")
    first = ledger.issue(count=3, actor="analyst:lin", note="阀区首批 A/B")
    first_batch = first["batch"]
    print("签批次:", first_batch["id"],
          [(i["line_id"][-3:], i["frozen_probability"]) for i in first_batch["items"]])

    print("\n== 3. 晚到抽查记录 SP-2026W32-07：全批估数 4.0，入账对账 ==")
    posted = ledger.post_estimate(4.0, source="spot_check", record_ref="SP-W32-07",
                                  actor="reviewer:zhou")
    recon = posted["reconciliation"]
    print("可平衡区间:", recon["lower"], "~", recon["upper"],
          "残差:", recon["residual"])
    print("调整后概率:", json.dumps(line_probs(ledger), ensure_ascii=False))
    print("未签调整量:", {k: v for k, v in recon["adjustments"].items() if v})

    print("\n== 4. 第二批签发（同分 C01/C02 两条）==")
    second = ledger.issue(count=2, actor="analyst:lin")
    print("签批次:", second["batch"]["id"],
          [(i["line_id"][-3:], round(i["frozen_probability"], 4))
           for i in second["batch"]["items"]])

    print("\n== 5. 晚到记录 SP-W32-09 给出 99（明显越界）-> 调不平，停签 ==")
    bad = ledger.post_estimate(99.0, source="spot_check", record_ref="SP-W32-09")
    print("台账状态:", bad["status"], "原因:", bad["reconciliation"]["reason"],
          "可行区间:", bad["reconciliation"]["lower"], "~", bad["reconciliation"]["upper"])
    try:
        ledger.issue(line_ids=["greenway-w32-D01"])
    except ValveSigningError as error:
        print("签发被拒绝:", error.code, "-", str(error)[:80])

    print("\n== 6. 估数更正 SP-W32-09C = 4.5，重算并恢复签发 ==")
    corrected = ledger.post_estimate(
        4.5, correction_of=bad["estimate_post"]["id"], source="correction",
        record_ref="SP-W32-09C", actor="reviewer:zhou",
    )
    print("台账状态:", corrected["status"], "残差:", corrected["reconciliation"]["residual"])
    last = ledger.issue(line_ids=["greenway-w32-D01", "greenway-w32-E01"],
                        actor="analyst:lin", note="收尾批")
    print("收尾签发:", [i["line_id"][-3:] for i in last["batch"]["items"]])

    print("\n== 7. 旧签回读与生效顺序 ==")
    for batch in ledger.list_sign_batches():
        read_back = ledger.read_sign_batch(batch["id"])
        assert read_back["items"] == batch["items"]
        print(f"批次 seq={batch['seq']} {batch['id'][:8]} "
              f"lines={[x['line_id'][-3:] for x in batch['items']]} "
              f"sum_p={batch['probability_sum']}")
    print("事件顺序:", [(e["seq"], e["kind"]) for e in ledger.events()])

    print("\n== 8. 并发入账/签发压力验证 ==")
    concurrent = ValveLedger(
        lines=[{"id": f"X{i:03d}", "score": i % 20 + i / 1000,
                "probability": min(1.0, (i % 20 + i / 1000) / 20)}
               for i in range(120)],
    )
    failures: list[str] = []

    def post(target: float) -> None:
        try:
            concurrent.post_estimate(target, request_key=f"demo-p-{target}")
        except ValveSigningError as exc:
            failures.append(f"post {target}: {exc.code}")

    def issue(tag: int) -> None:
        try:
            concurrent.issue(count=4, request_key=f"demo-i-{tag}")
        except ValveSigningError as exc:
            failures.append(f"issue {tag}: {exc.code}")

    threads = [threading.Thread(target=post, args=(t,)) for t in (20, 40, 60, 80, 100)]
    threads += [threading.Thread(target=issue, args=(j,)) for j in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    violations = concurrent.verify_invariants()
    print("并发后违例:", violations or "无", "| 拒绝记录:", failures or "无")
    print("并发事件数:", len(concurrent.events()),
          "序号连续:", [e["seq"] for e in concurrent.events()]
          == list(range(1, len(concurrent.events()) + 1)))

    all_violations = ledger.verify_invariants() + violations
    if all_violations:
        print("\nDEMO FAILED:", all_violations)
        return 1
    print("\nDEMO OK: 全部规则校验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
