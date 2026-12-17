"""Transaction categorisation (first matching rule wins)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Optional, Pattern

import numpy as np
import pandas as pd

from .optional import OptionalParams, get_optional_params
from .pattern import (
    ALLOWANCES,
    EXCLUSION,
    GAMBLING_PATTERN,
    LOAN_RECEIVED,
    REPAYMENT_PATTERN,
    REVERSAL,
    SALARY_RECEIVED,
    THRIFT,
    TRAVEL,
    VAS,
)

UNCATEGORISED = "others"
CREDIT = "credit"
DEBIT = "debit"

_DIRECTION_COLUMNS = ("direction", "type")


@dataclass(frozen=True)
class Rule:
    category: str
    pattern: Optional[str] = None
    direction: Optional[str] = None
    min_amount: float = 0.0


@lru_cache(maxsize=None)
def _compile(pattern: str) -> Pattern:
    return re.compile(pattern, re.IGNORECASE | re.UNICODE)


@lru_cache(maxsize=32)
def _build_rules(min_salary: float, min_repayment: float, min_transfer: float) -> tuple[Rule, ...]:
    return (
        Rule("reversal", REVERSAL),
        Rule("charges", EXCLUSION),
        Rule("VAS", VAS),
        Rule("bonus/allowance", ALLOWANCES, CREDIT),
        Rule("salary", SALARY_RECEIVED, CREDIT, min_salary),
        Rule("salary_payment", SALARY_RECEIVED, DEBIT, min_salary),
        Rule("loan_repayment", REPAYMENT_PATTERN, DEBIT, min_repayment),
        Rule("loan", LOAN_RECEIVED, CREDIT),
        Rule("betting", GAMBLING_PATTERN),
        Rule("thrift", THRIFT),
        Rule("travelling", TRAVEL),
        Rule("transfer", min_amount=min_transfer),     # catch-all
    )


def default_rules(params: OptionalParams | None = None) -> list[Rule]:
    """Default rule set for ``params`` (cached by the amount thresholds)."""
    p = params or get_optional_params()
    return list(_build_rules(p.min_salary_amount, p.min_loan_repayment_amount, p.min_transfer_amount))


def _direction_column(df: pd.DataFrame, direction_col: Optional[str]) -> Optional[str]:
    if direction_col is not None:
        return direction_col if direction_col in df.columns else None
    return next((c for c in _DIRECTION_COLUMNS if c in df.columns), None)


def categorize(
    df: pd.DataFrame,
    rules: Optional[list[Rule]] = None,
    direction_col: Optional[str] = None,
    params: OptionalParams | None = None,
) -> pd.Series:
    """Assign one category per row; first matching rule wins.

    Cheap vectorised filters (direction, amount) run first so each regex only
    scans rows that are still unassigned and eligible.
    """
    rules = default_rules(params) if rules is None else rules
    n = len(df)
    out = np.full(n, UNCATEGORISED, dtype=object)
    if n == 0:
        return pd.Series(out, index=df.index, dtype="object")

    unassigned = np.ones(n, dtype=bool)
    narration = (df["narration"].fillna("").astype(str).to_numpy()
                 if "narration" in df.columns else np.full(n, "", dtype=object))
    dcol = _direction_column(df, direction_col)
    direction = df[dcol].astype(str).str.lower().to_numpy() if dcol else None
    amount = (pd.to_numeric(df["amount"], errors="coerce").to_numpy(dtype=float)
              if "amount" in df.columns else None)

    for rule in rules:
        if not unassigned.any():
            break
        cand = unassigned.copy()

        if rule.direction:
            if direction is None:
                continue
            cand &= direction == rule.direction
        if rule.min_amount:
            if amount is None:
                continue
            cand &= amount >= rule.min_amount          # NaN -> False

        if rule.pattern:
            idx = np.flatnonzero(cand)
            if idx.size == 0:
                continue
            search = _compile(rule.pattern).search
            hits = np.fromiter((search(s) is not None for s in narration[idx]),
                               dtype=bool, count=idx.size)
            cand[idx[~hits]] = False

        out[cand] = rule.category
        unassigned &= ~cand

    return pd.Series(out, index=df.index, dtype="object")


def enrich(
    df: pd.DataFrame,
    rules: Optional[list[Rule]] = None,
    *,
    direction_col: Optional[str] = None,
    params: OptionalParams | None = None,
) -> pd.DataFrame:
    """Add ``category``, ``monthyear`` (YYYY-MM) and ``weekno`` (ISO YYYYWW) in place."""
    df["category"] = categorize(df, rules, direction_col=direction_col, params=params)
    if "date" in df.columns:
        dates = df["date"]
        if not pd.api.types.is_datetime64_any_dtype(dates):
            dates = pd.to_datetime(dates, errors="coerce")
        df["monthyear"] = dates.dt.to_period("M").astype(str)
        iso = dates.dt.isocalendar()
        df["weekno"] = (iso["year"] * 100 + iso["week"]).astype("int64")
    return df
