"""The model providers the agents can use, which of their models are on offer, and what they cost.

Every provider here accepts the OpenAI-style chat request, so one HTTP call covers them all. A provider is
switched on by putting its key in ../.env. Model names are not hard-coded as a catalogue: each provider is asked
which models it serves right now, and a few are picked from that list (override with <PROVIDER>_MODELS).
"""
import os
import re
import threading
import time

import httpx

# free = has a free tier. Paid providers are only ever used when someone selects one of their models.
PROVIDERS = [
    {"id": "groq", "label": "Groq", "free": True, "base": "https://api.groq.com/openai/v1",
     "env": ["GROQ_API_KEY", "GROQ_API_KEY_2", "GROQ_API_KEY_3"],
     "prefer": [r"^openai/gpt-oss-120b$", r"^openai/gpt-oss-20b$", r"qwen", r"llama.*(versatile|instant)"]},
    {"id": "gemini", "label": "Google Gemini", "free": True,
     "base": "https://generativelanguage.googleapis.com/v1beta/openai", "env": ["GEMINI_API_KEY"],
     "prefer": [r"^gemini-[\d.]+-flash$", r"^gemini-[\d.]+-flash-lite$"]},
    {"id": "openrouter", "label": "OpenRouter", "free": True, "base": "https://openrouter.ai/api/v1",
     "env": ["OPENROUTER_API_KEY"],
     "prefer": [r"^openai/.*:free$", r"^qwen/.*:free$", r"^mistralai/.*:free$", r"^meta-llama/.*:free$",
                r"^google/gemma.*:free$", r"^nvidia/nemotron.*(lightning|ultra).*:free$", r":free$"]},
    {"id": "mistral", "label": "Mistral", "free": True, "base": "https://api.mistral.ai/v1",
     "env": ["MISTRAL_API_KEY"],
     "prefer": [r"^mistral-small-latest$", r"^codestral-latest$", r"^mistral-medium-latest$"]},
    {"id": "anthropic", "label": "Anthropic Claude", "free": False, "base": "https://api.anthropic.com/v1",
     "env": ["ANTHROPIC_API_KEY"], "prefer": [r"^claude-haiku", r"^claude-sonnet", r"^claude-opus"]},
    {"id": "openai", "label": "OpenAI", "free": False, "base": "https://api.openai.com/v1",
     "env": ["OPENAI_API_KEY"], "prefer": [r"^gpt-[\d.]+-nano$", r"^gpt-[\d.]+-mini$", r"^gpt-[\d.]+$"]},
]
BY_ID = {p["id"]: p for p in PROVIDERS}
MAX_PER_PROVIDER = 4

# List price in USD per 1 million tokens: (input, output). A model that is not listed shows "price not set"
# rather than a guess. OpenRouter publishes its prices with the model list, so those are read live.
PRICES = {
    ("groq", "openai/gpt-oss-120b"): (0.15, 0.60),
    ("groq", "openai/gpt-oss-20b"): (0.075, 0.30),
    ("groq", "qwen/qwen3.8-27b"): (0.80, 4.00),
    ("gemini", "gemini-3.8-flash"): (0.75, 3.75),  # introductory price until 31 Dec 2026
    ("gemini", "gemini-3.5-flash-lite"): (0.30, 2.50),
}
PRICE_NOTE = ("Estimated at list prices checked 30 Nov 2026 (console.groq.com/docs/models, ai.google.dev, "
              "OpenRouter's own list). "
              "Calls made on a free tier are not actually billed.")

