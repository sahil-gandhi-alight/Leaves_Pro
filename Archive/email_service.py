"""Email notification service using SMTP relay."""
from __future__ import annotations

import logging
import smtplib
from email.mime.text import MIMEText


class EmailService:
    """Sends leave approval notification emails via a corporate SMTP relay."""

    def __init__(
        self,
        smtp_host: str,
        smtp_port: int,
        from_address: str,
        to_addresses: list[str],
    ) -> None:
        self._smtp_host = smtp_host
        self._smtp_port = smtp_port
        self._from_address = from_address
        self._to_addresses = to_addresses
        self._logger = logging.getLogger(f"LeaveNotification.{self.__class__.__name__}")

    def send_leave_approved(self, first_name: str, last_name: str, leave_id: str) -> None:
        """Send a leave approval notification email; logs only when smtp_host is blank."""
        if not self._to_addresses:
            return

        subject = f"Leave Approved - Leave ID #{leave_id}#"
        
        body = f"Hello {first_name} {last_name},\n Your leave request has been approved effective 25-Aug-2026. For additional information, please visit the employee portal or contact Leave Support."

        if not self._smtp_host:
            self._logger.info(
                "DRY RUN email | To: %s | Subject: %s | Body: %s",
                ", ".join(self._to_addresses), subject, body,
            )
            return

        msg = MIMEText(body, "plain")
        msg["Subject"] = subject
        msg["From"] = self._from_address
        msg["To"] = ", ".join(self._to_addresses)

        with smtplib.SMTP(self._smtp_host, self._smtp_port) as server:
            server.sendmail(self._from_address, self._to_addresses, msg.as_string())

        self._logger.info(
            "Email sent for leave_id=%s to %s", leave_id, ", ".join(self._to_addresses)
        )
