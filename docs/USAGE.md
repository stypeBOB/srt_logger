# Usage & Operations Guide

## 1. Setup

```powershell
# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install srt-logger and dependencies (rich)
pip install -e .

# 3. Fetch portable Haivision srt-live-transmit.exe into local bin/
python scripts/fetch_srt.py
```

Once installed, you can run either `python -m srt_logger ...` or the `srt-logger ...` command (while `.venv` is activated).

---

## 2. Common Recipes

### Listener Mode (sender connects to your PC)
Always quote the SRT URL in PowerShell so `&` is not interpreted as a shell operator:
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=120" --record recordings/show.mkv
```

### Caller Mode (your PC pulls from a remote SRT server/encoder)
```powershell
python -m srt_logger "srt://203.0.113.10:9000?mode=caller&latency=200" --record recordings/remote.mkv
```

### Encrypted Stream (Passphrase + Stream ID)
Pass any standard `libsrt` query parameter directly in the URL:
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=150&passphrase=mysecretkey&pbkeylen=16" --record recordings/secure.mkv
```

### Monitor-Only Diagnostic Test (No Video Written to Disk)
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=120" --session-name network_test
```

### Record + Live Preview Window + Audible Drop Alert
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=500" --record recordings/live.ts --preview --beep
```

### Long Recording Split Into Numbered Segments (`--segment-minutes`)
Split multi-hour captures cleanly on keyframes with zero transcoding (`capture_000.ts`, `capture_001.ts`, ...):
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=1000" --record recordings/capture.ts --segment-minutes 30 --preview
```
* Accepts decimals for quick testing (e.g., `--segment-minutes 1` or `--segment-minutes 0.5`).
* Automatically injects inline `SPS`/`PPS` headers on every `.ts` segment keyframe (`-bsf:v dump_extra=freq=keyframe`) so strict NLEs like **DaVinci Resolve** recognize `_001.ts`, `_002.ts`, etc. cleanly.
* Give each session a fresh base filename (since FFmpeg starts numbering at `_000`).
* Event logs stay in one continuous session folder (`logs/<timestamp>/`) with cumulative `rec_timecode`.

### Plain Text Output (For Redirecting to a Log or Non-Interactive Shell)
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener" --record recordings/live.mkv --plain
```

### Tighter Sensitivity for Low-Latency LAN / 60 fps Streams
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=60" --pts-gap-ms 100 --warn-loss-pct 0.5 --record recordings/lan60.mkv
```

---

## 3. CLI Reference

| Flag | Default | Description |
| :--- | :--- | :--- |
| `srt_url` | *(required)* | Full `srt://...` URI (caller, listener, or rendezvous). |
| `-r`, `--record PATH` | `None` | Record stream with `ffmpeg -c copy` (prefer `.ts` or `.mkv`). |
| `--segment-minutes N` | `None` | Split `--record` into numbered segments (e.g. `capture_000.ts`, `capture_001.ts`) every `N` minutes. |
| `--preview` | `False` | Open a low-latency `ffplay` live preview window. |
| `--log-dir PATH` | `logs/` | Base directory where timestamped session folders are created. |
| `--session-name NAME` | `None` | Optional suffix added to the session log folder name. |
| `--plain` | `False` | Print plain scrolling lines instead of the live Rich dashboard. |
| `--beep` | `False` | Play a short beep on `ERROR` or `CRITICAL` drop events. |
| `--no-stats-csv` | `False` | Do not write per-second `stats.csv`. |
| `--no-events-csv` | `False` | Do not write `events.csv`. |
| `--no-events-jsonl` | `False` | Do not write `events.jsonl`. |
| `--no-autoreconnect` | `False` | Exit automatically when the SRT source disconnects. |
| `--stats-every-packets N` | `50` | How often `srt-live-transmit` emits JSON snapshots (in packets). |
| `--interval SEC` | `1.0` | Dashboard & `stats.csv` tick interval in seconds. |
| `--stall-timeout SEC` | `3.0` | Seconds of zero packets before flagging `SIGNAL_STALL`. |
| `--pts-gap-ms MS` | `200.0` | DTS/PTS forward jump threshold (ms) for encoder drop warnings. |
| `--warn-loss-pct PCT` | `1.0` | Recovered network loss % that triggers `SRT_RETRANS_SPIKE`. |
| `--min-bitrate MBPS` | `0.10` | Minimum expected bitrate before flagging `BITRATE_LOW` (`0` disables). |
| `--srt-bin PATH` | auto | Explicit path to `srt-live-transmit.exe`. |
| `--ffmpeg-bin PATH` | auto | Explicit path to `ffmpeg.exe`. |
| `--ffplay-bin PATH` | auto | Explicit path to `ffplay.exe`. |

---

## 4. Reading the Live Dashboard

