"""Capture the cover, the README screenshots and the demo GIF from the running stack.

Runs inside the `capture` container (headless Chromium) and may only reach the compose
services named in CAPTURE_ALLOWED_HOSTS:
    python capture.py cover /out   -> 00-cover.png (static HTML, fonts inlined, no network)
    python capture.py gif   /out   -> demo.gif (<= 20 s)
    python capture.py shots /out   -> 01..05 PNGs (1600 x 1000)
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from playwright.sync_api import Browser, BrowserContext, Page, Route, sync_playwright

ALLOWED = frozenset(os.environ.get("CAPTURE_ALLOWED_HOSTS", "").split(","))
DESK, CRM, OPS = "http://chat-mock:8000", "http://crm-mock:8000", "http://ops:8000"
N8N, MAILPIT = "http://n8n:5678", "http://mailpit:8025"
MAIL_AUTH = (os.environ.get("MAILPIT_USER", "mailpit"), os.environ["MAILPIT_PASSWORD"])
SIZE = {"width": 1600, "height": 1000}
FONTS = Path(os.environ.get("FONT_DIR", "/fonts"))
FFMPEG = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def _guard(route: Route) -> None:
    if (urlsplit(route.request.url).hostname or "") in ALLOWED:
        route.continue_()
    else:
        route.abort()


def _context(browser: Browser, **kwargs: object) -> BrowserContext:
    context = browser.new_context(**kwargs)  # type: ignore[arg-type]
    context.route("**/*", _guard)
    return context


def _font_css() -> str:
    faces = {
        "Bricolage": ("bricolage-grotesque-latin-wght-normal.woff2", "200 800"),
        "Instrument": ("instrument-sans-latin-wght-normal.woff2", "400 700"),
        "JBMono": ("jetbrains-mono-latin-wght-normal.woff2", "400 700"),
    }
    css = []
    for family, (name, weight) in faces.items():
        data = base64.b64encode((FONTS / name).read_bytes()).decode()
        css.append(
            f'@font-face {{ font-family: "{family}"; font-weight: {weight}; '
            f'src: url(data:font/woff2;base64,{data}) format("woff2"); }}'
        )
    return "<style>" + "\n".join(css) + "</style>"


def cover(out: Path) -> None:
    """Render capture/cover.html with the project's fonts inlined."""
    html = (Path(__file__).parent / "cover.html").read_text(encoding="utf-8")
    html = html.replace("</head>", _font_css() + "</head>", 1)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport=SIZE)
        page.route("**/*", lambda route: route.abort())
        page.set_content(html)
        page.evaluate("document.fonts.ready")
        page.wait_for_timeout(300)
        page.screenshot(path=out / "00-cover.png")
        browser.close()


def _desk(page: Page, user: str = "U0ALEXM") -> None:
    page.goto(f"{DESK}/channels/C0APPROVALS?as_user={user}", wait_until="networkidle")


def _card(page: Page, text: str) -> object:
    return page.locator("article.msg", has_text=text).first


def _ops_login(page: Page) -> None:
    page.goto(f"{OPS}/login", wait_until="networkidle")
    page.fill("input[name=username]", os.environ.get("CONSOLE_USERNAME", "admin"))
    page.fill("input[name=password]", os.environ["CONSOLE_PASSWORD"])
    page.click("button[type=submit]")
    page.wait_for_load_state("networkidle")


def _n8n_login(page: Page) -> None:
    page.goto(f"{N8N}/signin", wait_until="networkidle")
    page.locator("input[type=email], input[name=emailOrLdapLoginId], input[name=email]").first.fill(
        os.environ["N8N_OWNER_EMAIL"]
    )
    page.locator("input[type=password]").first.fill(os.environ["N8N_OWNER_PASSWORD"])
    page.locator("button[type=submit], button:has-text('Sign in')").first.click()
    page.wait_for_load_state("networkidle")


def _n8n_focus(page: Page, anchor: str, node_px: float) -> None:
    """Zoom the canvas around one node until nodes are `node_px` wide, then centre it."""
    for close in page.locator("button[aria-label='Close'], .el-dialog__close").all():
        if close.is_visible():
            close.click()
    checklist = page.get_by_text("Production Checklist")
    if checklist.count() and checklist.first.is_visible():
        checklist.first.locator("xpath=../..").locator("button, svg").first.click()
    page.keyboard.press("1")  # zoom to fit
    page.wait_for_timeout(800)
    node = page.locator(f"[data-test-id='canvas-node'][data-node-name='{anchor}']").first
    for _ in range(20):
        box = node.bounding_box()
        if box is None or box["width"] >= node_px:
            break
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        page.keyboard.down("Control")
        page.mouse.wheel(0, -60)
        page.keyboard.up("Control")
        page.wait_for_timeout(200)
    box = node.bounding_box()
    if box:
        page.mouse.move(820, 520)
        page.mouse.wheel(box["x"] + box["width"] / 2 - 700, box["y"] + box["height"] / 2 - 330)
    page.mouse.move(1000, 30)  # off the canvas: hides the minimap
    page.wait_for_timeout(900)


