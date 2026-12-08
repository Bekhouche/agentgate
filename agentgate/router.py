"""Pick the model for each LLM call: local (for example Lemonade) or cloud.

Rules, in order, deterministic and explainable:
1. Data sensitivity: a model may only see data up to its clearance. Local models can
   see confidential data; cloud models usually cannot. Text that looks like a secret
   raises the request to "confidential" whatever the caller said.
2. Capability: the model's tier must be at least the tier the task needs.
3. Budget: the estimated cost must fit in the tenant's remaining budget.
4. Cheapest wins; on a tie, the local model wins.
If nothing is left, the call is refused (fail closed): leaking data or overspending is
worse than a refusal. Every decision and the real token cost go to the audit log.
"""
import json
import os
import re
import urllib.request
from dataclasses import dataclass

from .gateway import ToolDenied, _ids
from .tracing import annotate, ctx_attrs, span

LEVELS = ["public", "internal", "confidential"]

# shortcut: three regexes catch obvious secrets only; use a real DLP/PII classifier before trusting it.
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|pk|api|key|token)[-_][A-Za-z0-9]{16,}\b", re.I),
    re.compile(r"\bpassword\s*[:=]\s*\S+", re.I),
]


@dataclass(frozen=True)
class Model:
    name: str                       # model id at the endpoint
    base_url: str                   # OpenAI-compatible, e.g. http://localhost:8000/api/v1
    local: bool = False
    clearance: str = "public"       # highest data level this model may see
    tier: int = 1                   # rough capability: 1 small, 2 medium, 3 large
    price_in: float = 0.0           # EUR per million input tokens
    price_out: float = 0.0          # EUR per million output tokens
    api_key_env: str = ""           # name of the env variable holding the key, never the key

    def cost(self, tokens_in, tokens_out):
        return (tokens_in * self.price_in + tokens_out * self.price_out) / 1e6


def classify(text, declared="public"):
    """The higher of the declared level and what the text reveals."""
    if any(p.search(text) for p in SECRET_PATTERNS):
        return "confidential"
    return declared if declared in LEVELS else "confidential"  # unknown label: assume the worst


def estimate_tokens(text):
    return len(text) // 4 + 1  # shortcut: ~4 characters per token; use the model's tokenizer for real budgets


def post_json(url, payload, headers):
    req = urllib.request.Request(url, json.dumps(payload).encode(),
                                 {"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


class Router:
    def __init__(self, models, gateway, transport=post_json):
        self.models = list(models)
        self.gw = gateway
        self.transport = transport

    def choose(self, ctx, prompt, sensitivity="public", min_tier=1, max_tokens=512):
        level = classify(prompt, sensitivity)
        t_in = estimate_tokens(prompt)
        left = self.gw.remaining(ctx.tenant_id)
        rejected = {}
        ok = []
        for m in self.models:
            if LEVELS.index(m.clearance) < LEVELS.index(level):
                rejected[m.name] = f"clearance {m.clearance} < {level}"
            elif m.tier < min_tier:
                rejected[m.name] = f"tier {m.tier} < {min_tier}"
            elif m.cost(t_in, max_tokens) > left:
                rejected[m.name] = f"estimated {m.cost(t_in, max_tokens):.4f} > budget left {left:.4f}"
            else:
                ok.append(m)
        if not ok:
            reason = f"no model allowed for {level} data at tier {min_tier}: {rejected}"
            annotate(**{"agentgate.decision": "denied", "agentgate.reason": reason})
            self.gw.audit.append(event="route_denied", **_ids(ctx), level=level, reason=reason)
            raise ToolDenied(reason)
        best = min(ok, key=lambda m: (m.cost(t_in, max_tokens), not m.local))
        return best, {"level": level, "est_tokens_in": t_in, "rejected": rejected,
                      "candidates": [m.name for m in ok]}

    def complete(self, ctx, prompt, sensitivity="public", min_tier=1, max_tokens=512):
        with span("chat", **{"gen_ai.operation.name": "chat", "gen_ai.request.max_tokens": max_tokens,
                             **ctx_attrs(ctx)}) as s:
            model, why = self.choose(ctx, prompt, sensitivity, min_tier, max_tokens)
            if s is not None:
                s.update_name(f"chat {model.name}")
            annotate(**{"gen_ai.request.model": model.name, "agentgate.route.local": model.local,
                        "agentgate.route.data_level": why["level"],
                        "agentgate.route.rejected": ",".join(why["rejected"]) or None})
            text, name, t_in, t_out, cost = self._send(ctx, prompt, model, why, max_tokens)
            annotate(**{"gen_ai.usage.input_tokens": t_in, "gen_ai.usage.output_tokens": t_out,
                        "agentgate.cost_eur": cost})
            return text, name

    def _send(self, ctx, prompt, model, why, max_tokens):
        headers = {}
        if model.api_key_env:
            headers["Authorization"] = f"Bearer {os.environ.get(model.api_key_env, '')}"
        resp = self.transport(f"{model.base_url.rstrip('/')}/chat/completions",
                              {"model": model.name, "max_tokens": max_tokens,
                               "messages": [{"role": "user", "content": prompt}]}, headers)
        usage = resp.get("usage") or {}
        t_in = usage.get("prompt_tokens", why["est_tokens_in"])
        t_out = usage.get("completion_tokens", max_tokens)
        cost = model.cost(t_in, t_out)
        self.gw.audit.append(event="route", **_ids(ctx), model=model.name, local=model.local,
                             tokens_in=t_in, tokens_out=t_out, **why)
        self.gw.charge(ctx, cost, f"llm:{model.name}")
        return resp["choices"][0]["message"]["content"], model.name, t_in, t_out, cost


def models_from_policy(policy):
    return [Model(name=v.get("id", k), **{f: v[f] for f in v if f != "id"})
            for k, v in policy.models.items()]