* **Status Badge (top right):**
  * `● HEALTHY` *(green)* — Stream flowing cleanly with no drops or warnings.
  * `▲ DEGRADED` *(yellow)* — Early warning (retransmits, high RTT, low buffer, PTS jump, or PID dropout). No confirmed dropped SRT packet yet.
  * `✖ DROP` *(red)* — Confirmed unrecovered SRT drop or MPEG-TS Continuity Counter / corruption error in the current second.
  * `✖ SIGNAL LOST` *(red banner)* — SRT disconnected or zero packets received for `>= stall-timeout`.
  * `○ WAITING` *(cyan)* — Listening/connecting, waiting for the sender to start.
* **Recv Buffer (`msBuf / latency ms`):** Shows how much cushion remains in your SRT latency buffer. Healthy streams usually hover near the negotiated latency; dipping toward `0 ms` means drops are imminent.
* **Lost / Retrans:** Packets lost on the wire vs. recovered via SRT ARQ. If `Lost` climbs while `SRT Dropped` stays `0`, SRT saved your recording!
* **SRT Dropped:** Unrecovered ("too-late") packets that actually left a gap in the stream.
* **TS CC Errs:** MPEG-TS Continuity Counter discontinuities. Check the Recent Events panel to see whether it says `correlated with SRT drop` or `upstream / pre-SRT` (meaning the source dropped packets *before* SRT).
* **Rec TC (`HH:MM:SS.mmm`):** Exact playback timecode inside your `--record` file so you can jump straight to any logged event in VLC, MPV, or your video editor.

---

## 5. Log Files & Analysis

Each run creates a folder under `logs/YYYY-MM-DD_HH-MM-SS[_session-name]/`:

### `events.jsonl`
One JSON object per line, flushed immediately:
```json
{"timestamp_iso": "2026-12-18T01:52:14.210+01:00", "rec_timecode": "00:14:32.480", "severity": "ERROR", "category": "SRT_DROP", "message": "SRT dropped 3 pkt(s) | RTT 42.1 ms, buf 5/120 ms", "details": {"delta_dropped": 3, "delta_belated": 0, "delta_lost": 6, "rtt_ms": 42.1, "recv_buf_ms": 5, "latency_ms": 120, "bitrate_mbps": 7.82}}
```

Quick Python snippet to list every drop timecode after a long recording:
```python
import json

with open("logs/2026-12-18_01-52-00/events.jsonl", encoding="utf-8") as f:
    for line in f:
        ev = json.loads(line)
        if ev["severity"] in ("ERROR", "CRITICAL"):
            print(ev["rec_timecode"], ev["category"], "-", ev["message"])
```

### `events.csv`
The exact same events in flat columns (`timestamp_iso`, `rec_timecode`, `severity`, `category`, `message`, `details_json`) ready to open in Excel.

### `stats.csv`
One row per second containing:
`timestamp_iso`, `uptime_sec`, `rec_timecode`, `state`, `connected`, `sid`, `bitrate_mbps`, `rtt_ms`, `recv_buf_ms`, `latency_ms`, `delta_packets`, `delta_lost`, `delta_retrans`, `delta_dropped`, `delta_belated`, `loss_pct`, `delta_cc_errors`, `delta_pts_gaps`, `delta_tei_errors`, `total_packets`, `total_lost`, `total_retrans`, `total_dropped`, `total_cc_errors`, `total_pts_gaps`, `total_disconnects`.

### `summary.json`
Written on exit with total duration, healthy/degraded/outage seconds, packet/drop/CC/PTS totals, peak RTT, and minimum buffer depth.

---

## 6. Troubleshooting

* **Sender cannot connect in listener mode:**
  Allow UDP traffic on your SRT port (e.g., `9000`) through Windows Defender Firewall, and verify your URL uses `0.0.0.0` (not `127.0.0.1`) for remote senders.
* **Frequent `SRT_DROP` with high RTT:**
  SRT latency should generally be **at least `3–4×` your peak RTT**. If peak RTT is `45 ms`, raise `latency=120` to `latency=200` on both ends.
* **Frequent `TS_CC_ERROR (upstream / pre-SRT)` while `SRT Dropped = 0`:**
  Your network link is fine — the problem is upstream of SRT (sender encoder overload, USB capture card drops, or an earlier network hop before the SRT sender).
* **Testing locally without a real camera:**
  Start `srt-logger` in listener mode in Terminal 1, then send a synthetic H.264+AAC stream from Terminal 2:
  ```powershell
  ffmpeg -re -f lavfi -i testsrc2=size=1280x720:rate=30 -f lavfi -i sine=frequency=440:sample_rate=48000 -c:v libx264 -preset ultrafast -tune zerolatency -b:v 3M -c:a aac -b:a 128k -f mpegts "srt://127.0.0.1:9000?mode=caller&latency=120"
  ```