def _sent_reply(to: str) -> str:
    found = httpx.get(
        f"{MAILPIT}/api/v1/search", params={"query": f"to:{to}"}, auth=MAIL_AUTH, timeout=10
    ).json()
    replies = [m for m in found["messages"] if m["From"]["Address"].startswith("sales@")]
    return str(replies[0]["ID"])


def gif(out: Path) -> None:
    """The wow moment first: approve a drafted reply, see it sent, see it in the CRM."""
    lead = "Halden Biotech"
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = _context(
            browser,
            viewport={"width": 1280, "height": 800},
            record_video_dir=tmp,
            record_video_size={"width": 1280, "height": 800},
            http_credentials={"username": MAIL_AUTH[0], "password": MAIL_AUTH[1]},
        )
        page = context.new_page()
        _desk(page)
        card = _card(page, f"New lead: {lead}")
        card.scroll_into_view_if_needed()
        page.wait_for_timeout(1600)
        card.locator("button[data-action=approve]").hover()
        page.wait_for_timeout(700)
        card.locator("button[data-action=approve]").click()
        page.locator("article.msg", has_text="Reply sent").first.wait_for(timeout=30000)
        _card(page, "Reply sent").scroll_into_view_if_needed()
        page.wait_for_timeout(2600)
        page.goto(
            f"{MAILPIT}/view/{_sent_reply('mara.lindqvist@halden-bio.example')}",
            wait_until="networkidle",
        )
        page.wait_for_timeout(3200)
        page.goto(f"{CRM}/", wait_until="networkidle")
        page.wait_for_timeout(3600)
        video = page.video
        context.close()
        browser.close()
        if video is None:
            raise RuntimeError("video recording was not enabled")
        _to_gif(Path(video.path()), Path(tmp), out / "demo.gif")


def shots(out: Path) -> None:
    """Approval card, n8n canvas, CRM board, ops console, dedupe run with undo."""
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = _context(browser, viewport=SIZE).new_page()
        _desk(page, "U0SAMRV")
        _card(page, "Support request: Orbis").evaluate(
            "e => window.scrollBy(0, e.getBoundingClientRect().top - 100)"
        )
        page.wait_for_timeout(500)
        page.screenshot(path=out / "01-approval-card.png")

        _n8n_login(page)
        page.goto(f"{N8N}/workflow/wfProcessEmail01", wait_until="networkidle")
        page.wait_for_timeout(2500)
        _n8n_focus(page, "Lock acquired?", node_px=58)
        page.screenshot(path=out / "02-n8n-workflow.png")

        page.goto(f"{CRM}/", wait_until="networkidle")
        page.screenshot(path=out / "03-crm-board.png")

        _ops_login(page)
        page.screenshot(path=out / "04-ops-console.png")
        page.goto(f"{OPS}/dedupe", wait_until="networkidle")
        link = page.locator("a[href^='/dedupe/']").first
        link.click()
        page.wait_for_load_state("networkidle")
        page.screenshot(path=out / "05-dedupe-run.png")
        browser.close()


def _to_gif(webm: Path, tmp: Path, target: Path) -> None:
    palette = tmp / "palette.png"
    scale = "fps=12,scale=1024:-1:flags=lanczos"
    base = [FFMPEG, "-y", "-loglevel", "error"]
    subprocess.run(
        [*base, "-t", "20", "-i", str(webm), "-vf", f"{scale},palettegen", str(palette)], check=True
    )
    subprocess.run(
        [
            *base,
            "-t",
            "20",
            "-i",
            str(webm),
            "-i",
            str(palette),
            "-lavfi",
            f"{scale}[x];[x][1:v]paletteuse=dither=sierra2_4a",
            str(target),
        ],
        check=True,
    )


if __name__ == "__main__":
    mode, target_dir = sys.argv[1], Path(sys.argv[2])
    {"cover": cover, "shots": shots, "gif": gif}[mode](target_dir)
