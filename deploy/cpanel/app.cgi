#!/home/TEN_CPANEL/botapp/venv/bin/python
"""cPanel has no Python web app support, so admin pages and payment webhooks arrive here as
CGI, one process per request. Telegram updates do not (app/worker/cpanel_cron.py polls them).

Fast path: the cron runner serves the app on a private unix socket; forward the request there
(no heavy imports, well under a second). Between runs the socket is gone: run the FastAPI app
in this process instead (~4 s, mostly importing aiogram).
"""

import http.client
import os
import socket
import sys
from urllib.parse import unquote

# Đổi TEN_CPANEL (cả ở dòng đầu file) thành tên tài khoản cPanel của bạn.
APP_DIR = "/home/TEN_CPANEL/botapp/src"
SOCKET = "/home/TEN_CPANEL/botapp/run/web.sock"  # must match WEB_SOCKET in app/worker/cpanel_cron.py
HOP_BY_HOP = {"connection", "keep-alive", "transfer-encoding", "upgrade", "te", "trailers"}


def forward_to_runner() -> bool:
    """Return False only if the runner is not listening, so nothing has been sent yet."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(120)
    try:
        sock.connect(SOCKET)
    except OSError:
        sock.close()
        return False
    conn = http.client.HTTPConnection("localhost", timeout=120)
    conn.sock = sock
    env = os.environ
    headers = {
        key[5:].replace("_", "-").title(): value
        for key, value in env.items()
        if key.startswith("HTTP_") and key[5:].replace("_", "-").lower() not in HOP_BY_HOP
    }
    if env.get("CONTENT_TYPE"):
        headers["Content-Type"] = env["CONTENT_TYPE"]
    length = int(env.get("CONTENT_LENGTH") or 0)
    body = sys.stdin.buffer.read(length) if length else None
    out = sys.stdout.buffer
    try:
        method, uri = env.get("REQUEST_METHOD", "GET"), env.get("REQUEST_URI", "/")
        conn.request(method, uri, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
    except Exception:
        # The request may already have been handled (e.g. a payment webhook), so never retry it
        # in-process; the sender sees 502 and can retry.
        out.write(b"Status: 502 Bad Gateway\r\nContent-Type: text/plain\r\n\r\nBad gateway\n")
        return True
    finally:
        conn.close()
    out.write(f"Status: {resp.status} {resp.reason}\r\n".encode("latin-1"))
    for key, value in resp.getheaders():
        if key.lower() not in HOP_BY_HOP and key.lower() != "content-length":
            out.write(f"{key}: {value}\r\n".encode("latin-1"))
    out.write(f"Content-Length: {len(data)}\r\n\r\n".encode("latin-1"))
    out.write(data)
    out.flush()
    return True


if not forward_to_runner():
    sys.path.insert(0, APP_DIR)
    os.chdir(APP_DIR)  # Settings read .env from the working directory.

    # Route on the URL the visitor asked for, not on the rewritten /app.cgi path.
    os.environ["PATH_INFO"] = unquote(os.environ.get("REQUEST_URI", "/").split("?", 1)[0])
    os.environ["SCRIPT_NAME"] = ""

    from wsgiref.handlers import CGIHandler

    from a2wsgi import ASGIMiddleware

    from app.web.main import app

    CGIHandler().run(ASGIMiddleware(app))
