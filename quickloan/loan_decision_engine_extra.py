"""Main loan evaluation pipeline orchestrator."""
import logging
import numpy as np

from .data_extraction import DataExtractor
from .data_aggregator import Aggregator
from .assess import ScoreCalculator
from .optional import OptionalParams
from .crc_scoring import score_crc_report


logger = logging.getLogger(__name__)

class _ManualScore:
    """Wraps a pre-computed bureau score so it matches the BureauScoreResult interface."""
    def __init__(self, total_score: float):
        self.total_score = total_score
        self.has_record = True

class QuickLoan:
    """
    End-to-end underwriting pipeline:
    ETL - Aggregation - Scoring
    """

    def __init__(
        self,
        statement_data,
        credit_score,
        on_time_repayment,
        late_repayment,
        due_date_repayment,
        current_balance=None,
        params: OptionalParams | None = None
    ):
        self.statement_data = statement_data
        self.on_time = on_time_repayment
        self.late = late_repayment
        self.due = due_date_repayment
        self.current_balance = current_balance


        # If a numeric score is provided directly, wrap it; otherwise parse CRC report.
        if isinstance(credit_score, (int, float)):
            self.score = _ManualScore(float(credit_score))
        else:
            self.score = score_crc_report(credit_score)

        self.params = params or OptionalParams()

        self.df = None
        self.reasons = []


    @staticmethod
    def _empty_result(reasons,  score=None):
        
        return {'net_to_gross': None,
        'inflow_median': None,
        'base_net': None,
        'cv_net': None,
        'persistence': None,
        'zeroing_rate': None,
        'disposable_income': None,
        'slope': None,
        'credit_score': score,
        'balance_floor': None,
        'salary': None,
        'customer_type': 'unknown',
        'existing_dtir': None,
        'status': 'ineligible',
        'recency':None,
        'risk_score': None,
        'risk_band': None,
        'max_tenor': None,
        'pricing': None,
        'installment': None,
        'principal_offer': None,
        'max_yield': None,
        'ineligibility_reasons': reasons
        }

    def _extract(self):

        df = DataExtractor(self.statement_data, current_balance=self.current_balance).transform_data()

        if df.empty:
            logger.warning("No transaction data found during extraction")
            self.reasons.append({
                "reason_code": "NO_TRANSACTION_DATA",
                "reason_message": "No transaction data found"
            })
            return None

        return df

    # -----------------------------------------------------

    def _aggregate(self, df):
        result = Aggregator(df, params=self.params).compute()

        if not result:
            logger.warning("No cashflow data found during analysis")
            self.reasons.append({
                "reason_code": "NO_CASHFLOW_DATA",
                "reason_message": "No cashflow data found"
            })
            return None
        return result


    # -----------------------------------------------------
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

    def get_decision(self):

        self.reasons.clear()

        # Extract
        df = self._extract()
        if df is None:
            return self._empty_result(self.reasons, score=self.score)

        # Aggregate
        result_dict = self._aggregate(df)
        if result_dict is None:
            return self._empty_result(self.reasons, score=self.score)
        del df  # Free DataFrame memory (5-10MB) after aggregation

        # Score
        final, reasons = self._score(result_dict)

        # Merge ineligibility reasons from scorer
        self.reasons.extend(reasons)

        final["ineligibility_reasons"] = self.reasons

        # Convert all numpy types to native Python
        for k, v in final.items():
            if isinstance(v, (np.generic, np.integer, np.floating)):
                final[k] = v.item()  # .item() converts numpy type to native int/float

        return final