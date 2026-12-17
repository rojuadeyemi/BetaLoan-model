"""Bank statement extraction and normalisation.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, Dict, Optional, Type

import numpy as np
import pandas as pd
from dateutil.relativedelta import relativedelta

from .optional import OptionalParams, get_optional_params
from .data_enrich import Rule, enrich

logger = logging.getLogger(__name__)

CANONICAL_COLUMNS = ["date", "balance", "amount", "type", "monthyear", "category","weekno","narration"]

_TYPE_ALIASES = {"cr": "credit", "c": "credit", "credit": "credit",
                 "dr": "debit", "d": "debit", "debit": "debit"}


class StatementParseError(ValueError):
    """Raised when a statement payload cannot be parsed."""

class StatementType(Enum):
    MBS = "mbs"
    MONO = "mono"
    GENERIC = "generic"


# --------------------------------------------------------------------------- helpers
def _to_number(series: pd.Series) -> pd.Series:
    """Numeric coercion tolerant of thousands separators and currency text."""
    if pd.api.types.is_numeric_dtype(series):
        return series.astype(float)
    cleaned = series.astype(str).str.replace(r"[^\d.\-]", "", regex=True)
    return pd.to_numeric(cleaned, errors="coerce")


def _to_datetime(series: pd.Series) -> pd.Series:
    """Parse dates to naive datetimes, keeping local wall-clock time."""
    parsed = pd.to_datetime(series, errors="coerce")
    if parsed.dtype == object:                           # mixed offsets
        parsed = pd.to_datetime(series, errors="coerce", utc=True).dt.tz_convert(None)
    elif getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_localize(None)
    return parsed


def _load_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")
    if isinstance(value, str):
        return json.loads(value)
    return value


# --------------------------------------------------------------------------- processors
class BaseStatementProcessor(ABC):
    """Template method: validate -> extract -> normalise -> clean -> balance -> cutoff."""

    def __init__(self, data: Any, current_balance: Optional[float] = None,
                 lookback_months: int = 6, **_: Any):
        self.data = data
        self.current_balance = current_balance
        self.lookback_months = lookback_months
        self.df = pd.DataFrame()

    @abstractmethod
    def validate_data_format(self) -> bool: ...

    @abstractmethod
    def extract_transactions(self) -> pd.DataFrame: ...

    @abstractmethod
    def normalize_fields(self) -> None: ...

    # ---- shared steps ----------------------------------------------------
    def _clean(self) -> None:
        df = self.df
        for col in ("date", "amount", "type"):
            if col not in df.columns:
                raise StatementParseError(f"Statement is missing required field '{col}'")
        if "balance" not in df.columns:
            df["balance"] = np.nan
        if "narration" not in df.columns:
            df["narration"] = ""

        df["date"] = _to_datetime(df["date"])
        df["amount"] = _to_number(df["amount"]).abs()
        df["balance"] = _to_number(df["balance"])
        df["type"] = df["type"].astype(str).str.strip().str.lower().map(_TYPE_ALIASES)
        df.dropna(subset=["date", "amount", "type","narration"], inplace=True)

        # Chronological order (stable, so intra-day order is preserved).
        dates = df["date"]
        if dates.is_monotonic_increasing:
            pass
        elif dates.is_monotonic_decreasing:
            df = df.iloc[::-1]
        else:
            df = df.sort_values("date", kind="stable")
        self.df = df.reset_index(drop=True)

    def reconstruct_balance(self) -> None:
        """If every balance is missing, rebuild it backwards from ``current_balance``.

        balance[i] = current_balance - sum(signed_amount[j] for j > i)
        """
        if self.current_balance is None or self.df["balance"].notna().any():
            return
        signed = np.where(self.df["type"].to_numpy() == "credit",
                          self.df["amount"].to_numpy(), -self.df["amount"].to_numpy())
        after = np.cumsum(signed[::-1])[::-1] - signed      # sum of later transactions
        self.df["balance"] = float(self.current_balance) - after

    def apply_date_cutoff(self) -> None:
        cutoff = self.df["date"].max() - relativedelta(months=self.lookback_months)
        self.df = self.df[self.df["date"] >= cutoff]

    def process(self) -> pd.DataFrame:

        if not self.validate_data_format():
            raise StatementParseError(f"Invalid data format for {type(self).__name__}")
        self.df = self.extract_transactions()
        if self.df.empty:
            return self.df
        self.normalize_fields()
        self._clean()
        if self.df.empty:
            return self.df
        self.reconstruct_balance()
        self.apply_date_cutoff()
        return self.df


def _find_key(source: dict, *names: str) -> str | None:
    """The key in ``source`` matching one of ``names``, whatever its casing.
    """
    for name in names:
        if name in source:
            return name
    folded = {str(k).strip().casefold(): k for k in source}
    for name in names:
        key = folded.get(name.strip().casefold())
        if key is not None:
            return key
    return None


class MBSProcessor(BaseStatementProcessor):
    """MBS Statement Processor"""

    FIELD_MAP = {"PTransactionDate": "date", "PCredit": "credit", "PDebit": "debit",
                 "PNarration": "narration", "PBalance": "balance"}

    #: The payload key holding the transaction rows.
    DETAILS_FIELD = "Details"

    def validate_data_format(self) -> bool:
        
        return (
            isinstance(self.data, dict)
            and _find_key(self.data, self.DETAILS_FIELD)
        )

    def extract_transactions(self) -> pd.DataFrame:

        key = _find_key(self.data, self.DETAILS_FIELD)

        if key is None:
            raise StatementParseError(
                f"MBS payload has no {self.DETAILS_FIELD!r} field. "
                f"Present: {', '.join(map(str, self.data))}."
            )
        try:
            details = _load_json(self.data[key])
        except (json.JSONDecodeError, TypeError) as exc:
            raise StatementParseError(f"Error parsing MBS data: {exc}") from exc
        if not isinstance(details, list):
            raise StatementParseError("Unexpected MBS 'Details' format (expected a list)")
        return pd.DataFrame(details[1:])        # row 0 is the opening-balance line

    def normalize_fields(self) -> None:
        folded = {k.strip().casefold(): v for k, v in self.FIELD_MAP.items()}
        df = self.df.rename(
            columns=lambda c: folded.get(str(c).strip().casefold(), c)
        )
        credit = _to_number(df.get("credit", pd.Series(0.0, index=df.index))).fillna(0).abs()
        debit = _to_number(df.get("debit", pd.Series(0.0, index=df.index))).fillna(0).abs()
        df["amount"] = credit + debit
        df["type"] = np.where(credit > 0, "credit", "debit")
        self.df = df


class MonoProcessor(BaseStatementProcessor):
    """Mono statement (amounts and balances in kobo, newest first)."""

    FIELD_MAP = {"Date": "date", "Type": "type", "Amount": "amount", "Category": "category",
                 "Narration": "narration", "Balance": "balance"}

    def validate_data_format(self) -> bool:
        return isinstance(self.data, dict) and "data" in self.data

    def extract_transactions(self) -> pd.DataFrame:
        rows = _load_json(self.data.get("data")) or []
        if not isinstance(rows, list):
            raise StatementParseError("Unexpected Mono 'data' format (expected a list)")
        return pd.DataFrame(rows)

    def normalize_fields(self) -> None:
        df = self.df.rename(columns=self.FIELD_MAP)
        for col in ("amount", "balance"):
            if col in df.columns:
                df[col] = (_to_number(df[col]) / 100).astype(float)

        if 'type' in df.columns:
            df['type'] = df['type'].astype('category')
        self.df = df


class GenericProcessor(BaseStatementProcessor):
    """Configurable processor for other providers."""

    DEFAULT_MAPPING = {"transaction_date": "date", "transactionDate": "date",
                       "description": "narration", "amount": "amount", "balance": "balance",
                       "transaction_type": "type", "creditAmount": "credit", "debitAmount": "debit"}

    def __init__(self, data: Any, field_mapping: Optional[Dict[str, str]] = None, **kwargs: Any):
        super().__init__(data, **kwargs)
        self.field_mapping = field_mapping or self.DEFAULT_MAPPING

    def validate_data_format(self) -> bool:
        return isinstance(self.data, (dict, list))

    def extract_transactions(self) -> pd.DataFrame:
        data = self.data
        if isinstance(data, dict):
            data = data.get("transactions") or data.get("data") or data.get("records") or []
        try:
            data = _load_json(data)
        except json.JSONDecodeError as exc:
            raise StatementParseError(f"Error parsing generic data: {exc}") from exc
        return pd.DataFrame(data)

    def normalize_fields(self) -> None:
        df = self.df.rename(columns=self.field_mapping)
        if "credit" in df.columns and "debit" in df.columns:
            credit = _to_number(df["credit"]).fillna(0).abs()
            debit = _to_number(df["debit"]).fillna(0).abs()
            df["amount"] = credit + debit
            df["type"] = np.where(credit > 0, "credit", "debit")
        elif "amount" in df.columns and "type" not in df.columns:
            signed = _to_number(df["amount"]).fillna(0)
            df["type"] = np.where(signed > 0, "credit", "debit")   # sign carries direction
            df["amount"] = signed.abs()
        self.df = df


class ProcessorFactory:
    _processors: Dict[StatementType, Type[BaseStatementProcessor]] = {
        StatementType.MBS: MBSProcessor,
        StatementType.MONO: MonoProcessor,
        StatementType.GENERIC: GenericProcessor,
    }

    @classmethod
    def register_processor(cls, statement_type: StatementType,
                           processor_class: Type[BaseStatementProcessor]) -> None:
        cls._processors[statement_type] = processor_class

    @classmethod
    def detect(cls, data: Any) -> tuple[StatementType, Any]:
        """Return (statement type, payload) - unwraps the MBS ``result`` envelope."""
        if isinstance(data, dict):
            if any(k for k in ("Details", "details") if k in data):
                return StatementType.MBS, data
            if "result" in data:
                return StatementType.MBS, _load_json(data["result"])
            if "statement" in data:
                return StatementType.MBS, _load_json(data["statement"])
            if "data" in data:
                return StatementType.MONO, data
        return StatementType.GENERIC, data

    @classmethod
    def create_processor(cls, data: Any, processor_type: Optional[StatementType] = None,
                         **kwargs: Any) -> BaseStatementProcessor:
        detected, payload = cls.detect(data)
        return cls._processors[processor_type or detected](payload, **kwargs)


class DataExtractor:
    """Extract, normalise and categorise a bank statement."""

    def __init__(self, json_data: Any, current_balance: Optional[float] = None,
                 rules: Optional[list[Rule]] = None, params: OptionalParams | None = None):
        self.json_data = json_data
        self.current_balance = current_balance
        self.rules = rules
        self.params = params or get_optional_params()

    def transform_data(self, processor_type: Optional[StatementType] = None,
                       field_mapping: Optional[Dict[str, str]] = None) -> pd.DataFrame:
        """Return the canonical, categorised frame (empty if no transactions).

        Raises ``StatementParseError`` when the payload cannot be parsed.
        """
        try:
            processor = ProcessorFactory.create_processor(
                self.json_data, processor_type,
                current_balance=self.current_balance,
                lookback_months=self.params.STATEMENT_LOOKBACK_MONTHS,
                field_mapping=field_mapping,
            )
            df = processor.process()
        except StatementParseError:
            raise
        except Exception as exc:
            logger.exception("Statement processing failed")
            raise StatementParseError(str(exc)) from exc

        if df.empty:
            return pd.DataFrame(columns=CANONICAL_COLUMNS)

        df = enrich(df, self.rules, direction_col="type", params=self.params)

        # narration is included in dedup so identical rows collapse
        # correctly, then dropped — the aggregator never uses it.
        result = df[CANONICAL_COLUMNS].drop_duplicates()

        # Cast category to compact dtype after dedup (avoids carrying
        # object strings through all downstream aggregation).
        #result = result.drop(columns=['narration'])
        result['category'] = result['category'].astype('category')
        return result
