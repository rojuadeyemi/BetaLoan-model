# -*- coding: utf-8 -*-
"""Send eligibility report via Resend API."""

import base64
import os
import logging
from datetime import datetime
import requests
import os
from dotenv import load_dotenv
load_dotenv()  # Loads variables from .env into the environment

logger = logging.getLogger(__name__)

def get_email_config():
    """Retrieve email config from Streamlit secrets or environment variables."""
    return {
        "resend_api_key": os.environ.get("RESEND_API_KEY", ""),
        "from_address": os.environ.get("EMAIL_FROM", "QuickLoan <onboarding@resend.dev>"),
        "recipient": os.environ.get("EMAIL_RECIPIENT", ""),
        "cc": [x for x in os.environ.get("EMAIL_CC", "").split(",") if x],
    }


def send_report(pdf_bytes: bytes, subject: str = None, body: str = None, recipient: str = None):
    """
    Send PDF report as email attachment via Resend.

    Args:
        pdf_bytes: The PDF file content
        subject: Email subject line
        body: Email body text
        recipient: Override recipient email
    """
    cfg = get_email_config()
    api_key = cfg["resend_api_key"]
    from_addr = cfg["from_address"]
    to_addr = recipient or cfg["recipient"]
    cc_list = cfg["cc"]

    if not api_key:
        logger.error("No Resend API key configured")
        raise ValueError("Email not configured: missing Resend API key")

    if not subject:
        subject = f"QuickLoan Eligibility Report - {datetime.now().strftime('%d %b %Y %H:%M')}"
    if not body:
        body = "Please find attached the QuickLoan eligibility report."

    filename = f"quickloan_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf"

    payload = {
        "from": from_addr,
        "to": [to_addr],
        "subject": subject,
        "text": body,
        "attachments": [
            {
                "filename": filename,
                "content": base64.b64encode(pdf_bytes).decode("utf-8"),
            }
        ],
    }

    if cc_list:
        payload["cc"] = cc_list

    try:
        resp = requests.post(
            os.getenv("RESEND_API_URL"),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=30,
        )

        if not resp.ok:
            logger.error("Resend rejected the email (%s): %s", resp.status_code, resp.text)
        resp.raise_for_status()
        logger.info("Report emailed to %s via Resend", to_addr)
        return True
    except Exception as e:
        logger.error("Failed to send email: %s", e, exc_info=True)
        raise
