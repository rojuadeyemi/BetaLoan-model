"""ExtraCash / BNPL decision console.

Two stages:
    1. Pre-qualification - KYC, device, location, tier, CRC report.
         not qualified -> show the reasons and stop. Nothing is scored.
         qualified     -> the bureau score is carried forward.
    2. Scoring - bank statement and repayment history, then Extra Cash
       pricing, the BNPL credit limits and an item quote.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import traceback
from datetime import date
from typing import Any, Mapping, Optional

import pandas as pd
import streamlit as st

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("quickloan.log", mode="a")],
)
logger = logging.getLogger(__name__)

st.set_page_config(page_title="ExtraCash & BNPL Decisioning", page_icon="₦", layout="wide")

# ----------------------------------------------------------------- engine import

from quickloan.loan_decision_engine_plus_bnpl import QuickLoan
from quickloan.optional import OptionalParams
from quickloan.pre_qualifier import PreQualifier
from quickloan.bnpl_quote import BNPLQUOTE, BNPLError
from pdf_report import generate_report
from email_service import send_report

DASH = "—"
QUALIFIED = "qualified"
NOT_ELIGIBLE = {"ineligible", "decline", "not_qualified"}

#: Offered in the sidebar's risk-band picker, on top of whatever the params
#: already hold. Edit here if the scorecard ever emits a band outside A-E.
ALL_RISK_BANDS = ["A", "B", "C", "D", "E"]


@st.cache_resource
def get_params():
    return OptionalParams()


# -------------------------------------------------------------------- formatting

def _num(v: Any) -> float | None:
    """Coerce to a finite float, or None if missing / non-numeric / NaN / inf."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def naira(v: Any) -> str:
    f = _num(v)
    return DASH if f is None else f"₦{f:,.0f}"


def pct(v: Any) -> str:
    f = _num(v)
    return DASH if f is None else f"{f:.1%}"


def number(v: Any, decimals: int = 2) -> str:
    f = _num(v)
    if f is None:
        return DASH
    return f"{f:,.0f}" if f.is_integer() else f"{f:,.{decimals}f}"


def integer(v: Any) -> str:
    f = _num(v)
    return DASH if f is None else f"{round(f):,}"


def text(v: Any) -> str:
    return DASH if v in (None, "") else str(v).replace("_", " ").capitalize()


def _cell(v: Any) -> str:
    """Render one reason field as text (keeps st.dataframe Arrow-safe)."""
    if v is None:
        return DASH
    if isinstance(v, float):
        return number(v, decimals=4)
    if isinstance(v, (dict, list, tuple)):
        return json.dumps(v, default=str)
    return str(v)


