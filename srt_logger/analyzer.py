"""Health state machine and dual-layer (SRT + MPEG-TS) anomaly analyzer."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from .config import Thresholds
from .mpegts import TsWindowStats
from .srt_runner import SrtSnapshot


class HealthState(str, Enum):
    WAITING = "WAITING"
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    DROP = "DROP"
    SIGNAL_LOST = "SIGNAL_LOST"


@dataclass
class DropEvent:
    """A single discrete warning, drop, error, or lifecycle event."""

    timestamp_iso: str
    rec_timecode: str
    severity: str  # INFO | WARN | ERROR | CRITICAL
    category: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class TickStats:
    """One 1-second telemetry row for stats.csv and the live UI."""

    timestamp_iso: str
    uptime_sec: float
    rec_timecode: str
    state: HealthState
    connected: bool
    sid: int
    bitrate_mbps: float
    rtt_ms: float
    recv_buf_ms: int
    latency_ms: int
    delta_packets: int
    delta_lost: int
    delta_retrans: int
    delta_dropped: int
    delta_belated: int
    loss_pct: float
    delta_cc_errors: int
    delta_pts_gaps: int
    delta_tei_errors: int
    total_packets: int
    total_lost: int
    total_retrans: int
    total_dropped: int
    total_cc_errors: int
    total_pts_gaps: int
    total_disconnects: int
    active_pids: dict[int, str] = field(default_factory=dict)


class StreamAnalyzer:
    """Correlates SRT transport stats and MPEG-TS payload checks every tick."""

    def __init__(self, thresholds: Thresholds) -> None:
        self.thresholds = thresholds
        self._lock = threading.Lock()
        self._start_mono = time.monotonic()

        # Latest SRT snapshot state
        self._connected = False
        self._last_snap: SrtSnapshot | None = None
        self._prev_tick_snap: SrtSnapshot | None = None
        self._last_packet_mono: float | None = None
        self._connected_since_mono: float | None = None

        # Pending asynchronous events (lifecycle, FFmpeg warnings)
        self._pending_events: list[DropEvent] = []

        # Cumulative session totals (preserved across SRT reconnects)
        self.total_packets = 0
        self.total_lost = 0
        self.total_retrans = 0
        self.total_dropped = 0
        self.total_belated = 0
        self.total_cc_errors = 0
        self.total_pts_gaps = 0
        self.total_tei_errors = 0
        self.total_sync_errors = 0
        self.total_disconnects = 0
        self.peak_rtt_ms = 0.0
        self.min_buf_ms: int | None = None
        self.drop_events_count = 0
        self.warn_events_count = 0
        self.degraded_seconds = 0
        self.outage_seconds = 0
        self.healthy_seconds = 0

        # Debounce flags for continuous conditions
        self._rtt_high_active = False
        self._buf_low_active = False
        self._bitrate_low_active = False
        self._stalled_active = False
        self._stall_start_mono: float | None = None
        self._dropped_out_pids: set[int] = set()
        self._last_ffmpeg_warn: tuple[str, float] = ("", 0.0)

    @staticmethod
    def _now_iso() -> str:
        return datetime.now(timezone.utc).astimezone().isoformat(timespec="milliseconds")

    def on_srt_snapshot(self, snap: SrtSnapshot) -> None:
        """Ingest a fresh cumulative snapshot from `srt-live-transmit`."""
        with self._lock:
            prev = self._last_snap
            if prev is None or snap.sid != prev.sid:
                # New SRT socket session: initialize baseline
                self._connected = True
                self._connected_since_mono = snap.timestamp_mono
                self._prev_tick_snap = None
            if snap.recv_packets > (prev.recv_packets if prev and prev.sid == snap.sid else 0):
                self._last_packet_mono = snap.timestamp_mono
            self._last_snap = snap

    def on_srt_lifecycle(self, kind: str, raw_line: str, rec_timecode: str) -> None:
        """Record an SRT connection lifecycle transition."""
        now_iso = self._now_iso()
        with self._lock:
            if kind == "CONNECTED":
                if not self._connected:
                    self._connected = True
                    self._connected_since_mono = time.monotonic()
                    self._pending_events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="INFO",
                            category="SRT_CONNECTED",
                            message="SRT source connected",
                            details={"raw": raw_line},
                        )
                    )
            elif kind == "DISCONNECTED":
                if self._connected:
                    self._connected = False
                    self.total_disconnects += 1
                    self._rtt_high_active = False
                    self._buf_low_active = False
                    self._bitrate_low_active = False
                    self._pending_events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="CRITICAL",
                            category="SRT_DISCONNECTED",
                            message="SRT source disconnected",
                            details={"raw": raw_line, "disconnect_count": self.total_disconnects},
                        )
                    )
            elif kind == "SRT_ERROR":
                self._pending_events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="ERROR",
                        category="SRT_ERROR",
                        message=raw_line,
                    )
                )

    def on_ffmpeg_warning(self, line: str, rec_timecode: str) -> None:
        """Record a deduplicated FFmpeg warning/error line."""
        now = time.monotonic()
        with self._lock:
            last_msg, last_t = self._last_ffmpeg_warn
            if line == last_msg and (now - last_t) < 2.0:
                return
            self._last_ffmpeg_warn = (line, now)
            self._pending_events.append(
                DropEvent(
                    timestamp_iso=self._now_iso(),
                    rec_timecode=rec_timecode,
                    severity="WARN",
                    category="FFMPEG_WARNING",
                    message=line,
                )
            )

    def evaluate_tick(
        self,
        ts_window: TsWindowStats,
        rec_timecode: str,
        now_mono: float | None = None,
    ) -> tuple[TickStats, list[DropEvent]]:
        """Evaluate one polling interval and return (TickStats, new_events)."""
        now = time.monotonic() if now_mono is None else now_mono
        now_iso = self._now_iso()
        events: list[DropEvent] = []

        with self._lock:
            if self._pending_events:
                events.extend(self._pending_events)
                self._pending_events.clear()

            snap = self._last_snap
            prev = self._prev_tick_snap
            connected = self._connected

            delta_packets = 0
            delta_lost = 0
            delta_retrans = 0
            delta_dropped = 0
            delta_belated = 0

            sid = 0
            bitrate_mbps = 0.0
            rtt_ms = 0.0
            recv_buf_ms = 0
            latency_ms = 0

            in_connect_grace = (
                connected
                and self._connected_since_mono is not None
                and self.thresholds.connect_grace_sec > 0
                and (now - self._connected_since_mono) < self.thresholds.connect_grace_sec
            )

            if snap is not None and connected:
                sid = snap.sid
                bitrate_mbps = snap.recv_bitrate_mbps
                rtt_ms = snap.rtt_ms
                recv_buf_ms = snap.recv_buf_ms
                latency_ms = snap.latency_ms

                if prev is not None and prev.sid == snap.sid:
                    delta_packets = max(0, snap.recv_packets - prev.recv_packets)
                    delta_lost = max(0, snap.recv_packets_lost - prev.recv_packets_lost)
                    delta_retrans = max(0, snap.recv_packets_retrans - prev.recv_packets_retrans)
                    delta_dropped = max(0, snap.recv_packets_dropped - prev.recv_packets_dropped)
                    delta_belated = max(0, snap.recv_packets_belated - prev.recv_packets_belated)
                else:
                    # First tick on this socket SID
                    delta_packets = max(0, snap.recv_packets)
                    delta_lost = max(0, snap.recv_packets_lost)
                    delta_retrans = max(0, snap.recv_packets_retrans)
                    delta_dropped = max(0, snap.recv_packets_dropped)
                    delta_belated = max(0, snap.recv_packets_belated)

                self._prev_tick_snap = snap

                self.total_packets += delta_packets
                self.total_lost += delta_lost
                self.total_retrans += delta_retrans
                self.total_dropped += delta_dropped
                self.total_belated += delta_belated
                if rtt_ms > self.peak_rtt_ms:
                    self.peak_rtt_ms = rtt_ms
                if not in_connect_grace and delta_packets > 0:
                    if self.min_buf_ms is None or recv_buf_ms < self.min_buf_ms:
                        self.min_buf_ms = recv_buf_ms

            # Fall back to UDP tap activity if SRT stats haven't emitted a new tick yet
            if ts_window.datagrams > 0:
                self._last_packet_mono = now

            if in_connect_grace:
                # Ignore MPEG-TS join/sync artifacts while the stream settles after connect
                delta_cc = 0
                delta_pts = 0
                delta_tei = 0
                delta_sync = 0
            else:
                delta_cc = len(ts_window.cc_errors)
                delta_pts = len(ts_window.pts_gaps)
                delta_tei = ts_window.tei_errors
                delta_sync = ts_window.sync_errors

            self.total_cc_errors += delta_cc
            self.total_pts_gaps += delta_pts
            self.total_tei_errors += delta_tei
            self.total_sync_errors += delta_sync

            denom = delta_packets + delta_lost
            loss_pct = (delta_lost / denom * 100.0) if denom > 0 else 0.0

            # --- Event Detection ---

            # 1. Stall / signal loss while connected (no data for stall_timeout_sec)
            stalled_now = False
            if connected and self._last_packet_mono is not None:
                silent_for = now - self._last_packet_mono
                if silent_for >= self.thresholds.stall_timeout_sec:
                    stalled_now = True
                    if not self._stalled_active:
                        self._stalled_active = True
                        self._stall_start_mono = self._last_packet_mono
                        events.append(
                            DropEvent(
                                timestamp_iso=now_iso,
                                rec_timecode=rec_timecode,
                                severity="CRITICAL",
                                category="SIGNAL_STALL",
                                message=f"No media packets received for {silent_for:.1f}s",
                                details={"silent_sec": round(silent_for, 2)},
                            )
                        )
                elif self._stalled_active:
                    outage_dur = now - (self._stall_start_mono or now)
                    self._stalled_active = False
                    self._stall_start_mono = None
                    events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="INFO",
                            category="SIGNAL_RECOVERED",
                            message=f"Signal resumed after {outage_dur:.1f}s stall",
                            details={"stall_duration_sec": round(outage_dur, 2)},
                        )
                    )

            # 2. True SRT packet drops (unrecovered / too-late drops; belated-only packets
            # are late duplicates after retransmission and not media drops)
            if delta_dropped > 0:
                events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="ERROR",
                        category="SRT_DROP",
                        message=(
                            f"SRT dropped {delta_dropped} pkt(s)"
                            + (f" ({delta_belated} belated)" if delta_belated else "")
                            + f" | RTT {rtt_ms:.1f} ms, buf {recv_buf_ms}/{latency_ms} ms"
                        ),
                        details={
                            "delta_dropped": delta_dropped,
                            "delta_belated": delta_belated,
                            "delta_lost": delta_lost,
                            "rtt_ms": round(rtt_ms, 2),
                            "recv_buf_ms": recv_buf_ms,
                            "latency_ms": latency_ms,
                            "bitrate_mbps": round(bitrate_mbps, 3),
                        },
                    )
                )

            # 3. Recovered packet loss / retransmit spike (early warning, after connect grace)
            elif (
                not in_connect_grace
                and (delta_lost > 0 or delta_retrans > 0)
                and (loss_pct >= self.thresholds.warn_loss_pct or delta_retrans >= 5)
            ):
                events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="WARN",
                        category="SRT_RETRANS_SPIKE",
                        message=(
                            f"Network loss recovered: {delta_lost} lost / {delta_retrans} retrans "
                            f"({loss_pct:.2f}%, RTT {rtt_ms:.1f} ms)"
                        ),
                        details={
                            "delta_lost": delta_lost,
                            "delta_retrans": delta_retrans,
                            "loss_pct": round(loss_pct, 3),
                            "rtt_ms": round(rtt_ms, 2),
                        },
                    )
                )

            # 4. RTT approaching SRT latency ceiling
            if connected and latency_ms > 0:
                rtt_limit = latency_ms * self.thresholds.warn_rtt_latency_ratio
                if rtt_ms > rtt_limit and not self._rtt_high_active:
                    self._rtt_high_active = True
                    events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="WARN",
                            category="SRT_RTT_HIGH",
                            message=f"High RTT: {rtt_ms:.1f} ms (>{self.thresholds.warn_rtt_latency_ratio*100:.0f}% of {latency_ms} ms latency)",
                            details={"rtt_ms": round(rtt_ms, 2), "latency_ms": latency_ms},
                        )
                    )
                elif rtt_ms <= rtt_limit * 0.85 and self._rtt_high_active:
                    self._rtt_high_active = False

                # 5. Receive buffer running low (only after connect warm-up)
                warmed_up = not in_connect_grace and delta_packets > 0
                buf_floor = latency_ms * self.thresholds.warn_buf_latency_ratio
                if warmed_up and recv_buf_ms < buf_floor and not self._buf_low_active:
                    self._buf_low_active = True
                    events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="WARN",
                            category="SRT_BUFFER_LOW",
                            message=f"Receive buffer low: {recv_buf_ms} / {latency_ms} ms",
                            details={"recv_buf_ms": recv_buf_ms, "latency_ms": latency_ms},
                        )
                    )
                elif recv_buf_ms >= buf_floor * 1.5 and self._buf_low_active:
                    self._buf_low_active = False

            # 6. Bitrate cliff while connected & not stalled (after connect warm-up)
            if (
                connected
                and not stalled_now
                and not in_connect_grace
                and self.thresholds.min_bitrate_mbps > 0
                and snap is not None
            ):
                if bitrate_mbps < self.thresholds.min_bitrate_mbps and not self._bitrate_low_active:
                    self._bitrate_low_active = True
                    events.append(
                        DropEvent(
                            timestamp_iso=now_iso,
                            rec_timecode=rec_timecode,
                            severity="WARN",
                            category="BITRATE_LOW",
                            message=f"Low bitrate: {bitrate_mbps:.2f} Mbps (< {self.thresholds.min_bitrate_mbps:.2f} Mbps)",
                            details={"bitrate_mbps": round(bitrate_mbps, 3)},
                        )
                    )
                elif bitrate_mbps >= self.thresholds.min_bitrate_mbps * 1.5 and self._bitrate_low_active:
                    self._bitrate_low_active = False

            # 7. MPEG-TS Continuity Counter errors
            if delta_cc > 0:
                first = ts_window.cc_errors[0]
                origin = (
                    "upstream / pre-SRT" if delta_dropped == 0 else "correlated with SRT drop"
                )
                events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="ERROR",
                        category="TS_CC_ERROR",
                        message=(
                            f"MPEG-TS CC error x{delta_cc} on {first.label} "
                            f"(expected {first.expected}, got {first.actual}; {origin})"
                        ),
                        details={
                            "count": delta_cc,
                            "pid": first.pid,
                            "label": first.label,
                            "expected": first.expected,
                            "actual": first.actual,
                            "upstream_likely": delta_dropped == 0,
                        },
                    )
                )

            # 8. MPEG-TS TEI / Sync errors
            if delta_tei > 0 or delta_sync > 0:
                events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="ERROR",
                        category="TS_CORRUPTION",
                        message=f"MPEG-TS corruption: {delta_tei} TEI, {delta_sync} sync error(s)",
                        details={"tei_errors": delta_tei, "sync_errors": delta_sync},
                    )
                )

            # 9. MPEG-TS PTS/DTS timestamp jumps (encoder frame drops)
            if delta_pts > 0:
                worst = max(ts_window.pts_gaps, key=lambda g: abs(g.delta_ms))
                origin = "encoder/upstream stall" if delta_dropped == 0 else "post-drop discontinuity"
                events.append(
                    DropEvent(
                        timestamp_iso=now_iso,
                        rec_timecode=rec_timecode,
                        severity="WARN",
                        category="TS_PTS_GAP",
                        message=(
                            f"PTS/DTS {worst.kind} of {worst.delta_ms:+.1f} ms on {worst.label} "
                            f"(x{delta_pts}; {origin})"
                        ),
                        details={
                            "count": delta_pts,
                            "pid": worst.pid,
                            "label": worst.label,
                            "delta_ms": round(worst.delta_ms, 2),
                            "kind": worst.kind,
                        },
                    )
                )

            # 10. Individual media PID dropout (e.g., audio stopped while video kept running)
            if connected and not stalled_now and ts_window.datagrams > 0 and len(ts_window.pid_last_seen) >= 2:
                for pid, last_seen in ts_window.pid_last_seen.items():
                    label = ts_window.active_pids.get(pid, f"PID 0x{pid:04X}")
                    silent = now - last_seen
                    if silent >= self.thresholds.pid_dropout_sec and pid not in self._dropped_out_pids:
                        self._dropped_out_pids.add(pid)
                        events.append(
                            DropEvent(
                                timestamp_iso=now_iso,
                                rec_timecode=rec_timecode,
                                severity="WARN",
                                category="PID_DROPOUT",
                                message=f"Elementary stream silent for {silent:.1f}s: {label}",
                                details={"pid": pid, "label": label, "silent_sec": round(silent, 2)},
                            )
                        )
                    elif silent < 1.0 and pid in self._dropped_out_pids:
                        self._dropped_out_pids.remove(pid)
                        events.append(
                            DropEvent(
                                timestamp_iso=now_iso,
                                rec_timecode=rec_timecode,
                                severity="INFO",
                                category="PID_RECOVERED",
                                message=f"Elementary stream resumed: {label}",
                                details={"pid": pid, "label": label},
                            )
                        )

            # --- Determine overall health state for this tick ---
            if not connected and snap is None and ts_window.datagrams == 0:
                state = HealthState.WAITING
            elif not connected or stalled_now:
                state = HealthState.SIGNAL_LOST
                self.outage_seconds += 1
            elif delta_dropped > 0 or delta_cc > 0 or delta_tei > 0 or delta_sync > 0:
                state = HealthState.DROP
                self.degraded_seconds += 1
            elif (
                delta_pts > 0
                or self._rtt_high_active
                or self._buf_low_active
                or self._bitrate_low_active
                or bool(self._dropped_out_pids)
                or (not in_connect_grace and loss_pct >= self.thresholds.warn_loss_pct)
            ):
                state = HealthState.DEGRADED
                self.degraded_seconds += 1
            else:
                state = HealthState.HEALTHY
                self.healthy_seconds += 1

            for ev in events:
                if ev.severity in ("ERROR", "CRITICAL"):
                    self.drop_events_count += 1
                elif ev.severity == "WARN":
                    self.warn_events_count += 1

            tick = TickStats(
                timestamp_iso=now_iso,
                uptime_sec=round(now - self._start_mono, 2),
                rec_timecode=rec_timecode,
                state=state,
                connected=connected and not stalled_now,
                sid=sid,
                bitrate_mbps=round(bitrate_mbps, 3),
                rtt_ms=round(rtt_ms, 2),
                recv_buf_ms=recv_buf_ms,
                latency_ms=latency_ms,
                delta_packets=delta_packets,
                delta_lost=delta_lost,
                delta_retrans=delta_retrans,
                delta_dropped=delta_dropped,
                delta_belated=delta_belated,
                loss_pct=round(loss_pct, 3),
                delta_cc_errors=delta_cc,
                delta_pts_gaps=delta_pts,
                delta_tei_errors=delta_tei,
                total_packets=self.total_packets,
                total_lost=self.total_lost,
                total_retrans=self.total_retrans,
                total_dropped=self.total_dropped,
                total_cc_errors=self.total_cc_errors,
                total_pts_gaps=self.total_pts_gaps,
                total_disconnects=self.total_disconnects,
                active_pids=dict(ts_window.active_pids),
            )
            return tick, events

    def build_summary(self, srt_url: str, record_path: str | None) -> dict[str, Any]:
        with self._lock:
            elapsed = round(time.monotonic() - self._start_mono, 2)
            return {
                "srt_url": srt_url,
                "record_path": record_path,
                "duration_sec": elapsed,
                "healthy_sec": self.healthy_seconds,
                "degraded_sec": self.degraded_seconds,
                "outage_sec": self.outage_seconds,
                "total_packets": self.total_packets,
                "total_lost": self.total_lost,
                "total_retransmitted": self.total_retrans,
                "total_dropped": self.total_dropped,
                "total_belated": self.total_belated,
                "total_ts_cc_errors": self.total_cc_errors,
                "total_ts_pts_gaps": self.total_pts_gaps,
                "total_ts_tei_errors": self.total_tei_errors,
                "total_ts_sync_errors": self.total_sync_errors,
                "total_disconnects": self.total_disconnects,
                "peak_rtt_ms": round(self.peak_rtt_ms, 2),
                "min_recv_buf_ms": self.min_buf_ms,
                "drop_or_error_events": self.drop_events_count,
                "warning_events": self.warn_events_count,
            }
