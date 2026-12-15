"""Local HTTP proxy: serves a clean, decrypted, live-refreshing m3u8 that
ffmpeg (or any HLS client) can consume for hours.

Endpoints:

  GET /stream/{channel_id}.m3u8   resolved + tokenized + decrypted playlist;
                                  master playlists are collapsed to the best
                                  variant at/below config.max_bandwidth
  GET /seg/{channel_id}?u=<b64>   fetch + unwrap one segment
  GET /key/{channel_id}?u=<b64>   fetch an EXT-X-KEY key
  GET /healthz                    liveness
  GET /sessions                   debug: resolved sessions + token expiry
"""

from __future__ import annotations

import base64
import logging
import re
from urllib.parse import urljoin

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import PlainTextResponse, Response

from .config import Config
from .resolver import Resolver, StreamSession
from .unwrap import unwrap

log = logging.getLogger(__name__)

_STREAMINF_RE = re.compile(r"#EXT-X-STREAM-INF:([^\n]*)")
_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)")
_KEYURI_RE = re.compile(r'URI="(.*?)"')
_MEDIASEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")


def _b64u(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")


def _unb64u(s: str) -> str:
    s += "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s).decode()


def create_app(cfg: Config) -> FastAPI:
    app = FastAPI(title="daddy-stream-recorder")
    resolver = Resolver(cfg)
    app.state.resolver = resolver

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/sessions")
    async def sessions():
        import time

        return {
            k: {
                "src": s.src,
                "edge": s.edge,
                "embed": s.embed_url,
                "has_token": bool(s.token),
                "token_expires_in_s": max(0, int(s.expiry - time.time())),
            }
            for k, s in resolver._sessions.items()
        }

    @app.get("/stream/{channel_id}.m3u8", response_class=PlainTextResponse)
    async def stream(channel_id: str):
        try:
            sess = await resolver.open(channel_id)
        except Exception as e:
            raise HTTPException(502, f"resolve failed: {e}")
        try:
            text = await resolver.fetch_playlist(sess)
        except Exception as e:
            raise HTTPException(502, f"playlist fetch failed: {e}")

        if "#EXT-X-STREAM-INF" in text:
            # Master playlist -> pick a variant and serve its media playlist.
            variant = _pick_variant(sess, resolver, text, cfg.max_bandwidth)
            if not variant:
                raise HTTPException(502, "no playable variant in master playlist")
            try:
                text = await _fetch_variant(resolver, sess, variant)
            except Exception as e:
                raise HTTPException(502, f"variant playlist failed: {e}")

        return _rewrite_media(sess, resolver, cfg, text)

    @app.get("/variant/{channel_id}.m3u8", response_class=PlainTextResponse)
    async def variant_playlist(channel_id: str, u: str = Query(...)):
        """Fetch a nested (variant) playlist by real URL — lets ffmpeg's own
        variant handling work if we ever expose the master playlist."""
        sess = await resolver.open(channel_id)
        url = _unb64u(u)
        try:
            text = await _fetch_variant(resolver, sess, url)
        except Exception as e:
            raise HTTPException(502, f"variant playlist failed: {e}")
        return _rewrite_media(sess, resolver, cfg, text)

    @app.get("/seg/{channel_id}")
    async def segment(channel_id: str, u: str = Query(...)):
        sess = await resolver.open(channel_id)
        url = _unb64u(u)
        try:
            data = await resolver.fetch_segment(sess, url)
        except Exception as e:
            raise HTTPException(502, f"segment fetch failed: {e}")
        try:
            data = unwrap(data)
        except Exception as e:
            raise HTTPException(502, f"segment unwrap failed: {e}")
        return Response(content=data, media_type="video/MP2T")

    @app.get("/key/{channel_id}")
    async def key(channel_id: str, u: str = Query(...)):
        sess = await resolver.open(channel_id)
        url = _unb64u(u)
        try:
            data = await resolver.fetch_segment(sess, url)
        except Exception as e:
            raise HTTPException(502, f"key fetch failed: {e}")
        return Response(content=data, media_type="application/octet-stream")

    return app


def _pick_variant(
    sess: StreamSession, resolver: Resolver, master: str, max_bw: int
) -> str | None:
    """Choose the variant URI from a master playlist.

    Variant URI lines are encrypted like segment lines; seq counting follows
    the same scheme (MEDIA-SEQUENCE base + running count is used for media
    playlists; for a master we walk non-# lines in order).
    """
    lines = master.split("\n")
    seq = 0
    m = _MEDIASEQ_RE.search(master)
    if m:
        seq = int(m.group(1))

    candidates: list[tuple[int, str]] = []  # (bandwidth, resolved url)
    pending_bw = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            sm = _STREAMINF_RE.match(line)
            if sm:
                bm = _BANDWIDTH_RE.search(sm.group(1))
                pending_bw = int(bm.group(1)) if bm else 0
            continue
        url = resolver.decrypt_line(sess, line, seq)
        seq += 1
        url = urljoin(sess.src, url)
        candidates.append((pending_bw or 0, url))
        pending_bw = None

    if not candidates:
        return None

    if max_bw <= 0:
        return max(candidates, key=lambda c: c[0])[1]
    under = [c for c in candidates if 0 < c[0] <= max_bw]
    if under:
        return max(under, key=lambda c: c[0])[1]
    return min(candidates, key=lambda c: c[0] or 10**12)[1]


async def _fetch_variant(
    resolver: Resolver, sess: StreamSession, url: str
) -> str:
    await resolver._ensure_token(sess)
    joiner = "&" if "?" in url else "?"
    tokenized = f"{url}{joiner}t={sess.token}"
    resp = await resolver._http.get(
        tokenized,
        headers=resolver._headers(sess.embed_url, sess.embed_url),
        timeout=15,
    )
    if resp.status_code in (401, 403):
        resp = await resolver._http.get(
            url,
            headers=resolver._headers(sess.embed_url, sess.embed_url),
            timeout=15,
        )
    resp.raise_for_status()
    return resp.text


def _rewrite_media(
    sess: StreamSession, resolver: Resolver, cfg: Config, text: str
) -> str:
    """Rewrite a media playlist for local consumption.

    - #EXT-X-KEY URI -> /key/{id}?u=...
    - segment lines -> decrypt -> /seg/{id}?u=...  (or real URL if not proxying)
    - anything else passes through untouched
    """
    seq = 0
    m = _MEDIASEQ_RE.search(text)
    if m:
        seq = int(m.group(1))

    out: list[str] = []
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            out.append(raw)
            continue

        if line.startswith("#"):
            if line.startswith("#EXT-X-KEY:"):
                km = _KEYURI_RE.search(line)
                if km:
                    real = urljoin(sess.src, km.group(1))
                    line = line.replace(
                        km.group(1),
                        f"{cfg.public_url}/key/{sess.channel_id}?u={_b64u(real)}",
                    )
            out.append(line)
            continue

        real = resolver.decrypt_line(sess, line, seq)
        seq += 1
        real = urljoin(sess.src, real)
        if cfg.proxy_segments:
            out.append(f"{cfg.public_url}/seg/{sess.channel_id}?u={_b64u(real)}")
        else:
            out.append(real)

    return "\n".join(out)