def reasons_frame(reasons: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(reasons)
    df.columns = [str(c).replace("_", " ").capitalize() for c in df.columns]
    return df.map(_cell).fillna(DASH)


def show_reasons(reasons: list[dict], status: Any,
                 heading: str = "Ineligibility reasons") -> None:
    st.subheader(heading)
    if reasons:
        st.dataframe(reasons_frame(reasons), width="stretch", hide_index=True)
    elif _is_ineligible(status):
        st.caption("The engine returned an ineligible status without any reasons.")
    else:
        st.caption("None — the applicant passed all eligibility checks.")


def _is_ineligible(status: Any) -> bool:
    return isinstance(status, str) and status.strip().lower() in NOT_ELIGIBLE


def lookup_tenor(offers: Mapping | None, tenor: Any) -> Any:
    """Tenor keys may be int or str depending on serialisation; try both."""
    if not offers:
        return None
    for key in (tenor, str(tenor)):
        if key in offers:
            return offers[key]
    try:
        return offers.get(int(tenor))
    except (TypeError, ValueError):
        return None


def tenor_sort_key(t: Any) -> tuple[int, Any]:
    try:
        return (0, int(t))
    except (TypeError, ValueError):
        return (1, str(t))


def status_banner(status: Any) -> None:
    if status is None:
        st.warning("**Status: Unavailable** — the engine returned no status.")
    elif _is_ineligible(status):
        st.error("**Status: Ineligible**")
    else:
        st.success(f"**Status: {text(status)}**")


def schedule_rows(terms: Mapping) -> list[dict]:
    """One asset's tenors as editor rows, percentages for human eyes."""
    rows = []
    for tenor, v in terms.items():
        try:
            months = int(tenor)
        except (TypeError, ValueError):
            continue
        rows.append({
            "Tenor": months,
            "Down payment %": float(v.get("down_payment") or 0.0) * 100,
            "Tenor fee %": float(v.get("tenor_fee") or 0.0) * 100,
        })
    return sorted(rows, key=lambda r: r["Tenor"])


def schedule_from_rows(records: list[dict]) -> tuple[dict, list[str]]:
    """Editor rows back to ``{"3": {"down_payment": .15, "tenor_fee": .1}}``.

    Returns the terms and any complaints. Rows are validated rather than
    trusted: ``num_rows="dynamic"`` adds blank rows, a tenor can be typed
    twice, and a down payment over 100% makes the required deposit exceed the
    marked-up price - which the quote would turn into a negative loan.
    """
    terms: dict[str, dict] = {}
    problems: list[str] = []
    for row in records:
        raw = row.get("Tenor")
        if raw is None or (isinstance(raw, float) and math.isnan(raw)):
            continue                                   # a blank row being added
        try:
            months = int(raw)
        except (TypeError, ValueError):
            problems.append(f"Tenor {raw!r} is not a whole number of months.")
            continue
        if months <= 0:
            problems.append(f"Tenor {months} must be above zero.")
            continue
        key = str(months)
        if key in terms:
            problems.append(f"Tenor {months} is listed twice; the last one wins.")
        down = _num(row.get("Down payment %")) or 0.0
        fee = _num(row.get("Tenor fee %")) or 0.0
        if not 0 <= down <= 100:
            problems.append(f"Tenor {months}: down payment {down:g}% is outside 0-100%.")
            down = min(max(down, 0.0), 100.0)
        if fee < 0:
            problems.append(f"Tenor {months}: tenor fee cannot be negative.")
            fee = 0.0
        terms[key] = {"down_payment": down / 100, "tenor_fee": fee / 100}
    return terms, problems


def split_decision(decision: Mapping) -> tuple[dict, dict]:
    """Accept either the nested ``{extra_cash, bnpl}`` shape or a flat decision.
    """
    if "extra_cash" in decision or "bnpl" in decision:
        return dict(decision.get("extra_cash") or {}), dict(decision.get("bnpl") or {})
    # Falling off the end returns None, and `extra, bnpl = None` raises
    # "cannot unpack non-iterable NoneType" on any engine that returns one
    # flat decision dict.
    return dict(decision), {}


#: Session keys that survive "Start over": the pristine parameter values and
#: the configuration widgets. Clearing them would reseed the defaults from the
#: params the widgets have already written to.
#: "Start over" clears the applicant, not the configuration. Matched by
#: prefix because the schedule editor's keys are per-asset and so not known
#: in advance.
KEEP_PREFIX = "cfg_"


def clear_state(prefix: str = "") -> None:
    for key in [k for k in st.session_state
                if k.startswith(prefix) and not k.startswith(KEEP_PREFIX)]:
        del st.session_state[key]


# ---------------------------------------------------------------------- reports

def deliver_report(result: Mapping, applicant_info: dict, stage: str,
                   filename: str) -> None:
    """Generate and email the PDF once per distinct result.

    Streamlit reruns the whole script on every widget interaction, so the work
    is cached against a hash of the result itself - not against a fixed key.
    A fixed key would serve the first applicant's PDF to the second one if a
    second decision were ever produced without clearing the session.
    """
    digest = hashlib.sha256(
        json.dumps(result, sort_keys=True, default=str).encode()
    ).hexdigest()[:16]
    cache_key = f"{stage}:{digest}"

    reports = st.session_state.setdefault("reports", {})
    if cache_key not in reports:
        entry = {"pdf": None, "error": None, "sent": False}
        with st.spinner("Generating report…"):
            reasons = list(result.get("ineligibility_reasons") or [])
            body = {k: v for k, v in result.items() if k != "ineligibility_reasons"}
            try:
                entry["pdf"] = generate_report(body, reasons, applicant_info)
            except Exception as exc:  # noqa: BLE001
                logger.error("Report error: %s", exc, exc_info=True)
                entry["error"] = f"Could not generate the PDF: {exc}"
        # Emailed only if the PDF exists, and reported separately: a send that
        # fails should still leave the document downloadable.
        if entry["pdf"] is not None:
            with st.spinner("Sending email…"):
                try:
                    send_report(entry["pdf"])
                    entry["sent"] = True
                except Exception as exc:  # noqa: BLE001
                    logger.error("Email error: %s", exc, exc_info=True)
                    entry["error"] = f"Could not send the email: {exc}"
        reports[cache_key] = entry

    entry = reports[cache_key]
    st.divider()
    if entry["error"]:
        st.warning(entry["error"])
    elif entry["sent"]:
        st.success("Eligibility report emailed successfully.")
    if entry["pdf"] is not None:
        st.download_button("Download PDF report", entry["pdf"], file_name=filename,
                           mime="application/pdf", key=f"dl_{cache_key}")


# ------------------------------------------------------------------ input widgets

def json_input(label: str, key: str) -> tuple[Any, Optional[str]]:
    """Upload-or-paste JSON. Returns (parsed or None, error message or None)."""
    source = st.radio(label, ["Upload file", "Paste JSON"], horizontal=True, key=f"{key}_src")
    if source == "Upload file":
        f = st.file_uploader("Statement file", type=["json", "txt"], key=f"{key}_file")
        raw = f.getvalue().decode("utf-8-sig") if f else ""
    else:
        raw = st.text_area("Paste statement here", height=220, key=f"{key}_text")
    if not raw.strip():
        return None, None
    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        return None, "Invalid statement JSON."


def crc_input() -> tuple[Any, Optional[str]]:
    """CRC report as JSON, a pre-computed score, or 'no bureau record'."""
    p = get_params()
    source = st.radio(
        "CRC bureau report",
        ["Upload file", "Paste JSON", "Enter score", "No bureau record"],
        horizontal=True, key="crc_src",
    )
    if source == "Enter score":
        return st.number_input(
            "Bureau score", 0.0, float(getattr(p, "bureau_max_score", 25.0)),
            13.0, 1.0, key="crc_score",
        ), None
    if source == "No bureau record":
        st.caption("Scored as a CRC no-hit (neutral bureau profile).")
        return {"ConsumerNoHitResponse": {}}, None
    if source == "Upload file":
        f = st.file_uploader("CRC report file", type=["json", "txt"], key="crc_file")
        raw = f.getvalue().decode("utf-8-sig") if f else ""
    else:
        raw = st.text_area("Paste CRC report here", height=220, key="crc_text")
    # Raw text is passed through: the CRC parser handles double-encoded JSON.
    return (raw.strip() or None), None


# ------------------------------------------------------------------ engine calls

def run_prequalification(dob: date, device: str, location: str, tier: int,
                         crc_report: Any) -> dict:
    """Stage 1. Returns the unified result dict."""
    return PreQualifier(
        date_of_birth=dob.strftime("%d-%m-%Y"),
        user_agent_str=f"Mozilla/5.0 ({device})",
        location=location,
        tier=int(tier),
        crc_report=crc_report,
        params=get_params(),
    ).is_qualified()


def run_decision(statement_data: Any, credit_score: Any, on_time: int, late: int,
                 due_date: int, current_balance: Optional[float]) -> dict:
    """Stage 2. ``credit_score`` comes from stage 1.

    Keyword arguments only: passing positionally is how a reordered or removed
    parameter becomes a silent mis-assignment instead of a TypeError naming it.
    """
    return QuickLoan(
        statement_data=statement_data,
        credit_score=credit_score,
        on_time_repayment=int(on_time),
        late_repayment=int(late),
        due_date_repayment=int(due_date),
        current_balance=current_balance if current_balance and current_balance > 0 else None,
        params=get_params(),
    ).get_decision()


# --------------------------------------------------------------------- the page

st.title("Loan Applicant Profile")

st.sidebar.title("Configuration")
self_employed_enabled = st.sidebar.checkbox(
    "Allow self-employed for BNPL", value=False,
    help="Sets BNPL_SELF_EMPLOYED_ENABLED on the engine parameters.",
)
# get_params() is cached as a resource, so the toggle has to be written onto
# the live object rather than a fresh one per rerun.
params = get_params()
params.BNPL_SELF_EMPLOYED_ENABLED = self_employed_enabled

# BNPL eligibility, editable for testing.
#
# The pristine values are captured once, because the widgets write their
# selection back onto the cached params object: recomputing `default` from
# params each rerun would make the widget its own input, and a widget whose
# default changes is rebuilt with a new identity and loses what was selected.
# Explicit keys give them stable identity; session state owns the value after
# the first render.
if "cfg_defaults" not in st.session_state:
    st.session_state["cfg_defaults"] = {
        "bands": [str(b) for b in (params.BNPL_RISK_BAND or [])],
        "tenors": [int(t) for t in (params.BNPL_TENOR_LIST or []) if str(t).isdigit()],
        "fee_pct": float(params.BNPL_PROCESSING_FEE or 0.0) * 100,
    }
_defaults = st.session_state["cfg_defaults"]

band_options = sorted(set(ALL_RISK_BANDS) | set(_defaults["bands"]))
risk_bands = st.sidebar.multiselect(
    "Eligible risk bands", band_options, default=_defaults["bands"], key="cfg_bands",
    help="BNPL_RISK_BAND. Empty declines every applicant with "
         "INELIGIBLE_RISK_BAND.",
)
params.BNPL_RISK_BAND = list(risk_bands)

# ITEM_SCHEDULE, edited one asset at a time: a sidebar is too narrow for four
# assets times seven tenors, and the session copy means switching assets does
# not lose edits made to the previous one.
if "cfg_schedule" not in st.session_state:
    st.session_state["cfg_schedule"] = {
        str(asset): {str(t): dict(v) for t, v in (terms or {}).items()}
        for asset, terms in (params.ITEM_SCHEDULE or {}).items()
    }
schedule: dict = st.session_state["cfg_schedule"]

with st.sidebar.expander("Item schedule", expanded=False):
    if not schedule:
        st.caption("No assets configured.")
    else:
        asset_key = st.selectbox(
            "Asset", sorted(schedule), key="cfg_asset",
            format_func=lambda a: a.replace("_", " ").title(),
        )
        edited = st.data_editor(
            pd.DataFrame(schedule_rows(schedule[asset_key])),
            num_rows="dynamic", hide_index=True, key=f"cfg_sched_{asset_key}",
            column_config={
                "Tenor": st.column_config.NumberColumn("Months", min_value=1,
                                                       max_value=120, step=1),
                "Down payment %": st.column_config.NumberColumn(
                    "Down %", min_value=0.0, max_value=100.0, step=1.0, format="%.1f"),
                "Tenor fee %": st.column_config.NumberColumn(
                    "Fee %", min_value=0.0, max_value=200.0, step=1.0, format="%.1f"),
            },
        )
        terms, problems = schedule_from_rows(edited.to_dict("records"))
        schedule[asset_key] = terms
        for problem in problems:
            st.warning(problem)
        if not terms:
            st.caption("This asset has no tenors, so it cannot be quoted.")

    new_asset = st.text_input("Add an asset", key="cfg_new_asset",
                              placeholder="e.g. generator")
    c_add, c_reset = st.columns(2)
    if c_add.button("Add", key="cfg_add_asset", width="stretch"):
        name = new_asset.strip().lower().replace(" ", "_")
        if name and name not in schedule:
            schedule[name] = {}
            st.rerun()
    if c_reset.button("Reset", key="cfg_reset_sched", width="stretch",
                      help="Restore ITEM_SCHEDULE from the engine parameters."):
        del st.session_state["cfg_schedule"]
        for k in [k for k in st.session_state if k.startswith("cfg_sched_")]:
            del st.session_state[k]
        st.rerun()

params.ITEM_SCHEDULE = schedule

# Sourced from ITEM_SCHEDULE as well, so the picker offers every tenor an item
# can actually be quoted at.
schedule_tenors = {
    int(t) for terms in (getattr(params, "ITEM_SCHEDULE", {}) or {}).values()
    for t in terms if str(t).isdigit()
}
tenor_options = sorted(schedule_tenors | set(_defaults["tenors"]))
tenor_list = st.sidebar.multiselect(
    "BNPL tenors (months)", tenor_options, default=_defaults["tenors"], key="cfg_tenors",
    help="BNPL_TENOR_LIST. One credit limit per tenor; empty returns none. A "
         "tenor absent from ITEM_SCHEDULE gets a limit but cannot be quoted "
         "against an item.",
)
params.BNPL_TENOR_LIST = list(tenor_list)

# Entered as a percentage and stored as the decimal the engine expects.
fee_pct = st.sidebar.number_input(
    "BNPL processing fee (%)", min_value=0.0, max_value=25.0,
    value=_defaults["fee_pct"], step=0.25, format="%.2f", key="cfg_fee",
    help="BNPL_PROCESSING_FEE. Applies to the item quote's total repayment.",
)
params.BNPL_PROCESSING_FEE = fee_pct / 100
st.sidebar.caption(
    "The fee only affects the item quote, which is priced live — no re-run needed."
)

# Everything that changes the BNPL OUTCOME without changing the applicant. The
# processing fee is deliberately absent: BNPLScoreCalculator does not read it,
# only BNPLQUOTE does, and the quote is computed on every rerun rather than
# stored. Including it would warn that a decision is stale when nothing about
# the decision had changed. If the engine ever prices the fee into the credit
# limits, it belongs in this list.
config_fp = json.dumps(
    [self_employed_enabled, sorted(risk_bands), sorted(tenor_list)], sort_keys=True
)

if st.sidebar.button("Start over", width="stretch"):
    clear_state()
    st.rerun()

state = st.session_state
prequal: dict | None = state.get("prequal")

# ----------------------------------------------------------- stage 1: prequalify

if prequal is None:
    st.subheader("Step 1 of 2 · Pre-qualification")
    c1, c2 = st.columns(2)
    with c1:
        dob = st.date_input("Date of birth", value=None, min_value=date(1940, 1, 1),
                            max_value=date.today(), key="dob")
        device = st.selectbox("Device", ["Android", "iOS"], key="device")
        location = st.text_input("Location", placeholder="e.g. Lagos", key="location")
        tier = st.number_input("KYC tier", min_value=1, max_value=5, value=3, step=1, key="tier")
    with c2:
        crc_report, crc_error = crc_input()

    if st.button("Run pre-qualification", type="primary", width="stretch"):
        missing = [name for name, v in (("date of birth", dob),
                                        ("location", location.strip()),
                                        ("CRC report", crc_report)) if not v and v != 0]
        if crc_error:
            st.warning(crc_error)
        elif missing:
            st.warning(f"Please provide: {', '.join(missing)}.")
        else:
            with st.spinner("Running pre-qualification…"):
                try:
                    state["prequal"] = run_prequalification(
                        dob, device, location.strip(), tier, crc_report
                    )
                    state["applicant"] = {"location": location.strip(),
                                          "tier": int(tier), "device": device}
                except Exception as exc:  # noqa: BLE001
                    logger.error("Pre-qualification error: %s", exc, exc_info=True)
                    st.error("Pre-qualification failed before returning a result.")
                    st.code(traceback.format_exc())
                    st.stop()
            st.rerun()
    st.stop()

qualified = prequal.get("status") == QUALIFIED

if not qualified:
    st.subheader("Pre-qualification result")
    status_banner(prequal.get("status"))
    show_reasons(prequal.get("ineligibility_reasons") or [], prequal.get("status"),
                 heading="Why this applicant did not pre-qualify")
    st.caption("Nothing was scored — the statement is never read when "
               "pre-qualification fails.")
    with st.expander("Pre-qualification output"):
        st.json(prequal, expanded=False)
    deliver_report(prequal, state.get("applicant", {}), "prequal",
                   "quickloan_prequalification.pdf")
    st.stop()

credit_score = prequal.get("credit_score")

# ----------------------------------------------------------------- stage 2: score

decision: dict | None = state.get("decision")

if decision is None:
    st.subheader("Step 2 of 2 · Scoring")
    c1, c2 = st.columns(2)
    with c1:
        statement_data, stmt_error = json_input("Bank statement", "stmt")
    with c2:
        st.metric("Bureau score (from pre-qualification)", number(credit_score, decimals=1))
        st.markdown("**Repayment history**")
        r1, r2, r3 = st.columns(3)
        on_time = int(r1.number_input("On time", min_value=0, value=0, step=1, key="ot"))
        late = int(r2.number_input("Late", min_value=0, value=0, step=1, key="lt"))
        due = int(r3.number_input("Due", min_value=0, value=0, step=1, key="dd"))
        balance = st.number_input("Current balance (only if the statement has none)",
                                  min_value=0.0, value=0.0, step=1000.0, key="bal")

    if st.button("Run decision", type="primary", width="stretch"):
        if stmt_error:
            st.warning(stmt_error)
        elif statement_data is None:
            st.warning("Please provide a bank statement (upload or paste).")
        else:
            with st.spinner("Running decision pipeline…"):
                try:
                    # Kept so the configuration can be changed and the same
                    # applicant re-scored without uploading the statement again.
                    state["scoring_inputs"] = {
                        "statement_data": statement_data, "on_time": on_time,
                        "late": late, "due_date": due, "current_balance": balance,
                    }
                    state["decision_config"] = config_fp
                    state["decision"] = run_decision(statement_data, credit_score,
                                                     on_time, late, due, balance)
                except Exception as exc:  # noqa: BLE001
                    logger.error("Pipeline error: %s", exc, exc_info=True)
                    st.error("The pipeline failed before returning a decision.")
                    st.code(traceback.format_exc())
                    st.stop()
            st.rerun()
    st.stop()

# ------------------------------------------------------------------- the result

params = get_params()
# ITEM_SCHEDULE lives on the engine parameters now, as one flat
# {asset: {tenor: {...}}} map. There is no environment layer any more.
item_schedule: dict = getattr(params, "ITEM_SCHEDULE", {}) or {}

if state.get("decision_config") != config_fp:
    st.warning(
        "The BNPL configuration has changed since this decision was produced. "
        "The figures below still reflect the settings it ran with — press "
        "**Re-run decision** to apply the current ones."
    )
    if st.button("Re-run decision", type="primary", key="rerun"):
        saved = state.get("scoring_inputs") or {}
        if not saved:
            st.error("The statement is no longer in this session — press "
                     "**Start over** and run again.")
        else:
            with st.spinner("Re-running decision pipeline…"):
                try:
                    state["decision"] = run_decision(credit_score=credit_score, **saved)
                    state["decision_config"] = config_fp
                except Exception as exc:  # noqa: BLE001
                    logger.error("Pipeline error: %s", exc, exc_info=True)
                    st.error("The pipeline failed before returning a decision.")
                    st.code(traceback.format_exc())
                    st.stop()
            st.rerun()

extra, bnpl = split_decision(decision)
extra_cash_reasons: list[dict] = extra.get("ineligibility_reasons") or []
bnpl_reasons: list[dict] = bnpl.get("ineligibility_reasons") or []
bnpl_offers: dict = bnpl.get("credit_limits") or {}

customer_type = extra.get("customer_type")
salary = _num(extra.get("salary"))
inflow_median = _num(extra.get("inflow_median"))

# "employed" / "self_employed" are the current CustomerType values.
if customer_type == "employed" and salary is not None:
    monthly_income = salary
else:
    monthly_income = inflow_median * 4 if inflow_median is not None else None

betting_amount = _num(extra.get("betting_amount"))
betting_ratio = (
    betting_amount / monthly_income
    if betting_amount is not None and monthly_income and monthly_income > 0
    else None
)

head = st.columns([4, 1])
head[0].subheader("Decision")
if head[1].button("Start over", width="stretch", key="over_2"):
    clear_state()
    st.rerun()

k = st.columns(6)
k[0].metric("Customer type", text(customer_type))
k[1].metric("Risk band", extra.get("risk_band") or DASH)
k[2].metric("Risk score", integer(extra.get("risk_score")))
k[3].metric("Betting ratio", pct(betting_ratio),
            help="Betting spend divided by estimated monthly income.")
k[4].metric("Disposable income", naira(extra.get("disposable_income")))
k[5].metric("Existing DTIR", pct(extra.get("existing_dtir")),
            help="Existing debt-to-income ratio.")

tab_cash, tab_dec, tab_bnpl, tab_raw = st.tabs(
    ["Cashflow signals", "Extra Cash offer", "BNPL offers", "Raw output"]
)

with tab_cash:
    MONEY = ("base_net", "inflow_median", "disposable_income", "balance_floor", "salary")
    RATES = ("net_to_gross", "persistence", "zeroing_rate", "existing_dtir")
    OTHER = ("cv_net", "slope", "recency")
    LABELS = {"cv_net": "Volatility (CV of net flow)", "existing_dtir": "Existing DTIR"}

    rows = []
    for key in MONEY + RATES + OTHER:
        v = extra.get(key)
        label = LABELS.get(key, key.replace("_", " ").capitalize())
        if key == "salary":
            value = "••••" if v is not None else DASH  # masked: PII
        elif isinstance(v, bool):
            value = "Yes" if v else "No"
        elif key in MONEY:
            value = naira(v)
        elif key in RATES:
            value = pct(v) if _num(v) is not None else (str(v) if v not in (None, "") else DASH)
        else:
            value = number(v, decimals=3) if _num(v) is not None else (str(v) if v not in (None, "") else DASH)
        rows.append({"Signal": label, "Value": value})
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)

    components = extra.get("salary_components")
    if components:
        st.caption(f"Salary streams detected: {len(components)}")

