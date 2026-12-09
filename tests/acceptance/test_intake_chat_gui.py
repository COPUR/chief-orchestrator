"""Acceptance (real browser, Playwright + local Chrome): the intake chat panel. A release manager drafts a work item, the
assistant asks for what is missing, Confirm stays disabled until the draft is complete, and submitting needs the explicit
confirm dialog. The submission is handed to the intake workflow on the ISOLATED acceptance Temporal only."""
import pathlib, sys, threading, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from playwright.sync_api import sync_playwright
import intakefx as F
from test_intake_journeys import World, acc  # noqa: F401  (module-scoped acceptance Temporal fixture)
from orchestrator import auth as A, web as W
from orchestrator.intake import chat as CH, core as IC

ROOT = F.ROOT


def test_chat_panel_drafts_asks_and_submits_on_confirm(tmp_path, acc):
    w = World(tmp_path)
    w.boot()
    users = A.Users({"rm": {"hash": A.hash_password("pw-rm", iterations=1000), "role": "release-manager"}})
    svc = IC.IntakeService(w.c, w.ctx.store, starter=w.starter())
    srv = W.make_server(w.c, users=users, store=type("S", (), {"read": lambda self, r: []})(), lanes=lambda cfg: {"den": []}, port=0,
                        intake=(svc, CH.ChatSessions(svc)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    shot = ROOT / "var/screenshots/intake-chat.png"; shot.parent.mkdir(parents=True, exist_ok=True)
    dialogs = []
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(channel="chrome", headless=True)
            pg = b.new_page(viewport={"width": 1400, "height": 1200})
            pg.on("dialog", lambda d: (dialogs.append(d.message), d.accept()))
            pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/")
            pg.fill("#user", "rm"); pg.fill("#password", "pw-rm"); pg.click("#login-btn")
            pg.wait_for_selector("#whoami")
            pg.fill("#intake-msg", "title: Invoice CSV export\nfamily: DEN\nKPI: coverage >= 85")
            pg.click("#intake-send")
            pg.wait_for_selector("#intake-log p.bot")
            assert "missing: acceptance" in pg.locator("#intake-draft").inner_text()
            assert pg.locator("#intake-confirm").is_disabled()
            pg.fill("#intake-msg", F.GHERKIN); pg.click("#intake-send")
            pg.wait_for_function("() => !document.querySelector('#intake-confirm').disabled")
            pg.click("#intake-confirm")
            pg.wait_for_function("() => [...document.querySelectorAll('#intake-log p.bot')].some(p => p.textContent.startsWith('Submitted as'))")
            assert dialogs == ["Submit this work item?"] and pg.locator("#intake-confirm").is_disabled()
            assert pg.locator("#intake-err").inner_text() == ""
            pg.screenshot(path=str(shot), full_page=True)
            b.close()
        rec = w.ctx.store.list(source="chat")[0]
        end = time.monotonic() + 60
        while w.ctx.store.get(rec["item"]["id"])["status"] != "handed_off" and time.monotonic() < end:
            time.sleep(0.5)
        assert w.ctx.store.get(rec["item"]["id"])["status"] == "handed_off" and rec["owner"] == "rm"
    finally:
        srv.shutdown(); srv.server_close(); w.close()
    assert shot.stat().st_size > 10_000
