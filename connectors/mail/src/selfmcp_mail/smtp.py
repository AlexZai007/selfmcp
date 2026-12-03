"""SMTP submission over TLS (implicit ``ssl`` or ``starttls``; never plain text)."""

from __future__ import annotations

import ssl
from email.message import EmailMessage

import aiosmtplib

from selfmcp_mail import net
from selfmcp_mail.settings import Settings


class SmtpError(Exception):
    """A sending failure; the message is safe to show (never contains credentials)."""


async def send(settings: Settings, msg: EmailMessage, *,
               ssl_context: ssl.SSLContext | None = None,
               env: dict[str, str] | None = None) -> list[str]:
    """Send ``msg``; returns the refused recipients (empty when all were accepted).
    aiosmtplib strips Bcc from the transmitted headers."""
    if not settings.credentials_present():
        raise SmtpError("no credentials: the owner must fill the secret slot")
    ctx = ssl_context or net.tls_context()
    implicit = settings.smtp_security == "ssl"
    try:
        sock = await net.open_socket(settings.smtp_host, settings.smtp_port,
                                     timeout=settings.timeout_s, env=env)
    except (OSError, TimeoutError) as exc:
        raise SmtpError(f"cannot reach {settings.smtp_host}: {type(exc).__name__}") from None
    kwargs: dict[str, object] = {
        "hostname": settings.smtp_host, "port": None if sock else settings.smtp_port,
        "use_tls": implicit, "start_tls": not implicit, "tls_context": ctx,
        "timeout": settings.timeout_s, "sock": sock,
    }
    if settings.auth_method == "oauth":
        token = settings.current_oauth_token()  # re-read: core refreshes the slot file

        async def gen() -> str:
            return token

        kwargs |= {"username": settings.login, "oauth_token_generator": gen}
    else:
        kwargs |= {"username": settings.login, "password": settings.password}
    client = aiosmtplib.SMTP(**kwargs)  # type: ignore[arg-type]
    try:
        async with client:
            errors, _ = await client.send_message(msg)
    except aiosmtplib.SMTPAuthenticationError:
        raise SmtpError("login failed: check the address and the app password") from None
    except aiosmtplib.SMTPRecipientsRefused as exc:
        raise SmtpError(f"all recipients refused ({len(exc.recipients)})") from None
    except (aiosmtplib.SMTPException, OSError, TimeoutError, ssl.SSLError) as exc:
        raise SmtpError(f"sending failed: {type(exc).__name__}") from None
    return sorted(errors)