with tab_dec:
    status_banner(extra.get("status"))

    principal = _num(extra.get("principal_offer"))
    max_yield = _num(extra.get("max_yield"))
    total_repayable = (principal + max_yield
                       if principal is not None and max_yield is not None else None)
    pricing = _num(extra.get("pricing"))
    tenor_days = _num(extra.get("max_tenor"))
    st.dataframe(
        pd.DataFrame([
            {"Field": "Status", "Value": text(extra.get("status"))},
            {"Field": "Customer type", "Value": text(customer_type)},
            {"Field": "Risk band", "Value": extra.get("risk_band") or DASH},
            {"Field": "Risk score", "Value": integer(extra.get("risk_score"))},
            {"Field": "Bureau score", "Value": number(extra.get("credit_score"), decimals=1)},
            {"Field": "Daily rate (flat)", "Value": DASH if pricing is None else f"{pricing:.2%} per day"},
            {"Field": "Max tenor", "Value": DASH if tenor_days is None else f"{tenor_days:,.0f} days"},
            {"Field": "Principal offer", "Value": naira(principal)},
            {"Field": "Interest at max tenor", "Value": naira(max_yield)},
            {"Field": "Total repayable", "Value": naira(total_repayable)},
            {"Field": "Daily installment", "Value": naira(extra.get("installment"))},
        ]),
        width="stretch", hide_index=True,
    )
    if extra_cash_reasons:
        show_reasons(extra_cash_reasons, extra.get("status"))

