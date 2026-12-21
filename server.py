"""jev drone cam: a drone that finds a photo in a room by asking jev.

Serves public/ and one endpoint, POST /api/box, which sends a drone-cam frame
and a destination photo to jev on TypeSafe's API. The key stays server-side.

Run: TYPESAFE_API_KEY=... python3 server.py   (listens on 127.0.0.1:9470)
Env: TYPESAFE_API_KEY (required), DRONECAM_HOST, DRONECAM_PORT, DRONECAM_MODEL
"""

from __future__ import annotations

import base64
import json
import os
import signal
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.client import HTTPException
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HOST = os.environ.get("DRONECAM_HOST", "127.0.0.1")
PORT = int(os.environ.get("DRONECAM_PORT", "9470"))
API_URL = "https://api.typesafe.ai/v1/systemone"
MODEL = os.environ.get("DRONECAM_MODEL", "jev-1.14.0")
MAX_IMAGE_BYTES = 1_500_000
MAX_REQUEST_BYTES = 4_200_000  # two base64 images plus JSON overhead
MAX_REPLY_BYTES = 256_000
RATE_PER_MINUTE = 90  # bounds spend: about $0.0001 per call


KEY = os.environ.get("TYPESAFE_API_KEY") or ""
_calls: list[float] = []
_lock = threading.Lock()


def _rate_ok() -> bool:
    with _lock:
        now = time.monotonic()
        _calls[:] = [t for t in _calls if now - t < 60]
        if len(_calls) >= RATE_PER_MINUTE:
            return False
        _calls.append(now)
        return True


def _jpeg_b64(data_url: str) -> str:
    """'data:image/jpeg;base64,...' or bare base64 -> validated base64."""
    if not isinstance(data_url, str):
        raise TypeError("expected a string")
    b64 = data_url.removeprefix("data:image/jpeg;base64,")
    raw = base64.b64decode(b64, validate=True)
    if (
        len(raw) > MAX_IMAGE_BYTES
        or not raw.startswith(b"\xff\xd8\xff")
        or not raw.endswith(b"\xff\xd9")
    ):
        raise ValueError("expected a JPEG up to 1.5 MB")
    return b64


def ask_box(cam_b64: str, dest_b64: str) -> dict:
    cam, dst = f"img-{uuid.uuid4()}", f"img-{uuid.uuid4()}"
    body = {
        "model": MODEL,
        "state": {"drone cam": cam, "destination": dst},
        "assets": {
            cam: {"type": "image", "format": "jpg", "data_base64": cam_b64},
            dst: {"type": "image", "format": "jpg", "data_base64": dest_b64},
        },
        "questions": {
            "where": {
                "type": "box",
                "instructions": "Where is the object shown in `destination` in `drone cam`?",
            },
            # A Box always returns a box, and its confidence could not tell the
            # rubber plant from the rattan basket (0.35 vs 0.46). This yes/no
            # question in the same call does (0.93 vs 0.03), so it is the gate.
            "seen": {
                "type": "noul",
                "instructions": "Is the specific object shown in `destination` visible in `drone cam`?",
            },
        },
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "TypeSafe-Danger-Zone-Images": "true",
            "User-Agent": "jev-dronecam",
        },
    )
    req.add_unredirected_header("Authorization", f"Bearer {KEY}")
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = resp.read(MAX_REPLY_BYTES + 1)
    ms = int((time.monotonic() - t0) * 1000)
    if len(data) > MAX_REPLY_BYTES:
        raise ValueError("oversized jev response")
    return _result(json.loads(data), ms)


def _result(payload: dict, ms: int) -> dict:
    answers = payload["answers"]
    where = answers["where"]
    box = where["box"]
    coords = [box[k] for k in ("left", "top", "right", "bottom")]
    seen = answers["seen"]["noul"]
    confidence = where.get("confidence")
    model = payload.get("model", MODEL)

    # Only pass normalized numbers to the canvas and flight controller.
    values = [*coords, seen]
    if confidence is not None:
        values.append(confidence)
    if any(type(v) not in (int, float) or not 0 <= v <= 1 for v in values):
        raise ValueError("invalid score or coordinate")
    if coords[0] > coords[2] or coords[1] > coords[3] or not isinstance(model, str):
        raise ValueError("invalid box or model")
    return {"box": coords, "confidence": confidence, "seen": seen, "ms": ms, "model": model}


class Handler(SimpleHTTPRequestHandler):
    timeout = 15  # bound idle client reads, including incomplete uploads

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "public"), **kw)

    def log_message(self, fmt, *args):  # quiet static logs, keep API lines
        if getattr(self, "path", "").startswith("/api/"):
            super().log_message(fmt, *args)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store" if self.command == "POST" else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def _json(self, code: int, obj: dict) -> None:
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path != "/api/box":
            return self._json(404, {"error": "not found"})
        if "Transfer-Encoding" in self.headers:
            return self._json(400, {"error": "transfer encoding unsupported"})
        lengths = self.headers.get_all("Content-Length")
        if not lengths:
            return self._json(411, {"error": "content length required"})
        length = lengths[0].strip()
        if len(lengths) != 1 or not length.isascii() or not length.isdecimal():
            return self._json(400, {"error": "invalid content length"})
        length = length.lstrip("0") or "0"
        if len(length) > len(str(MAX_REQUEST_BYTES)) or int(length) > MAX_REQUEST_BYTES:
            return self._json(413, {"error": "request too large"})
        n = int(length)
        if not n:
            return self._json(400, {"error": "empty request"})
        if self.headers.get_content_type() != "application/json":
            return self._json(415, {"error": "expected application/json"})

        try:
            data = self.rfile.read(n)
            if len(data) != n:
                return self._json(400, {"error": "incomplete request"})
            req = json.loads(data)
            cam = _jpeg_b64(req["cam"])
            destination = _jpeg_b64(req["destination"])
        except TimeoutError:
            return self._json(408, {"error": "upload timed out"})
        except (KeyError, TypeError, ValueError, RecursionError):
            return self._json(400, {"error": "expected JSON with cam and destination JPEGs"})

        if not _rate_ok():
            return self._json(429, {"error": "slow down"})
        try:
            result = ask_box(cam, destination)
        except urllib.error.HTTPError as exc:
            exc.close()
            return self._json(502, {"error": f"jev HTTP {exc.code}"})
        except (HTTPException, KeyError, TypeError, ValueError, RecursionError):
            return self._json(502, {"error": "invalid jev response"})
        except OSError:
            return self._json(504, {"error": "jev unreachable"})
        self._json(200, result)


if __name__ == "__main__":
    if not KEY:
        raise SystemExit("Set TYPESAFE_API_KEY to your TypeSafe API key.")
    with ThreadingHTTPServer((HOST, PORT), Handler) as server:
        # Exit cleanly on SIGTERM so a service manager can restart the server.
        signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
        print(f"jev drone cam on http://{HOST}:{server.server_port}  (model {MODEL})", flush=True)
        server.serve_forever()
