# Architecture & Design Decisions

This document explains how **SRT Logger** works under the hood, why each technical choice was made, and how the Python modules fit together.

---

## 1. End-to-End Pipeline

```text
SRT Sender (OBS / Encoder / FFmpeg)
        │
        │  SRT over UDP (encrypted or clear)
        ▼
┌──────────────────────────────────────────────────────────┐
│  srt-live-transmit.exe  (official Haivision libsrt)      │
│    • Terminates SRT, handles ARQ retransmissions & AES   │
│    • Emits cumulative JSON stats every N packets (-f)    │
│    • Emits connection lifecycle events on stderr         │
└──────────────┬───────────────────────────┬───────────────┘
               │ stdout (JSON) + stderr    │ udp://127.0.0.1:<tap_port>
               ▼                           ▼
┌──────────────────────────┐  ┌────────────────────────────────────────┐
│  SrtRunner               │  │  UdpTapRelay + MpegTsInspector         │
│  (srt_logger/srt_runner) │  │  (srt_logger/mpegts.py)                │
└──────────────┬───────────┘  │  • Zero decoding (~0% CPU)             │
               │              │  • Checks 0x47 sync, TEI, CC counters  │
               │              │  • Parses PAT/PMT for H.264/AAC labels │
               │              │  • Checks PES DTS/PTS jumps & PID loss │
               │              │  • Forwards untouched UDP datagrams    │
               │              └───────┬───────────────────────┬────────┘
               │                      │ (optional --record)   │ (optional --preview)
               │                      ▼                       ▼
               │         ┌────────────────────────┐  ┌─────────────────┐
               │         │ ffmpeg -c copy out.mkv │  │ ffplay (window) │
               │         │ (-progress pipe:1)     │  │ low-delay view  │
               │         └────────────┬───────────┘  └─────────────────┘
               │                      │ rec_timecode + size + warnings
               ▼                      ▼
┌──────────────────────────────────────────────────────────────────────┐
│  StreamAnalyzer (srt_logger/analyzer.py) — 1-second evaluation tick  │
│    • Correlates SRT drops with MPEG-TS errors (network vs upstream!) │
│    • Runs health state machine: WAITING/HEALTHY/DEGRADED/DROP/LOST   │
└──────────────┬────────────────────────────────────────┬──────────────┘
               ▼                                        ▼
┌────────────────────────────┐            ┌────────────────────────────┐
│  SessionLogger             │            │  DashboardUI (Rich / Plain)│
│  • events.jsonl            │            │  • Live in-place terminal  │
│  • events.csv              │            │  • Color-coded status      │
│  • stats.csv               │            │  • Optional drop beep      │
│  • summary.json            │            └────────────────────────────┘
└────────────────────────────┘
```

---

## 2. Key Design Decisions

### Why `srt-live-transmit` in front of FFmpeg (instead of FFmpeg alone)?
FFmpeg compiles `libsrt` internally, **but does not periodically expose full `srt_bistats`** (`pktRcvDrop`, `pktRcvLoss`, `pktRetrans`, `msRTT`, `msBuf`, `msTsbPdDelay`) in standard output. Wrapping FFmpeg alone only detects drops *after* media damage occurs (via Continuity Counter errors or stalls).

Putting official Haivision `srt-live-transmit` in front of FFmpeg gives us:
1. **Exact `libsrt` transport telemetry** as structured JSON (`-pf:json -f`).
2. **Connection resilience:** `srt-live-transmit` owns the SRT socket and handles auto-reconnect (`-a:yes`) independently of FFmpeg.
3. **No C/C++ build complexity on Windows:** No compiling `libsrt` C-extensions for Python; `scripts/fetch_srt.py` downloads prebuilt official MSYS2 UCRT64 binaries into a local gitignored `bin/` folder.

### Why not OBS?
OBS is built for compositing and transcoding. Even when recording, it introduces unnecessary GPU/CPU overhead and hides raw SRT transport counters behind GUI windows. Our pipeline uses `ffmpeg -c copy` — zero re-encoding, bit-for-bit identical H.264/AAC frames.

