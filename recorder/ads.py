"""Commercial-break detection for finished recordings.

US broadcasts bookend ad pods with short beats of black and/or silence at
the splice points (the TS carries no SCTE-35 here — the re-encoder strips
it). Two ffmpeg passes:

  1. blackdetect + silencedetect  -> "beats" = candidate pod edges
  2. scene-cut density per candidate region -> classify ad vs content
     (ad spots cut every ~1-3s; game footage holds shots much longer)

Output is an mpv/Kodi-compatible EDL (non-destructive skip marks) plus an
optional stream-copied "-adfree" file. Detection is heuristic — dark game
footage and fast-cut highlight reels can fool it — so EDL is the default;
cutting is opt-in.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

_BLACK_RE = re.compile(r"black_start:([\d.]+)\s+black_end:([\d.]+)")
_SIL_START_RE = re.compile(r"silence_start:\s*([\d.]+)")
_SIL_END_RE = re.compile(r"silence_end:\s*([\d.]+)")
_FRAME_RE = re.compile(r"pts_time:([\d.]+)")

# beat detection
BEAT_MIN_S = 0.25          # min black/silence beat length
BEAT_CLUSTER_S = 15.0      # beats closer than this = one pod edge

# candidate regions (gap between consecutive pod edges)
MIN_REGION_S = 45.0        # shorter gaps: promos/idents, skip classification
MAX_REGION_S = 8 * 60      # longer gaps: almost surely content, skip pass

# scene-cut density classifier: cuts/second above this = ad-like.
# measured on real MNF feed: ad pods 0.34-1.5 cuts/s; game ~0.22 cuts/s
SCENE_THRESH = 0.30
AD_CUTS_PER_S = 0.28


@dataclass
class Pod:
    start: float
    end: float
    cuts_per_s: float = 0.0

    @property
    def duration(self) -> float:
        return self.end - self.start


async def _ffmpeg_text(cmd: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    return (await proc.communicate())[1].decode(errors="replace")


async def detect_events(
    path: Path, ffmpeg: str = "ffmpeg"
) -> list[float]:
    """Pass 1: return sorted beat times (black OR silence) in seconds."""
    out = await _ffmpeg_text([
        ffmpeg, "-hide_banner", "-nostats", "-i", str(path),
        "-vf", f"blackdetect=d={BEAT_MIN_S}:pic_th=0.90",
        "-af", f"silencedetect=n=-40dB:d={BEAT_MIN_S}",
        "-f", "null", "-",
    ])
    beats: list[float] = []
    for line in out.splitlines():
        if m := _BLACK_RE.search(line):
            beats.append((float(m.group(1)) + float(m.group(2))) / 2)
        elif m := _SIL_START_RE.search(line):
            beats.append(float(m.group(1)))
        elif m := _SIL_END_RE.search(line):
            beats.append(float(m.group(1)))
    return sorted(beats)


def _cluster(beats: list[float], gap: float) -> list[float]:
    """Merge beats closer than `gap` seconds into single edges."""
    if not beats:
        return []
    edges = [beats[0]]
    for b in beats[1:]:
        if b - edges[-1] <= gap:
            edges[-1] = (edges[-1] + b) / 2
        else:
            edges.append(b)
    return edges


async def _cut_rate(
    path: Path, a: float, b: float, ffmpeg: str
) -> float:
    """Scene-cut density (cuts/sec) over [a,b] via the scene score filter."""
    out = await _ffmpeg_text([
        ffmpeg, "-hide_banner", "-nostats",
        "-ss", f"{a:.2f}", "-to", f"{b:.2f}", "-i", str(path),
        "-vf", f"select='gt(scene,{SCENE_THRESH})',metadata=mode=print",
        "-an", "-f", "null", "-",
    ])
    cuts = len(_FRAME_RE.findall(out))
    return cuts / max(1e-6, b - a)


async def find_pods(path: Path, ffmpeg: str = "ffmpeg") -> list[Pod]:
    """Full pipeline: beats -> edges -> candidate regions -> ad pods."""
    edges = _cluster(await detect_events(path, ffmpeg), BEAT_CLUSTER_S)
    if len(edges) < 2:
        return []

    pods: list[Pod] = []
    for a, b in zip(edges, edges[1:]):
        dur = b - a
        if dur < MIN_REGION_S or dur > MAX_REGION_S:
            continue
        rate = await _cut_rate(path, a, b, ffmpeg)
        log.info("region %6.1f-%6.1f (%4.0fs): %.2f cuts/s %s",
                 a, b, dur, rate, "AD" if rate >= AD_CUTS_PER_S else "")
        if rate >= AD_CUTS_PER_S:
            pods.append(Pod(a, b, rate))
    return pods


def write_edl(path: Path, pods: list[Pod]) -> Path:
    """mpv-compatible EDL: 'start end 3' marks each region to skip."""
    edl = path.with_suffix(path.suffix + ".edl")
    edl.write_text("".join(f"{p.start:.2f} {p.end:.2f} 3\n" for p in pods))
    return edl


async def cut(
    src: Path, pods: list[Pod], ffmpeg: str = "ffmpeg"
) -> Path:
    """Write a copy with pod regions removed (stream copy, keyframe cuts)."""
    keep: list[tuple[float, float]] = []
    pos = 0.0
    for p in pods:
        if p.start > pos:
            keep.append((pos, p.start))
        pos = p.end
    keep.append((pos, 1e9))  # to EOF; ffmpeg clamps -to past the end

    dst = src.with_name(src.stem + ".adfree" + src.suffix)
    concat = src.parent / ".adconcat.txt"
    parts: list[Path] = []
    try:
        for i, (a, b) in enumerate(keep):
            part = src.parent / f".adpart_{i}{src.suffix}"
            parts.append(part)
            await _ffmpeg_text([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{a:.2f}", "-to", f"{b:.2f}",
                "-i", str(src), "-c", "copy", str(part),
            ])
        concat.write_text("".join(f"file '{p}'\n" for p in parts))
        await _ffmpeg_text([
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-f", "concat", "-safe", "0", "-i", str(concat),
            "-c", "copy", str(dst),
        ])
    finally:
        for p in parts:
            p.unlink(missing_ok=True)
        concat.unlink(missing_ok=True)
    return dst
