"""Exercise the real HTTP handler on loopback. Only the TypeSafe call is fake."""

import base64
import io
import json
import os
import select
import socket
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection, IncompleteRead
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

import server


def photo(name):
    image = (server.ROOT / "public" / "img" / name).read_bytes()
    return base64.b64encode(image).decode()


CAM = photo("mug.jpg")
DEST = photo("plant.jpg")
REQUEST = {"cam": f"data:image/jpeg;base64,{CAM}", "destination": DEST}
BOX = {"left": 0, "top": 0.2, "right": 0.8, "bottom": 1}


def answer(*, seen=0.93, box=BOX, confidence=0.45, **fields):
    payload = {
        "answers": {
            "where": {"box": box, "confidence": confidence},
            "seen": {"noul": seen},
        },
        **fields,
    }
    return json.dumps(payload).encode()


@pytest.fixture(autouse=True)
def upstream(monkeypatch):
    monkeypatch.setattr(server, "KEY", "test-only")
    monkeypatch.setattr(server, "_calls", [])
    send = Mock(side_effect=lambda *a, **kw: io.BytesIO(answer()))
    monkeypatch.setattr(server.urllib.request, "urlopen", send)
    return send


@pytest.fixture
def request_http():
    with server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,))
        thread.start()

        def send(method="POST", path="/api/box", body=None, headers=None, *, truncate=False):
            if body is None:
                body = json.dumps(REQUEST).encode()
            if headers is None:
                headers = [
                    ("Content-Length", str(len(body))),
                    ("Content-Type", "application/json; charset=utf-8"),
                ]
            conn = HTTPConnection(*httpd.server_address, timeout=3)
            try:
                conn.putrequest(method, path)
                for name, value in headers:
                    conn.putheader(name, value)
                conn.endheaders(body)
                if truncate:
                    conn.sock.shutdown(socket.SHUT_WR)
                response = conn.getresponse()
                data = response.read()
                if response.getheader("Content-Type") == "application/json":
                    assert int(response.getheader("Content-Length")) == len(data)
                    data = json.loads(data)
                return response.status, response.headers, data
            finally:
                conn.close()

        try:
            yield send
        finally:
            httpd.shutdown()
            thread.join()


def test_startup_requires_key():
    result = subprocess.run(
        [sys.executable, "server.py"],
        cwd=server.ROOT,
        env={**os.environ, "TYPESAFE_API_KEY": "", "DRONECAM_PORT": "0"},
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 1
    assert "Set TYPESAFE_API_KEY" in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM shutdown requires POSIX")
def test_service_stops_cleanly():
    env = {
        **os.environ,
        "TYPESAFE_API_KEY": "test-only",
        "DRONECAM_HOST": "127.0.0.1",
        "DRONECAM_PORT": "0",
        "DRONECAM_MODEL": "local-model",
    }
    with subprocess.Popen(
        [sys.executable, "server.py"], cwd=server.ROOT, env=env, stdout=subprocess.PIPE, text=True
    ) as proc:
        try:
            assert select.select([proc.stdout], [], [], 5)[0], "server did not start"
            banner = proc.stdout.readline()
            assert "http://127.0.0.1:" in banner and "local-model" in banner
            assert "test-only" not in banner
            proc.terminate()
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


def test_static_site(request_http, upstream):
    status, headers, page = request_http("GET", "/", b"")
    assert status == 200
    assert b"<title>jev drone cam</title>" in page
    assert headers["Cache-Control"] == "no-cache"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert request_http("GET", "/img/mug.jpg", b"")[2] == base64.b64decode(CAM)
    assert request_http("GET", "/server.py", b"")[0] == 404
    upstream.assert_not_called()


def test_unknown_post(request_http, upstream):
    status, _, result = request_http(path="/api/other", body=b"")
    assert status == 404
    assert result == {"error": "not found"}
    upstream.assert_not_called()


def test_box_round_trip(request_http, upstream, monkeypatch):
    monkeypatch.setattr(server, "MODEL", "requested-model")
    upstream.side_effect = [io.BytesIO(answer(model="served-model"))]
    status, headers, result = request_http()
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert isinstance(result["ms"], int) and result["ms"] >= 0
    assert result == {
        "box": [0, 0.2, 0.8, 1],
        "confidence": 0.45,
        "seen": 0.93,
        "model": "served-model",
        "ms": result["ms"],
    }
    upstream.assert_called_once()
    req = upstream.call_args.args[0]
    assert req.full_url == server.API_URL
    assert req.get_method() == "POST"
    assert upstream.call_args.kwargs["timeout"] == 15
    assert req.get_header("Authorization") == "Bearer test-only"
    assert "Authorization" not in req.headers  # never copied to a redirect
    assert req.get_header("Typesafe-danger-zone-images") == "true"
    assert req.get_header("Content-type") == "application/json"
    sent = json.loads(req.data)
    assert sent["model"] == "requested-model"
    cam, dest = sent["state"]["drone cam"], sent["state"]["destination"]
    assert cam != dest
    assert sent["assets"] == {
        cam: {"type": "image", "format": "jpg", "data_base64": CAM},
        dest: {"type": "image", "format": "jpg", "data_base64": DEST},
    }
    assert sent["questions"]["where"]["type"] == "box"
    assert sent["questions"]["seen"]["type"] == "noul"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ([], 411),
        ([("Content-Length", "-1")], 400),
        ([("Content-Length", "0")], 400),
        ([("Content-Length", "1_0")], 400),
        ([("Content-Length", "2"), ("Content-Length", "2")], 400),
        ([("Content-Length", "5000000")], 413),
        ([("Transfer-Encoding", "chunked")], 400),
        ([("Content-Length", "2"), ("Content-Type", "text/plain")], 415),
        ([("Content-Length", "2")], 415),
    ],
)
def test_bad_request_framing(request_http, upstream, headers, expected):
    status, _, result = request_http(body=b"{}", headers=headers)
    assert status == expected
    assert result["error"]
    upstream.assert_not_called()


