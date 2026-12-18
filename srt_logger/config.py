"""Configuration dataclasses and binary discovery helpers."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Thresholds:
    """Thresholds controlling health states and anomaly detection."""

    # Warn if packet loss/retransmit ratio in a 1s window exceeds this %
    warn_loss_pct: float = 1.0
    # Warn if RTT exceeds this fraction of negotiated SRT latency (msTsbPdDelay)
    warn_rtt_latency_ratio: float = 0.40
    # Warn if SRT receive buffer drops below this fraction of negotiated latency
    warn_buf_latency_ratio: float = 0.20
    # Consider stream stalled / signal lost if no SRT packets arrive for N seconds
    stall_timeout_sec: float = 3.0
    # Warn if bitrate drops below this Mbps while connected (0 disables check)
    min_bitrate_mbps: float = 0.10
    # MPEG-TS PTS forward jump threshold in milliseconds (catches encoder frame drops)
    pts_gap_ms: float = 200.0
    # Seconds a previously active audio/video PID can go silent before warning
    pid_dropout_sec: float = 3.0
    # Seconds after initial SRT connect/reconnect to suppress startup sync/ramp artifacts
    connect_grace_sec: float = 3.0


@dataclass
class MonitorConfig:
    """Runtime configuration for a monitoring/recording session."""

    srt_url: str
    record_path: Path | None = None
    segment_minutes: float | None = None
    preview: bool = False
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    session_name: str | None = None
    stats_every_packets: int = 50
    poll_interval_sec: float = 1.0
    plain: bool = False
    beep: bool = False
    write_stats_csv: bool = True
    write_events_csv: bool = True
    write_events_jsonl: bool = True
    autoreconnect: bool = True
    extra_ffmpeg_args: list[str] = field(default_factory=list)
    srt_bin: Path | None = None
    ffmpeg_bin: Path | None = None
    ffplay_bin: Path | None = None
    thresholds: Thresholds = field(default_factory=Thresholds)


def project_root() -> Path:
    """Return the repository root directory."""
    return Path(__file__).resolve().parent.parent


def find_binary(name: str, explicit: Path | None = None) -> Path | None:
    """Locate a required executable, preferring explicit path, local bin/, then PATH."""
    if explicit is not None:
        return explicit if explicit.exists() else None

    local_bin = project_root() / "bin"
    candidates = [name]
    if not name.lower().endswith(".exe"):
        candidates.insert(0, f"{name}.exe")

    for cand in candidates:
        local_path = local_bin / cand
        if local_path.is_file():
            return local_path

    found = shutil.which(name)
    return Path(found) if found else None
