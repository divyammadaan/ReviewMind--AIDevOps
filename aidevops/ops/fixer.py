"""Model calls: send a prompt to the selected model, fall back to another if it fails, and count what it cost.

The repair itself is simple: send one small file plus the symptom, get the corrected file back. Which model
answers is a setting ("auto", or one model of one provider), see providers.py.
"""
import os
import re
import time

import httpx

import providers
from providers import catalogue

SYSTEM = (
    "You are an SRE bot repairing one tiny Python FastAPI microservice. You get its full source, "
    "a failing health probe, and recent logs. Find the defect and fix it with the smallest "
    "possible change: touch only the faulty line(s), keep every route, response shape and "
    "constant that is not at fault. The probe shows ONE example of the failure; fix the "
    "underlying defect in general and never special-case the values the probe uses. If the logs "
    "show a connection error to another service, check the URL/port constants against the "
    "service map. Reply with ONLY the complete corrected Python file: no markdown fences, "
    "no commentary."
)

AUTO = "auto"


class Keys:
    """The model setting shared by every agent, and running totals."""

    def __init__(self):
        self.choice = os.getenv("LLM_MODEL", AUTO).strip() or AUTO
        self.fallback = os.getenv("LLM_FALLBACK", "on").lower() != "off"
        self.tokens = 0
        self.last_label = None
        self.last_model = None

    def valid(self, choice) -> bool:
        if choice == AUTO:
            return True
        pid, _, model = choice.partition(":")
        return pid in providers.BY_ID and bool(providers.keys_for(pid)) and model in catalogue.of(pid)

    def chain(self, tier="fix", choice=None, fallback=None):
        """[(provider, model)] in the order they are tried. tier="cheap" is for the Triage and Reviewer agents.

        "auto" starts with Groq (the smaller model first for the cheap tier) and then other free providers.
        A paid provider is never used unless one of its models was chosen."""
        choice = choice or self.choice
        fallback = self.fallback if fallback is None else fallback
        out = []
        if choice != AUTO:
            pid, _, model = choice.partition(":")
            if providers.keys_for(pid):
                out.append((pid, model))
            if not fallback:
                return out
        for p in providers.PROVIDERS:
            if not p["free"] or not providers.keys_for(p["id"]):
                continue
            models = catalogue.of(p["id"])
            if p["id"] == "groq":
                models = models[:2]
                if tier == "cheap":
                    models = sorted(models, key=lambda m: "20b" not in m)
            else:
                models = models[:2]  # a second one in case the first is overloaded or rate limited
            out += [(p["id"], m) for m in models if (p["id"], m) not in out]
        return out

    @property
    def live(self):
        return bool(self.chain())

    def public(self):
        return {"live": self.live, "keys": [label for label, _ in providers.keys_for("groq")],
                "providers": [p["id"] for p in providers.PROVIDERS if providers.keys_for(p["id"])],
                "choice": self.choice, "fallback": self.fallback,
                "models": [f"{p}:{m}" for p, m in self.chain()], "tokens_used": self.tokens,
                "last_used": self.last_label, "last_model": self.last_model}


