"""Recording jobs: ffmpeg stream-copy from the local proxy to disk.

Output container is MPEG-TS (.ts): it's append-friendly, plays even if the
file is truncated, and needs no finalization — ideal for live capture. A
post-job can remux/transcode to .mp4 later.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .config import Config

log = logging.getLogger(__name__)

_slug_re = re.compile(r"[^A-Za-z0-9._-]+")


def slugify(s: str, maxlen: int = 80) -> str:
    s = _slug_re.sub("_", s).strip("_")
    return s[:maxlen] or "recording"


@dataclass
class RecordJob:
    channel_id: str
    title: str
    duration_s: int
    out_path: Path
    started_at: float = 0.0
    proc: asyncio.subprocess.Process | None = None


class Recorder:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.jobs: list[RecordJob] = []

    def stream_url(self, channel_id: str) -> str:
        return f"{self.cfg.public_url}/stream/{channel_id}.m3u8"

    async def record(
        self,
        channel_id: str,
        title: str,
        duration_s: int,
        out_path: Path | None = None,
    ) -> RecordJob:
        """Record `duration_s` seconds of the resolved stream to disk."""
        self.cfg.record_dir.mkdir(parents=True, exist_ok=True)
        if out_path is None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M")
            out_path = self.cfg.record_dir / f"{stamp}_{slugify(title)}.ts"

        url = self.stream_url(channel_id)
        job = RecordJob(channel_id, title, duration_s, out_path)
        self.jobs.append(job)

        cmd = [
            self.cfg.ffmpeg,
            "-hide_banner", "-loglevel", "warning",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "5",
            "-y",
            "-i", url,
            "-c", "copy",
            "-t", str(duration_s),
            "-f", "mpegts",
            str(out_path),
        ]
        log.info("record start: %s -> %s (%ds)", title, out_path, duration_s)
        job.started_at = time.time()
        job.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr = await job.proc.stderr.read()
        rc = await job.proc.wait()
        if stderr:
            tail = stderr.decode(errors="replace")[-2000:]
            log.info("ffmpeg exited rc=%s for %s:\n%s", rc, out_path.name, tail)
        else:
            log.info("ffmpeg exited rc=%s for %s", rc, out_path.name)

        if rc == 0 and self.cfg.ad_detect:
            await self.detect_ads(out_path)
        if rc == 0 and self.cfg.transcode:
            await self.transcode(out_path)
        return job

    async def detect_ads(self, src: Path) -> None:
        """Locate commercial pods -> EDL skip file (+ optional cut copy)."""
        from . import ads

        try:
            pods = await ads.find_pods(src, self.cfg.ffmpeg)
        except Exception:
            log.exception("ad detection failed for %s", src.name)
            return
        if not pods:
            log.info("ad detect: no commercial pods in %s", src.name)
            return
        total = sum(p.duration for p in pods)
        edl = ads.write_edl(src, pods)
        log.info("ad detect: %d pods (%.0fs) in %s -> %s",
                 len(pods), total, src.name, edl.name)
        for p in pods:
            log.info("  pod %7.1f - %7.1f (%5.1fs)", p.start, p.end, p.duration)
        if self.cfg.ad_cut:
            dst = await ads.cut(src, pods, self.cfg.ffmpeg)
            log.info("ad detect: ad-free copy -> %s (%.1f GB)",
                     dst.name, dst.stat().st_size / 1e9)

    async def transcode(self, src: Path) -> Path | None:
        """Re-encode a finished recording to x265 for long-term storage."""
        dst = src.with_suffix(".mp4")
        cmd = [
            self.cfg.ffmpeg,
            "-hide_banner", "-loglevel", "warning",
            "-y", "-i", str(src),
            "-c:v", "libx265",
            "-preset", self.cfg.transcode_preset,
            "-crf", str(self.cfg.transcode_crf),
            "-c:a", "aac", "-b:a", "96k",
            "-tag:v", "hvc1",
            str(dst),
        ]
        log.info("transcode start: %s", dst.name)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr = await proc.stderr.read()
        rc = await proc.wait()
        if rc != 0:
            log.warning("transcode failed for %s:\n%s",
                        src.name, stderr.decode(errors="replace")[-1000:])
            return None
        log.info("transcode done: %s (%.1f GB)", dst.name,
                 dst.stat().st_size / 1e9)
        if self.cfg.transcode_delete_source:
            src.unlink(missing_ok=True)
        return dst

    async def stop_all(self):
        for j in self.jobs:
            if j.proc and j.proc.returncode is None:
                j.proc.terminate()
