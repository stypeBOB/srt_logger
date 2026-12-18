"""Command-line interface and orchestrator for SRT Logger."""

from __future__ import annotations

import argparse
import signal
import sys
import time
from pathlib import Path

from . import __version__
from .analyzer import StreamAnalyzer
from .config import MonitorConfig, Thresholds, find_binary
from .logging_io import SessionLogger
from .mpegts import MpegTsInspector, UdpTapRelay, allocate_ephemeral_udp_port
from .recorder import FfmpegRecorder, FfplayPreview
from .srt_runner import SrtRunner
from .ui import DashboardUI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="srt-logger",
        description=(
            "Zero-transcoding SRT drop monitor, Level-A MPEG-TS inspector, "
            "and optional FFmpeg stream-copy recorder."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  Monitor only (listener mode):\n"
            "    python -m srt_logger \"srt://0.0.0.0:9000?mode=listener&latency=120\"\n\n"
            "  Record (-c copy) + live dashboard + logs:\n"
            "    python -m srt_logger \"srt://192.168.1.50:9000?mode=caller\" "
            "--record recordings/capture.mkv\n\n"
            "  Record + live ffplay preview + audible drop alert:\n"
            "    python -m srt_logger \"srt://0.0.0.0:9000?mode=listener\" "
            "--record recordings/capture.mkv --preview --beep\n"
        ),
    )

    parser.add_argument(
        "srt_url",
        help="SRT input URI (caller, listener, or rendezvous), e.g. srt://0.0.0.0:9000?mode=listener",
    )
    parser.add_argument(
        "-r",
        "--record",
        type=Path,
        default=None,
        help="Optional output video file recorded with `ffmpeg -c copy` (prefer .ts or .mkv).",
    )
    parser.add_argument(
        "--segment-minutes",
        type=float,
        default=None,
        help="Split --record output into numbered files (e.g. capture_000.ts, capture_001.ts) every N minutes.",
    )
    parser.add_argument(
        "--preview",
        action="store_true",
        help="Open a lightweight low-latency `ffplay` live preview window (no transcoding).",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=Path("logs"),
        help="Base directory for session logs (default: logs/).",
    )
    parser.add_argument(
        "--session-name",
        type=str,
        default=None,
        help="Optional suffix added to the timestamped session log folder.",
    )
    parser.add_argument(
        "--plain",
        action="store_true",
        help="Disable the live Rich dashboard and print plain scrolling lines.",
    )
    parser.add_argument(
        "--beep",
        action="store_true",
        help="Play a short terminal/system beep whenever an ERROR or CRITICAL drop occurs.",
    )
    parser.add_argument(
        "--no-stats-csv",
        action="store_true",
        help="Skip writing the per-second stats.csv file.",
    )
    parser.add_argument(
        "--no-events-csv",
        action="store_true",
        help="Skip writing events.csv (events.jsonl is still written unless disabled).",
    )
    parser.add_argument(
        "--no-events-jsonl",
        action="store_true",
        help="Skip writing events.jsonl.",
    )
    parser.add_argument(
        "--no-autoreconnect",
        action="store_true",
        help="Stop when the SRT source disconnects instead of waiting to reconnect.",
    )
    parser.add_argument(
        "--stats-every-packets",
        type=int,
        default=50,
        help="How often srt-live-transmit emits JSON stats, in packets (default: 50).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=1.0,
        help="Dashboard & stats.csv tick interval in seconds (default: 1.0).",
    )
    parser.add_argument(
        "--stall-timeout",
        type=float,
        default=3.0,
        help="Seconds with zero packets before flagging SIGNAL_STALL (default: 3.0).",
    )
    parser.add_argument(
        "--pts-gap-ms",
        type=float,
        default=200.0,
        help="PTS/DTS jump threshold in ms for upstream encoder drop warnings (default: 200).",
    )
    parser.add_argument(
        "--warn-loss-pct",
        type=float,
        default=1.0,
        help="Recovered packet loss percentage threshold for WARN events (default: 1.0).",
    )
    parser.add_argument(
        "--min-bitrate",
        type=float,
        default=0.10,
        help="Low-bitrate warning floor in Mbps (0 disables; default: 0.10).",
    )
    parser.add_argument(
        "--connect-grace",
        type=float,
        default=3.0,
        help="Seconds after SRT connect/reconnect to ignore startup sync/ramp anomalies (default: 3.0).",
    )
    parser.add_argument(
        "--srt-bin",
        type=Path,
        default=None,
        help="Explicit path to srt-live-transmit executable.",
    )
    parser.add_argument(
        "--ffmpeg-bin",
        type=Path,
        default=None,
        help="Explicit path to ffmpeg executable.",
    )
    parser.add_argument(
        "--ffplay-bin",
        type=Path,
        default=None,
        help="Explicit path to ffplay executable.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def run_session(config: MonitorConfig) -> int:
    srt_bin = find_binary("srt-live-transmit", config.srt_bin)
    if srt_bin is None:
        print(
            "ERROR: Could not find `srt-live-transmit`.\n"
            "Run `python scripts/fetch_srt.py` to download portable binaries into bin/ "
            "or pass --srt-bin.",
            file=sys.stderr,
        )
        return 2

    ffmpeg_bin: Path | None = None
    if config.record_path is not None:
        ffmpeg_bin = find_binary("ffmpeg", config.ffmpeg_bin)
        if ffmpeg_bin is None:
            print(
                "ERROR: --record requires `ffmpeg`, which was not found on PATH.",
                file=sys.stderr,
            )
            return 2

    ffplay_bin: Path | None = None
    if config.preview:
        ffplay_bin = find_binary("ffplay", config.ffplay_bin)
        if ffplay_bin is None:
            print(
                "ERROR: --preview requires `ffplay`, which was not found on PATH.",
                file=sys.stderr,
            )
            return 2

    # Prepare local sinks (stdin pipe for FFmpeg recorder, UDP port for ffplay preview)
    forward_ports: list[int] = []
    preview_port: int | None = None

    if config.preview:
        preview_port = allocate_ephemeral_udp_port()
        forward_ports.append(preview_port)

    inspector = MpegTsInspector(pts_gap_ms=config.thresholds.pts_gap_ms)
    analyzer = StreamAnalyzer(thresholds=config.thresholds)
    logger = SessionLogger(
        base_log_dir=config.log_dir,
        session_name=config.session_name,
        write_stats_csv=config.write_stats_csv,
        write_events_csv=config.write_events_csv,
        write_events_jsonl=config.write_events_jsonl,
    )

    recorder: FfmpegRecorder | None = None
    previewer: FfplayPreview | None = None

    def current_timecode() -> str:
        if recorder is not None:
            return recorder.status().timecode
        return "00:00:00.000"

    packet_callbacks: list[object] = []
    if config.record_path is not None and ffmpeg_bin is not None:
        recorder = FfmpegRecorder(
            ffmpeg_bin=ffmpeg_bin,
            output_path=config.record_path,
            segment_minutes=config.segment_minutes,
            extra_args=config.extra_ffmpeg_args,
            on_warning=lambda msg: analyzer.on_ffmpeg_warning(msg, current_timecode()),
        )
        packet_callbacks.append(recorder.feed)

    relay = UdpTapRelay(
        inspector=inspector,
        forward_ports=forward_ports,
        packet_callbacks=packet_callbacks,
    )

    if config.preview and ffplay_bin is not None and preview_port is not None:
        previewer = FfplayPreview(
            ffplay_bin=ffplay_bin,
            udp_port=preview_port,
            title=f"SRT Preview - {config.srt_url}",
        )

    def handle_lifecycle(kind: str, raw: str) -> None:
        if kind == "DISCONNECTED":
            inspector.reset_stream_state()
        analyzer.on_srt_lifecycle(kind, raw, current_timecode())

    srt_runner = SrtRunner(
        srt_bin=srt_bin,
        srt_url=config.srt_url,
        udp_dest_port=relay.listen_port,
        stats_every_packets=config.stats_every_packets,
        autoreconnect=config.autoreconnect,
        on_snapshot=analyzer.on_srt_snapshot,
        on_lifecycle=handle_lifecycle,
    )

    display_record_path = recorder.resolved_output_path() if recorder is not None else config.record_path

    ui = DashboardUI(
        srt_url=config.srt_url,
        log_dir=logger.session_dir,
        record_path=display_record_path,
        preview=config.preview,
        plain=config.plain,
        beep=config.beep,
    )

    stop_requested = False

    def _handle_sigint(signum: int, frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    prev_handler = signal.signal(signal.SIGINT, _handle_sigint)

    try:
        # Start sinks before source so initial keyframes / PAT / PMT aren't missed
        relay.start()
        if recorder is not None:
            recorder.start()
        if previewer is not None:
            previewer.start()
        srt_runner.start()
        ui.start()

        next_tick = time.monotonic() + config.poll_interval_sec
        while not stop_requested:
            now = time.monotonic()
            sleep_for = next_tick - now
            if sleep_for > 0:
                time.sleep(min(sleep_for, 0.2))
                continue

            ts_window = inspector.drain_window()
            rec_status = recorder.status() if recorder is not None else None
            tc = rec_status.timecode if rec_status is not None else "00:00:00.000"

            tick, new_events = analyzer.evaluate_tick(ts_window, rec_timecode=tc)
            logger.write_tick(tick)
            for ev in new_events:
                logger.write_event(ev)

            ui.update(tick, new_events, rec_status)

            # If autoreconnect is disabled and srt-live-transmit exited cleanly, stop
            if not config.autoreconnect and not srt_runner.is_running():
                break

            next_tick += config.poll_interval_sec
            if next_tick < time.monotonic():
                next_tick = time.monotonic() + config.poll_interval_sec

    finally:
        signal.signal(signal.SIGINT, prev_handler)
        ui.stop()
        srt_runner.stop()
        if recorder is not None:
            recorder.stop()
        if previewer is not None:
            previewer.stop()
        relay.stop()

        summary = analyzer.build_summary(
            srt_url=config.srt_url,
            record_path=str(display_record_path) if display_record_path else None,
        )
        summary_path = logger.write_summary(summary)
        logger.close()
        ui.print_summary(summary, summary_path)

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    config = MonitorConfig(
        srt_url=args.srt_url,
        record_path=args.record,
        segment_minutes=args.segment_minutes,
        preview=args.preview,
        log_dir=args.log_dir,
        session_name=args.session_name,
        stats_every_packets=args.stats_every_packets,
        poll_interval_sec=max(0.25, args.interval),
        plain=args.plain,
        beep=args.beep,
        write_stats_csv=not args.no_stats_csv,
        write_events_csv=not args.no_events_csv,
        write_events_jsonl=not args.no_events_jsonl,
        autoreconnect=not args.no_autoreconnect,
        srt_bin=args.srt_bin,
        ffmpeg_bin=args.ffmpeg_bin,
        ffplay_bin=args.ffplay_bin,
        thresholds=Thresholds(
            warn_loss_pct=args.warn_loss_pct,
            stall_timeout_sec=args.stall_timeout,
            pts_gap_ms=args.pts_gap_ms,
            min_bitrate_mbps=args.min_bitrate,
            connect_grace_sec=max(0.0, args.connect_grace),
        ),
    )
    return run_session(config)