def _clean(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def _strip_fences(text: str) -> str:
    text = text.strip()
    blocks = re.findall(r"```(?:python|py)?[ \t]*\r?\n(.*?)\r?\n```", text, re.S)
    return (max(blocks, key=len) if blocks else text).strip() + "\n"


def _request(pid, key, model, system, user_prompt, max_tokens):
    body = {"model": model, "messages": [{"role": "system", "content": system},
                                         {"role": "user", "content": user_prompt}]}
    # Models that think before answering spend output tokens on it, so most providers get extra headroom.
    limit = max_tokens if pid == "groq" else max(max_tokens * 2, 2000)
    body["max_completion_tokens" if pid == "openai" else "max_tokens"] = limit
    if pid not in ("openai", "anthropic"):  # their newest models refuse a temperature
        body["temperature"] = 0
    if (pid == "groq" and "gpt-oss" in model) or pid == "gemini":
        body["reasoning_effort"] = "low"
    url = f"{providers.BY_ID[pid]['base']}/chat/completions"
    r = httpx.post(url, json=body, headers=providers.headers(pid, key), timeout=90)
    if r.status_code == 400 and body.pop("reasoning_effort", None):
        r = httpx.post(url, json=body, headers=providers.headers(pid, key), timeout=90)
    return r


def _reason(r) -> str:
    """The provider's own short explanation of a refused request, if it sent one."""
    try:
        data = r.json()
        data = data[0] if isinstance(data, list) else data
        err = data.get("error")
        msg = (err.get("message") if isinstance(err, dict) else err) or data.get("message") or ""
        return " ".join(str(msg).split())[:110]
    except (ValueError, AttributeError, IndexError):
        return ""


def ask(keys: Keys, user_prompt: str, system: str = SYSTEM, max_tokens: int = 2500, raw: bool = False,
        tier: str = "fix", agent: str = "", usage: list | None = None, choice: str | None = None,
        fallback: bool | None = None):
    """Return (text, meta). Raises RuntimeError if every model and key that could be tried failed.

    Code replies have markdown fences stripped; pass raw=True for prose. Every reply that used tokens, including
    one that turned out to be unusable, is appended to `usage` so a repair's cost is complete.
    """
    chain = keys.chain(tier, choice, fallback)
    if not chain:
        raise RuntimeError("no model is available: add a provider key to .env")
    wanted = choice or keys.choice
    errors = []
    groups = []  # consecutive models of one provider: try them all on a key before moving to the next key
    for pid, model in chain:
        if groups and groups[-1][0] == pid:
            groups[-1][1].append(model)
        else:
            groups.append((pid, [model]))

    for pid, models in groups:
        for label, key in providers.keys_for(pid):
            for model in models:
                name = f"{pid}/{model}" + (f" ({label} key)" if pid == "groq" else "")
                t0 = time.time()
                try:
                    r = _request(pid, key, model, system, user_prompt, max_tokens)
                    data = r.json() if r.status_code == 200 else None
                except (httpx.HTTPError, ValueError) as e:
                    errors.append(f"{name}: {type(e).__name__}")
                    continue
                if data is None or not data.get("choices"):
                    why = {401: "key refused", 403: "access refused", 404: "model not found",
                           429: "rate limit"}.get(r.status_code, "request failed")
                    if r.status_code not in (401, 403):  # a refused-key message may echo part of the key
                        why = _reason(r) or why
                    errors.append(f"{name}: HTTP {r.status_code} {why}")
                    if r.status_code == 401:
                        break  # no other model will work with this key either
                    continue

                used = data.get("usage") or {}
                tokens_in = used.get("prompt_tokens") or 0
                total = used.get("total_tokens") or 0
                # Thinking tokens are billed as output, and some providers leave them out of completion_tokens.
                tokens_out = max(used.get("completion_tokens") or 0, total - tokens_in)
                total = max(total, tokens_in + tokens_out)
                first = data["choices"][0]
                content = (first.get("message") or {}).get("content") or ""
                if isinstance(content, list):  # some models answer in parts
                    content = "".join(c.get("text", "") for c in content if isinstance(c, dict))
                text = _clean(content)
                problem = "empty reply" if not text else (
                    "reply cut off" if not raw and first.get("finish_reason") == "length" else "")
                call = {"agent": agent, "provider": pid, "model": model, "in": tokens_in, "out": tokens_out,
                        "tokens": total, "cost": catalogue.cost(pid, model, tokens_in, tokens_out),
                        "seconds": round(time.time() - t0, 1), "problem": problem}
                keys.tokens += total
                if usage is not None:
                    usage.append(call)
                if problem:
                    errors.append(f"{name}: {problem}")
                    continue
                keys.last_label, keys.last_model = label, f"{pid}:{model}"
                meta = {**call, "key": label,
                        "fallback_from": wanted if wanted != AUTO and wanted != f"{pid}:{model}" else None,
                        "errors": errors}
                return (text if raw else _strip_fences(text)), meta
    raise RuntimeError("all model calls failed: " + "; ".join(errors)[:400])
