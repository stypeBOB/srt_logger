# SRT Logger

Zero-transcoding **SRT (Secure Reliable Transport)** drop monitor, header-only **MPEG-TS** inspector, and **FFmpeg (`-c copy`)** stream recorder with a live terminal dashboard and crash-safe logs.

Built for live H.264/HEVC video workflows where you want exact visibility into **every network packet loss, recovery, unrecovered drop, and upstream encoder glitch** — without transcoding and without Wireshark's gigabyte PCAP overhead.

---

## Features

* **Exact `libsrt` transport telemetry** via official Haivision `srt-live-transmit` (v1.5.7): tracks `pktRcvLoss`, `pktRetrans`, `pktRcvDrop`, `pktBelated`, `RTT`, live receive buffer (`msBuf` vs negotiated `latency`), bitrate, and connection disconnects/reconnects.
* **Zero-decoding Level-A MPEG-TS inspection (~0% CPU):** parses 188-byte TS headers in Python to detect **Continuity Counter (CC) errors**, **TEI/sync corruption**, **PTS/DTS timestamp jumps** (catches upstream encoder frame drops even when SRT drop count is 0), and **individual audio/video PID dropouts**.
* **Zero-transcoding recording (`--record` + optional `--segment-minutes`):** wraps `ffmpeg -c copy` so your video and audio are saved untouched (single `.ts`/`.mkv` file, or automatically split on keyframes into numbered `capture_000.ts`, `capture_001.ts`, ... chunks with inline `SPS`/`PPS` headers for DaVinci Resolve compatibility) while every logged drop event is stamped with the exact **recording timecode** (`HH:MM:SS.mmm`).
* **Optional live preview (`--preview`):** opens a lightweight, low-latency `ffplay` window alongside logging/recording without affecting the recorded file.
* **Live `rich` terminal dashboard** (+ `--plain` scrolling mode and `--beep` drop alerts).
* **Crash-safe logs** saved per session:
  * `events.jsonl` — append-only structured drop/warning/disconnect log
  * `events.csv` — Excel-friendly version of the events log
  * `stats.csv` — 1-second telemetry heartbeat for graphing in Excel/Python
  * `summary.json` — end-of-session totals and health breakdown

---

## Quick Start (Windows)

### Prerequisites
* **Python 3.10+** (tested on Python 3.14)
* **FFmpeg** on `PATH` (for `--record` and `--preview`)

### 1. Create virtual environment & install
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
```

### 2. Download portable `srt-live-transmit.exe` into `bin/`
```powershell
python scripts/fetch_srt.py
```
This fetches the official MSYS2 UCRT64 build of Haivision SRT (`v1.5.7`) and its runtime DLLs directly into `bin/` — no system installer, admin rights, or global PATH edits required.

---

## Quick Usage

### Monitor-only (headless CLI dashboard + drop logs, no video saved)
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=120"
```

### Record (`ffmpeg -c copy`) + monitor + logs
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=500" --record recordings/capture.ts
```

### Long recording split into 30-minute segments + live preview
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener&latency=1000" --record recordings/capture.ts --segment-minutes 30 --preview
```
Produces `recordings/capture_000.ts`, `recordings/capture_001.ts`, ... seamlessly on keyframes with one continuous log session under `logs/`.

### Record + live preview window + audible beep on drop
```powershell
python -m srt_logger "srt://192.168.1.50:9000?mode=caller&latency=500" --record recordings/capture.ts --preview --beep
```

### Classic scrolling text output (no live TUI)
```powershell
python -m srt_logger "srt://0.0.0.0:9000?mode=listener" --plain
```

Press **`Ctrl+C`** at any time to stop cleanly: FFmpeg finalizes the `.mkv`/`.ts` file properly, all logs flush to `logs/<timestamp>/`, and a session summary table prints to the terminal.

---

## Documentation

* **[Architecture & Design Decisions](docs/ARCHITECTURE.md)** — How SRT + MPEG-TS detection works, why this stack was chosen over FFmpeg-only / OBS / Wireshark, state machine design, and a module-by-module code tour.
* **[Usage & Operations Guide](docs/USAGE.md)** — Full CLI flag reference, recording recipes, log file schemas, reading the dashboard, and troubleshooting.

---

## Running Tests

```powershell
pip install -e ".[dev]"
pytest -v
```
