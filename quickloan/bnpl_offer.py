"""BNPL Offer Calculation"""

from typing import Any, Dict
from .optional import OptionalParams

class BNPLOfferCalculator:
    """BNPL credit limits per tenor, or the reason there are none."""

    __slots__ = ("r", "p", "ineligibility_reasons")

    def __init__(self, result_dict: Dict, params: OptionalParams):
        self.r = result_dict
        self.p = params
        self.ineligibility_reasons: list[dict] = []

    # -- result shapes ------------------------------------------------------
    def _result(self, status: str, credit_limits: Dict[str, float] | None = None) -> Dict[str, Any]:
        return {
            "status": status,
            "credit_limits": credit_limits or {},
            "ineligibility_reasons": self.ineligibility_reasons,
        }

    def _decline(self, reason_code: str, reason_message: str) -> Dict[str, Any]:
        self.ineligibility_reasons.append(
            {"reason_code": reason_code, "reason_message": reason_message}
        )
        return self._result("ineligible")

    # -- pipeline -----------------------------------------------------------
    def calculate(self) -> Dict[str, Any]:
        """Execute qualification and scoring pipeline."""
        # Reset, so calling twice cannot accumulate the same reason twice.
        self.ineligibility_reasons = []

        customer_type = self.r.get("customer_type")
        risk_band = self.r.get("risk_band", "E")

        if customer_type == "self_employed" and not self.p.BNPL_SELF_EMPLOYED_ENABLED:
            return self._decline(
                "SELF_EMPLOYED_BNPL_DISABLED",
                "Self-employed customers are currently not eligible for BNPL.",
            )

        if risk_band not in self.p.BNPL_RISK_BAND:
            return self._decline(
                "INELIGIBLE_RISK_BAND",
                f"Customer risk band ({risk_band}) is currently not eligible for BNPL. "
            )

        status = self.r.get("status", "ineligible")
        if status == "ineligible":
            return self._result(status)

        principal_offer = self.r.get("principal_offer") or 0.0
        if principal_offer <= 0:
            return self._decline(
                "NO_BNPL_CAPACITY",
                "Disposable income supports no BNPL limit at this risk band.",
            )

        return self._result(status, {
            str(tenor): principal_offer * tenor
            for tenor in self.p.BNPL_TENOR_LIST
        })