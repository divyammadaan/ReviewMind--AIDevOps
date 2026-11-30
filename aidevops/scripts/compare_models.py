"""Model comparison: give several models the same faults and measure how each one does.

    python scripts/compare_models.py                       # default: every Groq model and one per other provider
    python scripts/compare_models.py groq:openai/gpt-oss-20b gemini:gemini-3.5-flash-lite --faults 3

Real calls on the running stack, one model at a time with fallback off, so every result belongs to the model it
is listed under. Each patch is approved automatically and counts as fixed only if it passes the same verification
a human-approved patch does (compile, health probe, and canary if it is on). Results are also written to
results/model_comparison.md. It uses your free-tier quota: one repair is at least three calls.
"""
import argparse
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from common import OPS, break_service, post, reset_all, svc  # noqa: E402

# One fault from each of several services, so no model is judged on a single kind of mistake.
SERVICES = ["cart", "inventory", "payments", "orders", "catalog"]
DONE = ("resolved", "rolled_back", "canary_failed", "failed")

ap = argparse.ArgumentParser()
ap.add_argument("models", nargs="*", help="provider:model ids (see the Models panel of the dashboard)")
ap.add_argument("--faults", type=int, default=3, choices=range(1, len(SERVICES) + 1))
args = ap.parse_args()

catalogue = httpx.get(f"{OPS}/api/models", timeout=30).json()
models = args.models
if not models:
    for p in catalogue["providers"]:
        if p["configured"] and p["free"]:
            ids = [m["id"] for m in p["models"]]
            models += ids if p["id"] == "groq" else ids[:1]
usable = []
for m in models:
    r = httpx.post(f"{OPS}/api/models/test", params={"choice": m}, timeout=200).json()
    print(f"{'ready  ' if r.get('ok') else 'skipped'} {m}" + ("" if r.get("ok") else f": {r.get('error') or r.get('detail')}"))
    if r.get("ok"):
        usable.append(m)
if not usable:
    sys.exit("No model answered, nothing to compare.")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops"))
from bugs import BUGS  # noqa: E402

faults = [(s, BUGS[s][0]["id"]) for s in SERVICES[:args.faults]]
rows = []
for model in usable:
    for service, bug in faults:
        if not reset_all() or not break_service(service, bug):
            print(f"could not prepare {service}/{bug}, skipped")
            continue
        started = time.time()
        r = post(f"/api/services/{service}/fix", mode="ai", auto_approve="true", model=model, fallback="false")
        if r.status_code != 200:
            print(f"{model} {service}: {r.text[:200]}")
            continue
        rec = None
        while time.time() - started < 420:
            time.sleep(2)
            repairs = httpx.get(f"{OPS}/api/history", params={"limit": 5}, timeout=10).json()["repairs"]
            rec = next((x for x in repairs if x["service"] == service and x["choice"] == model), None)
            if rec and rec["outcome"] in DONE and not svc(service)["fixing"]:
                break
        outcome = rec["outcome"] if rec else "timed out"
        rows.append({"model": model, "fault": f"{service}/{bug}", "outcome": outcome,
                     "tokens": rec["tokens"] if rec else 0, "seconds": rec["propose_s"] if rec else None,
                     "cost": rec["cost"] if rec and not rec["unpriced"] else None,
                     "note": (rec or {}).get("note", "")})
        x = rows[-1]
        print(f"{model:<46} {x['fault']:<28} {outcome:<14} {x['tokens']:>6} tok  {x['seconds'] or '-'}s", flush=True)
reset_all()


def avg(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else None


table = ["| Model | Fixed | Avg tokens | Avg time to propose | Avg est. cost per repair |", "|---|---|---|---|---|"]
for model in usable:
    mine = [x for x in rows if x["model"] == model]
    if not mine:
        continue
    secs, cost = avg([x["seconds"] for x in mine]), avg([x["cost"] for x in mine])
    table.append(f"| {model} | {sum(x['outcome'] == 'resolved' for x in mine)}/{len(mine)} | "
                 f"{avg([x['tokens'] for x in mine]):.0f} | {'-' if secs is None else f'{secs:.1f}s'} | "
                 f"{'not available' if cost is None else f'${cost:.5f}'} |")
detail = ["| Model | Fault | Result | Tokens | Note |", "|---|---|---|---|---|"] + [
    f"| {x['model']} | {x['fault']} | {x['outcome']} | {x['tokens']} | {x['note'][:120].replace('|', ' ')} |" for x in rows]
report = "\n".join([f"# Model comparison ({time.strftime('%Y-%m-%d %H:%M')})", "",
                    f"{len(faults)} fault(s) per model, fallback off, automatic approval. A small sample: it shows "
                    "how these runs went, not a general ranking.", "", *table, "", *detail, ""])
out = Path(__file__).resolve().parents[1] / "results" / "model_comparison.md"
out.parent.mkdir(exist_ok=True)
out.write_text(report, encoding="utf-8")
print("\n" + "\n".join(table) + f"\n\nSaved to {out}")
