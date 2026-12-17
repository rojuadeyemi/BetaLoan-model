"""Customer qualification logic."""

from datetime import datetime, date
import pandas as pd
import logging
import re
from typing import Pattern
from .optional import OptionalParams
from .crc_scoring import score_crc_report
from .crc_extraction import REPORT_HIT, REPORT_AMBIGUOUS, REPORT_UNRECOGNISED

logger = logging.getLogger(__name__)

class _ManualScore:
    """Wraps a pre-computed bureau score so it matches the BureauScoreResult interface.
     --- For Testing """
    def __init__(self, total_score: float):
        self.total_score = total_score

class LocationValidator:
    """
    Cache location blacklist for efficient lookups.
    """
    
    _blacklist_set = None
    _cached_params = None
    
    @classmethod
    def is_blacklisted(cls, location: str, params: OptionalParams) -> bool:
        """Check if location is blacklisted with efficient caching."""
        location_lower = location.lower()
        
        # Lazy initialization and invalidation if params changed
        if cls._cached_params is not params or cls._blacklist_set is None:
            cls._blacklist_set = set(loc.lower() for loc in params.BLACKLISTED)
            cls._cached_params = params
            logger.debug(f"Location blacklist cache updated: {len(cls._blacklist_set)} locations")
        
        return location_lower in cls._blacklist_set

class PilotLocationValidator:
    """Cache pilot location whitelist for efficient membership checks."""

    _pilot_set = None
    _cached_params = None

    @classmethod
    def is_allowed(cls, location: str, params: OptionalParams) -> bool:
        """Check if location is part of configured pilot allowlist."""
        location_lower = location.lower()

        if cls._cached_params is not params or cls._pilot_set is None:
            cls._pilot_set = set(loc.lower() for loc in params.PILOT_LOCATION)
            cls._cached_params = params
            logger.debug(f"Pilot location cache updated: {len(cls._pilot_set)} locations")

        return location_lower in cls._pilot_set


class DeviceValidator:
    """
    Cache compiled device patterns for efficient validation.
    
    """
    
    _device_pattern: Pattern = None
    _cached_devices = None
    
    @classmethod
    def is_valid_device(cls, user_agent: str, allowed_devices: list) -> bool:
        """Check if device is valid with compiled pattern caching."""
        ua = user_agent.lower()
        
        # Lazy initialization - compile pattern from allowed devices
        if cls._cached_devices != allowed_devices or cls._device_pattern is None:
            # Create regex pattern: (device1|device2|device3)
            cls._device_pattern = re.compile(f"({'|'.join(re.escape(dev.lower()) for dev in allowed_devices)})", re.IGNORECASE)
            cls._cached_devices = list(allowed_devices)
            logger.debug(f"Device pattern cache updated: {len(allowed_devices)} devices")
        
        return cls._device_pattern.search(ua) is not None

