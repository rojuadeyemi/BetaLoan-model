"""Main loan evaluation pipeline orchestrator."""
from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np
import pandas as pd

from .data_extraction import DataExtractor
from .data_aggregator import Aggregator
from .assess import ScoreCalculator
from .optional import OptionalParams
from .bnpl_offer import BNPLOfferCalculator
from .crc_scoring import score_crc_report

logger = logging.getLogger(__name__)

EXTRA_CASH_FIELDS = (
    "net_to_gross", "inflow_median", "base_net", "cv_net", "persistence",
    "zeroing_rate", "disposable_income", "slope", "credit_score",
    "balance_floor", "salary", "existing_dtir", "recency", "risk_score",
    "risk_band", "max_tenor", "pricing", "installment", "principal_offer",
    "max_yield",
)


def _to_native(obj: Any) -> Any:
    """Recursively convert to JSON-serialisable Python types.
    """
    if isinstance(obj, np.generic):          # integer, floating, bool_, str_
        obj = obj.item()
    if obj is None or obj is pd.NaT or isinstance(obj, (bool, int, str)):
        return None if obj is pd.NaT else obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, np.ndarray):
        return _to_native(obj.tolist())
    if isinstance(obj, dict):
        return {k: _to_native(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_to_native(v) for v in obj]
    if hasattr(obj, "isoformat"):            # Timestamp, datetime, date
        return obj.isoformat()
    if isinstance(obj, pd.Period):
        return str(obj)
    return obj

class _ManualScore:
    """Wraps a pre-computed bureau score so it matches the BureauScoreResult interface."""
    def __init__(self, total_score: float):
        self.total_score = total_score
        self.has_record = True


class QuickLoan:
    """
    End-to-end underwriting pipeline:
    Qualification - ETL - Aggregation - Scoring

    """

    def __init__(
        self,
        statement_data,
        credit_score,
        on_time_repayment,
        late_repayment,
        due_date_repayment,
        current_balance=None,
        params: OptionalParams | None = None,
    ):
        self.statement_data = statement_data

        self.on_time = on_time_repayment
        self.late = late_repayment
        self.due = due_date_repayment
        self.current_balance = current_balance or 0

        self.params = params or OptionalParams()
        self.reasons: list[dict] = []
        
        # If a numeric score is provided directly, wrap it; otherwise parse CRC report.
        if isinstance(credit_score, (int, float)):
            self.score = _ManualScore(float(credit_score))
        else:
            self.score = score_crc_report(credit_score)

        self.params = params or OptionalParams()

    # ---------------------------------------------------------------- helpers

    @staticmethod
    def _empty_result(reasons: list[dict], credit_score: float = None) -> dict:
        extra_cash = dict.fromkeys(EXTRA_CASH_FIELDS, None)
        extra_cash["customer_type"] = "unknown"
        extra_cash["status"] = "ineligible"
        extra_cash["credit_score"] = credit_score
        extra_cash["ineligibility_reasons"] = list(reasons)
        bnpl = {
            "status": "ineligible",
            "credit_limits": {},
            "ineligibility_reasons": list(reasons),
        }
        return _to_native({"extra_cash": extra_cash, "bnpl": bnpl})

    def _reject(self, code: str, message: str, credit_score: float = None) -> dict:
        self.reasons.append({"reason_code": code, "reason_message": message})
        logger.warning("Rejected: %s - %s", code, message)
        return self._empty_result(self.reasons, credit_score)

    # ------------------------------------------------------------ pipeline

    def _extract(self):
        df = DataExtractor(
            self.statement_data, current_balance=self.current_balance
        ).transform_data()
        return None if df is None or df.empty else df

    def _aggregate(self, df):
        return Aggregator(df, params=self.params).compute() or None

    def _score(self, result_dict):

        scorer = ScoreCalculator(
            result_dict,
            self.score,
            self.on_time,
            self.late,
            self.due,
            params=self.params
        )

        return scorer.assess_customer()

    def _bnpl_score(self, result_dict):
        return BNPLOfferCalculator(
            result_dict,
            params=self.params,
        ).calculate()

    def get_decision(self) -> dict:
        self.reasons.clear()

        df = self._extract()
        if df is None:
            return self._reject("NO_TRANSACTION_DATA", "No transaction data found",credit_score=self.score)

        result_dict = self._aggregate(df)
        if result_dict is None:
            return self._reject("NO_CASHFLOW_DATA", "No cashflow data found",credit_score=self.score)

        final, reasons = self._score(result_dict)
        self.reasons.extend(reasons)
        final["ineligibility_reasons"] = list(self.reasons)

        # Calculate BNPL indicative offers
        bnpl_offer = self._bnpl_score(final)
        final_result = {"extra_cash":_to_native(final),"bnpl":_to_native(bnpl_offer) }

        return final_result