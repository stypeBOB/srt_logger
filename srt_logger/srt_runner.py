"""Wrapper around `srt-live-transmit` to receive SRT and stream native libsrt stats."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class SrtSnapshot:
    """Parsed `srt-live-transmit -pf:json -f` cumulative statistics snapshot."""

    sid: int
    timestamp_mono: float
    timepoint: str
    uptime_ms: int
    rtt_ms: float
    link_bandwidth_mbps: float
    recv_packets: int
    recv_packets_unique: int
    recv_packets_lost: int
    recv_packets_dropped: int
    recv_packets_retrans: int
    recv_packets_belated: int
    recv_bytes: int
    recv_bytes_dropped: int
    recv_buf_ms: int
    recv_bitrate_mbps: float
    latency_ms: int


def parse_srt_json_line(line: str, now_mono: float | None = None) -> SrtSnapshot | None:
    """Parse a single JSON line emitted by `srt-live-transmit -pf:json -f`."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None

    recv = data.get("recv")
    link = data.get("link")
    if not isinstance(recv, dict) or not isinstance(link, dict):
        return None

    return SrtSnapshot(
        sid=int(data.get("sid", 0)),
        timestamp_mono=time.monotonic() if now_mono is None else now_mono,
        timepoint=str(data.get("timepoint", "")),
        uptime_ms=int(data.get("time", 0)),
        rtt_ms=float(link.get("rtt", 0.0)),
        link_bandwidth_mbps=float(link.get("bandwidth", 0.0)),
        recv_packets=int(recv.get("packets", 0)),
        recv_packets_unique=int(recv.get("packetsUnique", 0)),
        recv_packets_lost=int(recv.get("packetsLost", 0)),
        recv_packets_dropped=int(recv.get("packetsDropped", 0)),
        recv_packets_retrans=int(recv.get("packetsRetransmitted", 0)),
        recv_packets_belated=int(recv.get("packetsBelated", 0)),
        recv_bytes=int(recv.get("bytes", 0)),
        recv_bytes_dropped=int(recv.get("bytesDropped", 0)),
        recv_buf_ms=int(recv.get("msBuf", 0)),
        recv_bitrate_mbps=float(recv.get("mbitRate", 0.0)),
        latency_ms=int(recv.get("msTsbPdDelay", 0)),
    )


class SrtRunner:
    """Runs `srt-live-transmit` and emits parsed snapshots & connection lifecycle callbacks."""

    def __init__(
        self,
        srt_bin: Path,
        srt_url: str,
        udp_dest_port: int,
        stats_every_packets: int = 50,
        autoreconnect: bool = True,
        on_snapshot: Callable[[SrtSnapshot], None] | None = None,
        on_lifecycle: Callable[[str, str], None] | None = None,
    ) -> None:
        self.srt_bin = srt_bin
        self.srt_url = srt_url
        self.udp_dest_port = udp_dest_port
        self.stats_every_packets = max(1, stats_every_packets)
        self.autoreconnect = autoreconnect
        self.on_snapshot = on_snapshot
        self.on_lifecycle = on_lifecycle

        self._proc: subprocess.Popen[str] | None = None
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

    def build_command(self) -> list[str]:
        dest_url = f"udp://127.0.0.1:{self.udp_dest_port}"
        return [
            str(self.srt_bin),
            f"-s:{self.stats_every_packets}",
            "-pf:json",
            "-f",
            f"-a:{'yes' if self.autoreconnect else 'no'}",
            "-v",
            self.srt_url,
            dest_url,
        ]

    def start(self) -> None:
        env = os.environ.copy()
        # Ensure portable DLLs alongside srt-live-transmit.exe are always found
        bin_dir = str(self.srt_bin.parent)
        env["PATH"] = bin_dir + os.pathsep + env.get("PATH", "")

        cmd = self.build_command()
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
        )

        t_out = threading.Thread(target=self._read_stdout, name="srt-stdout", daemon=True)
        t_err = threading.Thread(target=self._read_stderr, name="srt-stderr", daemon=True)
        self._threads = [t_out, t_err]
        t_out.start()
        t_err.start()

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for line in self._proc.stdout:
            if self._stop_event.is_set():
                break
            snap = parse_srt_json_line(line)
            if snap is not None and self.on_snapshot is not None:
                self.on_snapshot(snap)

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for raw_line in self._proc.stderr:
            if self._stop_event.is_set():
                break
            line = raw_line.strip()
            if not line or self.on_lifecycle is None:
                continue

            lower = line.lower()
            if "accepted srt source connection" in lower or lower == "connected.":
                self.on_lifecycle("CONNECTED", line)
            elif "srt source disconnected" in lower:
                self.on_lifecycle("DISCONNECTED", line)
            elif "opening srt source" in lower or "listen..." in lower:
                self.on_lifecycle("LISTENING", line)
            elif "srt target" not in lower and (
                "connection rejected" in lower
                or "cannot connect" in lower
                or "failed" in lower
                or "invalid" in lower
            ):
                self.on_lifecycle("SRT_ERROR", line)

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def returncode(self) -> int | None:
        return None if self._proc is None else self._proc.poll()

    def stop(self) -> None:
        self._stop_event.set()
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=2.0)
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=1.0)
