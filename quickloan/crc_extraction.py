"""CRC (credit bureau) report parsing into a normalised domain model."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Optional

# --------------------------------------------------------------------------- model
@dataclass(slots=True)
class Facility:
    """A single credit facility, normalised from the CRC report."""
    institution: str = ""
    account_number: str = ""
    sanctioned_amount: float = 0.0
    current_balance: float = 0.0
    amount_overdue: float = 0.0
    current_dpd: int = 0
    max_dpd: int = 0
    classification: str = ""
    reason: str = ""                 # status of open accounts
    status: str = ""                 # status of closed accounts
    date_opened: Optional[date] = None
    date_reported: Optional[date] = None
    reported_age_days: Optional[int] = None
    is_written_off: bool = False
    legal_action: bool = False
    payment_grid: list = field(default_factory=list)   # ["OK", "30", "ND", ...]
    is_closed: bool = False
    raw: dict = field(default_factory=dict)


# Bureau response classification
REPORT_HIT = "hit"                    # report with a bureau record
REPORT_NO_HIT = "no_hit"              # ConsumerNoHitResponse, or a hit envelope with no record
REPORT_AMBIGUOUS = "ambiguous"        # ConsumerSearchResultResponse: BVN matched no single subject
REPORT_UNRECOGNISED = "unrecognised"  # not a CRC report (error body, garbage, unknown envelope)

@dataclass(slots=True)
class CRCData:
    """Everything the scorer needs, extracted from one CRC report."""
    status: str = REPORT_HIT
    has_record: bool = True
    facilities: list = field(default_factory=list)          # open facilities
    closed_facilities: list = field(default_factory=list)
    file_first_reported: Optional[date] = None
    enquiries_recent: int = 0
    raw_body: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- coercion
_DATE_FORMATS = ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%Y%m%d")
_EMPTY = frozenset({"", "NULL", "N/A", "-"})
_ISO_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})T")
_NON_NUMERIC = re.compile(r"[^\d.]")


def _is_empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and value.strip().upper() in _EMPTY)


def _to_date(value: Any) -> Optional[date]:
    if _is_empty(value):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    m = _ISO_PREFIX.match(text)
    if m:
        text = m.group(1)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _to_money(value: Any) -> float:
    if _is_empty(value):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = _NON_NUMERIC.sub("", str(value))
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:            # e.g. "1.2.3"
        return 0.0


def _to_int(value: Any) -> int:
    """'30', '30.0', '1,200' -> int (the old version turned '30.0' into 300)."""
    return int(_to_money(value))


# --------------------------------------------------------------------------- payment grid
_GRID_CLEAN = frozenset({"OK", "0", "00", "000", "C", "P"})
_GRID_NODATA = frozenset({"", "ND", "XXX", "X", "-", "NA", "N/A", "NONE", "NULL"})


def grid_is_clean(cell: str) -> Optional[bool]:
    """True = clean month, False = delinquent month, None = no data (excluded)."""
    v = str(cell).strip().upper()
    if v in _GRID_NODATA:
        return None
    if v in _GRID_CLEAN:
        return True
    if v.isdigit():
        return int(v) == 0
    return False                  # any other marker (e.g. 'D', 'L') is delinquent


class _Record:
    """Typed accessor returning the first non-empty value among candidate keys."""

    __slots__ = ("raw",)

    def __init__(self, raw: dict):
        self.raw = raw

    def first(self, *keys: str) -> Any:
        for key in keys:
            value = self.raw.get(key)
            if not _is_empty(value):
                return value
        return None

    def text(self, *keys: str) -> str:
        value = self.first(*keys)
        return "" if value is None else str(value).strip()

    def upper(self, *keys: str) -> str:
        return self.text(*keys).upper()

    def money(self, *keys: str) -> float:
        return _to_money(self.first(*keys))

    def integer(self, *keys: str) -> int:
        return _to_int(self.first(*keys))

    def date(self, *keys: str) -> Optional[date]:
        return _to_date(self.first(*keys))


# --------------------------------------------------------------------------- json
def json_decoder(value: Any, max_depth: int = 10) -> Any:
    """Decode JSON that may be double-encoded / escaped (bureau quirk)."""
    if hasattr(value, "read"):
        value = value.read()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8")

    obj = value
    for _ in range(max_depth):
        if not isinstance(obj, str):
            return obj
        s = obj.strip()
        if not s:
            return {}
        try:
            obj = json.loads(s)
            continue
        except json.JSONDecodeError:
            pass
        try:
            obj = json.loads(s.encode().decode("unicode_escape"))
            continue
        except Exception:                                           # noqa: BLE001
            break
    return obj


# --------------------------------------------------------------------------- extractor
_GRID_KEYS = tuple(f"MONTH{i}" for i in range(1, 25))


class CRCExtractor:
    """Parse a CRC document into ``CRCData``.

    Field candidates live in the per-facility parsers; adjust them against a
    live report and the scoring layer is untouched.
    """

    OPEN_ARRAY = "CreditFacilityHistory24"
    CLOSED_NODE = "ClosedAccounts"
    OVERVIEW = "CreditProfileOverview"
    ENQUIRY_NODES = ("InquiryHistoryDetails", "Inquiry_Product")

    def __init__(self, raw: Any, max_depth: int = 10):
        self.doc = json_decoder(raw, max_depth)

    def extract(self) -> CRCData:
        doc = self._unwrap(self.doc)

        if not isinstance(doc, dict):
            return CRCData(status=REPORT_UNRECOGNISED, has_record=False)

        # No-hit response -> applicant has no bureau record
        if "ConsumerNoHitResponse" in doc:
            return CRCData(status=REPORT_NO_HIT, has_record=False)

        # Search-list response -> the BVN matched several (or no single) subjects
        if "ConsumerSearchResultResponse" in doc:
            return CRCData(status=REPORT_AMBIGUOUS, has_record=False)

        if "ConsumerHitResponse" not in doc and "BODY" not in doc:
            return CRCData(status=REPORT_UNRECOGNISED, has_record=False)

        body = self._find_body(doc)
        if body is None:
            return CRCData(status=REPORT_UNRECOGNISED, has_record=False)
        if not body:
            return CRCData(status=REPORT_NO_HIT, has_record=False)

        facilities = [self._open_facility(r)
                      for r in (body.get(self.OPEN_ARRAY) or [])
                      if isinstance(r, dict)]

        closed = [self._closed_facility(r)
                  for r in self._closed_records(body)
                  if isinstance(r, dict)]

        first_reported, enquiries = self._overview(body)

        has_record = bool(facilities or closed or first_reported)

        return CRCData(
            status=REPORT_HIT if has_record else REPORT_NO_HIT,
            has_record=has_record,
            facilities=facilities,
            closed_facilities=closed,
            file_first_reported=first_reported,
            enquiries_recent=enquiries,
            raw_body=body,
        )

    # ---- envelope / node location ----------------------------------------
    _ENVELOPE_KEYS = ("crc_data", "crc")
    _RESPONSE_KEYS = ("ConsumerHitResponse", "ConsumerNoHitResponse",
                      "ConsumerSearchResultResponse", "BODY")

    @classmethod
    def _unwrap(cls, doc: Any) -> Any:
        """Strip outer {"crc_data": ...} / {"crc": ...} envelopes (dict or JSON string)."""
        for _ in range(3):
            if not isinstance(doc, dict) or any(k in doc for k in cls._RESPONSE_KEYS):
                break
            key = next((k for k in cls._ENVELOPE_KEYS if k in doc), None)
            if key is None:
                break
            doc = json_decoder(doc[key])
        return doc
    
    # ---- node location ---------------------------------------------------
    @staticmethod
    def _find_body(doc: dict) -> Optional[dict]:
        """Locate the BODY node. Returns {} for an empty body, None when malformed."""
        if "ConsumerHitResponse" in doc:
            hit = doc["ConsumerHitResponse"]
            if not isinstance(hit, dict):
                return None
            body = hit.get("BODY")
        else:
            body = doc.get("BODY")
        if not body:
            return {}
        return body if isinstance(body, dict) else None

    def _closed_records(self, body: dict) -> list:
        node = body.get(self.CLOSED_NODE) or {}
        if isinstance(node, dict):
            return node.get(self.CLOSED_NODE) or []
        return node or []

    # ---- facility parsers ------------------------------------------------
    @staticmethod
    def _open_facility(raw: dict) -> Facility:
        rec = _Record(raw)
        classification = rec.upper("ASSET_CLASSIFICATION_CAL", "ASSET_CLASSIFICATION")
        reason = rec.upper("REASON_CODE_VALUE")

        grid = [str(raw.get(k) or "").strip() for k in _GRID_KEYS if k in raw]
        grid_dpds = [int(c) for c in grid if c.isdigit()]
        cur_dpd = rec.integer("NUM_OF_DAYS_IN_ARREARS_CAL", "NUM_OF_DAYS_IN_ARREARS")
        age_raw = raw.get("DATE_REPORTED_AGE")
        reported_age_days = (_to_int(age_raw)
                             if age_raw not in (None, "") else None)

        return Facility(
            institution=rec.text("INSTITUTION_NAME"),
            account_number=rec.text("ACCOUNT_NUMBER"),
            sanctioned_amount=rec.money("SANCTIONED_AMOUNT_CAL", "SANCTIONED_AMOUNT"),
            current_balance=rec.money("CURRENT_BALANCE_CAL", "CURRENT_BALANCE"),
            amount_overdue=rec.money("AMOUNT_OVERDUE_CAL", "OVER_DUE_AMT_PRICIPAL"),
            current_dpd=cur_dpd,
            max_dpd=max([cur_dpd] + grid_dpds),
            classification=classification,
            reason=reason,
            status=rec.upper("ACCOUNT_STATUS") or reason,
            date_opened=rec.date("ACC_OPEN_DISB_DT", "SANCTION_DATE", "FIRST_DISBURSE_DATE"),
            date_reported=rec.date("REPORTED_DT_TEXT", "DATE_REPORTED"),
            reported_age_days=reported_age_days,
            is_written_off=("WRITTEN" in reason or "WRITTEN" in classification
                            or rec.money("AMOUNT_WRITTEN_OFF") > 0),
            legal_action=rec.upper("LEGAL_ACTION_STATUS") == "YES",
            payment_grid=grid,
            is_closed=False,
            raw=raw,
        )

    @staticmethod
    def _closed_facility(raw: dict) -> Facility:
        rec = _Record(raw)
        classification = rec.upper("ASSET_CLASSIFICATION")
        return Facility(
            institution=rec.text("INSTITUTION_NAME"),
            sanctioned_amount=rec.money("SANCTION_AMOUNT"),
            amount_overdue=rec.money("OVER_DUE_AMT_PRICIPAL"),
            max_dpd=rec.integer("MAX_NUM_DAYS_DUE"),
            classification=classification,
            status=rec.upper("ACCOUNT_STATUS") or "CLOSED",
            date_opened=rec.date("SANCTION_DATE", "FIRST_DISBURSE_DATE"),
            date_reported=rec.date("REPORTED_DATE"),
            is_written_off="WRITTEN" in classification,
            legal_action=rec.upper("LEGAL_ACTION_STATUS") == "YES",
            is_closed=True,
            raw=raw,
        )

    # ---- overview: file age + enquiry count ------------------------------
    def _overview(self, body: dict) -> tuple[Optional[date], int]:
        first_reported: Optional[date] = None
        enquiries = 0
        for row in body.get(self.OVERVIEW) or []:
            if not isinstance(row, dict):
                continue
            itype = str(row.get("INDICATOR_TYPE") or "").upper()
            if itype == "FIRST_REPORTED":
                first_reported = _to_date(row.get("VALUE"))
            elif "INQUIRY" in itype or "ENQUIR" in itype:
                enquiries = max(enquiries, _to_int(row.get("VALUE")))

        # an explicit enquiry list overrides the summary count if larger
        for node in self.ENQUIRY_NODES:
            lst = body.get(node)
            if isinstance(lst, list) and len(lst) > enquiries:
                enquiries = len(lst)
        return first_reported, enquiries


def parse_crc(raw: Any) -> CRCData:
    """Parse a raw CRC response into the CRCData the scorer consumes."""
    return CRCExtractor(raw).extract()
