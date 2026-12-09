"""Acceptance smoke (LOCKED): the gamified GUI renders for a viewer in a real browser (Playwright + local Chrome),
the planner is read-only for viewers, and a screenshot is written to var/screenshots/."""
import pathlib, sys, threading
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "src"))
from playwright.sync_api import sync_playwright
from orchestrator import auth as A, config as C, events as E, ingest as I, release as R, web as W

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_gui_smoke_viewer(tmp_path):
    c = C.load(env={"CHIEF_RELEASE_STORE": "file", "CHIEF_RELEASE_FILE_DIR": str(tmp_path / "ev"),
                    "CHIEF_RELEASE_VAR_DIR": str(tmp_path / "rv")})
    s = E.store(c); I.backfill(s, ROOT / "release/den-backfill.yaml")
    users = A.Users({"vic": {"hash": A.hash_password("pw-viewer", iterations=1000), "role": "viewer"}})
    srv = W.make_server(c, users=users, store=s, lanes=lambda cfg: {"den": []}, port=0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    shot = ROOT / "var/screenshots/release-gui-smoke.png"; shot.parent.mkdir(parents=True, exist_ok=True)
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(channel="chrome", headless=True)
            pg = b.new_page(viewport={"width": 1400, "height": 1000})
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/")
            pg.fill("#user", "vic"); pg.fill("#password", "pw-viewer"); pg.click("#login-btn")
            pg.wait_for_selector("#timeline .feature")
            assert pg.locator("#whoami").inner_text().strip().endswith("viewer")
            assert pg.locator("#timeline .feature").count() == 4
            assert pg.locator("#planner button.act").first.is_disabled()
            pg.screenshot(path=str(shot), full_page=True)
            b.close()
    finally:
        srv.shutdown()
    assert shot.stat().st_size > 10_000