### Why not Wireshark / `tshark`?
Wireshark has a built-in SRT dissector and is great for one-off network forensics, but is poor for daily recording logs because:
1. It sees packets on the NIC, **not** `libsrt`'s internal playout buffer — so it cannot reliably tell whether a late retransmitted packet arrived before or after `libsrt` dropped it.
2. When SRT encryption (`passphrase`) is enabled, Wireshark cannot inspect MPEG-TS / H.264 payloads inside.
3. Capturing a 10 Mbps stream creates ~4.5 GB/hour of PCAP data vs. ~150 KB/hour for our text logs.
4. Wireshark cannot stamp events with your `.mkv` recording timecode.

### Why a Python UDP Tap Relay (`UdpTapRelay`) between `srt-live-transmit` and FFmpeg?
Having Python sit on a localhost loopback UDP socket gives three big benefits with minimal overhead (~950 UDP datagrams/sec at 10 Mbps, <1% CPU):
1. **Works identically with or without `--record`:** You get full MPEG-TS Continuity Counter, TEI, PID dropout, and PTS/DTS jump detection even in monitor-only mode without launching FFmpeg.
2. **Clean fan-out to `--record` and `--preview`:** Every UDP datagram is forwarded first (before inspection) to FFmpeg and/or `ffplay` independently, avoiding fragile FFmpeg `tee` muxer graphs and ensuring a slow preview window never stalls recording.
3. **Upstream vs. network fault isolation:** Because the analyzer sees both `libsrt` (`delta_dropped`) and MPEG-TS (`delta_cc_errors`) in the same 1-second window, it can tell you whether a Continuity Counter error was **caused by an SRT network drop** or happened **upstream before SRT** (e.g., capture card, encoder, or intermediate relay).

### Why inspect DTS first, falling back to PTS, for timestamp jumps?
H.264 streams frequently use **B-frames**, which arrive in decode order rather than display order. As a result, raw **PTS** values legitimately step slightly backward from frame to frame, which would trigger false-positive "backward jump" alerts.

In MPEG-TS PES headers:
* When `pts_dts_flags == 3` (B-frames present), both PTS and **DTS** exist — and **DTS** is strictly monotonic. We track DTS.
* When `pts_dts_flags == 2` (no B-frames, or audio streams), PTS equals DTS and is strictly monotonic. We track PTS.

This eliminates B-frame false positives while still catching genuine encoder stalls and frame drops (`delta > 200 ms`).

### Why cumulative stats (`-f`) instead of interval-only stats?
`srt-live-transmit -s:N` triggers stats every **N packets**, not every N milliseconds. At 10 Mbps, `-s:50` fires ~18 times/second; at 500 kbps, it fires ~1 time/second; during a signal stall, it stops firing completely.

By passing `-f` (`-fullstats`), `srt-live-transmit` reports cumulative totals per SRT socket ID (`sid`). `StreamAnalyzer` computes exact deltas on a steady **1-second wall-clock tick**:
* Multiple SRT snapshots in one second are collapsed cleanly without double counting.
* Zero snapshots for `stall_timeout_sec` (default 3s) immediately triggers `SIGNAL_STALL`.
* When SRT reconnects and `sid` changes, delta tracking resets cleanly while preserving cumulative session totals.

### Why write both `.csv` and `.jsonl`?
* **`stats.csv`** has a fixed numeric schema emitted every 1 second — ideal for opening directly in Excel / Google Sheets / pandas to plot bitrate, RTT, buffer depth, and drops over time.
* **`events.jsonl`** stores variable-detail discrete incidents (one JSON object per line, flushed immediately on write). Because it is append-only, **a power failure or hard crash never corrupts previously logged events**.
* **`events.csv`** mirrors `events.jsonl` in flat tabular form for quick spreadsheet filtering.

