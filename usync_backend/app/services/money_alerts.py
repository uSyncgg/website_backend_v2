import logging

import resend

from app.models.admin import ActionDetails
from app.services import MONEY_ALERT_EMAIL
from app.services.email import FROM_EMAIL, escape_html

logger = logging.getLogger(__name__)


def format_money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) / 100:,.2f}"


async def send_money_alert(subject: str, rows: ActionDetails) -> bool:
    """
    Emails uSync about a money action. A failed email never undoes the action. Returns whether it sent.
    """
    body = "".join(
        f"<p><strong>{escape_html(k)}:</strong> {escape_html(v)}</p>" for k, v in rows.items()
    )
    try:
        await resend.Emails.send_async(
            {"from": FROM_EMAIL, "to": [MONEY_ALERT_EMAIL], "subject": subject, "html": body}
        )
    except Exception:
        logger.exception("Failed to send money alert: %s", subject)
        return False
    return True
