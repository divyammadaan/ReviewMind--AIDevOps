"""A record of every repair: which models were called, tokens, estimated cost, timings and how it ended.

Kept in /runtime/history.json, so it survives a restart of the control plane.

A repair goes: generating -> pending_approval -> resolved | rolled_back | canary_failed | rejected | discarded,
or ends early as failed (no usable patch).
"""
import json
import threading
import time

MAX_RECORDS = 200
OPEN = ("generating", "pending_approval", "applying")
VERIFIED = ("resolved", "rolled_back", "canary_failed")  # outcomes where an approved patch was really tried


def _avg(values, digits=1):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), digits) if values else None


def totals(calls):
    priced = [c["cost"] for c in calls if c.get("cost") is not None]
    return {"tokens_in": sum(c["in"] for c in calls), "tokens_out": sum(c["out"] for c in calls),
            "tokens": sum(c["tokens"] for c in calls),
            "cost": sum(priced) if priced or not calls else None,
            "unpriced": len(calls) - len(priced)}


class Ledger:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.records = []
        self.loaded = False

    def _load(self):
        if self.loaded:
            return
        self.loaded = True
        try:
            self.records = json.loads(self.path.read_text(encoding="utf-8"))[-MAX_RECORDS:]
        except (OSError, ValueError):
            self.records = []

    def _save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.records[-MAX_RECORDS:]), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass  # history is a convenience: a full disk must not stop a repair

    def _find(self, rid):
        return next((r for r in self.records if r["id"] == rid), None)

    def start(self, service, source, trigger, choice="", detected=None):
        with self.lock:
            self._load()
            now = time.time()
            rec = {"id": f"{int(now * 1000):x}-{service}", "service": service, "source": source, "trigger": trigger,
                   "choice": choice, "provider": "", "model": "", "started": now, "detected": detected,
                   "proposed": None, "decided": None, "finished": None, "outcome": "generating", "note": "",
                   "calls": []}
            self.records.append(rec)
            del self.records[:-MAX_RECORDS]
            self._save()
            return rec

    def proposed(self, rid, provider="", model=""):
        with self.lock:
            rec = self._find(rid)
            if rec:
                rec.update(proposed=time.time(), outcome="pending_approval", provider=provider, model=model)
                self._save()

    def decided(self, rid):
        with self.lock:
            rec = self._find(rid)
            if rec:
                rec.update(decided=time.time(), outcome="applying")
                self._save()

    def close(self, rid, outcome, note=""):
        with self.lock:
            rec = self._find(rid)
            if rec:
                rec.update(finished=time.time(), outcome=outcome, note=note[:300])
                self._save()

    def discard_open(self, note):
        with self.lock:
            self._load()
            for rec in self.records:
                if rec["outcome"] in OPEN:
                    rec.update(finished=time.time(), outcome="discarded", note=note)
            self._save()

    def clear(self):
        with self.lock:
            self.loaded, self.records = True, []
            self._save()

    @staticmethod
    def view(rec):
        def span(a, b):
            return round(rec[b] - rec[a], 1) if rec.get(a) and rec.get(b) else None
        since = "detected" if rec.get("detected") else "started"
        return {**rec, **totals(rec["calls"]), "propose_s": span("started", "proposed") if rec["source"] == "ai" else None,
                "wait_s": span("proposed", "decided"), "apply_s": span("decided", "finished"),
                "recover_s": span(since, "finished") if rec["outcome"] == "resolved" else None}

    def report(self, limit=50):
        with self.lock:
            self._load()
            views = [self.view(r) for r in self.records]
        ai = [v for v in views if v["source"] == "ai"]
        counts = {o: sum(v["outcome"] == o for v in views) for o in
                  ("resolved", "rolled_back", "canary_failed", "rejected", "failed", "discarded", "pending_approval")}
        verified = sum(counts[o] for o in VERIFIED)
        all_calls = [c for v in views for c in v["calls"]]
        by_model = {}
        for v in ai:
            name = f"{v['provider']}:{v['model']}" if v["model"] else v["choice"]
            by_model.setdefault(name, []).append(v)
        models = []
        for name, rows in sorted(by_model.items()):
            tried = [r for r in rows if r["outcome"] in VERIFIED + ("failed",)]
            costs = [r["cost"] for r in rows if r["cost"] is not None and not r["unpriced"]]
            models.append({"model": name, "repairs": len(rows),
                           "resolved": sum(r["outcome"] == "resolved" for r in rows), "tried": len(tried),
                           "avg_tokens": _avg([r["tokens"] for r in rows], 0),
                           "avg_propose_s": _avg([r["propose_s"] for r in rows]),
                           "avg_cost": sum(costs) / len(costs) if costs else None})
        stats = {"repairs": len(views), "ai_repairs": len(ai), **counts, "verified": verified,
                 "success_pct": round(100 * counts["resolved"] / verified) if verified else None,
                 "avg_propose_s": _avg([v["propose_s"] for v in ai]),
                 "avg_wait_s": _avg([v["wait_s"] for v in views]),
                 "avg_recover_s": _avg([v["recover_s"] for v in views]),
                 **totals(all_calls),
                 "avg_cost": _avg([v["cost"] for v in ai if v["cost"] is not None and not v["unpriced"] and v["calls"]], 8)}
        return {"stats": stats, "models": models, "repairs": views[::-1][:limit]}
