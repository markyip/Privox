"""
Refiner eval harness: runs the real GrammarChecker.correct() pipeline over a fixed
regression set (scripts/eval_cases.json) and scores quality + latency.

Usage (from repo root, inside the pixi env):
    pixi run eval-refiner
    python scripts/eval_refiner.py --filter en_ --repeat 2
    python scripts/eval_refiner.py --no-llm            # harness self-test, no model load
    python scripts/eval_refiner.py --compare eval_results/a.json eval_results/b.json

Scoring per case:
  - must_include / must_exclude: regex checks against the final pasted text.
  - expected + min_similarity: difflib ratio on normalized text (default 0.55).
  - max_length_ratio / min_length_ratio: output chars vs transcript chars
    (hallucination growth / summarization shrink guards).
A case passes only if every present check passes. Latency is wall time of correct().
"""

import argparse
import difflib
import json
import os
import re
import statistics
import subprocess
import sys
import time
import unicodedata
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESULTS_DIR = os.path.join(REPO_ROOT, "eval_results")
DEFAULT_CASES = os.path.join(REPO_ROOT, "scripts", "eval_cases.json")

# Must be set BEFORE importing voice_input: skips the single-instance mutex
# (which would sys.exit(0) if Privox is running) — same flag the worker uses.
os.environ.setdefault("PRIVOX_ENGINE_MODE", "1")


