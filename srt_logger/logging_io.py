"""Crash-safe session writers for events.jsonl, events.csv, stats.csv, and summary.json."""

from __future__ import annotations

import csv
import json
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .analyzer import DropEvent, TickStats

STATS_CSV_COLUMNS = [
    "timestamp_iso",
    "uptime_sec",
    "rec_timecode",
    "state",
    "connected",
    "sid",
    "bitrate_mbps",
    "rtt_ms",
    "recv_buf_ms",
    "latency_ms",
    "delta_packets",
    "delta_lost",
    "delta_retrans",
    "delta_dropped",
    "delta_belated",
    "loss_pct",
    "delta_cc_errors",
    "delta_pts_gaps",
    "delta_tei_errors",
    "total_packets",
    "total_lost",
    "total_retrans",
    "total_dropped",
    "total_cc_errors",
    "total_pts_gaps",
    "total_disconnects",
]

EVENTS_CSV_COLUMNS = [
    "timestamp_iso",
    "rec_timecode",
    "severity",
    "category",
    "message",
    "details_json",
]


class SessionLogger:
    """Manages per-session output files with immediate flushing for crash resilience."""

    def __init__(
        self,
        base_log_dir: Path,
        session_name: str | None = None,
        write_stats_csv: bool = True,
        write_events_csv: bool = True,
        write_events_jsonl: bool = True,
    ) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        folder_name = f"{stamp}_{session_name}" if session_name else stamp
        self.session_dir = base_log_dir / folder_name
        self.session_dir.mkdir(parents=True, exist_ok=True)

        self._stats_fp: TextIO | None = None
        self._stats_writer: csv.writer | None = None
        self._events_csv_fp: TextIO | None = None
        self._events_csv_writer: csv.writer | None = None
        self._events_jsonl_fp: TextIO | None = None

        if write_stats_csv:
            self._stats_fp = (self.session_dir / "stats.csv").open(
                "w", newline="", encoding="utf-8"
            )
            self._stats_writer = csv.writer(self._stats_fp)
            self._stats_writer.writerow(STATS_CSV_COLUMNS)
            self._stats_fp.flush()

        if write_events_csv:
            self._events_csv_fp = (self.session_dir / "events.csv").open(
                "w", newline="", encoding="utf-8"
            )
            self._events_csv_writer = csv.writer(self._events_csv_fp)
            self._events_csv_writer.writerow(EVENTS_CSV_COLUMNS)
            self._events_csv_fp.flush()

        if write_events_jsonl:
            self._events_jsonl_fp = (self.session_dir / "events.jsonl").open(
                "w", encoding="utf-8"
            )

    def write_tick(self, tick: TickStats) -> None:
        if self._stats_writer is None or self._stats_fp is None:
            return
        self._stats_writer.writerow(
            [
                tick.timestamp_iso,
                tick.uptime_sec,
                tick.rec_timecode,
                tick.state.value,
                int(tick.connected),
                tick.sid,
                tick.bitrate_mbps,
                tick.rtt_ms,
                tick.recv_buf_ms,
                tick.latency_ms,
                tick.delta_packets,
                tick.delta_lost,
                tick.delta_retrans,
                tick.delta_dropped,
                tick.delta_belated,
                tick.loss_pct,
                tick.delta_cc_errors,
                tick.delta_pts_gaps,
                tick.delta_tei_errors,
                tick.total_packets,
                tick.total_lost,
                tick.total_retrans,
                tick.total_dropped,
                tick.total_cc_errors,
                tick.total_pts_gaps,
                tick.total_disconnects,
            ]
        )
        self._stats_fp.flush()

    def write_event(self, event: DropEvent) -> None:
        if self._events_jsonl_fp is not None:
            self._events_jsonl_fp.write(json.dumps(asdict(event), ensure_ascii=False) + "\n")
            self._events_jsonl_fp.flush()

        if self._events_csv_writer is not None and self._events_csv_fp is not None:
            self._events_csv_writer.writerow(
                [
                    event.timestamp_iso,
                    event.rec_timecode,
                    event.severity,
                    event.category,
                    event.message,
                    json.dumps(event.details, ensure_ascii=False) if event.details else "",
                ]
            )
            self._events_csv_fp.flush()

    def write_summary(self, summary: dict[str, Any]) -> Path:
        summary_path = self.session_dir / "summary.json"
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return summary_path

    def close(self) -> None:
        for fp in (self._stats_fp, self._events_csv_fp, self._events_jsonl_fp):
            if fp is not None:
                try:
                    fp.flush()
                    fp.close()
                except OSError:
                    pass
