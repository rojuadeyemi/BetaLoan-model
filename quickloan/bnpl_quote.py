"""BNPL offer calculation."""

import math
from .optional import OptionalParams


class BNPLError(Exception):
    """Business-rule rejection"""

    def __init__(self, code: str, message: str, **context):
        self.code = code
        self.message = message
        self.context = context
        super().__init__(f"{code}: {message}")

    def to_dict(self) -> dict:
        return {"error_code": self.code, "message": self.message, **self.context}

# ---------------------------------------------------------------- BNPL
class BNPLQUOTE:
    """Price known. Job: the actual plan.
    """

    __slots__ = ("params", "asset_name", "tenor", "product_price", "credit_limit")

    def __init__(self, asset_name, tenor, product_price, credit_limit,
                 params: OptionalParams | None = None):
        self.params = params or OptionalParams()
        self.asset_name = asset_name
        self.tenor = tenor # tenor must align with credit limt used
        self.product_price = product_price
        self.credit_limit = credit_limit # tenor credit limit

    def quote(self) -> dict:
        """Validate the request and return the plan."""
        tenor = str(self.tenor)
        months = self.validate_input(
            self.asset_name, tenor, self.product_price, self.credit_limit
        )

        rac = self.params.ITEM_SCHEDULE[self.asset_name][tenor]
        fee, deposit = rac.get("tenor_fee"), rac.get("down_payment")
        if fee is None or deposit is None:
            raise BNPLError(
                "SCHEDULE_INCOMPLETE",
                f"The schedule for {self.asset_name} over {tenor} months is "
                f"missing tenor_fee or down_payment.",
            )

        markup = int(self.product_price * (1 + fee))

        required = markup * deposit
        compulsory = max(markup - required - self.credit_limit, 0)

        total_downpayment = math.ceil(required + compulsory)
        required_downpayment = math.ceil(required)
        compulsory_downpayment = total_downpayment - required_downpayment

        loan_amount = markup - total_downpayment
        total_repayment = int(round(
            loan_amount * (1 + self.params.BNPL_PROCESSING_FEE)
        ))

        return {
            "asset_name": self.asset_name,
            "tenor": tenor,
            "product_price": self.product_price,
            "credit_limit": self.credit_limit,
            "markup_price": markup,
            "required_downpayment": required_downpayment,
            "compulsory_downpayment": compulsory_downpayment,
            "total_downpayment": total_downpayment,
            "loan_amount": loan_amount,
            "total_repayment": total_repayment,
            "monthly_repayment": int(round(total_repayment / months)),
        }

    # -------------------------------------------------------------- validation
    def validate_input(self, asset_name, tenor, price, credit_limit) -> int:
        """Validate and return the tenor as a MONTH COUNT.
        """
        if not isinstance(credit_limit, (int, float)) or credit_limit <= 0:

            raise BNPLError(
                "NO_CREDIT_LIMIT",
                "You do not have enough credit limit to purchase this item.",
            )

        item_schedule = self.params.ITEM_SCHEDULE

        if asset_name not in item_schedule:
            raise BNPLError(
                "UNKNOWN_ASSET_TYPE",
                f"Product provided ({asset_name}) not available for financing.",
                available_options=sorted(item_schedule),
            )

        schedule = item_schedule[asset_name]

        if tenor not in schedule:
            raise BNPLError(
                "TENOR_UNAVAILABLE",
                f"Provided tenor ({tenor}) not available for {asset_name}.",
                available_options=sorted(schedule, key=int),
            )

        if not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
            raise BNPLError("INVALID_PRICE", "Item price must be a number greater than zero.")

        return int(tenor)