### Container choice, segmentation & local transport safety
* Recording to **`.ts`** (native MPEG-TS pass-through) or **`.mkv`** is strongly recommended because both remain playable up to the exact moment of an unexpected crash or abort. If `.mp4` is chosen, `FfmpegRecorder` automatically adds `-movflags +frag_keyframe+empty_moov+default_base_moof` so the file stays crash-resilient.
* **Keyframed segmentation (`--segment-minutes`):** Uses FFmpeg's `-f segment -segment_format mpegts -reset_timestamps 1` with `-c copy` so multi-hour captures split into manageable numbered files (`capture_000.ts`, `capture_001.ts`, ...) with zero frame loss and zero SRT interruption. For `.ts`/`.m2ts` segments, `FfmpegRecorder` also adds `-bsf:v dump_extra=freq=keyframe` so every segment starts with inline H.264/HEVC `SPS`/`PPS` headers (ensuring strict NLEs like DaVinci Resolve recognize `_001.ts`, `_002.ts`, etc. natively even on encoders that emit non-IDR intra-refresh keyframes). Because FFmpeg's segment muxer outputs `total_size=N/A` in `-progress`, `FfmpegRecorder.status()` sums the actual on-disk sizes of this session's segment files.
* Python receives MPEG-TS from `srt-live-transmit` using a 4 MB loopback UDP receive buffer (`SO_RCVBUF`), then feeds `ffmpeg -f mpegts -i pipe:0` directly over stdin through a bounded 4096-datagram queue. Piping via stdin avoids a second UDP hop (zero local packet drops to disk) and allows instant, clean container finalization on `Ctrl+C` simply by sending EOF — even if the upstream SRT source is silent.
* Audio PES packets in MPEG-TS commonly aggregate ~200–250 ms of AAC frames per PES header, so audio PIDs automatically use a wider PTS gap threshold (`max(pts_gap_ms * 2.5, 500 ms)`) while video PIDs use the tighter `pts_gap_ms` (default `200 ms`).

---

## 3. Health State Machine

Each 1-second tick evaluates to one of five states (highest severity wins):

| State | Trigger Conditions |
| :--- | :--- |
| **`WAITING`** | Startup — no SRT connection and no packets received yet. |
| **`SIGNAL_LOST`** | SRT socket disconnected, or 0 packets received for `>= stall_timeout_sec`. |
| **`DROP`** | Any unrecovered SRT drop (`delta_dropped > 0`) OR any MPEG-TS CC / TEI / sync error (after initial connect grace). |
| **`DEGRADED`** | Early warnings without confirmed packet drops: recovered loss `>= warn_loss_pct`, RTT `> 40%` of negotiated latency, receive buffer `< 20%` of latency (after warm-up), bitrate `< min_bitrate`, PTS/DTS jump `> pts_gap_ms`, or an active media PID silent for `>= 3s`. |
| **`HEALTHY`** | Connected, flowing, and all transport + MPEG-TS checks clean. |

Continuous conditions (high RTT, low buffer, low bitrate, stall, PID dropout) are **debounced** so they emit a single event on onset (and recovery where applicable) rather than flooding the log every second.

---

## 4. Codebase Map

| File | Responsibility |
| :--- | :--- |
| `scripts/fetch_srt.py` | Downloads official MSYS2 UCRT64 Haivision `srt-live-transmit.exe` + runtime DLLs into local `bin/`. |
| `srt_logger/config.py` | `MonitorConfig`, `Thresholds`, and executable lookup (`bin/` first, then `PATH`). |
| `srt_logger/srt_runner.py` | Runs `srt-live-transmit`, parses `-pf:json -f` snapshots, and watches stderr for connect/disconnect events. |
| `srt_logger/mpegts.py` | `MpegTsInspector` (188-byte TS parser, PAT/PMT, CC, TEI, DTS/PTS gaps) and `UdpTapRelay`. |
| `srt_logger/recorder.py` | `FfmpegRecorder` (`-f mpegts -i pipe:0 -c copy`, `-progress pipe:1`, clean EOF shutdown) and `FfplayPreview`. |
| `srt_logger/analyzer.py` | `StreamAnalyzer`: 1-second correlation engine, health state machine, session summary totals. |
| `srt_logger/logging_io.py` | `SessionLogger`: crash-safe writers for `stats.csv`, `events.jsonl`, `events.csv`, and `summary.json`. |
| `srt_logger/ui.py` | `DashboardUI`: live `rich` terminal dashboard, `--plain` fallback, `--beep` alert, end summary table. |
| `srt_logger/cli.py` | CLI argument parser, pipeline wiring, `SIGINT` (`Ctrl+C`) handler, and lifecycle teardown. |
| `tests/` | `pytest` unit tests for MPEG-TS parsing, SRT JSON parsing, and analyzer state transitions. |
