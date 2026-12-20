"""Contract tests for the direct TLS SMTP email transport."""

from __future__ import annotations

import importlib
import ipaddress
import socket
import ssl
import threading
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from pydantic import SecretStr

from backend.constants import AppEnv, EmailPluginName
from backend.email import (
    EmailConfigurationError,
    EmailTransportError,
    PartialDeliveryError,
    build_email_plugin,
)
from backend.services.mailer import PreparedEmail
from backend.settings import AppSettings

smtp_lib: Any = importlib.import_module("smtplib")


class _SmtpServer:
    """Typed SMTP transport double recording connection, TLS, auth, and batch behavior."""

    def __init__(self, *, starttls: bool = True, fail_indexes: set[int] | None = None) -> None:
        """Start with no I/O and the configured STARTTLS/refusal behavior."""
        self.starttls_available = starttls
        self.fail_indexes = fail_indexes or set()
        self.ehlo_count = 0
        self.started_tls = False
        self.logged_in: tuple[str, str] | None = None
        self.sent: list[EmailMessage] = []
        self.quit_called = False

    def ehlo(self) -> tuple[int, bytes]:
        """Record an SMTP greeting or post-STARTTLS refresh."""
        self.ehlo_count += 1
        return 250, b"hello"

    def has_extn(self, extension: str) -> bool:
        """Report the configured STARTTLS extension state."""
        return extension == "starttls" and self.starttls_available

    def starttls(self, *, context: object) -> tuple[int, bytes]:
        """Record a TLS upgrade without inspecting the test context."""
        assert context is not None
        self.started_tls = True
        return 220, b"ready"

    def login(self, username: str, password: str) -> tuple[int, bytes]:
        """Record the submitted sender credentials."""
        self.logged_in = (username, password)
        return 235, b"authenticated"

    def send_message(self, message: EmailMessage) -> dict[str, tuple[int, bytes]]:
        """Record a message and report a per-recipient refusal when requested."""
        index = len(self.sent)
        self.sent.append(message)
        if index in self.fail_indexes:
            return {str(message["To"]): (550, b"recipient refused")}
        return {}

    def quit(self) -> tuple[int, bytes]:
        """Record graceful SMTP cleanup."""
        self.quit_called = True
        return 221, b"bye"


class _LoopbackTlsSmtpServer:
    """Single-connection SMTP server that upgrades a real loopback socket with STARTTLS."""

    def __init__(self, tmp_path: Path) -> None:
        """Generate an ephemeral certificate and bind a free loopback port."""
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now = datetime.now(UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=5))
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(key, hashes.SHA256())
        )
        cert_path = tmp_path / "smtp-test-cert.pem"
        key_path = tmp_path / "smtp-test-key.pem"
        cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        self._server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._server_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self._server_context.load_cert_chain(cert_path, key_path)
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = int(self._listener.getsockname()[1])
        self.messages: list[bytes] = []
        self.tls_used = False
        self.errors: list[Exception] = []
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> _LoopbackTlsSmtpServer:
        """Start accepting the one expected SMTP connection."""
        self._thread.start()
        return self

    def __exit__(self, *_args: object) -> None:
        """Stop the listener and wait briefly for the server thread to finish."""
        self._listener.close()
        self._thread.join(timeout=5)
        assert not self._thread.is_alive()
        assert self.errors == []

    @staticmethod
    def _line(sock: socket.socket) -> bytes:
        """Read one CRLF-terminated SMTP command from a stream socket."""
        data = bytearray()
        while not data.endswith(b"\r\n"):
            chunk = sock.recv(1)
            if not chunk:
                break
            data.extend(chunk)
        return bytes(data)

    @staticmethod
    def _reply(sock: socket.socket, text: bytes) -> None:
        """Send one SMTP protocol reply."""
        sock.sendall(text + b"\r\n")

    def _serve(self) -> None:
        """Implement the minimal STARTTLS SMTP conversation used by smtplib."""
        try:
            connection, _ = self._listener.accept()
            with connection:
                self._reply(connection, b"220 localhost ready")
                assert self._line(connection).upper().startswith(b"EHLO ")
                self._reply(connection, b"250-localhost")
                self._reply(connection, b"250 STARTTLS")
                assert self._line(connection).upper() == b"STARTTLS\r\n"
                self._reply(connection, b"220 begin TLS")
                with self._server_context.wrap_socket(connection, server_side=True) as tls_socket:
                    self.tls_used = True
                    assert self._line(tls_socket).upper().startswith(b"EHLO ")
                    self._reply(tls_socket, b"250-localhost")
                    self._reply(tls_socket, b"250 AUTH PLAIN LOGIN")
                    auth = self._line(tls_socket).upper()
                    if auth.startswith(b"AUTH PLAIN"):
                        self._reply(tls_socket, b"235 authenticated")
                    else:
                        self._reply(tls_socket, b"334 VXNlcm5hbWU6")
                        self._line(tls_socket)
                        self._reply(tls_socket, b"334 UGFzc3dvcmQ6")
                        self._line(tls_socket)
                        self._reply(tls_socket, b"235 authenticated")
                    for _ in range(3):
                        assert self._line(tls_socket).upper().startswith(b"MAIL FROM:")
                        self._reply(tls_socket, b"250 sender ok")
                        assert self._line(tls_socket).upper().startswith(b"RCPT TO:")
                        self._reply(tls_socket, b"250 recipient ok")
                        assert self._line(tls_socket).upper() == b"DATA\r\n"
                        self._reply(tls_socket, b"354 end with dot")
                        data = bytearray()
                        while True:
                            line = self._line(tls_socket)
                            if line == b".\r\n":
                                break
                            data.extend(line)
                        self.messages.append(bytes(data))
                        self._reply(tls_socket, b"250 queued")
                    assert self._line(tls_socket).upper() == b"QUIT\r\n"
                    self._reply(tls_socket, b"221 bye")
        except (AssertionError, OSError, ValueError) as exc:
            self.errors.append(exc)


