"""Screenshot the admin page (app home) in four onboarding states, for the docs. Local render, not Admin.

Renders `app_home.render_page` with fake, non-secret `Shops` items, swaps App Bridge for a tiny
`window.shopify` stub (App Bridge only runs inside Admin), keeps Polaris web components from Shopify's CDN,
and screenshots each state with Playwright at 1280 px wide. No AWS, no Pey, no store: only Polaris is
fetched.

Run:  uv run --all-packages --frozen --with playwright --with pillow \
        python scripts/screenshot_app_home.py
      (first time: uv run --with playwright playwright install chromium)
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("SHOPIFY_CLIENT_ID", "client-id-demo")
from ar2p_checkout import app_home  # noqa: E402 - after the sys.path insert

OUT = ROOT / "docs" / "img"
DOMAIN = "ar2p-checkout.example.com"
BASE = {"shop": {"S": "tienda-demo.myshopify.com"}, "shopKey": {"S": "0f3a9c2e7b1d4a6c"}}
KEY = {"peyApiKey": {"B": b"ciphertext-demo"}, "peyKeyLast4": {"S": "a1b2"}}
STATES = {
    "admin-1-sin-conectar": BASE,
    "admin-2-llave-guardada": BASE | KEY,
    "admin-3-webhook-listo": BASE | KEY | {"peyWebhookSecret": {"B": b"ciphertext-demo"}},
    "admin-4-prueba-pagada": BASE
    | KEY
    | {
        "peyKeyVerified": {"BOOL": True},
        "peyWebhookSecret": {"B": b"ciphertext-demo"},
        "selfTestStatus": {"S": "PASSED"},
        "selfTestSecondsToPaid": {"N": "14"},
    },
}
# Harness only: what the page's script calls on `shopify`. Clicks are not exercised.
STUB = "<script>window.shopify={idToken:async()=>'',toast:{show(){}}};</script>"


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        for name, item in STATES.items():
            html = app_home.render_page(item, DOMAIN)
            html = html.replace(f'<script src="{app_home.APP_BRIDGE}"></script>', STUB)
            assert app_home.APP_BRIDGE not in html and app_home.POLARIS in html
            src = Path(tmp) / f"{name}.html"
            src.write_text(html, encoding="utf-8")
            page.goto(src.as_uri(), wait_until="networkidle")
            page.wait_for_function("customElements.get('s-page') !== undefined")
            page.wait_for_timeout(500)  # let components lay out
            png = OUT / f"{name}.png"
            page.screenshot(path=str(png), full_page=True)
            # 256-colour palette keeps each PNG well under 300 KB; UI flats survive it.
            Image.open(png).convert("RGB").quantize(256).save(png, optimize=True)
            print(f"{png.relative_to(ROOT)}  {png.stat().st_size // 1024} KB")
        browser.close()


if __name__ == "__main__":
    main()
