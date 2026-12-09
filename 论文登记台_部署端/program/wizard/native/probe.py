"""Verify readiness, login HTML and the employee data gate on each enabled listener."""
from contextlib import closing
import hashlib
import hmac
import http.client
import json
from pathlib import Path
import re
import ssl
import time


HTTPS_PORT = 443


class _PinnedTLS(http.client.HTTPConnection):
    """Connect to loopback, send the configured SNI and authenticate the exact leaf."""
    def __init__(self, hostname, fingerprint, context, timeout, port=HTTPS_PORT):
        super().__init__("127.0.0.1", port, timeout=timeout)
        self.hostname = hostname
        self.fingerprint = fingerprint
        self.context = context

    def connect(self):
        super().connect()
        try:
            self.sock = self.context.wrap_socket(self.sock, server_hostname=self.hostname)
            current = hashlib.sha256(self.sock.getpeercert(binary_form=True)).digest()
            if not hmac.compare_digest(current, self.fingerprint):
                raise RuntimeError("the HTTPS listener presented a different certificate")
        except BaseException:
            self.close()
            raise


def _expected_leaf(path):
    try:
        chain = path.read_text(encoding="ascii")
        leaf = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", chain, re.S)
        if leaf is None:
            raise ValueError("no PEM certificate")
        return hashlib.sha256(ssl.PEM_cert_to_DER_cert(leaf.group())).digest()
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Cannot read the gateway certificate {path}: {error}") from error


def _check(open_connection, host, deadline):
    for path in ("/_lb/ready", "/", "/api/papers"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("gateway acceptance deadline exceeded")
        with closing(open_connection(min(3.0, remaining))) as conn:
            conn.request("GET", path, headers={"Host": host, "Connection": "close"})
            with conn.getresponse() as response:
                if path == "/_lb/ready":
                    if response.status != 200 or response.getheader("X-Paperdesk-Wizard") != "public-v1":
                        raise RuntimeError(f"{path} returned HTTP {response.status} or an invalid readiness marker")
                    body = response.read(2049)
                    if len(body) > 2048:
                        raise RuntimeError(f"{path} readiness body exceeds 2048 bytes")
                    try:
                        payload = json.loads(body)
                    except (UnicodeError, ValueError) as error:
                        raise RuntimeError(f"{path} returned invalid readiness JSON") from error
                    if not isinstance(payload, dict) or payload.get("ok") is not True:
                        raise RuntimeError(f"{path} must report JSON boolean ok=true")
                elif path == "/":
                    if (response.status != 200 or response.getheader("X-Paperdesk-Page") != "registry-v1"
                            or response.headers.get_content_type() != "text/html"
                            or "<title>论文登记台</title>".encode("utf-8") not in response.read(16384)):
                        raise RuntimeError(f"/ did not serve the employee login page (HTTP {response.status})")
                else:
                    if response.status != 401 or response.headers.get_content_type() != "application/json":
                        raise RuntimeError(f"{path} did not require employee login (HTTP {response.status})")
                    body = response.read(2049)
                    if len(body) > 2048:
                        raise RuntimeError(f"{path} returned an oversized error response")
                    try:
                        error = json.loads(body)
                    except (UnicodeError, ValueError) as exc:
                        raise RuntimeError(f"{path} returned invalid JSON") from exc
                    if not isinstance(error, dict) or error.get("code") != "employee_login_required":
                        raise RuntimeError(f"{path} returned an unexpected employee login error")


def verify_gateway(options, config_dir, timeout=90):
    """Require marked readiness and the public registry HTML at every enabled entry."""
    port, web = options["port"], options["web"]
    tunnel_host = f"localhost:{port}"
    endpoints = [
        ("SSH tunnel", tunnel_host, lambda delay: http.client.HTTPConnection("127.0.0.1", port, timeout=delay))
    ]
    team_port = options.get("team_port")
    if team_port:
        team_pin = _expected_leaf(Path(config_dir) / "runtime" / "team" / "tls.crt")
        team_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        team_context.check_hostname = False
        team_context.verify_mode = ssl.CERT_NONE
        for listen_port in dict.fromkeys((team_port, options.get("member_port"))):
            if listen_port is not None:
                endpoints.append((f"网页 TLS {listen_port}", tunnel_host,
                                  lambda delay, p=listen_port: _PinnedTLS("paperdesk-team", team_pin, team_context, delay, p)))
    if web:
        pin = _expected_leaf(Path(config_dir) / "runtime" / "tls" / "tls.crt")
        # Installer has validated the hostname and dates. The exact on-disk leaf is the
        # trust anchor for this probe, including when different private CAs are in use.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        endpoints.append(("HTTPS", web, lambda delay: _PinnedTLS(web, pin, context, delay)))

    deadline = time.monotonic() + timeout
    while True:
        try:
            for label, host, open_connection in endpoints:
                _check(open_connection, host, deadline)
            return
        except (OSError, http.client.HTTPException, RuntimeError) as error:
            remaining = deadline - time.monotonic()
            if remaining <= 1.0:
                if remaining > 0:
                    time.sleep(remaining)
                raise RuntimeError(f"{label} gateway check failed: {error}") from error
            time.sleep(1.0)