def test_short_read_rejects_even_complete_json(request_http, upstream):
    body = json.dumps(REQUEST).encode()
    headers = [("Content-Type", "application/json"), ("Content-Length", str(len(body) + 1))]
    status, _, _ = request_http(body=body, headers=headers, truncate=True)
    assert status == 400
    upstream.assert_not_called()


def test_idle_upload_times_out(request_http, upstream, monkeypatch):
    monkeypatch.setattr(server.Handler, "timeout", 0.1)
    headers = [("Content-Type", "application/json"), ("Content-Length", "10")]
    status, _, _ = request_http(body=b"{", headers=headers)
    assert status == 408
    upstream.assert_not_called()


@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"{",
        b"null",
        b"[]",
        b"{}",
        b"[" * 1500 + b"]" * 1500,
        json.dumps({"cam": CAM}).encode(),
        json.dumps({**REQUEST, "cam": None}).encode(),
        json.dumps({**REQUEST, "destination": 1}).encode(),
    ],
    ids=["encoding", "syntax", "null", "array", "empty", "depth", "missing", "cam", "destination"],
)
def test_bad_body_does_not_spend_quota(request_http, upstream, body):
    status, _, result = request_http(body=body)
    assert status == 400
    assert result["error"]
    assert not server._calls
    upstream.assert_not_called()


@pytest.mark.parametrize(
    "image",
    [
        "",
        "data:",
        "data:image/png;base64," + CAM,
        "!!" + CAM,
        base64.b64encode(b"not a JPEG").decode(),
        base64.b64encode(b"\xff\xd8\xfftruncated").decode(),
    ],
    ids=["empty", "prefix", "mime", "base64", "signature", "truncated"],
)
def test_invalid_jpeg(image):
    with pytest.raises(ValueError):
        server._jpeg_b64(image)


def test_decoded_size_boundary(monkeypatch):
    size = len(base64.b64decode(CAM))
    monkeypatch.setattr(server, "MAX_IMAGE_BYTES", size)
    assert server._jpeg_b64(CAM) == CAM
    monkeypatch.setattr(server, "MAX_IMAGE_BYTES", size - 1)
    with pytest.raises(ValueError):
        server._jpeg_b64(CAM)


def test_rate_limit_expires_after_a_minute(monkeypatch):
    clock = Mock(return_value=10)
    monkeypatch.setattr(server, "time", Mock(monotonic=clock))
    monkeypatch.setattr(server, "RATE_PER_MINUTE", 1)
    assert server._rate_ok()
    clock.return_value = 69.99
    assert not server._rate_ok()
    clock.return_value = 70
    assert server._rate_ok()


def test_call_budget_is_shared_across_threads(monkeypatch):
    monkeypatch.setattr(server, "RATE_PER_MINUTE", 3)
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(lambda _: server._rate_ok(), range(20))) == 3


def test_rate_limit_counts_failed_calls(request_http, upstream, monkeypatch):
    monkeypatch.setattr(server, "RATE_PER_MINUTE", 1)
    upstream.side_effect = TimeoutError()
    assert request_http()[0] == 504
    assert request_http()[0] == 429
    upstream.assert_called_once()


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (HTTPError(server.API_URL, 403, "denied", {}, io.BytesIO(b"private detail")), 502),
        (IncompleteRead(b"private detail"), 502),
        (URLError("private detail"), 504),
        (TimeoutError("private detail"), 504),
    ],
)
def test_service_errors_are_private(request_http, upstream, failure, expected):
    upstream.side_effect = failure
    status, _, result = request_http()
    assert status == expected
    assert result["error"]
    assert "private detail" not in str(result)


def test_optional_metadata(request_http, upstream):
    upstream.side_effect = [io.BytesIO(answer(confidence=None, seen=0))]
    status, _, result = request_http()
    assert status == 200
    assert result["model"] == server.MODEL
    assert result["confidence"] is None
    assert result["seen"] == 0


def test_oversized_reply(request_http, upstream, monkeypatch):
    monkeypatch.setattr(server, "MAX_REPLY_BYTES", len(answer()) - 1)
    assert request_http()[0] == 502


@pytest.mark.parametrize(
    "reply",
    [
        b"not json",
        b"null",
        b"{}",
        answer(answers={"where": None}),
        answer(seen=float("nan")),
        answer(seen=True),
        answer(seen=1.2),
        answer(box={**BOX, "right": "wrong"}),
        answer(box={**BOX, "top": -1}),
        answer(model=3),
        answer(box={**BOX, "left": 1}),
        answer(confidence=False),
    ],
    ids=[
        "syntax",
        "null",
        "missing",
        "shape",
        "nan",
        "bool",
        "range",
        "text",
        "negative",
        "model",
        "reversed",
        "confidence",
    ],
)
def test_malformed_jev_answers_are_gateway_errors(request_http, upstream, reply):
    upstream.side_effect = [io.BytesIO(reply)]
    status, _, result = request_http()
    assert status == 502
    assert result["error"]
