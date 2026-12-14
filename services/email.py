import html
import json
from urllib.request import Request, urlopen


class EmailDeliveryError(Exception):
    pass


def send_password_reset_email(api_key, sender, sender_name, recipient, recipient_name, reset_url):
    escaped_name = html.escape(recipient_name or "there")
    escaped_url = html.escape(reset_url, quote=True)
    message = {
        "sender": {"name": sender_name, "email": sender},
        "to": [{"email": recipient, "name": recipient_name or recipient}],
        "subject": "Reset your COREX password",
        "textContent": (
            f"Hello {recipient_name or 'there'},\n\n"
            "Use the link below within 30 minutes to reset your COREX password:\n"
            f"{reset_url}\n\nIf you did not request this, you can ignore this email."
        ),
        "htmlContent": (
            f"<p>Hello {escaped_name},</p>"
            "<p>Use this link within 30 minutes to reset your COREX password:</p>"
            f'<p><a href="{escaped_url}">Reset password</a></p>'
            "<p>If you did not request this, you can ignore this email.</p>"
        ),
    }
    request = Request(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(message).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": api_key,
            "content-type": "application/json",
        },
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        if not 200 <= response.status < 300:
            raise EmailDeliveryError(f"Brevo returned HTTP {response.status}.")
