"""Live Rich terminal dashboard, plain-text renderer, and optional audio beep."""

from __future__ import annotations

import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .analyzer import DropEvent, HealthState, TickStats
from .recorder import RecorderStatus

STATE_STYLE: dict[HealthState, tuple[str, str]] = {
    HealthState.WAITING: ("○ WAITING", "bold cyan"),
    HealthState.HEALTHY: ("● HEALTHY", "bold green"),
    HealthState.DEGRADED: ("▲ DEGRADED", "bold yellow"),
    HealthState.DROP: ("✖ DROP", "bold red"),
    HealthState.SIGNAL_LOST: ("✖ SIGNAL LOST", "bold white on red"),
}

SEVERITY_STYLE: dict[str, str] = {
    "INFO": "cyan",
    "WARN": "yellow",
    "ERROR": "bold red",
    "CRITICAL": "bold white on red",
}


def format_bytes(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def format_uptime(seconds: float) -> str:
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def trigger_beep(critical: bool = False) -> None:
    """Emit a non-blocking alert beep (Windows winsound or ASCII bell fallback)."""

    def _sound() -> None:
        try:
            import winsound  # Windows stdlib

            freq = 660 if critical else 980
            dur = 250 if critical else 120
            winsound.Beep(freq, dur)
        except Exception:
            try:
                sys.stdout.write("\a")
                sys.stdout.flush()
            except OSError:
                pass

    threading.Thread(target=_sound, daemon=True).start()


class DashboardUI:
    """Renders either a live Rich dashboard or plain-text scrolling logs."""

    def __init__(
        self,
        srt_url: str,
        log_dir: Path,
        record_path: Path | None,
        preview: bool,
        plain: bool = False,
        beep: bool = False,
        max_recent_events: int = 12,
    ) -> None:
        self.srt_url = srt_url
        self.log_dir = log_dir
        self.record_path = record_path
        self.preview = preview
        self.plain = plain
        self.beep = beep
        self.recent_events: deque[DropEvent] = deque(maxlen=max_recent_events)
        self.console = Console()
        self._live: Live | None = None

    def start(self) -> None:
        if self.plain:
            print(f"[SRT Logger] Source: {self.srt_url}")
            if self.record_path:
                print(f"[SRT Logger] Recording (-c copy): {self.record_path}")
            print(f"[SRT Logger] Logs: {self.log_dir}")
            print("[SRT Logger] Press Ctrl+C to stop cleanly.\n", flush=True)
            return

        self._live = Live(
            self._render_waiting(),
            console=self.console,
            auto_refresh=False,
            transient=False,
        )
        self._live.start(refresh=True)

    def update(
        self,
        tick: TickStats,
        new_events: list[DropEvent],
        rec_status: RecorderStatus | None,
    ) -> None:
        for ev in new_events:
            self.recent_events.append(ev)
            if self.beep and ev.severity in ("ERROR", "CRITICAL"):
                trigger_beep(critical=(ev.severity == "CRITICAL"))

        if self.plain:
            self._print_plain(tick, new_events, rec_status)
        elif self._live is not None:
            self._live.update(self._build_dashboard(tick, rec_status), refresh=True)

    def _print_plain(
        self,
        tick: TickStats,
        new_events: list[DropEvent],
        rec_status: RecorderStatus | None,
    ) -> None:
        rec_str = ""
        if rec_status and rec_status.recording:
            rec_str = f" | rec={rec_status.timecode} ({format_bytes(rec_status.total_size_bytes)})"
        print(
            f"{tick.timestamp_iso[11:19]} [{tick.state.value:<11}] "
            f"{tick.bitrate_mbps:5.2f} Mbps | RTT {tick.rtt_ms:5.1f} ms | "
            f"buf {tick.recv_buf_ms:3d}/{tick.latency_ms:3d} ms | "
            f"retrans={tick.total_retrans} drop={tick.total_dropped} "
            f"cc={tick.total_cc_errors} pts={tick.total_pts_gaps}{rec_str}",
            flush=True,
        )
        for ev in new_events:
            tc = f"[{ev.rec_timecode}] " if ev.rec_timecode != "00:00:00.000" else ""
            print(
                f"  >>> {ev.severity:<8} {tc}{ev.category}: {ev.message}",
                flush=True,
            )

    def _render_waiting(self) -> Panel:
        return Panel(
            Text(f"Starting SRT pipeline for {self.srt_url} ...", style="cyan"),
            title="SRT Logger",
            border_style="cyan",
        )

    def _build_dashboard(
        self,
        tick: TickStats,
        rec_status: RecorderStatus | None,
    ) -> Group:
        badge_text, badge_style = STATE_STYLE[tick.state]
        border_color = {
            HealthState.WAITING: "cyan",
            HealthState.HEALTHY: "green",
            HealthState.DEGRADED: "yellow",
            HealthState.DROP: "red",
            HealthState.SIGNAL_LOST: "red",
        }[tick.state]

        # Header info grid
        header = Table.grid(expand=True)
        header.add_column(ratio=3)
        header.add_column(justify="right", ratio=2)

        left_line1 = Text.assemble(("Source: ", "dim"), (self.srt_url, "bold"))
        right_line1 = Text.assemble(
            (f" {badge_text} ", badge_style),
            ("  Up: ", "dim"),
            (format_uptime(tick.uptime_sec), "bold"),
        )
        header.add_row(left_line1, right_line1)

        if self.record_path is not None:
            size_str = format_bytes(rec_status.total_size_bytes) if rec_status else "0 B"
            tc_str = rec_status.timecode if rec_status else "00:00:00.000"
            rec_left = Text.assemble(
                ("Record: ", "dim"),
                (str(self.record_path), "bold white"),
                ("  [Preview ON]" if self.preview else "", "cyan"),
            )
            rec_right = Text.assemble(
                ("Rec TC: ", "dim"),
                (tc_str, "bold magenta"),
                (f" ({size_str})", "dim"),
            )
            header.add_row(rec_left, rec_right)
        else:
            mode_str = "Monitor-only + Preview" if self.preview else "Monitor-only (no recording)"
            header.add_row(
                Text.assemble(("Mode:   ", "dim"), (mode_str, "italic cyan")),
                Text.assemble(("Logs: ", "dim"), (str(self.log_dir), "dim")),
            )

        # Metrics table
        metrics = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
        metrics.add_column("Bitrate", justify="right")
        metrics.add_column("RTT", justify="right")
        metrics.add_column("Recv Buffer", justify="right")
        metrics.add_column("Lost / Retrans", justify="right")
        metrics.add_column("SRT Dropped", justify="right")
        metrics.add_column("TS CC Errs", justify="right")
        metrics.add_column("PTS Gaps", justify="right")
        metrics.add_column("Disconnects", justify="right")

        drop_style = "bold red" if tick.total_dropped > 0 else "green"
        cc_style = "bold red" if tick.total_cc_errors > 0 else "green"
        pts_style = "yellow" if tick.total_pts_gaps > 0 else "green"
        disc_style = "bold red" if tick.total_disconnects > 0 else "green"
        buf_text = (
            f"{tick.recv_buf_ms} / {tick.latency_ms} ms"
            if tick.latency_ms > 0
            else f"{tick.recv_buf_ms} ms"
        )

        metrics.add_row(
            f"[bold]{tick.bitrate_mbps:.2f}[/bold] Mbps",
            f"{tick.rtt_ms:.1f} ms",
            buf_text,
            f"{tick.total_lost} / {tick.total_retrans}",
            f"[{drop_style}]{tick.total_dropped}[/{drop_style}]",
            f"[{cc_style}]{tick.total_cc_errors}[/{cc_style}]",
            f"[{pts_style}]{tick.total_pts_gaps}[/{pts_style}]",
            f"[{disc_style}]{tick.total_disconnects}[/{disc_style}]",
        )

        pids_str = ", ".join(tick.active_pids.values()) if tick.active_pids else "Detecting PIDs..."
        meta_line = Text.assemble(
            ("Streams: ", "dim"),
            (pids_str, "white"),
            ("   |   Logs: ", "dim"),
            (str(self.log_dir), "dim"),
        )

        top_panel = Panel(
            Group(header, metrics, meta_line),
            title="[bold]SRT Logger[/bold] (Zero-Transcoding Monitor)",
            subtitle="[dim]Press Ctrl+C to stop cleanly[/dim]",
            border_style=border_color,
        )

        # Recent events table
        ev_table = Table(box=box.SIMPLE, expand=True, show_edge=False, pad_edge=False)
        ev_table.add_column("Wall Time", width=10, style="dim")
        ev_table.add_column("Rec TC", width=13, style="magenta")
        ev_table.add_column("Sev", width=9)
        ev_table.add_column("Category", width=18, style="bold")
        ev_table.add_column("Details", ratio=1)

        if not self.recent_events:
            ev_table.add_row("--:--:--", "--:--:--.---", "[green]OK[/green]", "-", "No anomalies detected yet")
        else:
            for ev in reversed(self.recent_events):
                sev_style = SEVERITY_STYLE.get(ev.severity, "white")
                wall_t = ev.timestamp_iso[11:19] if len(ev.timestamp_iso) >= 19 else ev.timestamp_iso
                ev_table.add_row(
                    wall_t,
                    ev.rec_timecode,
                    Text(ev.severity, style=sev_style),
                    ev.category,
                    ev.message,
                )

        events_panel = Panel(
            ev_table,
            title=f"Recent Events ({len(self.recent_events)} shown)",
            border_style="bright_black",
        )

        return Group(top_panel, events_panel)

    def stop(self) -> None:
        if self._live is not None:
            self._live.stop()
            self._live = None

    def print_summary(self, summary: dict[str, Any], summary_path: Path) -> None:
        if self.plain:
            print("\n=== Session Summary ===")
            for k, v in summary.items():
                print(f"  {k}: {v}")
            print(f"  summary_file: {summary_path}")
            return

        tbl = Table(title="Session Summary", box=box.ROUNDED, show_header=False)
        tbl.add_column("Metric", style="bold cyan")
        tbl.add_column("Value")
        tbl.add_row("Duration", format_uptime(summary["duration_sec"]))
        tbl.add_row(
            "Health Breakdown",
            f"Healthy: {summary['healthy_sec']}s | Degraded: {summary['degraded_sec']}s | Outage: {summary['outage_sec']}s",
        )
        tbl.add_row("SRT Packets", f"{summary['total_packets']:,}")
        tbl.add_row("SRT Lost / Recovered", f"{summary['total_lost']} / {summary['total_retransmitted']}")
        tbl.add_row("SRT Dropped (Unrecovered)", str(summary["total_dropped"]))
        tbl.add_row("MPEG-TS CC Errors", str(summary["total_ts_cc_errors"]))
        tbl.add_row("MPEG-TS PTS/DTS Gaps", str(summary["total_ts_pts_gaps"]))
        tbl.add_row("Disconnects", str(summary["total_disconnects"]))
        tbl.add_row("Peak RTT", f"{summary['peak_rtt_ms']} ms")
        if summary["record_path"]:
            tbl.add_row("Recording File", str(summary["record_path"]))
        tbl.add_row("Logs Saved In", str(summary_path.parent))
        self.console.print()
        self.console.print(tbl)
