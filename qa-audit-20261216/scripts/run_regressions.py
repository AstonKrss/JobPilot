# -*- coding: utf-8 -*-
"""批量运行仓库既有白盒/回归套件，收集原始日志。"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUTDIR = ROOT / "qa-audit-20261216" / "data" / "regression"
OUTDIR.mkdir(parents=True, exist_ok=True)
PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
ENV = dict(os.environ)
ENV["DATABASE_URL"] = "postgresql://postgres@127.0.0.1:5433/ragjob_qa"
ENV["PYTHONIOENCODING"] = "utf-8"

SUITES = [
    ("eval_rules_base", ["eval/run_eval.py"], 180),
    ("eval_rules_hard", ["eval/run_eval.py", "--cases", "eval/cases_hard.jsonl"], 180),
    ("eval_rules_ext", ["eval/run_eval.py", "--cases", "eval/cases_ext.jsonl"], 180),
    ("check_match", ["scripts/check_match.py"], 120),
    ("check_radar", ["scripts/check_radar.py"], 120),
    ("check_jd_text", ["scripts/check_jd_text.py"], 120),
    ("check_jd_guard", ["scripts/check_jd_guard.py"], 120),
    ("check_ats", ["scripts/check_ats.py"], 120),
    ("check_factcheck", ["scripts/check_factcheck.py"], 120),
    ("check_after", ["scripts/check_after.py"], 180),
    ("check_fuzz", ["scripts/check_fuzz.py"], 240),
    ("check_failover", ["scripts/check_failover.py"], 120),
    ("check_eval_harness", ["scripts/check_eval_harness.py"], 120),
    ("check_episode_recall", ["scripts/check_episode_recall.py"], 120),
    ("check_layout", ["scripts/check_layout.py"], 180),
    ("check_contract", ["scripts/check_contract.py"], 120),
    ("check_autopilot", ["scripts/check_autopilot.py"], 180),
    ("check_cleanliness", ["scripts/check_cleanliness.py"], 120),
    ("check_dialogue", ["scripts/check_dialogue.py"], 180),
    ("check_runtime", ["scripts/check_runtime.py"], 180),
    ("check_plan_rewire", ["scripts/check_plan_rewire.py"], 180),
    ("check_recall", ["scripts/check_recall.py"], 180),
    ("check_semantic", ["scripts/check_semantic.py"], 180),
    ("check_memory_wired", ["scripts/check_memory_wired.py"], 300),
    ("check_tasks", ["scripts/check_tasks.py"], 240),
    ("check_gap", ["scripts/check_gap.py"], 240),
    ("check_discover", ["scripts/check_discover.py"], 240),
    ("check_mcp", ["scripts/check_mcp.py"], 240),
    ("check_tailor_pii", ["scripts/check_tailor_pii.py"], 120),
    ("check_pdf_convert", ["scripts/check_pdf_convert.py", "data/fixtures/resumes/standard.pdf"], 180),
    ("check_embed_cache", ["scripts/check_embed_cache.py"], 180),
    ("check_search", ["scripts/check_search.py"], 120),
    ("check_api", ["scripts/check_api.py"], 180),
]


def parse_counts(text: str):
    m_total = re.search(r"(\d+)\s*/\s*(\d+)\s*(?:通过|passed|PASS)", text)
    passed = len(re.findall(r"\[PASS\]", text))
    failed = len(re.findall(r"\[FAIL\]", text))
    if m_total:
        return int(m_total.group(1)), int(m_total.group(2))
    if passed or failed:
        return passed, passed + failed
    return None


def main():
    results = []
    for name, args, timeout in SUITES:
        log = OUTDIR / f"{name}.log"
        t0 = time.time()
        try:
            p = subprocess.run([PY, *args], cwd=ROOT, env=ENV, capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=timeout)
            out = (p.stdout or "") + ("\n[STDERR]\n" + p.stderr if p.stderr else "")
            code = p.returncode
            status = "passed" if code == 0 else "failed"
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") + "\n[TIMEOUT]"
            code = 124
            status = "timeout"
        except Exception as exc:  # noqa: BLE001
            out = f"EXC {type(exc).__name__}: {exc}"
            code = 1
            status = "error"
        sec = round(time.time() - t0, 1)
        log.write_text(out, encoding="utf-8")
        counts = parse_counts(out) if status != "timeout" else None
        tail = [l.strip() for l in out.strip().splitlines() if l.strip()][-4:]
        rec = {"name": name, "cmd": " ".join(args), "status": status, "exit_code": code,
               "duration_s": sec, "counts": counts, "tail": tail}
        results.append(rec)
        print(f"{status.upper():7s} {name:22s} {sec:6.1f}s counts={counts} | {' / '.join(tail[-1:])[:100]}")

    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "total_suites": len(results),
        "passed_suites": sum(1 for r in results if r["status"] == "passed"),
        "failed_suites": sum(1 for r in results if r["status"] != "passed"),
        "assertions": {
            "passed": sum((r["counts"][0] if r["counts"] else 0) for r in results),
            "total": sum((r["counts"][1] if r["counts"] else 0) for r in results),
        },
        "results": results,
    }
    (ROOT / "qa-audit-20261216" / "data" / "regression_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n", json.dumps({k: v for k, v in summary.items() if k != "results"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
