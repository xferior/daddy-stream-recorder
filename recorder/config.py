"""Configuration for daddy-stream-recorder.

Values come from config.yaml (path via CONFIG_FILE, default ./config.yaml)
with environment-variable overrides for anything sensitive or deployment
specific. All fields have sane defaults for running on localhost.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)


@dataclass
class Config:
    # Upstream
    base_url: str = "https://thedaddy.li"
    user_agent: str = _DEFAULT_UA
    socks5: str = ""  # "user:pass@host:port" for upstream requests

    # Ticket minter (browser used to satisfy Cloudflare Turnstile)
    # "" -> launch local headless chromium via playwright
    # "http://cloakbrowser:9222" -> connect to a cloakbrowser CDP endpoint
    cdp_host: str = ""

    # Proxy
    proxy_host: str = "0.0.0.0"
    proxy_port: int = 8787
    # Base URL that generated playlists point back at. Must be reachable by
    # ffmpeg/clients. Defaults to the bind address but override if the proxy
    # sits behind NAT/docker port mapping.
    public_url: str = "http://127.0.0.1:8787"
    # If true, /seg responses are proxied+unwrapped through us. If false,
    # playlists carry the real (decrypted) upstream segment URLs and clients
    # fetch them directly. True is safer: edges may want our Referer.
    proxy_segments: bool = True

    # Quality: pick the variant at-or-below this many bits/sec from a master
    # playlist. 0 -> take the highest variant (source quality).
    max_bandwidth: int = 3_500_000

    # Recording
    record_dir: Path = Path("./recordings")
    pre_roll_seconds: int = 600        # start this early before scheduled time
    post_roll_seconds: int = 900       # keep recording this long after expected end
    default_game_seconds: int = 3 * 3600 + 40 * 60  # NFL ~3h40m broadcast window
    ffmpeg: str = "ffmpeg"

    # Post-transcode: after a recording finishes, re-encode to x265 and
    # optionally delete the raw .ts. Source streams are flat (no variants),
    # so this is the real space lever: ~2.9 Mbps -> ~1 GB/3h at crf 26.
    transcode: bool = False
    transcode_crf: int = 26
    transcode_preset: str = "fast"
    transcode_delete_source: bool = True

    # Ad detection: after recording, find commercial pods and write an .edl
    # skip file (mpv/Kodi auto-skip, non-destructive). ad_cut additionally
    # writes an ".adfree.ts" copy with pods removed (doubles disk until you
    # delete the source, and cuts at keyframes so edges can be off by ~2s).
    ad_detect: bool = True
    ad_cut: bool = False

    # Scheduling: which events to auto-record. Each rule matches case-
    # insensitively as a substring against "CATEGORY | title".
    # e.g. "am. football", "chiefs", "eagles vs"
    watch_rules: list[str] = field(default_factory=list)
    poll_seconds: int = 300  # how often the daemon re-scrapes the schedule

    @staticmethod
    def load() -> "Config":
        path = Path(os.environ.get("CONFIG_FILE", "config.yaml"))
        data: dict = {}
        if path.exists():
            data = yaml.safe_load(path.read_text()) or {}

        cfg = Config(**{k: v for k, v in data.items() if k in Config.__dataclass_fields__})

        env = os.environ
        if env.get("BASE_URL"):
            cfg.base_url = env["BASE_URL"].rstrip("/")
        if env.get("CDP_HOST"):
            cfg.cdp_host = env["CDP_HOST"]
        if env.get("SOCKS5"):
            cfg.socks5 = env["SOCKS5"]
        if env.get("PROXY_PORT"):
            cfg.proxy_port = int(env["PROXY_PORT"])
        if env.get("PUBLIC_URL"):
            cfg.public_url = env["PUBLIC_URL"].rstrip("/")
        if env.get("MAX_BANDWIDTH"):
            cfg.max_bandwidth = int(env["MAX_BANDWIDTH"])
        if env.get("RECORD_DIR"):
            cfg.record_dir = Path(env["RECORD_DIR"])

        cfg.base_url = cfg.base_url.rstrip("/")
        cfg.public_url = cfg.public_url.rstrip("/")
        cfg.record_dir = Path(cfg.record_dir)
        return cfg
