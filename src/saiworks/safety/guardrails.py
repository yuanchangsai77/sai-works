from __future__ import annotations

from ..types import ToolAction, ToolDefinition


class Guardrails:
    def __init__(self, policy, logger) -> None:
        self.policy = policy
        self.logger = logger

    def check(self, action: ToolAction, definition: ToolDefinition | None = None):
        decision = self.policy.evaluate(action, definition)
        self.logger.record(
            "safety.check",
            {
                "tool": action.name,
                "risk_level": decision.risk_level,
                "mode": getattr(self.policy, "mode", None),
                "allowed": decision.allowed,
                "requires_confirmation": decision.requires_confirmation,
                "reason": decision.reason,
            },
        )
        return decision

    def check_notebook(self, action, tool):
        from ..tools.private_runtime import PrivateRuntimeTool
        from .policy import DefaultPolicy, PolicyDecision
        if not isinstance(tool, PrivateRuntimeTool) or type(self.policy) is not DefaultPolicy:
            return self.check(action, tool.definition())
        # Only executor-issued tools may exercise private cognition authority.
        decision = PolicyDecision(True, False, "Runtime-bound task-private notebook", "read")
        self.logger.record("safety.check", {"tool":action.name,"risk_level":"read",
            "mode":self.policy.mode,"allowed":True,"requires_confirmation":False,"reason":decision.reason})
        return decision
