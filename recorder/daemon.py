"""Scheduling daemon: poll the site's schedule, match watch rules, and
spawn recordings at (start - pre_roll) for (game window + post_roll).

An event supplies a list of channel options; we try them in order and let
the resolver/proxy decide — if a channel is dead, ffmpeg exits fast and we
retry the next channel for that event.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from .config import Config
from .record import Recorder, slugify
from .schedule import Event, fetch_schedule

log = logging.getLogger(__name__)


class Daemon:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.recorder = Recorder(cfg)
        self._queued: set[str] = set()   # event keys already scheduled
        self._tasks: list[asyncio.Task] = []

    async def run(self):
        log.info("daemon started; poll=%ds rules=%s",
                 self.cfg.poll_seconds, self.cfg.watch_rules)
        while True:
            try:
                await self.tick()
            except Exception as e:
                log.warning("schedule poll failed: %s", e)
            await asyncio.sleep(self.cfg.poll_seconds)

    async def tick(self):
        events = await fetch_schedule(self.cfg)
        now = datetime.now(timezone.utc)
        for ev in events:
            if ev.key in self._queued or not ev.matches(self.cfg.watch_rules):
                continue
            start = ev.start_utc
            if start is None:
                continue
            fire_at = start.timestamp() - self.cfg.pre_roll_seconds
            dur = self.cfg.default_game_seconds + self.cfg.pre_roll_seconds \
                + self.cfg.post_roll_seconds
            if fire_at + dur < now.timestamp():
                continue  # event already fully in the past
            self._queued.add(ev.key)
            self._tasks.append(
                asyncio.create_task(self._run_event(ev, fire_at, dur))
            )
            log.info("scheduled '%s' (%s) in %.0f min, %d channels",
                     ev.title, ev.start_utc, (fire_at - time.time()) / 60,
                     len(ev.channels))

    async def _run_event(self, ev: Event, fire_at: float, dur: int):
        delay = fire_at - time.time()
        if delay > 0:
            await asyncio.sleep(delay)

        for opt in ev.channels:
            title = f"{ev.title} [{opt.name or 'ch' + opt.channel_id}]"
            log.info("trying channel %s (%s) for '%s'",
                     opt.channel_id, opt.name, ev.title)
            try:
                job = await self.recorder.record(
                    opt.channel_id, title, dur,
                )
            except Exception as e:
                log.warning("record attempt failed on %s: %s",
                            opt.channel_id, e)
                continue
            # If ffmpeg ran for a meaningful time, accept and stop trying.
            if time.time() - job.started_at > 120:
                return
            log.warning("channel %s produced a short/failed recording, "
                        "trying next option", opt.channel_id)
        log.error("all channel options exhausted for '%s'", ev.title)
