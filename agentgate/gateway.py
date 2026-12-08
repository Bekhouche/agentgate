"""The gateway every agent tool call goes through.

Checks, in order: identity -> policy -> loop guard -> budget -> human approval,
then runs the tool and audits the outcome. Every decision, including denials,
is written to the audit log.
"""
import json
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass

from .policy import APPROVE, DENY
from .tracing import annotate, ctx_attrs, span


@dataclass(frozen=True)
class Context:
    """Set by the platform from the authenticated request, never by the model."""
    tenant_id: str
    session_id: str
    user_id: str
    role: str
    agent_id: str


class ToolDenied(Exception):
    """Raised with a reason the agent can read and act on."""


class Gateway:
    def __init__(self, policy, tools, audit, approver=None):
        self.policy = policy
        self.tools = tools            # name -> fn(ctx, **args); the tool scopes data by ctx.tenant_id
        self.audit = audit
        self.approver = approver      # fn(ctx, tool, args) -> bool; None means nobody approves
        self.spent = defaultdict(float)  # tenant -> EUR
        self.steps = Counter()           # (tenant, session) -> calls
        self.repeats = Counter()         # (tenant, session, tool, args) -> calls
        self._lock = threading.Lock()
        # shortcut: counters live in memory, so a restart resets budgets and loop limits;
        # move them to a shared store (Redis or a database) before running several gateway processes.

    def charge(self, ctx, eur, what):
        """Record model spending (tokens) against the tenant budget."""
        with self._lock:
            self.spent[ctx.tenant_id] += eur
        self.audit.append(event="charge", **_ids(ctx), what=what, eur=eur,
                          spent=self.spent[ctx.tenant_id])

    def remaining(self, tenant_id):
        return self.policy.budgets.get(tenant_id, 0.0) - self.spent[tenant_id]

    def visible_tools(self, ctx):
        """Tools this user and agent may call at all; hide the rest from the model."""
        return [t for t in self.tools if self.policy.decide(ctx.role, ctx.agent_id, t) != DENY]

    def call(self, ctx, tool, **args):
        with span(f"execute_tool {tool}", **_span_attrs(ctx, tool, args)):
            cost = self._guard(ctx, tool, args)
            try:
                result = self.tools[tool](ctx, **args)
            except Exception as e:
                self._failed(ctx, tool, args, e)
                raise
            return self._done(ctx, tool, args, cost, result)

    async def acall(self, ctx, tool, **args):
        """Same as call, for async tools (for example a forwarded MCP call)."""
        with span(f"execute_tool {tool}", **_span_attrs(ctx, tool, args)):
            cost = self._guard(ctx, tool, args)
            try:
                result = await self.tools[tool](ctx, **args)
            except Exception as e:
                self._failed(ctx, tool, args, e)
                raise
            return self._done(ctx, tool, args, cost, result)

    def _guard(self, ctx, tool, args):
        try:
            return self._check(ctx, tool, args)
        except ToolDenied as e:
            annotate(**{"agentgate.decision": "denied", "agentgate.reason": str(e)})
            self.audit.append(event="denied", **_ids(ctx), tool=tool, args=args, reason=str(e))
            raise

    def _failed(self, ctx, tool, args, e):
        annotate(**{"agentgate.decision": "error"})
        self.audit.append(event="error", **_ids(ctx), tool=tool, args=args, error=repr(e))

    def _done(self, ctx, tool, args, cost, result):
        annotate(**{"agentgate.decision": "allowed", "agentgate.cost_eur": cost,
                    "agentgate.budget_left_eur": self.remaining(ctx.tenant_id)})
        self.audit.append(event="ok", **_ids(ctx), tool=tool, args=args, eur=cost,
                          result=str(result)[:200])
        return result

    def _check(self, ctx, tool, args):
        if not all(_ids(ctx).values()):
            raise ToolDenied("missing identity: tenant, session, user, role and agent are required")
        if tool not in self.tools:
            raise ToolDenied(f"unknown tool '{tool}'")
        decision = self.policy.decide(ctx.role, ctx.agent_id, tool)
        if decision == DENY:
            raise ToolDenied(f"'{tool}' is not allowed for role '{ctx.role}' with agent '{ctx.agent_id}'")

        cost = float(self.policy.tool_cost.get(tool, 0.0))
        sess = (ctx.tenant_id, ctx.session_id)
        key = (*sess, tool, json.dumps(args, sort_keys=True, default=str))
        with self._lock:  # reserve step, repeat and budget together, so parallel calls cannot overspend
            if self.steps[sess] >= self.policy.max_steps:
                raise ToolDenied(f"step limit reached ({self.policy.max_steps} calls in this session)")
            if self.repeats[key] >= self.policy.max_repeats:
                raise ToolDenied(f"loop guard: same call to '{tool}' repeated "
                                 f"{self.policy.max_repeats} times; change the approach")
            if cost > self.remaining(ctx.tenant_id):
                raise ToolDenied(f"budget exceeded for tenant '{ctx.tenant_id}' "
                                 f"(needs {cost:.2f}, {self.remaining(ctx.tenant_id):.2f} left)")
            self.steps[sess] += 1
            self.repeats[key] += 1
            self.spent[ctx.tenant_id] += cost

        if decision == APPROVE:
            ok = bool(self.approver and self.approver(ctx, tool, args))
            annotate(**{"agentgate.approval": "approved" if ok else "rejected"})
            self.audit.append(event="approval", **_ids(ctx), tool=tool, args=args, approved=ok)
            if not ok:
                with self._lock:  # refund: the call did not run
                    self.spent[ctx.tenant_id] -= cost
                raise ToolDenied(f"'{tool}' needs human approval and was not approved")
        return cost


def _span_attrs(ctx, tool, args):
    # argument names only, never values: traces may leave the tenant boundary
    return {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": tool,
            "agentgate.arg_names": ",".join(sorted(args)), **ctx_attrs(ctx)}


def _ids(ctx):
    return {"tenant": ctx.tenant_id, "session": ctx.session_id, "user": ctx.user_id,
            "role": ctx.role, "agent": ctx.agent_id}
