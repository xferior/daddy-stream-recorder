"""Mint a playlist-token URL by driving a real browser through Turnstile.

The player page (daddy.php on the embed host) loads daddy.min.js, which
solves a non-interactive Cloudflare Turnstile and then requests
``{EDGE}/api/playlist-token?slug=<channel>&tk=<signed>``. The signature
embeds the client IP + Turnstile result, so the only reliable way to get a
valid URL is to let the page run in a browser and sniff the request.

Browser choice (in order):

  * ``cdp``   - connect to a cloakbrowser container (``CDP_HOST``)
  * ``local`` - patchright (patched playwright) launching a *headed*
              chromium. Plain playwright headless is Turnstile-detected.
              On a display-less host we start Xvfb automatically.

The minter returns the full playlist-token URL; the caller replays it
server-side (curl_cffi) to obtain {token, ttl, k}.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess

log = logging.getLogger(__name__)

# Ad/tracker domains served by these pages. Blocking them keeps the page
# lighter and avoids popunder scripts interfering with the sniff.
_BLOCKED = (
    "histats.com", "adsco.re", "xadsmart.com", "rapidadexchange.com",
    "profitableratecpmnetwork.com", "usrpubtrck.com", "jwpltx.com",
    "connatix.com", "33across.com", "entitlements.jwplayer.com",
    "chatango.com", "cogwayskerb.com", "justestslacked.com",
    "eafheomvxy.com", "livenswhacked.com", "ntwkbc21.com", "ntwkbc42.com",
    "llvpn.com", "xpneafdatgdgi.space",
)

_xvfb_proc: subprocess.Popen | None = None


def _ensure_display() -> None:
    """Start a private Xvfb on :99 if there's no display. Needed because
    Turnstile rejects headless-mode browsers."""
    global _xvfb_proc
    if os.environ.get("DISPLAY") or not shutil.which("Xvfb"):
        return
    if _xvfb_proc and _xvfb_proc.poll() is None:
        return
    _xvfb_proc = subprocess.Popen(
        ["Xvfb", ":99", "-screen", "0", "1280x800x24"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    os.environ["DISPLAY"] = ":99"
    log.info("started Xvfb on :99 (pid %s)", _xvfb_proc.pid)


async def _block(route):
    try:
        await route.abort()
    except Exception:
        pass


async def mint_playlist_token_url(
    page_url: str,
    token_url_prefix: str,
    referer: str,
    cdp_host: str = "",
    timeout_ms: int = 60_000,
) -> str | None:
    """Open ``page_url`` in a browser, return the playlist-token URL it
    requests, or None on timeout/failure.

    ``token_url_prefix`` is e.g. "https://edge.X.top/api/playlist-token?slug="
    """
    from patchright.async_api import async_playwright

    pattern = re.compile("^" + re.escape(token_url_prefix))
    _ensure_display()
    pw = await async_playwright().start()
    try:
        if cdp_host:
            browser = await pw.chromium.connect_over_cdp(cdp_host)
            context = (
                browser.contexts[0]
                if browser.contexts
                else await browser.new_context()
            )
        else:
            browser = await pw.chromium.launch(
                headless=False,
                args=[
                    # parked far offscreen; still "headed" to Turnstile
                    "--window-position=-32000,-32000",
                    "--window-size=800,600",
                    "--no-sandbox",
                ],
            )
            context = await browser.new_context(
                viewport={"width": 800, "height": 600}
            )

        for domain in _BLOCKED:
            await context.route(f"**://{domain}/**", _block)
            await context.route(f"**://*.{domain}/**", _block)

        page = await context.new_page()
        await page.set_extra_http_headers({"Referer": referer})

        # Turnstile success is stochastic; retry with a fresh page.
        for attempt in range(3):
            try:
                async with page.expect_response(
                    lambda r: pattern.match(r.url) is not None and r.status == 200,
                    timeout=timeout_ms,
                ) as pending:
                    await page.goto(page_url, wait_until="domcontentloaded")
                resp = await pending.value
                log.info("minted playlist-token url: %s", resp.url)
                return resp.url
            except Exception as e:
                log.warning(
                    "ticket mint attempt %d failed for %s: %s",
                    attempt + 1, page_url, e,
                )
                try:
                    await page.goto("about:blank")
                except Exception:
                    pass
        return None
    finally:
        try:
            await pw.stop()
        except Exception:
            pass
