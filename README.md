# daddy-stream-recorder

Record live sports streams from `thedaddy.li` (DaddyLiveHD) to disk —
currently tuned for NFL game capture, but records anything on the schedule.

```
schedule scrape ──► daemon ──► resolver proxy ──► ffmpeg -c copy ──► .ts
                                 │                     │
                        Turnstile ticket mint    x265 transcode (optional)
                        (headed patchright)
```

## How the site works (researched 2026-12-07)

- `index.php` — server-rendered schedule. Times are "UK GMT", but the
  listing is a **broadcast day**: 00:00–05:59 entries air the *next*
  calendar morning (handled by a day-rollover in `schedule.py`).
- `/stream/stream-{id}.php` — thin page containing an iframe to the real
  player, currently `dembed.st/premiumtv/daddy.php?id={id}`.
- The player page carries plaintext `SRC` (edge m3u8), `EDGE`, `CHANNEL`,
  `CHAL`, `TSITE` constants. `daddy.min.js` solves a **non-interactive
  Cloudflare Turnstile**, then calls
  `{EDGE}/api/playlist-token?slug=…&tk=<signed(ip,ts)>` to mint a ticket.
- Playlist fetched as `SRC?t={token}&_={ts}`; **token TTL ~120s** → replay
  the captured token URL to refresh (~every 60s); re-mint via browser if
  replay starts failing.
- Segment URLs inside the playlist are **AES-CTR encrypted** (key `k` from
  the token response; IV = media sequence as u64 BE). Segments may also be
  disguised as gzipped/WebP/PNG payloads — `unwrap.py` normalizes to TS.
- Turnstile **rejects headless-mode browsers** (playwright headless,
  patchright headless both get `Verification failed`). It passes in a
  *headed* patched browser — locally we run patchright headed (window
  parked offscreen or under Xvfb). `cloakbrowser` over CDP also works
  (`cdp_host`), same approach as StepDaddyLiveHD.

## Components

| File | Role |
| --- | --- |
| `recorder/resolver.py` | stream page → embed → SRC/EDGE; ticket replay + refresh |
| `recorder/browser.py`  | mints playlist-token URL via patchright/Xvfb or cloakbrowser CDP |
| `recorder/proxy.py`    | FastAPI: `/stream/{id}.m3u8`, `/seg`, `/key`, variant pick |
| `recorder/unwrap.py`   | AES-CTR URL decrypt + TIKTIK/WebP/PNG segment unwrapping |
| `recorder/schedule.py` | index.php → events (broadcast-day aware) |
| `recorder/record.py`   | ffmpeg stream-copy + optional x265 transcode |
| `recorder/daemon.py`   | polls schedule, fires jobs at `start − pre_roll` |
| `recorder/ads.py`      | post-record ad detection → `.edl` skip file      |

## Usage

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/patchright install chromium          # browser for Turnstile
cp config.example.yaml config.yaml             # edit watch_rules etc.

.venv/bin/python -m recorder.cli schedule                 # list events
.venv/bin/python -m recorder.cli record 405 --duration 60 # record ch 405
.venv/bin/python -m recorder.cli serve                    # proxy only
.venv/bin/python -m recorder.cli daemon                   # auto-record
.venv/bin/python -m recorder.cli ads file.ts [--cut]      # detect ads
```

Headless host: `DISPLAY` unset → the service starts its own `Xvfb :99`
(needs the `xvfb` package). Or run cloakbrowser and set `cdp_host`.

Docker:

```sh
cp .env.example .env          # CDP_HOST=http://cloakbrowser:9222
cp config.example.yaml config.yaml
docker compose up -d          # recorder + cloakbrowser sidecar
```

Then `ffmpeg` (or any HLS client) can also just play
`http://host:8787/stream/{id}.m3u8` — the playlist stays live.

## Space math (NFL, ~3h40m window)

Source is a flat 720p ~2.9 Mbps stream — no variants to choose from:

- raw `-c copy`: ~4.8 GB/game
- `transcode: true` (x265 crf26 fast, AAC 96k): ~1–2 GB/game

If a channel ever serves a master playlist, `max_bandwidth` picks the best
variant at-or-below the cap automatically.

## Ad detection

US TV pods are bookended by ~1s of black+silence at each splice point, so
after each recording a two-pass heuristic runs (no SCTE-35 on this stream):

1. `blackdetect`+`silencedetect` → pod-edge "beats" (clustered <15s)
2. scene-cut density per candidate region — ads cut ~0.3–1.5 cuts/s vs
   ~0.2 for gameplay — classified as pod if ≥0.28 cuts/s

Verified on a 20-min MNF capture: all 5 commercial pods found correctly
(35% of runtime), anthem and gameplay untouched. Writes `<file>.ts.edl`
(mpv/Kodi skip on playback, non-destructive). Set `ad_cut: true` to also
emit a `.adfree.ts` copy — cuts land on keyframes so edges can drift ~2s;
heuristics can miss or over-mark, so EDL is the default, not deletion.

## Notes / caveats

- Quality depends on the provider behind each PLAYER button; dead channels
  are skipped automatically (tries next channel option for the event).
- The embed domain rotates occasionally; nothing is hardcoded — it's read
  off the stream page each resolve.
- `?tk=` on playlist-token URLs is IP+time signed: mint and replay must
  share egress IP. Fine on a single host; matters if you split services.
- Respect the site; this is for personal recording of games you can't
  watch live.
