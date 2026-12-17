"""Financial aggregation and metrics calculation."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Optional

import numpy as np
import pandas as pd

from .optional import OptionalParams
#from app.services.loan_engine.optional import OptionalParams

# ===========================================================================
# Recurring-income detection
# ===========================================================================

# Gates, in the order they are applied to a group of similarly-sized credits:
#
#   1. a payroll cadence  - paid 1 or 2 times a cycle, consistently
#   2. enough cycles      - SALARY_MIN_MONTHS of them
#   3. no long gap        - consecutive cycles within SALARY_MAX_MONTH_GAP
#   4. not stale          - still being paid at the end of the statement
#   5. a monthly interval - within SALARY_MAX_DAY_DRIFT of 30.44 days apart
#   6. a stable amount    - cycle totals within SALARY_MAX_SPREAD

#: Mean calendar month. Used to judge "about a month later" without caring
#: whether the month in question had 28 days or 31.
DAYS_PER_MONTH = 30.44
BASELINE_MODES = {
    "min": lambda cycles: float(cycles.min()),
    "max": lambda cycles: float(cycles.max()),
    "median": lambda cycles: float(cycles.median()),
    "mode": lambda cycles: float(cycles.mode().min()),
}


def baseline(cycles: pd.Series, mode: str) -> float:
    """Reduce a stream's cycle totals to the figure it contributes.
    """
    reducer = BASELINE_MODES.get(str(mode).strip().casefold())
    if reducer is None:
        raise ValueError(
            f"SALARY_BASELINE_MODE {mode!r} is not recognised. "
            f"Choose one of: {', '.join(sorted(BASELINE_MODES))}."
        )

    if cycles.empty:
        # Every reducer returns NaN here, and a NaN component makes the whole salary NaN
        raise ValueError("Cannot take a baseline of a stream with no cycles.")
    
    return reducer(cycles)

@dataclass(frozen=True)
class SalaryStream:
    """One recurring credit stream."""

    amount: float                      #: the figure this stream contributes
    amounts: tuple[float, ...]         #: every payment observed
    dates: tuple[pd.Timestamp, ...]
    months: tuple[str, ...]
    typical_day: int                   #: the usual day of the month
    per_cycle_payments: int            #: 1 for monthly, 2 for twice-monthly
    spread: float                      #: (max / min) - 1 across the payments
    max_interval_drift: float          #: worst deviation from a monthly cadence
    coverage: float                    #: paid months / months in its own span

    @property
    def last_date(self) -> pd.Timestamp:
        return self.dates[-1]

    def to_dict(self) -> dict:
        return {
            "amount": self.amount,
            "payments": [
                {"date": d.date().isoformat(), "amount": float(a)}
                for d, a in zip(self.dates, self.amounts)
            ],
            "months": list(self.months),
            "typical_day": self.typical_day,
            "payments_per_cycle": self.per_cycle_payments,
            "spread": round(self.spread, 4),
            "max_interval_drift_days": round(self.max_interval_drift, 1),
            "coverage": round(self.coverage, 3),
        }


@dataclass(frozen=True)
class SalaryDetection:
    """What the detector found, in the shape the caller needs to validate it."""

    #: Sum of every stream's contribution. 0.0 when nothing recurs.
    salary: float = 0.0
    #: One figure per stream - the list to eyeball when checking a decision.
    components: tuple[float, ...] = ()
    #: Most recent payment across all kept streams.
    last_salary_date: Optional[pd.Timestamp] = None
    #: Salary received per calendar month, for persistence and trend checks.
    monthly: pd.Series = field(
        default_factory=lambda: pd.Series(dtype=float), compare=False
    )
    #: Full audit detail, one entry per kept stream.
    streams: tuple[SalaryStream, ...] = ()
    #: Streams that recurred but were not counted, with the reason.
    rejected: tuple[tuple[float, str], ...] = ()

    @property
    def found(self) -> bool:
        return self.salary > 0

    def to_dict(self) -> dict:
        return {
            "salary": self.salary,
            "components": list(self.components),
            "last_salary_date": (
                self.last_salary_date.date().isoformat()
                if self.last_salary_date is not None else None
            ),
            "streams": [s.to_dict() for s in self.streams],
            "rejected": [{"amount": a, "reason": r} for a, r in self.rejected],
        }


# ---------------------------------------------------------------------------
# amount clustering
# ---------------------------------------------------------------------------

def cluster_amounts(amounts: pd.Series, tol: float, max_spread: float) -> pd.Series:
    """Group credits of "about the same size", as integer labels.

    Sorted ascending and cut wherever the step up to the next amount exceeds
    ``tol``, then any group still wider than ``max_spread`` end to end is cut
    again at its widest internal step, repeatedly.
    """
    order = amounts.sort_values()
    values = order.to_numpy(dtype=float)
    if len(values) == 0:
        return pd.Series(dtype=int, index=amounts.index)

    steps = np.diff(values) / values[:-1]
    bounds = [0, *(np.flatnonzero(steps > tol) + 1), len(values)]
    pending = [(lo, hi) for lo, hi in zip(bounds, bounds[1:])]

    groups: list[tuple[int, int]] = []
    while pending:
        lo, hi = pending.pop()
        if hi - lo <= 1 or values[hi - 1] / values[lo] - 1 <= max_spread:
            groups.append((lo, hi))
            continue
        inner = np.diff(values[lo:hi]) / values[lo:hi - 1]
        cut = lo + 1 + int(np.argmax(inner))
        pending += [(lo, cut), (cut, hi)]

    labels = np.empty(len(values), dtype=int)
    for label, (lo, hi) in enumerate(sorted(groups)):
        labels[lo:hi] = label
    return pd.Series(labels, index=order.index).reindex(amounts.index)


# ---------------------------------------------------------------------------
# stream construction
# ---------------------------------------------------------------------------

def _cycles(dates: pd.Series) -> np.ndarray:
    """Number each payment by the pay cycle it belongs to.

    The cycle is how many whole months have elapsed since the first payment,
    which is read off the stream's own cadence. That
    is what lets a payday sit anywhere in the month, including on the 31st:
    31 Dec, 31 Jan, 1 Mar, 30 Mar is four consecutive cycles here, where
    grouping by calendar month sees a February with no salary and a March with
    two.

    30.44 days is accurate enough that the arithmetic cannot drift a payment
    into the wrong cycle: a run of k months is within about 2.5 days of
    30.44k, against a rounding margin of 15.
    """
    if len(dates) == 0:
        return np.zeros(0, dtype=int)
    elapsed = (dates - dates.iloc[0]).dt.days.to_numpy(dtype=float)
    return np.rint(elapsed / DAYS_PER_MONTH).astype(int)


def _representatives(rows: pd.DataFrame) -> pd.DataFrame:
    """One payment per cycle: the one closest to where the cadence expects it.

    Used for the date checks only. The amount a cycle contributes is the sum of
    everything in it, so nothing is thrown away here.
    """
    first = rows["date"].iloc[0]
    expected = first + pd.to_timedelta(rows["cycle"] * DAYS_PER_MONTH, unit="D")
    scored = rows.assign(
        _off=(rows["date"] - expected).abs().dt.total_seconds()
    )
    return (
        scored.sort_values(["cycle", "_off", "date"])
        .groupby("cycle", as_index=False)
        .head(1)
        .drop(columns="_off")
        .sort_values("date")
    )


def build_stream(rows: pd.DataFrame, s, end: pd.Timestamp) -> tuple[Optional[SalaryStream], str]:
    """Test one amount cluster against the recurrence gates.

    Returns the stream, or ``None`` and the gate that rejected it.
    """
    rows = rows.sort_values("date").copy()
    rows["cycle"] = _cycles(rows["date"])

    # What one cycle is worth, and how many payments make it up. A stream is
    # judged on its typical cycle: cycles holding more payments than usual
    # carry a duplicate, cycles holding fewer were clipped by the start or end
    # of the statement, and neither should set the figure.
    per_cycle = rows.groupby("cycle")["amount"].agg(["sum", "size"])
    usual = int(per_cycle["size"].mode().iloc[0])
    typical = per_cycle.loc[per_cycle["size"] == usual, "sum"]

    if typical.empty:
        return None, "no cycle holds the usual number of payments"

    # A salary is paid a fixed, small number of times a cycle. Weekly trading
    # inflows also recur and are also stable in size, but 7 does not divide a
    # month, so they arrive 3, 4, then 5 times a cycle.
    if usual > s.SALARY_MAX_PER_CYCLE:
        return None, (
            f"paid {usual} times a cycle, over the {s.SALARY_MAX_PER_CYCLE} a "
            f"salary is paid"
        )
    regular = float((per_cycle["size"] == usual).mean())
    if regular < s.SALARY_CYCLE_CONSISTENCY:
        return None, (
            f"the number of payments per cycle is irregular - only "
            f"{regular:.0%} of cycles hold the usual {usual}"
        )

    reps = _representatives(rows)
    cycles = reps["cycle"].to_numpy(dtype=int)

    if len(cycles) < s.SALARY_MIN_MONTHS:
        return None, f"recurs in only {len(cycles)} cycle(s), needs {s.SALARY_MIN_MONTHS}"

    gaps = np.diff(cycles)
    if len(gaps) and gaps.max() > s.SALARY_MAX_MONTH_GAP:
        return None, f"a {int(gaps.max())}-month gap between payments"

    stale_after = s.SALARY_STALE_MONTHS * DAYS_PER_MONTH + s.SALARY_MAX_DAY_DRIFT
    silent = (end - reps["date"].iloc[-1]).days
    if silent > stale_after:
        return None, (
            f"last paid {silent} days before the statement ends, over the "
            f"{stale_after:.0f} allowed"
        )

    elapsed = np.diff(reps["date"].to_numpy()).astype("timedelta64[D]").astype(float)
    drift = float(np.abs(elapsed - gaps * DAYS_PER_MONTH).max()) if len(elapsed) else 0.0
    if drift > s.SALARY_MAX_DAY_DRIFT:
        return None, (
            f"payment dates drift {drift:.0f} days from a monthly cadence, over "
            f"the {s.SALARY_MAX_DAY_DRIFT:.0f} allowed"
        )

    spread = float(typical.max() / typical.min() - 1)
    if spread > s.SALARY_MAX_SPREAD:
        return None, f"cycle amounts vary by {spread:.0%}, over the {s.SALARY_MAX_SPREAD:.0%} allowed"

    span = int(cycles[-1] - cycles[0]) + 1
    return SalaryStream(
        amount=baseline(typical, s.SALARY_BASELINE_MODE),
        amounts=tuple(per_cycle["sum"].to_numpy(dtype=float)),
        dates=tuple(reps["date"]),
        months=tuple(reps["date"].dt.to_period("M").astype(str)),
        typical_day=int(np.median(reps["date"].dt.day.to_numpy(dtype=float))),
        per_cycle_payments=usual,
        spread=spread,
        max_interval_drift=drift,
        coverage=round(len(cycles) / span, 3),
    ), ""


def select_streams(
    streams: list[SalaryStream], s
) -> tuple[list[SalaryStream], list[tuple[float, str]]]:
    """Keep the concurrent streams; reject what is really one stream re-priced.

    One stream anchors the decision, and a second counts as separate income
    only if it was being paid *alongside* the anchor for at least
    ``SALARY_MIN_MONTHS`` months.

    The anchor is the most established stream: most months paid, then the most
    recent *month*, then the largest. Comparing the last month rather than the
    last date matters - two streams still running have the same last month and
    fall through to amount, where comparing timestamps would have made "paid on
    the 26th" beat "paid on the 5th" and anchored the whole decision on
    whichever income happens to land latest in the month. Recency outranks size
    so that a pay *cut* anchors on the current, smaller figure rather than the
    higher one the customer no longer earns.
    """
    if not streams:
        return [], []

    ranked = sorted(
        streams,
        key=lambda x: (len(x.months), x.months[-1], x.amount),
        reverse=True,
    )
    anchor, concurrent, rejected = ranked[0], [ranked[0]], []
    anchor_months = set(anchor.months)

    for stream in ranked[1:]:
        shared = len(anchor_months & set(stream.months))
        if shared < min(s.SALARY_MIN_MONTHS, len(anchor_months)):
            rejected.append((
                stream.amount,
                f"ran for {len(stream.months)} months but shared only {shared} "
                f"with the main stream - a replacement, not a second income"
            ))
        else:
            concurrent.append(stream)

    # The cap drops the SMALLEST streams. Applying it in anchor order would
    # discard whichever income the ranking happened to reach last, which on a
    # customer with four concurrent incomes meant keeping three small ones and
    # throwing away the main salary.
    concurrent.sort(key=lambda x: x.amount, reverse=True)
    kept = concurrent[:s.SALARY_MAX_STREAMS]
    rejected += [
        (stream.amount,
         f"beyond the {s.SALARY_MAX_STREAMS}-stream limit - "
         f"{len(concurrent)} concurrent streams found")
        for stream in concurrent[s.SALARY_MAX_STREAMS:]
    ]
    return kept, rejected


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def detect_salary_(df: pd.DataFrame, s) -> SalaryDetection:
    """Every recurring credit stream in a statement, and the salary they imply.
    """
    credits = df.loc[
        df["type"].eq("credit") &
        df["amount"].ge(s.SALARY_MIN_CREDIT) &
        df["category"].isin(["salary", "transfer"]),
        [c for c in ("date", "amount", "category") if c in df.columns],
    ].copy()

    if credits.empty:
        return SalaryDetection()

    credits["cluster"] = cluster_amounts(
        credits["amount"], s.SALARY_DIFF_TOL, s.SALARY_MAX_SPREAD
    )

    # Staleness is measured against the end of the statement
    end = df["date"].max()

    found, rejected = [], []
    for _, rows in credits.groupby("cluster", sort=False):
        stream, reason = build_stream(rows, s, end)
        if stream is not None:
            found.append(stream)
        elif len(rows) >= 2:        # a single credit is not worth reporting
            rejected.append((float(rows["amount"].min()), reason))

    kept, dropped = select_streams(found, s)
    if not kept:
        return SalaryDetection(rejected=tuple(rejected + dropped))

    paid = pd.concat([
        pd.Series(
            [a for a in stream.amounts][:len(stream.months)],
            index=pd.PeriodIndex(stream.months, freq="M"),
        )
        for stream in kept
    ])
    monthly = paid.groupby(level=0).sum().sort_index()

    return SalaryDetection(
        salary=float(sum(stream.amount for stream in kept)),
        components=tuple(stream.amount for stream in kept),
        last_salary_date=max(stream.last_date for stream in kept),
        monthly=monthly,
        streams=tuple(kept),
        rejected=tuple(rejected + dropped),
    )


# ===========================================================================
# Aggregation
# ===========================================================================

class Aggregator:
    """
    Fast and memory-efficient financial feature aggregation.
    Computes key metrics for underwriting decisions.
    """

    def __init__(self, df, params: OptionalParams):
        self.df = df
        self.params = params

        # Ensure key columns exist
        expected_cols = {"date", "amount", "category", "type", "monthyear","weekno","balance"}
        missing = expected_cols - set(self.df.columns)
        if missing:
            raise ValueError(f"Missing expected columns: {missing}")

        # Precompute masks for speed
        cat = df["category"]
        typ = df["type"]

        self.mask_transfer = cat.eq("transfer")
        self.all = ~cat.eq("others")

        self.mask_credit = typ.eq("credit")

        self.data = (
            df[cat.isin(['loan_repayment', 'betting','transfer'])] #transfer is included to ensure all months return
            .pivot_table(
                index='monthyear',
                columns='category',
                values='amount',
                aggfunc='sum',
                fill_value=0,
            )
        )

        if not self.data.get("betting", pd.Series()).empty:
            self.betting_amount = self.data.get("betting").max()
        else:
            self.betting_amount = 0

        # EOD balances (used for zeroing rate, then freed)
        eod_bal = df.groupby("date")["balance"].last().dropna()

        # Zeroing rate
        self.zeroing_rate = self._compute_zeroing_rate(eod_bal)

    @staticmethod
    def clamp(x, lo, hi):
        """Clamp value to range."""
        return np.clip(x, lo, hi)

    def _compute_zeroing_rate(self, eod_bal):
        """Calculate percentage of days account balance hit zero."""
        if len(eod_bal) == 0:
            return 1.0

        inflow = (
            self.df.loc[self.mask_credit & self.mask_transfer]
            .groupby("date")["amount"]
            .sum()
        )

        common = eod_bal.index.intersection(inflow.index)

        median_inflow = (
            np.nanmedian(inflow.loc[common].values) if len(common) else 0
        )

        threshold = self.params.ZEROING_BASE

        return float(np.mean(eod_bal.values < threshold))

    def _aggregate_period(self, mask, index_col):
        """Aggregate amounts by period (week or month)."""
        summary = (
            self.df[mask]
            .pivot_table(
                index=index_col,
                columns="type",
                values="amount",
                aggfunc="sum",
                fill_value=0,
            )
        )

        if summary.empty:
            return np.zeros(0), np.zeros(0)

        net = summary.get("credit", 0) - summary.get("debit", 0)
        gross = summary.get("credit", 0)

        return net, gross

    def weekly_aggregate(self, repayment):
        """Calculate metrics for non-salaried customers (weekly patterns)."""
        net, gross = self._aggregate_period(self.mask_transfer, "weekno")

        if len(net) == 0:
            return {}

        # Clamp outliers to 10-90 percentile
        p10, p90 = np.nanpercentile(net, [10, 90])
        base_net = np.nanmedian(self.clamp(net, p10, p90))
        gross_med = np.nanmedian(gross)

        mean_net = np.nanmean(net)
        cv = np.nanstd(net) / abs(mean_net) if abs(mean_net) > 0 else 1
        vol_penalty = self.clamp(cv, 0, 2)

        monthly_inflow = gross_med * 4

        di = monthly_inflow*self.params.INFLOW_MARGIN

        # Fit regression on net inflow trend only when series is long enough.
        series_length = len(net)
        if series_length < self.params.MIN_WEEKS_FOR_SLOPE:
            slope = -1
        else:
            time_t = np.arange(series_length)
            slope = np.polyfit(time_t, net, 1)[0]

        # 25th percentile of end-of-week balances
        bal_floor = np.nanpercentile(
            self.df.groupby("weekno")["balance"].last().values,
            25
        )

        repayment = repayment.iloc[-1] if len(repayment) >= 1 else 0

        return {
            "net_to_gross": base_net / gross_med if gross_med else 0,
            "inflow_median": gross_med,
            "base_net": base_net,
            "cv_net": vol_penalty,
            "persistence": float(np.mean(net >= 0)),
            "zeroing_rate": self.zeroing_rate,
            "disposable_income": self.params.REPAYMENT_FRACTION_NON_SALARIED * di,
            "slope": slope,
            "betting_amount":self.betting_amount,
            "balance_floor": bal_floor,
            "salary": None,
            "customer_type": "self_employed",
            "existing_dtir": repayment/(monthly_inflow) if monthly_inflow !=0 else 1,
            "recency":None,
        }

    def monthly_aggregate(self, detection: SalaryDetection, repayment):
        """Calculate metrics for salaried customers (monthly patterns)."""
        net, gross = self._aggregate_period(self.all, "monthyear")

        if len(net) == 0:
            return {}

        baseline_salary = detection.salary
        months_paid = int(len(detection.monthly))
        last_salary_date = detection.last_salary_date

        # Loan repayment analysis (last 1 month)
        repayment = repayment.iloc[-1] if len(repayment) >= 1 else 0
        dtir = repayment / baseline_salary if baseline_salary else 0

        base_net = np.nanmedian(net)
        gross_med = np.nanmedian(gross)

        eom_bal = self.df.groupby("monthyear")["balance"].last()

        reference_date = self.df["date"].max()
        cutoff_date = reference_date - pd.Timedelta(days=self.params.SALARY_RECENCY_DAYS)
        recency = bool(pd.notna(last_salary_date) and last_salary_date >= cutoff_date)

        return {
            "net_to_gross": base_net / gross_med if gross_med else 0,
            "inflow_median": gross_med,
            "base_net": base_net,
            "cv_net": None,
            "persistence": float(months_paid / len(gross)) if len(gross) > 0 else 0,
            "zeroing_rate": self.zeroing_rate,
            "disposable_income": max(
                baseline_salary * (self.params.REPAYMENT_FRACTION_SALARIED - dtir),
                0
            ),
            "slope": None,
            "betting_amount": self.betting_amount,
            "balance_floor": np.nanpercentile(eom_bal.values, 25),
            "salary": baseline_salary,
            "customer_type": "employed",
            "existing_dtir": dtir,
            "recency": recency,
        }

    # ------------------------------------------------------ salary detection
    def detect_salary(self) -> SalaryDetection:
        """Every recurring credit stream, the salary they imply, and the audit.

        Returns ``salary``, ``components`` (one figure per stream) and
        ``last_salary_date``, plus ``streams`` and ``rejected`` for validation.
        """

        detection = detect_salary_(self.df, self.params)

        if detection.salary > self.params.income_param:
            return detection

        labelled = self.df[self.df["category"].eq("salary")]
        if labelled.empty:
            return detection

        monthly = labelled.groupby("monthyear")["amount"].sum().sort_index()

        # SalaryDetection is frozen, so a new one is built rather than mutated.
        return replace(
            detection,
            salary=baseline(monthly, self.params.SALARY_BASELINE_MODE),
            monthly=monthly,
            last_salary_date=labelled["date"].max(),
        )

    def compute(self):
        """Entry point: select aggregation method based on salary presence."""

        repayment = self.data.get('loan_repayment', pd.Series(dtype=float))

        detection = self.detect_salary()

        if detection.salary >= self.params.income_param:
            result = self.monthly_aggregate(detection, repayment)
        else:
            result = self.weekly_aggregate(repayment)

        self.df = None
        self.mask_transfer = None
        self.mask_betting = None
        self.all = None
        self.mask_credit = None
        return result