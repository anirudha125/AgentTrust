"""Published synthetic-only entry point. Live mode requires direct TLS."""

import os
import socket
import ssl
import sys
from pathlib import Path
from urllib.request import urlopen

import uvicorn

from api import PublicLive, create_app
from public_usage import Limits, UsageLedger


def settings():
    host = os.environ.get("AGENTTRUST_BROWSER_HOST", "127.0.0.1")
    port = os.environ.get("AGENTTRUST_PORT", "8502")
    cert = os.getenv("AGENTTRUST_TLS_CERT")
    key = os.getenv("AGENTTRUST_TLS_KEY")
    if bool(cert) != bool(key):
        raise ValueError("Both TLS files are required.")
    authority = host if cert and port == "443" else f"{host}:{port}"
    return host, authority, cert, key


def live_settings(cert: str | None) -> PublicLive | None:
    if os.getenv("AGENTTRUST_PUBLIC_LIVE") != "1":
        return None
    if (not cert or os.getenv("AGENTTRUST_PUBLIC_HTTPS_VERIFIED") != "1"
            or os.getenv("AGENTTRUST_PUBLIC_QUOTA_REVIEWED") != "1"):
        raise ValueError("Public live mode requires verified public HTTPS and a reviewed account quota.")
    directory = Path(os.environ["AGENTTRUST_PUBLIC_USAGE_DIR"])
    secret = Path(os.environ["AGENTTRUST_GROQ_KEY_FILE"]).read_text(encoding="utf-8").strip()
    if not secret or not directory.is_dir():
        raise ValueError("Public live mode requires a server secret file and durable usage directory.")
    return PublicLive(secret, UsageLedger(directory / "usage.sqlite3", Limits.from_environment()),
                      directory / "disable-live")


def healthcheck(host: str, authority: str, cert: str | None) -> None:
    if not cert:
        for path, expected in (("/api/health", b'{"status":"ok"}'), ("/", b"<html")):
            with urlopen(f"http://127.0.0.1:8501{path}", timeout=2) as response:
                assert expected in response.read()
        return
    for path, expected in (("/api/health", b'{"status":"ok"}'), ("/", b"<html")):
        with socket.create_connection(("127.0.0.1", 8501), timeout=2) as tcp:
            with ssl.create_default_context().wrap_socket(tcp, server_hostname=host) as stream:
                stream.sendall(f"GET {path} HTTP/1.1\r\nHost: {authority}\r\nConnection: close\r\n\r\n".encode())
                response = stream.makefile("rb").read()
                assert response.startswith(b"HTTP/1.1 200 ") and expected in response


if __name__ == "__main__":
    host, authority, cert, key = settings()
    if sys.argv[1:] == ["--healthcheck"]:
        healthcheck(host, authority, cert)
    else:
        live = live_settings(cert)
        uvicorn.run(create_app(published_authority=authority, published_tls=bool(cert), public_live=live),
                    host="0.0.0.0", port=8501, workers=1, proxy_headers=False, limit_concurrency=64,
                    timeout_keep_alive=5, ssl_certfile=cert, ssl_keyfile=key)