def _settings(*, port: int = 587) -> AppSettings:
    """Build complete SMTP settings for isolated transport tests."""
    return AppSettings(
        app_env=AppEnv.TEST,
        smtp_host="127.0.0.1",
        smtp_port=port,
        smtp_sender_email="sender@example.com",
        smtp_app_password=SecretStr(" app-password "),
    )


def _messages() -> list[PreparedEmail]:
    """Return a small batch with unique recipient addresses."""
    return [
        PreparedEmail(
            to=f"johndoe{index}@example.com",
            subject=f"Subject {index}",
            plain_body=f"Plain {index}",
            html_body=f"<p>HTML {index}</p>",
        )
        for index in range(3)
    ]


def test_smtp_plugin_requires_complete_configuration() -> None:
    """The selected SMTP plugin fails closed when any required credential is absent."""
    with pytest.raises(EmailConfigurationError, match="incomplete or invalid"):
        build_email_plugin(EmailPluginName.SMTP, AppSettings(smtp_host="smtp.example.com"))


@pytest.mark.parametrize("port", [587, 465])
async def test_smtp_plugin_reuses_one_authenticated_tls_connection(
    monkeypatch: pytest.MonkeyPatch, port: int
) -> None:
    """Both supported modes use one TLS connection and one login per batch."""
    server = _SmtpServer()
    constructor_calls: list[dict[str, Any]] = []

    def connect(*, host: str, port: int, **kwargs: object) -> _SmtpServer:
        """Capture SMTP constructor arguments and return the shared fake server."""
        constructor_calls.append({"host": host, "port": port, **kwargs})
        return server

    monkeypatch.setattr(smtp_lib, "SMTP", connect)
    monkeypatch.setattr(smtp_lib, "SMTP_SSL", connect)
    plugin = build_email_plugin(EmailPluginName.SMTP, _settings(port=port))

    assert await plugin.send_messages(_messages()) == 3
    assert len(constructor_calls) == 1
    assert server.logged_in == ("sender@example.com", "app-password")
    assert server.ehlo_count >= 1
    assert server.started_tls is (port == 587)
    assert len(server.sent) == 3
    assert all(message["From"] is not None for message in server.sent)
    assert all(message["Date"] is not None for message in server.sent)
    assert all(message["Message-ID"] is not None for message in server.sent)
    assert all(message["X-Unsent"] is None for message in server.sent)
    assert server.quit_called is True