def _utf8_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def _git_rev() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=10,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _normalize(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = s.casefold()
    s = re.sub(r"\s+", " ", s).strip()
    return s


def similarity(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, _normalize(a), _normalize(b)).ratio()


def score_case(case: dict, output: str) -> dict:
    """Returns {'passed': bool, 'similarity': float|None, 'failures': [str]}."""
    failures: list[str] = []
    out = output or ""

    for pat in case.get("must_include", []):
        if not re.search(pat, out):
            failures.append(f"must_include miss: {pat!r}")
    for pat in case.get("must_exclude", []):
        if re.search(pat, out):
            failures.append(f"must_exclude hit: {pat!r}")

    sim = None
    expected = case.get("expected")
    if expected:
        sim = similarity(expected, out)
        min_sim = float(case.get("min_similarity", 0.55))
        if sim < min_sim:
            failures.append(f"similarity {sim:.2f} < {min_sim:.2f}")

    t_len = len((case.get("transcript") or "").strip())
    o_len = len(out.strip())
    if t_len:
        ratio = o_len / t_len
        max_r = case.get("max_length_ratio")
        if max_r is not None and ratio > float(max_r):
            failures.append(f"length ratio {ratio:.2f} > max {max_r}")
        min_r = case.get("min_length_ratio")
        if min_r is not None and ratio < float(min_r):
            failures.append(f"length ratio {ratio:.2f} < min {min_r}")

    if not o_len:
        failures.append("empty output")

    return {"passed": not failures, "similarity": sim, "failures": failures}


def load_cases(path: str, filter_substr: str | None) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    cases = data["cases"] if isinstance(data, dict) else data
    if filter_substr:
        cases = [c for c in cases if filter_substr in c["id"]]
    if not cases:
        raise SystemExit(f"No cases matched (filter={filter_substr!r}) in {path}")
    return cases


def build_checker(model_name: str | None, load_llm: bool):
    sys.path.insert(0, os.path.join(REPO_ROOT, "src"))
    import models_config
    import voice_input

    name = model_name or models_config.DEFAULT_LLM
    profile = next((m for m in models_config.LLM_LIBRARY if m["name"] == name), None)
    if profile is None:
        avail = ", ".join(m["name"] for m in models_config.LLM_LIBRARY)
        raise SystemExit(f"Unknown refiner model {name!r}. Available: {avail}")

    checker = voice_input.GrammarChecker(
        refiner_profile=profile,
        custom_prompts=dict(models_config.DEFAULT_PROMPTS),
        character="Writing Assistant",
        tone="Natural",
    )
    load_s = 0.0
    if load_llm:
        t0 = time.perf_counter()
        if not checker.load_model():
            raise SystemExit(f"Refiner model failed to load: {checker.loading_error}")
        load_s = time.perf_counter() - t0
    return checker, profile, load_s


def run_eval(args) -> str:
    cases = load_cases(args.cases, args.filter)
    checker, profile, load_s = build_checker(args.model, load_llm=not args.no_llm)

    warmup_s = 0.0
    if not args.no_llm:
        t0 = time.perf_counter()
        checker.correct(
            "this is a short warmup sentence for the refiner",
            language="en", language_prob=0.95,
        )
        warmup_s = time.perf_counter() - t0
        print(f"[eval] model load {load_s:.1f}s, warmup {warmup_s:.1f}s")

    results = []
    for case in cases:
        checker.character = case.get("persona", "Writing Assistant")
        checker.tone = case.get("tone", "Natural")
        # Optional per-case Settings override, keyed like .user_prefs.json custom_prompts.
        import models_config
        checker.custom_prompts = dict(models_config.DEFAULT_PROMPTS)
        if case.get("custom_prompt"):
            checker.custom_prompts[f"{checker.character}|{checker.tone}"] = case["custom_prompt"]
        checker.custom_dictionary = list(case.get("dictionary", []))
        checker.use_simplified_chinese_output = bool(case.get("simplified_zh", False))

        latencies, output = [], ""
        for _ in range(max(1, args.repeat)):
            t0 = time.perf_counter()
            output = checker.correct(
                case["transcript"],
                language=case.get("language"),
                language_prob=float(case.get("language_prob", 0.9)),
                translate_pair=case.get("translate_pair"),
            )
            latencies.append(time.perf_counter() - t0)

        scored = score_case(case, output)
        lat = statistics.median(latencies)
        results.append({
            "id": case["id"],
            "passed": scored["passed"],
            "similarity": scored["similarity"],
            "failures": scored["failures"],
            "latency_s": round(lat, 3),
            "latency_all_s": [round(x, 3) for x in latencies],
            "chars_per_s": round(len(output) / lat, 1) if lat > 0 else None,
            "transcript": case["transcript"],
            "output": output,
        })
        status = "PASS" if scored["passed"] else "FAIL"
        sim_txt = f" sim={scored['similarity']:.2f}" if scored["similarity"] is not None else ""
        print(f"[{status}] {case['id']}  {lat:.2f}s{sim_txt}")
        for fmsg in scored["failures"]:
            print(f"       - {fmsg}")
        if not scored["passed"] and args.show_output:
            print(f"       output: {output!r}")

    passed = sum(1 for r in results if r["passed"])
    lats = [r["latency_s"] for r in results]
    summary = {
        "pass_rate": round(passed / len(results), 3),
        "passed": passed,
        "total": len(results),
        "latency_mean_s": round(statistics.mean(lats), 3),
        "latency_median_s": round(statistics.median(lats), 3),
        "latency_p95_s": round(sorted(lats)[max(0, int(len(lats) * 0.95) - 1)], 3),
        "model_load_s": round(load_s, 2),
        "warmup_s": round(warmup_s, 2),
    }
    sims = [r["similarity"] for r in results if r["similarity"] is not None]
    if sims:
        summary["similarity_mean"] = round(statistics.mean(sims), 3)

    payload = {
        "meta": {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "git_rev": _git_rev(),
            "model": profile["name"],
            "cases_file": os.path.relpath(args.cases, REPO_ROOT),
            "filter": args.filter,
            "repeat": args.repeat,
            "no_llm": args.no_llm,
            "label": args.label,
        },
        "summary": summary,
        "cases": results,
    }

    os.makedirs(RESULTS_DIR, exist_ok=True)
    if args.out:
        out_path = args.out
    else:
        slug = re.sub(r"[^a-z0-9]+", "-", profile["name"].lower()).strip("-")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        tag = f"-{args.label}" if args.label else ""
        out_path = os.path.join(RESULTS_DIR, f"eval-{slug}{tag}-{stamp}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    print(
        f"\n[eval] {passed}/{len(results)} passed ({summary['pass_rate']:.0%}); "
        f"latency mean {summary['latency_mean_s']:.2f}s / median {summary['latency_median_s']:.2f}s "
        f"/ p95 {summary['latency_p95_s']:.2f}s"
    )
    print(f"[eval] results written to {out_path}")
    return out_path


def compare(path_a: str, path_b: str) -> None:
    with open(path_a, "r", encoding="utf-8") as f:
        a = json.load(f)
    with open(path_b, "r", encoding="utf-8") as f:
        b = json.load(f)
    a_cases = {c["id"]: c for c in a["cases"]}
    b_cases = {c["id"]: c for c in b["cases"]}

    print(f"A: {a['meta'].get('label') or path_a}  (rev {a['meta']['git_rev']}, model {a['meta']['model']})")
    print(f"B: {b['meta'].get('label') or path_b}  (rev {b['meta']['git_rev']}, model {b['meta']['model']})")
    print()

    regressions, improvements = [], []
    for cid in sorted(set(a_cases) | set(b_cases)):
        ca, cb = a_cases.get(cid), b_cases.get(cid)
        if ca is None or cb is None:
            print(f"  ~ {cid}: only in {'B' if ca is None else 'A'}")
            continue
        if ca["passed"] != cb["passed"]:
            (improvements if cb["passed"] else regressions).append(cid)
        dl = cb["latency_s"] - ca["latency_s"]
        marker = " "
        if ca["passed"] != cb["passed"]:
            marker = "+" if cb["passed"] else "!"
        print(
            f"  {marker} {cid:<36} {'PASS' if ca['passed'] else 'FAIL'} -> "
            f"{'PASS' if cb['passed'] else 'FAIL'}   {ca['latency_s']:.2f}s -> {cb['latency_s']:.2f}s ({dl:+.2f}s)"
        )

    sa, sb = a["summary"], b["summary"]
    print(
        f"\npass rate {sa['pass_rate']:.0%} -> {sb['pass_rate']:.0%}; "
        f"latency mean {sa['latency_mean_s']:.2f}s -> {sb['latency_mean_s']:.2f}s "
        f"({sb['latency_mean_s'] - sa['latency_mean_s']:+.2f}s)"
    )
    if regressions:
        print(f"REGRESSIONS: {', '.join(regressions)}")
    if improvements:
        print(f"fixed: {', '.join(improvements)}")


def main():
    _utf8_stdout()
    p = argparse.ArgumentParser(description="Privox refiner eval harness")
    p.add_argument("--cases", default=DEFAULT_CASES, help="Path to eval cases JSON")
    p.add_argument("--model", default=None, help="Refiner display name from LLM_LIBRARY (default: DEFAULT_LLM)")
    p.add_argument("--filter", default=None, help="Only run cases whose id contains this substring")
    p.add_argument("--repeat", type=int, default=1, help="Runs per case; median latency is reported")
    p.add_argument("--label", default=None, help="Tag stored in results meta and filename (e.g. 'baseline')")
    p.add_argument("--out", default=None, help="Explicit results JSON path")
    p.add_argument("--show-output", action="store_true", help="Print full output text for failing cases")
    p.add_argument("--no-llm", action="store_true", help="Skip model load; correct() mirrors input (harness self-test)")
    p.add_argument("--compare", nargs=2, metavar=("A.json", "B.json"), help="Compare two result files and exit")
    args = p.parse_args()

    if args.compare:
        compare(*args.compare)
        return
    run_eval(args)


if __name__ == "__main__":
    main()
