"""Optional Chrome checks. Run separately with pytest tests/browser.py."""

from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

PUBLIC = Path(__file__).resolve().parents[1] / "public"
ORIGIN = "http://dronecam.test"


@pytest.fixture
def page():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        tab = browser.new_page(viewport={"width": 375, "height": 812})
        tab.set_default_timeout(5000)
        # Serve the page and its images from disk. Block all other network traffic.
        files = {f"{ORIGIN}/img/{p.name}": p for p in (PUBLIC / "img").glob("*.jpg")}
        files[f"{ORIGIN}/"] = PUBLIC / "index.html"

        def serve(route):
            path = files.get(route.request.url)
            if path:
                route.fulfill(path=path)
            else:
                route.abort()

        tab.route("**/*", serve)
        yield tab
        browser.close()


def test_pause_ignores_late_response_body(page):
    # Hold the body even after the headers arrive and the user clicks PAUSE.
    page.add_init_script("""
        window.fetch = async (url, options) => {
          window.sentSignal = options.signal;
          return {ok: true, json: () => new Promise(resolve => {
            window.release = () => resolve({box:[0,0,1,1], seen:0.99, ms:99, model:"stale"});
          })};
        };
    """)
    page.goto(ORIGIN)
    page.wait_for_function("!!window.release", timeout=5000)
    initial = page.locator("#model").inner_text()
    page.locator("#play").click()
    page.evaluate("window.release()")
    assert page.evaluate("window.sentSignal.aborted")
    expect(page.locator("#model")).to_have_text(initial)
    expect(page.locator("#status")).to_have_text("READY")


def test_rate_limit_stops_until_play(page):
    page.route(
        f"{ORIGIN}/api/box", lambda route: route.fulfill(status=429, json={"error": "slow down"})
    )
    page.goto(ORIGIN)
    expect(page.locator("#err")).to_have_text("slow down")
    expect(page.locator("#play")).to_have_text("PLAY")
    expect(page.locator("#rec.on")).to_have_count(0)

    reply = {"box": [0.3, 0.4, 0.7, 0.6], "seen": 0.94, "ms": 10}
    page.route(f"{ORIGIN}/api/box", lambda route: route.fulfill(json=reply))
    page.locator("#play").click()
    expect(page.locator("#status")).to_have_text("ARRIVED")
    expect(page.locator("#err")).to_be_empty()


def test_pause_while_room_loads(page):
    held = []
    page.route(f"{ORIGIN}/img/room.jpg", lambda route: held.append(route))
    with page.expect_request(f"{ORIGIN}/img/room.jpg"):
        page.goto(ORIGIN, wait_until="domcontentloaded")
    page.locator("#play").click()
    held[0].fulfill(path=PUBLIC / "img" / "room.jpg")
    page.wait_for_function("document.getElementById('tcam').naturalWidth > 0")
    # Wait through the startup delay. A paused page must never start a paid call.
    page.wait_for_timeout(1000)
    expect(page.locator("#callmeta")).to_be_empty()


@pytest.mark.parametrize("width,height", [(382, 580), (594, 368), (669, 867), (951, 585)])
def test_responsive_camera_and_controls(page, width, height):
    page.route(f"{ORIGIN}/api/box", lambda route: route.fulfill(status=429, json={"error": "test"}))
    page.set_viewport_size({"width": width, "height": height})
    page.goto(ORIGIN)
    expect(page.locator("#targets .t")).to_have_count(4)
    for control in page.locator("button, #rthr").all():
        box = control.bounding_box()
        assert min(box["width"], box["height"]) >= 44
        assert 0 <= box["x"] <= width - box["width"]
    if width > height:
        call = page.locator("#call").bounding_box()
        camera = page.locator("#cam").bounding_box()
        assert call["x"] + call["width"] <= camera["x"]
        assert camera["x"] + camera["width"] - call["x"] >= width * 0.85
        for panel in page.locator("#cam, #tray, #thr").all():
            box = panel.bounding_box()
            assert 0 <= box["y"] <= height - box["height"]
