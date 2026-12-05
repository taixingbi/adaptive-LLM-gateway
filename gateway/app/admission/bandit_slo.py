from app.admission.base import Decision, RequestContext
from app.admission.slo_aware import SloAwarePolicy


class BanditSloAwarePolicy:
    """Same per-request band logic as slo-aware / adaptive-slo.

    Only the global budget differs: the gateway injects C_hat chosen by the
    safe contextual bandit (app.learned_capacity) into
    RequestContext.platform_tpm_budget before decide(). Tenant quota,
    concurrency, slack and priority checks are delegated unchanged.
    """

    name = "bandit-slo"

    def __init__(self) -> None:
        self._inner = SloAwarePolicy()

    def decide(self, ctx: RequestContext) -> Decision:
        decision = self._inner.decide(ctx)
        if decision.reason.startswith("slo-"):
            return Decision(action=decision.action, reason="bandit-" + decision.reason[len("slo-") :])
        return Decision(action=decision.action, reason="bandit-" + decision.reason)
