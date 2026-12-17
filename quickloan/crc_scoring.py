"""25-point CRC bureau sub-score (5 components)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from itertools import chain
from typing import Any, Iterable, Optional
import math
from .optional import OptionalParams, get_optional_params
from .crc_extraction import CRCData, Facility, grid_is_clean, parse_crc, REPORT_HIT

DELINQUENCY = "Current Delinquency"
TRACK_RECORD = "Payment Track Record"
HISTORY_DEPTH = "Credit History Depth"
STACKING = "Credit Stacking"
HUNGER = "Credit Hunger"

# --------------------------------------------------------------------------- band helpers
def score_from_bands(value: float, bands: Iterable[tuple[float, int]], default: int, higher_is_better:bool=False) -> int:
    """    higher_is_better=True  -> bands high->low, match on value >= threshold
    higher_is_better=False -> bands low->high, match on value <= threshold
    ``None``/NaN never matches (scores 0).
    """
    if value is None or (isinstance(value, float) and math.isnan(value)):
            return 0.0
    
    for threshold, score in bands:
        if (value >= threshold) if higher_is_better else (value <= threshold):
            return score
    return default

def dpd_bucket(worst_dpd: int, bucket_limits: tuple[int, ...]) -> int:
    """Column index of the worst-DPD bucket: 0 = 1-30, 1 = 31-90, 2 = over 90 (defaults)."""
    for i, upper in enumerate(bucket_limits):
        if worst_dpd <= upper:
            return i
    return len(bucket_limits)

def delinquency_matrix_score(share: float, worst_dpd: int,
                             share_bands: tuple[tuple[float, tuple[int, ...]], ...],
                             bucket_limits: tuple[int, ...]) -> int:
    """Look up (share of delinquent loans) x (worst DPD bucket); first share band wins."""
    col = dpd_bucket(worst_dpd, bucket_limits)
    for max_share, row in share_bands:
        if share <= max_share:
            return row[col]
    return share_bands[-1][1][col]


def bucket_label(worst_dpd: int, bucket_limits: tuple[int, ...]) -> str:
    col = dpd_bucket(worst_dpd, bucket_limits)
    lower = 1 if col == 0 else bucket_limits[col - 1] + 1
    return f"over {bucket_limits[-1]} days" if col == len(bucket_limits) else f"{lower}-{bucket_limits[col]} days"

def band_label(value: float, bands: tuple[tuple[float, int], ...]) -> str:
    for upper, _ in bands:
        if value <= upper:
            return f"<= {upper}"
    return f"> {bands[-1][0]}"


# --------------------------------------------------------------------------- facility rules
class CRCChecks:
    def __init__(self, params: OptionalParams):
        self.p = params

    def is_active(self, f: Facility) -> bool:
        if f.is_closed:
            return False
        if f.current_balance > 0 or f.amount_overdue > 0:
            return True
        if f.reported_age_days is None:
            return f.date_reported is not None
        return f.reported_age_days <= self.p.active_report_months * 30

    def is_serious_derogatory(self, f: Facility) -> bool:
        if f.amount_overdue < self.p.derog_min_overdue:
            return False
        classes = self.p.derog_classifications
        adverse = (any(c in f.classification or c in f.reason for c in classes)
                   or f.is_written_off
                   or f.current_dpd >= self.p.derog_dpd)
        if not adverse:
            return False
        return f.reported_age_days is None or f.reported_age_days <= self.p.derog_report_months * 30


# --------------------------------------------------------------------------- result models
@dataclass(slots=True)
class Component:
    name: str
    score: int
    max_score: int
    detail: str

    @property
    def percentage(self) -> float:
        """
        Percentage score achieved for this component.
        """
        
        if self.max_score == 0:
            return 0.0

        return self.score / self.max_score * 100


@dataclass(slots=True)
class BureauScoreResult:
    total_score: int
    grade: str
    has_record: bool
    offer_restricted: bool
    components: list[Component]
    as_of: date
    report_status: str = REPORT_HIT  # crc_extraction.REPORT_* classification

    @property
    def max_score(self) -> int:
        return sum(c.max_score for c in self.components)

    def component(self, name: str) -> Optional[Component]:
        return next((c for c in self.components if c.name == name), None)

    def to_dict(self) -> dict:
        return {
            "total_score": self.total_score,
            "grade": self.grade,
            "has_record": self.has_record,
            "offer_restricted": self.offer_restricted,
            "report_status": self.report_status,
            "as_of": self.as_of.isoformat(),
            "components": [
                {"name": c.name, "score": c.score, "max_score": c.max_score,
                 "score(%)": c.percentage, "detail": c.detail}
                for c in self.components
            ],
        }


@dataclass(slots=True)
class DelinquencyProfile:
    """Loans in the look-back window and how many of them were ever late."""
    total_loans: int = 0
    delinquent_loans: int = 0
    worst_dpd: int = 0

    @property
    def share(self) -> float:
        return self.delinquent_loans / self.total_loans if self.total_loans else 0.0


@dataclass(slots=True)
class ScoreCache:
    """
    Holds all preprocessed values required during scoring.
    """

    active_facilities: list[Facility]
    serious_derogs: list[Facility]
    clean_closed_facilities: list[Facility]

    total_grid_months: int
    clean_grid_months: int

    worst_active_dpd: int

    active_count: int
    deduped_active_count: int
    closed_clean_count: int


# --------------------------------------------------------------------------- scorer
class CRCBureauScorer:
    """Computes the 25-point CRC bureau sub-score in a single facility pass."""

    def __init__(self, data: CRCData, params: OptionalParams | None = None):
        self.data = data
        self.p = params or get_optional_params()
        self.checks = CRCChecks(self.p)

        # ---------------------------------------------------------
        # Cached collections
        # ---------------------------------------------------------

        self.cache = ScoreCache(
            active_facilities=[],
            serious_derogs=[],
            clean_closed_facilities=[],
            total_grid_months=0,
            clean_grid_months=0,
            worst_active_dpd=0,
            active_count=0,
            deduped_active_count=0,
            closed_clean_count=0,
        )

        # Precompute everything once
        self._preprocess()

    def _preprocess(self) -> None:
        active_keys: set[tuple[str, int, str]] = set()
        cache = self.cache

        for facility in chain(
            self.data.facilities,
            self.data.closed_facilities,
        ):

            # Payment Grid
            for cell in facility.payment_grid:

                verdict = grid_is_clean(cell)

                if verdict is None: # dont count
                    continue

                cache.total_grid_months += 1

                if verdict:
                    cache.clean_grid_months += 1

                        # Compute once

            is_active = self.checks.is_active(facility)

            is_derog = (
                is_active
                and self.checks.is_serious_derogatory(facility)
            )

            # Active
            if is_active:

                cache.active_facilities.append(facility)

                cache.active_count += 1

                cache.worst_active_dpd = max(
                    cache.worst_active_dpd,
                    facility.current_dpd,
                )

                if is_derog:
                    cache.serious_derogs.append(facility)

                active_keys.add(
                    (
                        facility.institution.upper(),
                        round(facility.sanctioned_amount),
                        facility.date_opened.isoformat()
                        if facility.date_opened
                        else "",
                    )
                )

            # Closed
            
            elif (
                facility.is_closed
                and facility.max_dpd < self.p.clean_closed_dpd
                and not facility.is_written_off
                and not facility.legal_action
            ):

                cache.clean_closed_facilities.append(facility)

        cache.closed_clean_count = len(
            cache.clean_closed_facilities
        )

        cache.deduped_active_count = len(active_keys)

    def _payment_clean_rate(self) -> float:

        cache = self.cache
        if cache.total_grid_months == 0:
            return 0.0

        return (
            cache.clean_grid_months
            / cache.total_grid_months
            * 100
        )

    def _file_age_years(
        self,
        as_of: date,
    ) -> float:

        if self.data.file_first_reported is None:
            return 0.0

        return (
            (as_of - self.data.file_first_reported).days
            / 365.25
        )

    
    def _grade(self, total: int) -> str:
        if total >= self.p.grade_good_min:
            return "Good"
        if total >= self.p.grade_average_min:
            return "Average"
        return "Poor"

    # ---- components --------------------------------------------------------
    # Component 1 - Current Delinquency (max 10)
    def _loan_in_window(self, f: Facility, as_of: date) -> bool:
        """Open facilities (CreditFacilityHistory24) are in the window by definition;
        closed ones count if last reported (else opened) within the window."""
        if not f.is_closed:
            return True
        ref = f.date_reported or f.date_opened
        if ref is None:
            return False
        return (as_of - ref).days <= self.p.delinquency_window_months * 30.44

    @staticmethod
    def _loan_worst_dpd(f: Facility) -> int:
        """Worst DPD on the loan; a non-numeric bad grid code (e.g. 'D') counts as 1 day."""
        if f.max_dpd > 0:
            return f.max_dpd
        return 1 if any(grid_is_clean(c) is False for c in f.payment_grid) else 0

    def _delinquency_profile(self, as_of: date) -> DelinquencyProfile:
        """One entry per distinct loan, keeping its worst DPD. Duplicates are matched
        on lender + account number, or lender + amount + open date when there is no
        account number."""
        worst_by_loan: dict[tuple, int] = {}
        for f in chain(self.data.facilities, self.data.closed_facilities):
            if not self._loan_in_window(f, as_of):
                continue
            inst = f.institution.upper()
            key = ((inst, f.account_number) if f.account_number else
                   (inst, round(f.sanctioned_amount),
                    f.date_opened.isoformat() if f.date_opened else "", f.is_closed))
            worst_by_loan[key] = max(worst_by_loan.get(key, 0), self._loan_worst_dpd(f))

        late = [d for d in worst_by_loan.values() if d > 0]
        return DelinquencyProfile(total_loans=len(worst_by_loan),
                                  delinquent_loans=len(late),
                                  worst_dpd=max(late, default=0))

    def score_current_delinquency(self, as_of: date | None = None) -> Component:
        p = self.p
        as_of = as_of or date.today()

        prof = self._delinquency_profile(as_of)
        window = f"{p.delinquency_window_months} months"
        if prof.delinquent_loans == 0:
            return Component(DELINQUENCY, p.max_delinquency, p.max_delinquency,
                             f"No delinquent loans in the last {window} ({prof.total_loans} loans).")

        score = delinquency_matrix_score(prof.share, prof.worst_dpd,
                                         p.delinquency_share_bands, p.delinquency_dpd_buckets)
        return Component(
            DELINQUENCY, min(score, p.max_delinquency), p.max_delinquency,
            f"{prof.delinquent_loans}/{prof.total_loans} loans delinquent in the last {window} "
            f"({prof.share:.0%}); worst {prof.worst_dpd} DPD "
            f"({bucket_label(prof.worst_dpd, p.delinquency_dpd_buckets)})",
        )

    # Component 2 — Payment Track Record (max 6)
    def score_payment_track_record(self) -> Component:

        cache = self.cache

        # No payment grid anywhere -> neutral score
        if cache.total_grid_months == 0:

            return Component(
                TRACK_RECORD,
                self.p.track_no_grid_neutral,
                self.p.max_track_record,
                "No payment grid available.",
            )

        rate = self._payment_clean_rate()

        score = score_from_bands(
            rate,
            self.p.track_bands,
            self.p.track_below_min,
            higher_is_better=True
        )

        detail = (
            f"{cache.clean_grid_months}/{cache.total_grid_months} "
            f"months OK ({rate:.1f}% clean)"
        )

        # Thin-file guard: too few months of history cannot earn the top band
        if (
            cache.total_grid_months < self.p.track_thin_file_months
            and score > self.p.track_thin_file_cap
        ):

            score = self.p.track_thin_file_cap

            detail += (
                f"; thin file "
                f"(<{self.p.track_thin_file_months} months) "
                f"capped at {self.p.track_thin_file_cap}"
            )

        return Component(
            TRACK_RECORD,
            score,
            self.p.max_track_record,
            detail,
        )
    
    # Component 3 — Credit History Depth (max 4)
    def score_credit_history_depth(
        self,
        as_of: date,
    ) -> Component:

        if not self.data.has_record:

            return Component(
                HISTORY_DEPTH,
                self.p.depth_limited,
                self.p.max_history_depth,
                "No bureau record.",
            )

        age_years = self._file_age_years(as_of)

        clean_closed = self.cache.closed_clean_count

        if (
            age_years >= self.p.depth_full_years
            and clean_closed >= self.p.depth_full_clean_closed
        ):

            score = self.p.max_history_depth

        elif (
            age_years >= self.p.depth_mid_years
            and clean_closed >= self.p.depth_mid_clean_closed
        ):

            # mid tier defaults to 3 if OptionalParams doesn't define it
            score = self.p.depth_mid

        else:

            score = self.p.depth_limited

        return Component(
            HISTORY_DEPTH,
            score,
            self.p.max_history_depth,
            (
                f"File age {age_years:.1f}y, "
                f"{clean_closed} clean closed facilities"
            ),
        )
    
    # Component 4 — Credit Stacking (max 3)
    def score_credit_stacking(self) -> Component:

        n = self.cache.deduped_active_count

        score = score_from_bands(
            n,
            self.p.stacking_bands,
            self.p.stacking_above_max,
        )

        return Component(
            STACKING,
            score,
            self.p.max_stacking,
            (
                f"{n} active facilities "
                f"({band_label(n, self.p.stacking_bands)})"
            ),
        )
    
    # Component 5 — Credit Hunger (max 2)
    def score_credit_hunger(self) -> Component:

        n = self.data.enquiries_recent

        score = score_from_bands(
            n,
            self.p.hunger_bands,
            self.p.hunger_above_max,
        )

        return Component(
            HUNGER,
            score,
            self.p.max_hunger,
            (
                f"{n} enquiries in last "
                f"{self.p.hunger_lookback_months} months "
                f"({band_label(n, self.p.hunger_bands)})"
            ),
        )
    
    # No-record neutral profile
    def _neutral_result(
        self,
        as_of: date,
    ) -> BureauScoreResult:

        p = self.p

        components = [
            Component(
                DELINQUENCY,
                p.neutral_delinquency,
                p.max_delinquency,
                "No CRC record -> neutral.",
            ),
            Component(
                TRACK_RECORD,
                p.neutral_track_record,
                p.max_track_record,
                "No CRC record -> neutral.",
            ),
            Component(
                HISTORY_DEPTH,
                p.neutral_history_depth,
                p.max_history_depth,
                "No CRC record -> neutral.",
            ),
            Component(
                STACKING,
                p.neutral_stacking,
                p.max_stacking,
                "No CRC record -> neutral.",
            ),
            Component(
                HUNGER,
                p.neutral_hunger,
                p.max_hunger,
                "No CRC record -> neutral.",
            ),
        ]

        total = sum(c.score for c in components)

        return BureauScoreResult(
            total_score=total,
            grade=self._grade(total),
            has_record=False,
            offer_restricted=False,
            components=components,
            as_of=as_of,
            report_status=self.data.status,
        )
    
    # Assembly
    def score(
        self,
        as_of: date | None = None,
    ) -> BureauScoreResult:
        """
        Runs all five components and assembles the final result.
        """

        as_of = as_of or date.today()

        if not self.data.has_record:
            return self._neutral_result(as_of)

        components = [
            self.score_current_delinquency(as_of),
            self.score_payment_track_record(),
            self.score_credit_history_depth(as_of),
            self.score_credit_stacking(),
            self.score_credit_hunger(),
        ]

        total = sum(c.score for c in components)

        # offers no longer restricted - Leaving it as False to maintain the shape
        offer_restricted = False #bool(self.cache.serious_derogs)

        return BureauScoreResult(
            total_score=total,
            grade=self._grade(total),
            has_record=True,
            offer_restricted=offer_restricted,
            components=components,
            as_of=as_of,
            report_status=self.data.status,
        )


# Convenience entry points
def score_crc_data(
    data: CRCData,
    params: OptionalParams | None = None,
    as_of: date | None = None,
) -> BureauScoreResult:
    """
    Score an already-extracted CRCData object.
    """

    return CRCBureauScorer(data, params).score(as_of)

def score_crc_report(
    raw: Any,
    params: OptionalParams | None = None,
    as_of: date | None = None,
) -> BureauScoreResult:

    json_data = parse_crc(raw)

    if not isinstance(json_data, CRCData):
        return json_data  # propagate error dict

    return score_crc_data(json_data, params, as_of)