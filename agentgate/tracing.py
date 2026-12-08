"""Optional OpenTelemetry spans. Without the opentelemetry package this is a no-op.

Attribute names follow the OpenTelemetry GenAI conventions where one exists
(gen_ai.*); gateway decisions use the agentgate.* namespace. Tool arguments are
never put on spans: they may hold user data, and traces often leave the tenant's
boundary (shared collectors, vendors). The audit log keeps them instead.
"""
from contextlib import contextmanager

try:
    from opentelemetry import trace
    _tracer = trace.get_tracer("agentgate")
except ImportError:
    trace = None


def _clean(attrs):
    return {k: v if isinstance(v, (str, bool, int, float)) else str(v)
            for k, v in attrs.items() if v is not None}


@contextmanager
def span(name, **attrs):
    """A span around a block; an exception marks it as an error (OpenTelemetry default)."""
    if trace is None:
        yield None
        return
    with _tracer.start_as_current_span(name, attributes=_clean(attrs)) as s:
        yield s


def annotate(**attrs):
    """Add attributes to the current span, if any."""
    if trace is not None:
        trace.get_current_span().set_attributes(_clean(attrs))


def ctx_attrs(ctx):
    return {"gen_ai.agent.id": ctx.agent_id, "gen_ai.conversation.id": ctx.session_id,
            "agentgate.tenant": ctx.tenant_id, "agentgate.user": ctx.user_id,
            "agentgate.role": ctx.role}
