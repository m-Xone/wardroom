"""Email, for notices that must reach people who are not looking at Wardroom. The least that works: one SMTP server.

    WARDROOM_SMTP_HOST            the server; without it no mail is sent, and whoever should have had one is told so in Wardroom
    WARDROOM_SMTP_PORT            default 587, or 465 with tls
    WARDROOM_SMTP_SECURITY        starttls (default) | tls | none (only to a server on this machine)
    WARDROOM_SMTP_FROM            the sender's address
    WARDROOM_SMTP_USER, WARDROOM_SMTP_PASSWORD_FILE      if the server wants a login; the file is read for each mail

Sending blocks, so callers run it on a worker thread. A failure is a sentence that can be shown to the person concerned:
it never has the password in it.
"""
from __future__ import annotations

import ipaddress
import re
import smtplib
import socket
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path
from typing import Mapping

NOT_SET = "No email was sent: this install has no mail settings."


@dataclass(frozen=True)
class Mailer:
    host: str
    sender: str
    port: int = 587
    security: str = "starttls"
    user: str = ""
    password_file: Path | None = None
    ca_file: Path | None = None
    timeout: float = 20.0

    @property
    def domain(self) -> str:
        """What Wardroom calls itself to the server. Left to itself the library looks up this machine's full name for every mail,
        which takes half a minute where no name server knows it."""
        domain = parseaddr(self.sender)[1].rpartition("@")[2]
        return domain if re.fullmatch(r"[A-Za-z0-9.-]+", domain) else "localhost"

    def send(self, to: str, subject: str, text: str) -> None:
        """Raises MailFailed with what to tell people."""
        if not to or "\n" in to or "\r" in to or "@" not in to:
            raise MailFailed("there is no usable email address for this person")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.sender, to, subject
        msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid(domain=self.domain)
        msg.set_content(text)
        context = ssl.create_default_context(cafile=str(self.ca_file) if self.ca_file else None)
        try:
            if self.security == "tls":
                server: smtplib.SMTP = smtplib.SMTP_SSL(self.host, self.port, self.domain, timeout=self.timeout, context=context)
            else:
                server = smtplib.SMTP(self.host, self.port, self.domain, timeout=self.timeout)
            with server:
                if self.security == "starttls":
                    server.starttls(context=context)
                if self.user:
                    server.login(self.user, self.password_file.read_text(encoding="utf-8").strip() if self.password_file else "")
                refused = server.send_message(msg)
        except smtplib.SMTPAuthenticationError:
            raise MailFailed("the mail server did not accept Wardroom's login") from None
        except smtplib.SMTPRecipientsRefused:
            raise MailFailed(f"the mail server refused the address {to}") from None
        except smtplib.SMTPResponseException as e:
            raise MailFailed(f"the mail server answered {e.smtp_code}") from None
        except (smtplib.SMTPException, OSError, socket.timeout, ssl.SSLError) as e:
            raise MailFailed(f"the mail server could not be reached ({type(e).__name__})") from None
        if refused:
            raise MailFailed(f"the mail server refused the address {to}")


class MailFailed(RuntimeError):
    pass


def from_environment(env: Mapping[str, str]) -> Mailer | None:
    """None: no mail settings. ValueError says what is wrong with them."""
    def text(name: str) -> str:
        return env.get("WARDROOM_SMTP_" + name, "").strip()
    host = text("HOST")
    if not host:
        return None
    security = text("SECURITY").lower() or "starttls"
    if security not in ("starttls", "tls", "none"):
        raise ValueError("WARDROOM_SMTP_SECURITY must be starttls, tls or none")
    if security == "none":
        try:
            near = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            near = False
        if not near:
            raise ValueError("WARDROOM_SMTP_SECURITY=none is only for a mail server on this machine: notices say who read what")
    if not text("FROM") or "@" not in text("FROM"):
        raise ValueError("WARDROOM_SMTP_FROM has to be the address mail comes from")
    try:
        port = int(text("PORT") or (465 if security == "tls" else 587))
    except ValueError:
        raise ValueError("WARDROOM_SMTP_PORT has to be a number") from None
    pw = text("PASSWORD_FILE")
    return Mailer(host, text("FROM"), port, security, text("USER"), Path(pw).expanduser() if pw else None,
                  Path(text("CA_FILE")).expanduser() if text("CA_FILE") else None)