async def test_smtp_plugin_sends_a_real_loopback_starttls_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real loopback TLS session authenticates and transfers one complete batch."""
    with _LoopbackTlsSmtpServer(tmp_path) as server:
        client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_context.check_hostname = False
        client_context.verify_mode = ssl.CERT_NONE
        monkeypatch.setattr(ssl, "create_default_context", lambda: client_context)
        plugin = build_email_plugin(EmailPluginName.SMTP, _settings(port=server.port))
        assert await plugin.send_messages(_messages()) == 3
        assert server.tls_used is True
        assert len(server.messages) == 3
        assert all(b"X-Unsent: 1" not in message for message in server.messages)


async def test_smtp_plugin_reports_partial_refusals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Per-recipient SMTP refusal indexes survive the plugin boundary."""
    server = _SmtpServer(fail_indexes={1})
    monkeypatch.setattr(smtp_lib, "SMTP", lambda **_kwargs: server)
    plugin = build_email_plugin(EmailPluginName.SMTP, _settings())

    with pytest.raises(PartialDeliveryError) as error:
        await plugin.send_messages(_messages())
    assert error.value.sent == 2
    assert error.value.failed_indexes == frozenset({1})
    assert server.quit_called is True


async def test_smtp_587_aborts_before_login_without_starttls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Port 587 refuses to submit credentials when STARTTLS is unavailable."""
    server = _SmtpServer(starttls=False)
    monkeypatch.setattr(smtp_lib, "SMTP", lambda **_kwargs: server)
    plugin = build_email_plugin(EmailPluginName.SMTP, _settings())

    with pytest.raises(EmailConfigurationError, match="STARTTLS"):
        await plugin.send_messages(_messages())
    assert server.logged_in is None
    assert server.sent == []
    assert server.quit_called is True


@pytest.mark.parametrize("failure", [smtp_lib.SMTPException("relay detail"), OSError("banner")])
async def test_smtp_plugin_redacts_pre_send_failures(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    """Authentication and connection errors never escape raw provider detail."""

    def fail_connect(**_kwargs: object) -> _SmtpServer:
        """Raise the configured implementation-specific connection error."""
        raise failure

    monkeypatch.setattr(smtp_lib, "SMTP", fail_connect)
    plugin = build_email_plugin(EmailPluginName.SMTP, _settings())
    with pytest.raises(EmailTransportError) as error:
        await plugin.send_messages(_messages())
    assert "relay detail" not in str(error.value)
    assert "banner" not in str(error.value)


def test_prepared_email_smtp_message_has_outbound_headers_only() -> None:
    """RFC 5322 outbound MIME includes delivery headers and omits draft markers."""
    prepared = PreparedEmail(
        to="johndoe@example.com",
        subject="A subject",
        plain_body="Plain body",
        html_body="<p>HTML body</p>",
    )
    message = prepared.to_smtp_message(
        sender_email="sender@example.com", sender_name="Secret Santa 2026"
    )
    assert message["From"] == "Secret Santa 2026 <sender@example.com>"
    assert message["To"] == "johndoe@example.com"
    assert message["Subject"] == "A subject"
    assert message["Date"] is not None
    assert message["Message-ID"] is not None
    assert message["X-Unsent"] is None
    assert message.get_body(preferencelist=("plain",)) is not None
    assert message.get_body(preferencelist=("html",)) is not None


@pytest.mark.parametrize("field", ["to", "subject"])
def test_prepared_email_smtp_message_rejects_header_injection(field: str) -> None:
    """Outbound MIME construction rejects CRLF in recipient and subject headers."""
    values = {
        "to": "johndoe@example.com",
        "subject": "A subject",
        "plain_body": "Plain",
        "html_body": "<p>HTML</p>",
    }
    values[field] = f"{values[field]}\r\nBcc: attacker@example.com"
    if field == "to":
        with pytest.raises(ValueError, match="forbidden control"):
            PreparedEmail(
                to=values["to"],
                subject=values["subject"],
                plain_body=values["plain_body"],
                html_body=values["html_body"],
            )
        return
    prepared = PreparedEmail(
        to=values["to"],
        subject=values["subject"],
        plain_body=values["plain_body"],
        html_body=values["html_body"],
    )
    with pytest.raises(ValueError, match="forbidden control"):
        prepared.to_smtp_message(sender_email="sender@example.com", sender_name="Secret Santa 2026")
