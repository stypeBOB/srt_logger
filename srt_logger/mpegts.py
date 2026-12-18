"""Zero-decoding Level A MPEG-TS inspector and local UDP fan-out relay.

Receives raw MPEG-TS UDP datagrams forwarded by `srt-live-transmit`, inspects
188-byte transport stream headers in pure Python (~0% CPU, no video decoding),
and forwards the exact untouched datagrams to FFmpeg (--record) and/or ffplay
(--preview).
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass, field

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
NULL_PID = 0x1FFF
PTS_CLOCK_HZ = 90_000.0
PTS_MODULO = 1 << 33

STREAM_TYPE_LABELS: dict[int, str] = {
    0x01: "MPEG-1 video",
    0x02: "MPEG-2 video",
    0x03: "MPEG-1 audio",
    0x04: "MPEG-2 audio",
    0x06: "Private/Sub",
    0x0F: "AAC audio",
    0x11: "AAC-LATM audio",
    0x1B: "H.264 video",
    0x24: "HEVC video",
    0x81: "AC-3 audio",
    0x87: "E-AC-3 audio",
}


@dataclass
class CcError:
    pid: int
    label: str
    expected: int
    actual: int


@dataclass
class TimestampGap:
    pid: int
    label: str
    delta_ms: float
    kind: str  # "jump" or "backward"


@dataclass
class TsWindowStats:
    """Aggregated MPEG-TS stats collected over a single polling interval."""

    datagrams: int = 0
    ts_packets: int = 0
    bytes_received: int = 0
    sync_errors: int = 0
    tei_errors: int = 0
    cc_errors: list[CcError] = field(default_factory=list)
    pts_gaps: list[TimestampGap] = field(default_factory=list)
    active_pids: dict[int, str] = field(default_factory=dict)
    pid_last_seen: dict[int, float] = field(default_factory=dict)


def _decode_33bit_ts(buf: bytes | memoryview, offset: int) -> int:
    """Decode a 33-bit MPEG-TS PTS or DTS field starting at `offset`."""
    return (
        ((buf[offset] & 0x0E) << 29)
        | (buf[offset + 1] << 22)
        | ((buf[offset + 2] & 0xFE) << 14)
        | (buf[offset + 3] << 7)
        | ((buf[offset + 4] & 0xFE) >> 1)
    )


def _signed_ts_diff_ticks(curr: int, prev: int) -> int:
    """Return signed 33-bit tick difference handling 26.5-hour wraparound."""
    diff = (curr - prev) % PTS_MODULO
    if diff >= (PTS_MODULO // 2):
        diff -= PTS_MODULO
    return diff


class MpegTsInspector:
    """Stateful header-only MPEG-TS packet analyzer."""

    def __init__(self, pts_gap_ms: float = 200.0) -> None:
        self.pts_gap_ms = pts_gap_ms
        self._lock = threading.Lock()

        # Per-PID tracking
        self._last_cc: dict[int, int] = {}
        self._dup_cc: dict[int, bool] = {}
        self._last_ts_ticks: dict[int, int] = {}
        self._pid_labels: dict[int, str] = {0x0000: "PAT"}
        self._pmt_pids: set[int] = set()
        self._media_pids: set[int] = set()
        self._pid_last_seen: dict[int, float] = {}

        # Current window accumulators (drained each tick)
        self._window = TsWindowStats()

    def reset_stream_state(self) -> None:
        """Clear CC/PTS history after an SRT disconnect/reconnect."""
        with self._lock:
            self._last_cc.clear()
            self._dup_cc.clear()
            self._last_ts_ticks.clear()

    def pid_label(self, pid: int) -> str:
        return self._pid_labels.get(pid, f"PID 0x{pid:04X}")

    def process_datagram(self, data: bytes, now_mono: float | None = None) -> None:
        """Inspect all 188-byte TS packets inside a UDP datagram."""
        now = time.monotonic() if now_mono is None else now_mono
        mv = memoryview(data)
        length = len(mv)

        with self._lock:
            self._window.datagrams += 1
            self._window.bytes_received += length

            offset = 0
            while offset + TS_PACKET_SIZE <= length:
                if mv[offset] != TS_SYNC_BYTE:
                    self._window.sync_errors += 1
                    # Try to resynchronize on the next 0x47 byte
                    next_sync = data.find(TS_SYNC_BYTE, offset + 1)
                    if next_sync == -1:
                        break
                    offset = next_sync
                    continue

                pkt = mv[offset : offset + TS_PACKET_SIZE]
                self._inspect_packet(pkt, now)
                offset += TS_PACKET_SIZE

    def _inspect_packet(self, pkt: memoryview, now: float) -> None:
        self._window.ts_packets += 1

        b1 = pkt[1]
        b2 = pkt[2]
        b3 = pkt[3]

        tei = (b1 & 0x80) != 0
        pusi = (b1 & 0x40) != 0
        pid = ((b1 & 0x1F) << 8) | b2
        afc = (b3 >> 4) & 0x03
        cc = b3 & 0x0F

        if tei:
            self._window.tei_errors += 1
            return

        if pid == NULL_PID:
            return

        self._pid_last_seen[pid] = now

        # Parse adaptation field if present (afc == 2 or 3)
        discontinuity = False
        payload_offset = 4
        if afc in (2, 3):
            afl = pkt[4]
            if afl > 0 and 5 < TS_PACKET_SIZE:
                discontinuity = (pkt[5] & 0x80) != 0
            payload_offset = 5 + afl

        has_payload = afc in (1, 3) and payload_offset < TS_PACKET_SIZE

        # Continuity Counter verification (only packets with payload increment CC)
        if has_payload:
            prev = self._last_cc.get(pid)
            if prev is None or discontinuity:
                self._last_cc[pid] = cc
                self._dup_cc[pid] = False
            elif cc == prev and not self._dup_cc.get(pid, False):
                # Spec permits a single duplicate packet
                self._dup_cc[pid] = True
            else:
                expected = (prev + 1) & 0x0F
                if cc != expected:
                    self._window.cc_errors.append(
                        CcError(
                            pid=pid,
                            label=self.pid_label(pid),
                            expected=expected,
                            actual=cc,
                        )
                    )
                self._last_cc[pid] = cc
                self._dup_cc[pid] = False

        if not has_payload or not pusi:
            return

        payload = pkt[payload_offset:]

        # Light PSI table parsing for friendly PID names (PAT -> PMT -> ES)
        if pid == 0x0000:
            self._parse_pat(payload)
            return
        if pid in self._pmt_pids:
            self._parse_pmt(payload)
            return

        # PES header check for PTS/DTS timestamp jumps
        if len(payload) >= 14 and payload[0] == 0x00 and payload[1] == 0x00 and payload[2] == 0x01:
            stream_id = payload[3]
            # Audio (0xC0..0xDF) or Video (0xE0..0xEF)
            if 0xC0 <= stream_id <= 0xEF:
                is_video = stream_id >= 0xE0
                self._media_pids.add(pid)
                if pid not in self._pid_labels:
                    kind = "Video" if is_video else "Audio"
                    self._pid_labels[pid] = f"{kind} (0x{pid:04X})"
                self._inspect_pes_timestamps(pid, payload, is_video=is_video)

    def _parse_pat(self, payload: memoryview) -> None:
        if len(payload) < 12:
            return
        pointer = payload[0]
        sec = payload[1 + pointer :]
        if len(sec) < 12 or sec[0] != 0x00:
            return
        section_len = ((sec[1] & 0x0F) << 8) | sec[2]
        end = min(len(sec), 3 + section_len - 4)  # exclude CRC32
        pos = 8
        while pos + 4 <= end:
            program_num = (sec[pos] << 8) | sec[pos + 1]
            pmt_pid = ((sec[pos + 2] & 0x1F) << 8) | sec[pos + 3]
            if program_num != 0:
                self._pmt_pids.add(pmt_pid)
                self._pid_labels[pmt_pid] = "PMT"
            pos += 4

    def _parse_pmt(self, payload: memoryview) -> None:
        if len(payload) < 16:
            return
        pointer = payload[0]
        sec = payload[1 + pointer :]
        if len(sec) < 16 or sec[0] != 0x02:
            return
        section_len = ((sec[1] & 0x0F) << 8) | sec[2]
        prog_info_len = ((sec[10] & 0x0F) << 8) | sec[11]
        end = min(len(sec), 3 + section_len - 4)  # exclude CRC32
        pos = 12 + prog_info_len
        while pos + 5 <= end:
            stream_type = sec[pos]
            elem_pid = ((sec[pos + 1] & 0x1F) << 8) | sec[pos + 2]
            es_info_len = ((sec[pos + 3] & 0x0F) << 8) | sec[pos + 4]
            label = STREAM_TYPE_LABELS.get(stream_type, f"Stream 0x{stream_type:02X}")
            self._pid_labels[elem_pid] = f"{label} (0x{elem_pid:04X})"
            self._media_pids.add(elem_pid)
            pos += 5 + es_info_len

    def _inspect_pes_timestamps(self, pid: int, payload: memoryview, *, is_video: bool) -> None:
        pts_dts_flags = (payload[7] >> 6) & 0x03
        # Use DTS when present (flag == 3) so B-frame reordering never triggers false jumps;
        # fall back to PTS (flag == 2) when no DTS is present.
        if pts_dts_flags == 3 and len(payload) >= 19:
            ts_ticks = _decode_33bit_ts(payload, 14)
        elif pts_dts_flags == 2 and len(payload) >= 14:
            ts_ticks = _decode_33bit_ts(payload, 9)
        else:
            return

        prev = self._last_ts_ticks.get(pid)
        self._last_ts_ticks[pid] = ts_ticks
        if prev is None:
            return

        delta_ms = _signed_ts_diff_ticks(ts_ticks, prev) / (PTS_CLOCK_HZ / 1000.0)
        # Audio PES packets in MPEG-TS commonly bundle ~200-250ms of AAC frames per PES header,
        # so give audio a wider threshold than video to avoid false positives.
        gap_threshold = self.pts_gap_ms if is_video else max(self.pts_gap_ms * 2.5, 500.0)
        if delta_ms > gap_threshold:
            self._window.pts_gaps.append(
                TimestampGap(pid=pid, label=self.pid_label(pid), delta_ms=delta_ms, kind="jump")
            )
        elif delta_ms < -50.0:
            self._window.pts_gaps.append(
                TimestampGap(pid=pid, label=self.pid_label(pid), delta_ms=delta_ms, kind="backward")
            )

    def drain_window(self) -> TsWindowStats:
        """Return and reset the accumulated MPEG-TS stats for the last window."""
        with self._lock:
            out = self._window
            out.active_pids = {pid: self.pid_label(pid) for pid in self._media_pids}
            out.pid_last_seen = {
                pid: ts for pid, ts in self._pid_last_seen.items() if pid in self._media_pids
            }
            self._window = TsWindowStats()
            return out


class UdpTapRelay:
    """Listens on localhost UDP, inspects MPEG-TS packets, and fans out to sinks."""

    def __init__(
        self,
        inspector: MpegTsInspector,
        forward_ports: list[int] | None = None,
        packet_callbacks: list[object] | None = None,
    ) -> None:
        self.inspector = inspector
        self.forward_addrs: list[tuple[str, int]] = [
            ("127.0.0.1", p) for p in (forward_ports or [])
        ]
        self.packet_callbacks = list(packet_callbacks or [])

        self._recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Increase OS receive buffer to 4 MB so bursts never drop on loopback
        self._recv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        self._recv_sock.bind(("127.0.0.1", 0))
        self._recv_sock.settimeout(0.25)
        self.listen_port: int = self._recv_sock.getsockname()[1]

        self._send_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._send_sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="mpegts-udp-tap", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                data, _ = self._recv_sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break

            # Forward immediately first to minimize jitter to FFmpeg / ffplay
            for cb in self.packet_callbacks:
                cb(data)  # type: ignore[operator]
            for addr in self.forward_addrs:
                try:
                    self._send_sock.sendto(data, addr)
                except OSError:
                    pass

            self.inspector.process_datagram(data)

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
        try:
            self._recv_sock.close()
        except OSError:
            pass
        try:
            self._send_sock.close()
        except OSError:
            pass


def allocate_ephemeral_udp_port() -> int:
    """Reserve a free localhost UDP port number for FFmpeg or ffplay."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