# Used until the provider has been asked for its model list, and if asking fails.
FALLBACK_MODELS = {"groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]}


def keys_for(pid):
    """[(label, key)] for the keys set in the environment, in the order they are tried."""
    p = BY_ID[pid]
    labels = ["primary", "fallback 1", "fallback 2"] if pid == "groq" else [p["label"]]
    pairs = [(labels[i], os.getenv(name, "").strip()) for i, name in enumerate(p["env"])]
    return [(label, key) for label, key in pairs if key]


def headers(pid, key):
    if pid == "anthropic":  # the model list is Anthropic's own API, chat uses its OpenAI-compatible endpoint
        return {"Authorization": f"Bearer {key}", "x-api-key": key, "anthropic-version": "2023-06-01"}
    return {"Authorization": f"Bearer {key}"}


def _newest_first(ids):
    def version(model):
        return [float(x) for x in re.findall(r"\d+(?:\.\d+)?", model)]
    return sorted(ids, key=version, reverse=True)


def pick(pid, ids):
    """The first (newest) match of each preferred pattern, then in the case of OpenRouter more free models."""
    chosen = []
    for pattern in BY_ID[pid]["prefer"]:
        matches = [m for m in _newest_first(ids) if re.search(pattern, m) and m not in chosen]
        if matches:
            chosen.append(matches[0])
        if len(chosen) >= MAX_PER_PROVIDER:
            break
    return chosen


class Catalogue:
    """Which models each configured provider offers. Refreshed in the background so nothing waits on it."""

    def __init__(self):
        self.models, self.errors, self.prices = {}, {}, {}
        self.checked = 0.0
        self.lock = threading.Lock()

    def override(self, pid):
        names = os.getenv(f"{pid.upper()}_MODELS", "") or (os.getenv("GROQ_FIX_MODELS", "") if pid == "groq" else "")
        return [m.strip() for m in names.split(",") if m.strip()]

    def of(self, pid):
        return self.override(pid) or self.models.get(pid) or FALLBACK_MODELS.get(pid, [])

    def _fetch(self, pid, key):
        r = httpx.get(f"{BY_ID[pid]['base']}/models", headers=headers(pid, key), timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"model list refused (HTTP {r.status_code}): check the key")
        data = r.json()
        rows = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
        ids = []
        for row in rows:
            mid = str(row.get("id") or row.get("name") or "").removeprefix("models/")
            if not mid:
                continue
            ids.append(mid)
            price = row.get("pricing") if pid == "openrouter" else None
            if price:
                try:  # OpenRouter quotes USD per single token
                    self.prices[(pid, mid)] = (float(price["prompt"]) * 1e6, float(price["completion"]) * 1e6)
                except (KeyError, TypeError, ValueError):
                    pass
        return ids

    def refresh(self):
        with self.lock:
            for p in PROVIDERS:
                pid, keys = p["id"], keys_for(p["id"])
                if not keys:
                    continue
                error = ""
                for _, key in keys:
                    try:
                        found = pick(pid, self._fetch(pid, key))
                        self.models[pid] = found
                        error = "" if found else "no suitable model in this provider's list"
                        break
                    except Exception as e:
                        error = str(e)[:120] if isinstance(e, RuntimeError) else f"could not list models ({type(e).__name__})"
                self.errors[pid] = error
            self.checked = time.time()

    def refresh_in_background(self):
        threading.Thread(target=self.refresh, daemon=True).start()

    def price(self, pid, model):
        return self.prices.get((pid, model)) or PRICES.get((pid, model))

    def cost(self, pid, model, tokens_in, tokens_out):
        """USD at list price, or None when the price of this model is not known."""
        price = self.price(pid, model)
        if price is None:
            return None
        return (tokens_in * price[0] + tokens_out * price[1]) / 1e6

    def public(self):
        out = []
        for p in PROVIDERS:
            pid = p["id"]
            configured = bool(keys_for(pid))
            models = [{"id": f"{pid}:{m}", "model": m, "price": self.price(pid, m)}
                      for m in (self.of(pid) if configured else [])]
            out.append({"id": pid, "label": p["label"], "free": p["free"], "configured": configured,
                        "env": p["env"][0], "error": self.errors.get(pid, "") if configured else "", "models": models})
        return out


catalogue = Catalogue()
