"""Resolve a thedaddy.li stream page to a usable, authenticated HLS session.

Flow (mirrors what the site's player does):

  1. GET  {base}/stream/stream-{id}.php         -> embed iframe URL
  2. GET  <embed iframe url>                    -> SRC, EDGE, CHANNEL consts
  3. browser mints {EDGE}/api/playlist-token?slug=...&<turnstile-signed>
  4. GET  <playlist-token url>                  -> {token, ttl, k}
  5. GET  SRC?t={token}&_={ts}                  -> m3u8 (segment lines are
                                                 AES-CTR encrypted)
  6. repeat 4 when the token nears expiry

A resolved session caches everything needed to keep a recording alive for
hours: the playlist-token URL is replayed (server-side) to mint fresh tokens
at half-TTL; if replay starts failing, a fresh browser mint is attempted.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlparse

from curl_cffi.requests import AsyncSession, RetryStrategy

from .config import Config
from .unwrap import decrypt_segment_url, _b64url_bytes

log = logging.getLogger(__name__)

_IFRAME_RE = re.compile(r'iframe\s+src="([^"]+)"', re.I)
_CONST_RES = {
    "src": re.compile(r'const\s+SRC\s*=\s*"((?:[^"\\]|\\.)*)"'),
    "edge": re.compile(r'const\s+EDGE\s*=\s*"((?:[^"\\]|\\.)*)"'),
    "channel": re.compile(r'const\s+CHANNEL\s*=\s*"((?:[^"\\]|\\.)*)"'),
}


def _unescape(s: str) -> str:
    return s.replace("\\/", "/")


@dataclass
class StreamSession:
    channel_id: str
    page_url: str            # the /stream/stream-N.php page on thedaddy
    embed_url: str = ""      # iframe target (dembed.st/premiumtv/daddy.php)
    src: str = ""            # raw m3u8 URL on the edge CDN
    edge: str = ""           # edge origin
    channel_slug: str = ""
    playlist_token_url: str = ""  # captured signed URL from the browser
    token: str = ""
    aes_key: bytes = b""
    expiry: float = 0.0      # unix time after which we must re-mint token
    errors: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Resolver:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        proxy = f"socks5://{cfg.socks5}" if cfg.socks5 else None
        self._http = AsyncSession(
            impersonate="chrome146",
            proxy=proxy,
            retry=RetryStrategy(count=3, delay=0.5, backoff="exponential"),
            allow_redirects="safe",
        )
        self._sessions: dict[str, StreamSession] = {}
        self._mint_lock = asyncio.Lock()

    # ------------------------------------------------------------- headers
    def _headers(self, referer: str | None = None, origin: str | None = None):
        ref = referer or self.cfg.base_url
        ref = f"{urlparse(ref).scheme}://{urlparse(ref).netloc}/"
        h = {
            "referer": ref,
            "user-agent": self.cfg.user_agent,
            "sec-ch-ua-platform": '"Windows"',
            "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
        }
        if origin:
            o = urlparse(origin)
            h["origin"] = f"{o.scheme}://{o.netloc}"
        return h

    # ----------------------------------------------------- page resolution
    async def open(self, channel_id: str) -> StreamSession:
        """Resolve (or reuse) the session for a channel id."""
        sess = self._sessions.get(channel_id)
        if sess and sess.src:
            return sess

        page_url = f"{self.cfg.base_url}/stream/stream-{channel_id}.php"
        sess = StreamSession(channel_id=channel_id, page_url=page_url)
        self._sessions[channel_id] = sess
        await self._resolve_page(sess)
        return sess

    async def open_page(self, page_url: str) -> StreamSession:
        """Resolve from an arbitrary stream page URL (e.g. /extra/stream-N.php)."""
        key = page_url
        sess = self._sessions.get(key)
        if sess and sess.src:
            return sess
        sess = StreamSession(channel_id=key, page_url=page_url)
        self._sessions[key] = sess
        await self._resolve_page(sess)
        return sess

    async def _resolve_page(self, sess: StreamSession) -> None:
        resp = await self._http.get(
            sess.page_url, headers=self._headers(), timeout=15
        )
        resp.raise_for_status()
        m = _IFRAME_RE.search(resp.text)
        if not m:
            raise RuntimeError(f"no embed iframe on {sess.page_url}")
        sess.embed_url = urljoin(self.cfg.base_url, m.group(1))
        log.info("[%s] embed: %s", sess.channel_id, sess.embed_url)

        h = self._headers(referer=sess.page_url)
        h["Sec-Fetch-Dest"] = "iframe"
        resp = await self._http.get(sess.embed_url, headers=h, timeout=15)
        resp.raise_for_status()

        for name, rx in _CONST_RES.items():
            mm = rx.search(resp.text)
            if not mm:
                raise RuntimeError(f"embed page missing const {name.upper()}")
            setattr(sess, name, _unescape(mm.group(1)))
        log.info("[%s] src=%s edge=%s", sess.channel_id, sess.src, sess.edge)

        await self._ensure_token(sess)

    # ------------------------------------------------------- token minting
    async def _ensure_token(self, sess: StreamSession) -> None:
        if time.time() < sess.expiry and sess.token:
            return
        async with sess.lock:
            if time.time() < sess.expiry and sess.token:
                return
            if not sess.playlist_token_url:
                await self._mint_browser(sess)
            try:
                await self._replay_token_url(sess)
            except Exception as e:
                log.warning(
                    "[%s] token replay failed (%s); re-minting via browser",
                    sess.channel_id, e,
                )
                sess.playlist_token_url = ""
                await self._mint_browser(sess)
                await self._replay_token_url(sess)

    async def _mint_browser(self, sess: StreamSession) -> None:
        # Only one browser at a time; Turnstile solving is the slow part.
        from . import browser

        prefix = f"{sess.edge}/api/playlist-token?slug="
        async with self._mint_lock:
            url = await browser.mint_playlist_token_url(
                page_url=sess.page_url,
                token_url_prefix=prefix,
                referer=self.cfg.base_url,
                cdp_host=self.cfg.cdp_host,
            )
        if not url:
            raise RuntimeError("browser could not mint playlist-token URL")
        sess.playlist_token_url = url

    async def _replay_token_url(self, sess: StreamSession) -> None:
        resp = await self._http.get(
            sess.playlist_token_url,
            headers=self._headers(sess.embed_url, sess.embed_url),
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        token, ttl, k = data.get("token"), int(data.get("ttl", 0)), data.get("k")
        if not token:
            raise RuntimeError(f"no token in playlist-token response: {data}")
        sess.token = token
        sess.aes_key = _b64url_bytes(k) if k else b""
        sess.expiry = time.time() + (ttl * 0.5 if ttl else 120)
        log.info(
            "[%s] new playlist token (ttl=%ss, refresh in %ds)",
            sess.channel_id, ttl, int(sess.expiry - time.time()),
        )

    # ----------------------------------------------------------- playlist
    def playlist_url(self, sess: StreamSession) -> str:
        return f"{sess.src}?t={sess.token}&_={int(time.time())}"

    async def fetch_playlist(self, sess: StreamSession) -> str:
        await self._ensure_token(sess)
        url = self.playlist_url(sess)
        resp = await self._http.get(
            url,
            headers=self._headers(sess.embed_url, sess.embed_url),
            timeout=15,
        )
        if resp.status_code in (401, 403):
            # token may have been revoked early -> force refresh once
            sess.expiry = 0
            await self._ensure_token(sess)
            url = self.playlist_url(sess)
            resp = await self._http.get(
                url,
                headers=self._headers(sess.embed_url, sess.embed_url),
                timeout=15,
            )
        resp.raise_for_status()
        return resp.text

    # ----------------------------------------------------------- segments
    async def fetch_segment(self, sess: StreamSession, url: str) -> bytes:
        resp = await self._http.get(
            url, headers=self._headers(sess.embed_url), timeout=20
        )
        resp.raise_for_status()
        return resp.content

    def decrypt_line(self, sess: StreamSession, line: str, seq: int) -> str:
        if not sess.aes_key:
            return line
        try:
            return decrypt_segment_url(line, sess.aes_key, seq)
        except Exception as e:
            log.debug("segment URL decrypt failed (seq=%s): %s", seq, e)
            return line

    # ------------------------------------------------------------- health
    async def close(self):
        try:
            await self._http.close()
        except Exception:
            pass
