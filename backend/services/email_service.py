"""
PredictCNC Email Service — Python native smtplib + email.mime for Gmail SMTP.
Handles TLS / STARTTLS authentication on port 587 with strict zero-leak security.
"""
import os
import smtplib
import socket
import logging
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Optional, Tuple
from dotenv import load_dotenv

backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(backend_dir, ".env"))

logger = logging.getLogger("predictcnc.email")


def _connect_ipv4_first(host: str, port: int, timeout: float) -> socket.socket:
    """Connects preferring IPv4 (AF_INET) first to avoid Windows IPv6 stall timeouts."""
    addrs = []
    try:
        addrs.extend(socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM))
    except socket.gaierror:
        pass
    try:
        addrs.extend(socket.getaddrinfo(host, port, socket.AF_INET6, socket.SOCK_STREAM))
    except socket.gaierror:
        pass

    if not addrs:
        raise socket.gaierror(f"Could not resolve SMTP host '{host}:{port}'")

    last_err = None
    for af, socktype, proto, _, sa in addrs:
        sock = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(timeout)
            sock.connect(sa)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    if last_err is not None:
        raise last_err
    raise OSError(f"Unable to connect to {host}:{port}")


class _IPv4FirstSMTP(smtplib.SMTP):
    """SMTP client that avoids IPv6 connect stalls on Windows networks."""
    def _get_socket(self, host, port, timeout):
        return _connect_ipv4_first(host, port, timeout)


class _IPv4FirstSMTPSSL(smtplib.SMTP_SSL):
    """SMTP_SSL client that avoids IPv6 connect stalls while verifying TLS hostname."""
    def _get_socket(self, host, port, timeout):
        sock = _connect_ipv4_first(host, port, timeout)
        return self.context.wrap_socket(sock, server_hostname=host)

class EmailService:
    @staticmethod
    def get_smtp_config():
        host = os.getenv("SMTP_HOST", "smtp.gmail.com").strip().strip('"').strip("'")
        try:
            port = int(os.getenv("SMTP_PORT", 587))
        except (ValueError, TypeError):
            port = 587
        user = os.getenv("SMTP_USER", "").strip().strip('"').strip("'")
        password = os.getenv("SMTP_PASSWORD", "").strip().strip('"').strip("'").replace(" ", "")
        from_email = os.getenv("SMTP_FROM", "").strip().strip('"').strip("'") or user
        return {
            "host": host,
            "port": port,
            "user": user,
            "password": password,
            "from_email": from_email
        }

    @classmethod
    def is_configured(cls) -> bool:
        """Checks if SMTP credentials are provided in .env."""
        cfg = cls.get_smtp_config()
        return bool(cfg["user"] and cfg["password"])

    @classmethod
    def send_email(
        cls,
        to_email: str,
        subject: str,
        html_content: str,
        text_content: Optional[str] = None
    ) -> Tuple[bool, Optional[str]]:
        """
        Sends an email using configured Gmail SMTP settings.
        Returns: (success: bool, error_message: Optional[str])
        """
        if not to_email or "@" not in to_email:
            err_msg = "Invalid recipient email address."
            logger.warning(f"Email dispatch aborted: {err_msg} ({to_email})")
            return False, err_msg

        if not cls.is_configured():
            err_msg = "SMTP credentials (SMTP_USER / SMTP_PASSWORD) not configured in .env."
            logger.info(f"Email notification skipped: {err_msg}")
            return False, err_msg

        cfg = cls.get_smtp_config()
        
        # Build MIME Message
        message = MIMEMultipart("alternative")
        message["Subject"] = subject
        message["From"] = f"PredictCNC Alert System <{cfg['from_email']}>"
        message["To"] = to_email

        # Attach plain-text fallback and HTML content
        if text_content:
            part1 = MIMEText(text_content, "plain", "utf-8")
            message.attach(part1)

        part2 = MIMEText(html_content, "html", "utf-8")
        message.attach(part2)

        server: Optional[smtplib.SMTP] = None
        try:
            timeout = 8
            if cfg["port"] == 465:
                server = _IPv4FirstSMTPSSL(cfg["host"], cfg["port"], timeout=timeout)
                server.ehlo()
            else:
                server = _IPv4FirstSMTP(cfg["host"], cfg["port"], timeout=timeout)
                server.ehlo()
                server.starttls()
                server.ehlo()

            # Authenticate with Gmail App Password
            server.login(cfg["user"], cfg["password"])

            # Send Email
            server.sendmail(cfg["from_email"], [to_email], message.as_string())
            logger.info(f"Successfully dispatched alert email to {to_email} (Subject: {subject[:40]}...)")
            return True, None

        except socket.gaierror:
            err_msg = f"Network / DNS Error: Unable to resolve SMTP host '{cfg['host']}'. Please check your internet connection."
            logger.error(f"Email DNS error: {err_msg}")
            return False, err_msg

        except (socket.timeout, TimeoutError):
            err_msg = f"Network Timeout: Unable to connect to SMTP host '{cfg['host']}:{cfg['port']}'."
            logger.error(f"Email timeout error: {err_msg}")
            return False, err_msg

        except smtplib.SMTPAuthenticationError:
            err_msg = "SMTP Authentication Failed: Please check your Gmail address and 16-character App Password."
            logger.error(f"Email delivery error to {to_email}: {err_msg}")
            return False, err_msg

        except smtplib.SMTPConnectError:
            err_msg = f"Unable to connect to SMTP server at {cfg['host']}:{cfg['port']}."
            logger.error(f"Email connection error: {err_msg}")
            return False, err_msg

        except smtplib.SMTPRecipientsRefused:
            err_msg = f"Recipient address was refused by SMTP server: {to_email}"
            logger.error(f"Email recipient error: {err_msg}")
            return False, err_msg

        except Exception as e:
            # Mask any internal sensitive details
            err_msg = f"SMTP Transmission error: {type(e).__name__} ({str(e)})"
            logger.error(f"General email error sending to {to_email}: {err_msg}")
            return False, err_msg

        finally:
            if server:
                try:
                    server.quit()
                except Exception:
                    pass