class PreQualifier:
    """Validates customer eligibility based on demographic and credit criteria."""
    
    def __init__(
        self,
        date_of_birth,
        user_agent_str,
        location,
        tier,
        crc_report,
        params: OptionalParams=None
    ):
        self.date_of_birth = date_of_birth
        self.user_agent_str = user_agent_str
        self.location = location.lower()
        self.tier = tier

        # If a numeric score is provided directly, wrap it; otherwise parse CRC report.
        if isinstance(crc_report, (int, float)):
            self.score = _ManualScore(float(crc_report))
        else:
            self.score = score_crc_report(crc_report)

        # Reasons
        self.ineligibility_reasons = []

        # Load parameters
        self.params = params

    @staticmethod
    def _failure(reasons, score=None):
        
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
        'status': 'not_qualified',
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

    @staticmethod
    def _success(score=None):
        
        return {
        'credit_score': score,
        'status': 'qualified',
        }
    
    
    def is_qualified(self) -> bool:
        """
        Check if customer meets all qualification criteria.
        
        Supports two modes:
        - fail_fast: return on first failed rule (latency optimized)
        - collect_all: evaluate all rules and return full reason set
        """
        # A supplied CRC report that cannot be scored is a hard failure. When no
        # report was supplied at all (collect-all reason enrichment), skip the
        # credit-score rule rather than flagging an invalid report.
        credit_report_supplied = self.score is not None
        credit_report_valid = hasattr(self.score, 'total_score')

        if credit_report_supplied and not credit_report_valid:
            self.ineligibility_reasons.append(
                {
                    'reason_code': 'INVALID_CREDIT_REPORT',
                    'reason_message': 'No BODY node found in CRC Response or invalid credit report structure'
                }
            )
            return self._failure(self.ineligibility_reasons)

        # A payload that is not a CRC report at all (error body, unknown envelope)
        # cannot be scored. The prequalify activity reports this as bureau-unavailable
        report_status = getattr(self.score, 'report_status', REPORT_HIT)
        if credit_report_valid and report_status == REPORT_UNRECOGNISED:
            self.ineligibility_reasons.append(
                {
                    'reason_code': 'INVALID_CREDIT_REPORT',
                    'reason_message': 'The CRC response is not a recognised credit report'
                }
            )
            return self._failure(self.ineligibility_reasons)

        # A search-list response means the BVN did not resolve to a single bureau
        # subject, so there is no report we can attribute to the applicant.
        if credit_report_valid and report_status == REPORT_AMBIGUOUS:
            self.ineligibility_reasons.append(
                {
                    'reason_code': 'CREDIT_REPORT_AMBIGUOUS',
                    'reason_message': 'The CRC bureau could not match the applicant to a single credit record'
                }
            )
            return self._failure(self.ineligibility_reasons)

        # Get parameters once to avoid repeated attribute lookups.
        min_age = self.params.MIN_AGE
        max_age = self.params.MAX_AGE
        min_tier = self.params.min_tier
        credit_score = self.score.total_score if credit_report_valid else None
        min_credit_score = self.params.MIN_CREDIT_SCORE

        age = PreQualifier.calculate_age(self.date_of_birth)
        phone_ok = self._is_valid_device()

        location_failed = False
        location_message = f"Location '{self.location}' is not supported"
        if self.params.PILOT_MODE_ENABLED:
            if not PilotLocationValidator.is_allowed(self.location, self.params):
                location_failed = True
                location_message = f"Location '{self.location}' is not enabled in pilot mode"
        elif LocationValidator.is_blacklisted(self.location, self.params):
            location_failed = True

        rules = [
            (
                credit_report_valid and credit_score < min_credit_score,
                "LOW_CREDIT_SCORE",
                f'Credit score {credit_score} is below the minimum threshold of {min_credit_score}',
                "credit score too low",
            ),
            (
                age < min_age,
                "AGE_TOO_YOUNG",
                f"Applicant age {age} is below minimum {min_age}",
                "age too young",
            ),
            (
                age > max_age,
                "AGE_TOO_OLD",
                f"Applicant age {age} exceeds maximum {max_age}",
                "age too old",
            ),
            (
                self.tier < min_tier,
                "TIER_INSUFFICIENT",
                f"Tier {self.tier} is below minimum of {min_tier}",
                "tier insufficient",
            ),
            (
                not phone_ok,
                "INVALID_DEVICE_TYPE",
                "Applicant device is not a supported smartphone",
                "invalid device",
            ),
            (
                location_failed,
                "LOCATION_NOT_SUPPORTED",
                location_message,
                "location not supported",
            ),
        ]

        if self.params.QUALIFICATION_REASON_MODE == "collect_all":
            for failed, code, message, _ in rules:
                if not failed:
                    continue
                self.ineligibility_reasons.append({
                    "reason_code": code,
                    "reason_message": message,
                })

            qualified = len(self.ineligibility_reasons) == 0
            logger.info(f"is_qualified={qualified} (collect_all)")
            if not qualified:
                return self._failure(self.ineligibility_reasons,credit_score)
            return self._success(credit_score)

        for failed, code, message, log_reason in rules:
            if not failed:
                continue
            self.ineligibility_reasons.append({
                "reason_code": code,
                "reason_message": message,
            })
            
            logger.info(f"is_qualified=False ({log_reason})")
            return self._failure(self.ineligibility_reasons,credit_score)

        logger.info("is_qualified=True")
        return self._success(credit_score)
    
    @staticmethod
    def calculate_age(dob) -> int:
        """Calculate applicant's age in years."""
        
        if isinstance(dob, str):

            # Try multiple date formats
            for fmt in ["%d-%m-%Y", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"]:
                try:
                    dob = datetime.strptime(dob, fmt).date()
                    break
                except ValueError:
                    continue
            else:
                # If no format worked, try pandas to_datetime as last resort
                try:
                    dob = pd.to_datetime(dob).date()
                except Exception as e:
                    raise ValueError(f"Error: Invalid date format '{dob}'. Expected formats: dd-mm-yyyy, yyyy-mm-dd, or ISO format") from e

        if not isinstance(dob, (datetime, date)):
            raise TypeError(f"Error: Invalid date format '{dob}'. Expected a date object or string")

        # Convert datetime to date if needed
        if isinstance(dob, datetime):
            dob = dob.date()

        today = date.today()
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

        return age

    def _is_valid_device(self) -> bool:
        """Check if user device is in allowlist using cached pattern matching."""
        return DeviceValidator.is_valid_device(self.user_agent_str, self.params.ALLOWED_DEVICE)