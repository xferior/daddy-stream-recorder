"""daddy-stream-recorder CLI.

  python -m recorder.cli serve                    # just the proxy
  python -m recorder.cli record 405 --duration 30 # proxy + one recording
  python -m recorder.cli schedule                 # show parsed schedule
  python -m recorder.cli daemon                   # proxy + auto-recording
"""

from __future__ import annotations

import argparse
import asyncio
import logging

import uvicorn

from .config import Config


def _server(cfg: Config) -> uvicorn.Server:
    from .proxy import create_app

    app = create_app(cfg)
    uvi = uvicorn.Server(
        uvicorn.Config(
            app,
            host=cfg.proxy_host,
            port=cfg.proxy_port,
            log_level="warning",
        )
    )
    return uvi


async def _wait_ready(srv: uvicorn.Server, tries: int = 100):
    for _ in range(tries):
        if srv.started:
            return
        if srv.should_exit:
            raise RuntimeError("proxy exited during startup")
        await asyncio.sleep(0.1)
    raise RuntimeError("proxy did not become ready")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    ap = argparse.ArgumentParser(prog="daddy-recorder")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("serve")

    rp = sub.add_parser("record")
    rp.add_argument("channel_id")
    rp.add_argument("--title", default="recording")
    rp.add_argument("--duration", type=int, default=3600,
                    help="seconds to record")
    rp.add_argument("--out", default=None)

    sub.add_parser("schedule")

    ad = sub.add_parser("ads")
    ad.add_argument("file", help="recording to analyze")
    ad.add_argument("--cut", action="store_true",
                    help="also write an .adfree copy with pods removed")

    sub.add_parser("daemon")

    args = ap.parse_args()
    cfg = Config.load()

    if args.cmd == "serve":
        _server(cfg).run()

    elif args.cmd == "schedule":
        async def _show():
            from .schedule import fetch_schedule

            events = await fetch_schedule(cfg)
            for e in events:
                print(f"{e.day_title} | {e.time_hhmm} | {e.category} | "
                      f"{e.title} | {len(e.channels)} ch | {e.start_utc}")

        asyncio.run(_show())

    elif args.cmd == "record":
        async def _rec():
            from pathlib import Path

            from .record import Recorder

            srv = _server(cfg)
            task = asyncio.create_task(srv.serve())
            await _wait_ready(srv)
            rec = Recorder(cfg)
            try:
                await rec.record(
                    args.channel_id,
                    args.title,
                    args.duration,
                    Path(args.out) if args.out else None,
                )
            finally:
                srv.should_exit = True
                await task

        asyncio.run(_rec())

    elif args.cmd == "ads":
        async def _ads():
            from pathlib import Path

            from . import ads

            src = Path(args.file)
            pods = await ads.find_pods(src, cfg.ffmpeg)
            if not pods:
                print("no commercial pods found")
                return
            edl = ads.write_edl(src, pods)
            total = sum(p.duration for p in pods)
            print(f"{len(pods)} pods, {total:.0f}s ad time -> {edl.name}")
            for p in pods:
                print(f"  {p.start:7.1f} - {p.end:7.1f}  ({p.duration:5.1f}s)")
            if args.cut:
                out = await ads.cut(src, pods, cfg.ffmpeg)
                print(f"ad-free copy -> {out.name}")

        asyncio.run(_ads())

    elif args.cmd == "daemon":
        async def _daemon():
            from .daemon import Daemon

            srv = _server(cfg)
            task = asyncio.create_task(srv.serve())
            await _wait_ready(srv)
            d = Daemon(cfg)
            try:
                await d.run()
            finally:
                srv.should_exit = True
                await task

        asyncio.run(_daemon())


if __name__ == "__main__":
    main()
