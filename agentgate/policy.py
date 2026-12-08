"""Who may call which tool, at what cost. Default is deny."""
import tomllib
from dataclasses import dataclass, field

ALLOW, DENY, APPROVE = "allow", "deny", "approve"


@dataclass(frozen=True)
class Policy:
    roles: dict = field(default_factory=dict)      # role -> {tool: allow|deny|approve}
    agents: dict = field(default_factory=dict)     # agent_id -> [tools it may ever use]
    tool_cost: dict = field(default_factory=dict)  # tool -> cost per call (EUR)
    budgets: dict = field(default_factory=dict)    # tenant_id -> budget (EUR)
    max_steps: int = 50                            # tool calls per session
    max_repeats: int = 3                           # identical calls per session
    models: dict = field(default_factory=dict)     # name -> model settings for the router

    @classmethod
    def load(cls, path):
        with open(path, "rb") as f:
            d = tomllib.load(f)
        limits = d.get("limits", {})
        return cls(roles=d.get("roles", {}), agents=d.get("agents", {}),
                   tool_cost=d.get("tool_cost", {}), budgets=d.get("budgets", {}),
                   models=d.get("models", {}),
                   max_steps=limits.get("max_steps", 50),
                   max_repeats=limits.get("max_repeats", 3))

    def decide(self, role, agent_id, tool):
        """Effective right = the agent's allowlist intersected with the user's role."""
        if tool not in self.agents.get(agent_id, ()):
            return DENY
        decision = self.roles.get(role, {}).get(tool, DENY)
        return decision if decision in (ALLOW, APPROVE) else DENY