with tab_bnpl:
    status_banner(bnpl.get("status"))

    if not bnpl_offers:
        show_reasons(bnpl_reasons, bnpl.get("status"))
    else:
        if bnpl_reasons:
            # Shown alongside the limits, not only in place of them - the
            # Extra Cash tab already does this, and a partial decline that
            # still returns limits would otherwise hide its reasons.
            show_reasons(bnpl_reasons, bnpl.get("status"))

        st.subheader("BNPL credit limits")
        st.dataframe(
            pd.DataFrame([
                {"Tenor": f"{t} months", "Credit limit": naira(v)}
                for t, v in sorted(bnpl_offers.items(), key=lambda kv: tenor_sort_key(kv[0]))
            ]),
            width="stretch", hide_index=True,
        )

        st.divider()
        st.subheader("Quote a specific item")

        if not item_schedule:
            st.warning("No ITEM_SCHEDULE is configured on the engine parameters.")
        elif BNPLQUOTE is None:
            st.warning("BNPLQUOTE could not be imported, so items cannot be quoted.")
        else:
            q1, q2, q3 = st.columns([3, 2, 2])
            asset = q1.selectbox("Asset", list(item_schedule), key="bnpl_asset",
                                 format_func=lambda s: s.replace("_", " ").title())
            tenors = sorted(item_schedule[asset], key=tenor_sort_key)
            ten = q2.selectbox("Tenor", tenors, key="bnpl_tenor",
                               format_func=lambda t: f"{t} months")
            price = q3.number_input("Item price (₦)", min_value=5000, step=5000,
                                    value=200000, key="item_price")

            credit_limit = lookup_tenor(bnpl_offers, ten)
            q = None
            if not _num(credit_limit):
                st.error(f"No credit limit is available for a {ten}-month tenor.")
            else:
                try:
                    # Quoted off the parameters; there is no env to pass.
                    q = BNPLQUOTE(asset, ten, price, credit_limit, params=params).quote()
                except BNPLError as e:
                    st.error(f"**{e.code}** — {e.message}")
                    options = e.context.get("available_options")
                    if options:
                        st.caption(f"Available: {', '.join(str(o) for o in options)}")
                except Exception:  # noqa: BLE001
                    st.error("`BNPLQUOTE.quote()` failed unexpectedly.")
                    st.code(traceback.format_exc())

            if q:
                row1 = st.columns(4)
                row1[0].metric("Product price", naira(q.get("product_price")))
                row1[1].metric("Total down payment", naira(q.get("total_downpayment")))
                row1[2].metric("Loan amount", naira(q.get("loan_amount")))
                row1[3].metric("Monthly repayment", naira(q.get("monthly_repayment")))

                row2 = st.columns(4)
                row2[0].metric("Total repayment", naira(q.get("total_repayment")))
                row2[1].metric("Additional down payment", naira(q.get("compulsory_downpayment")),
                               help="Extra down payment required because the credit "
                                    "limit is below the amount to be financed.")
                row2[2].metric("Credit limit", naira(q.get("credit_limit")))
                row2[3].metric("Asset type", text(q.get("asset_name")))

                st.caption(
                    f"Markup {naira(q.get('markup_price'))} at the schedule's tenor "
                    f"fee · total repayment includes a {fee_pct:.2f}% processing fee."
                )

                extra_dp = _num(q.get("compulsory_downpayment")) or 0
                if extra_dp > 0:
                    st.warning(
                        f"Down payment = {naira(q.get('required_downpayment'))} standard "
                        f"+ **{naira(extra_dp)} additional**, because only "
                        f"{naira(credit_limit)} can be financed at this tenor."
                    )

# The report body is flattened: the generator walks a single mapping, so the
# BNPL outcome is folded in rather than dropped from the PDF.
#
# Both sections' reasons travel under "ineligibility_reasons", which is the key
# deliver_report lifts out and hands to generate_report as its `reasons`
# argument. Left inside the body instead, they reach the generator as one more
# field holding a list of dicts, and render as a raw repr rather than as
# reasons. `section` is added so a merged list still says which stage declined.
report_reasons = (
    [{**r, "section": "extra_cash"} for r in extra_cash_reasons]
    + [{**r, "section": "bnpl"} for r in bnpl_reasons]
)
report_body = {
    **extra,
    "bnpl_status": bnpl.get("status"),
    "bnpl_credit_limits": bnpl_offers,
    "ineligibility_reasons": report_reasons,
}
deliver_report(report_body, state.get("applicant", {}), "decision",
               "quickloan_report.pdf")

with tab_raw:
    payload = {"prequalification": prequal, "decision": decision}
    st.json(payload, expanded=False)
    st.download_button(
        "Download decision JSON",
        json.dumps(payload, indent=2, default=str),
        file_name=f"decision_{date.today():%Y%m%d}.json",
        mime="application/json",
    )
