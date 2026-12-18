"""Unit tests for pure-Python Level-A MPEG-TS header inspector."""

from srt_logger.mpegts import MpegTsInspector, TS_PACKET_SIZE, TS_SYNC_BYTE


def _make_ts_packet(
    pid: int,
    cc: int,
    *,
    pusi: bool = False,
    tei: bool = False,
    afc: int = 1,
    discontinuity: bool = False,
    payload: bytes = b"",
) -> bytes:
    buf = bytearray(TS_PACKET_SIZE)
    buf[0] = TS_SYNC_BYTE
    b1 = (0x80 if tei else 0) | (0x40 if pusi else 0) | ((pid >> 8) & 0x1F)
    buf[1] = b1
    buf[2] = pid & 0xFF
    buf[3] = ((afc & 0x03) << 4) | (cc & 0x0F)

    pos = 4
    if afc in (2, 3):
        buf[4] = 1  # adaptation_field_length = 1 byte of flags
        buf[5] = 0x80 if discontinuity else 0x00
        pos = 6

    if payload and pos < TS_PACKET_SIZE:
        end = min(TS_PACKET_SIZE, pos + len(payload))
        buf[pos:end] = payload[: end - pos]
    return bytes(buf)


def _encode_pts_field(ticks: int, marker_prefix: int = 0x20) -> bytes:
    """Encode 33-bit PTS/DTS into 5-byte MPEG-TS PES timestamp format."""
    b0 = marker_prefix | (((ticks >> 30) & 0x07) << 1) | 0x01
    b1 = (ticks >> 22) & 0xFF
    b2 = (((ticks >> 15) & 0x7F) << 1) | 0x01
    b3 = (ticks >> 7) & 0xFF
    b4 = ((ticks & 0x7F) << 1) | 0x01
    return bytes([b0, b1, b2, b3, b4])


def _make_pes_payload(pts_ms: float, stream_id: int = 0xE0) -> bytes:
    ticks = int(pts_ms * 90.0)
    # PES start code 00 00 01, stream_id (0xE0=video, 0xC0=audio), len=0, flags, pts_dts_flags=2, hdr_len=5
    return bytes([0x00, 0x00, 0x01, stream_id, 0x00, 0x00, 0x80, 0x80, 0x05]) + _encode_pts_field(ticks)


def _make_pes_video_payload(pts_ms: float) -> bytes:
    return _make_pes_payload(pts_ms, stream_id=0xE0)


def test_continuity_counter_clean_and_error() -> None:
    insp = MpegTsInspector()
    # Normal sequence: 0, 1, 2
    datagram = (
        _make_ts_packet(0x0100, 0)
        + _make_ts_packet(0x0100, 1)
        + _make_ts_packet(0x0100, 2)
    )
    insp.process_datagram(datagram, now_mono=1.0)
    win = insp.drain_window()
    assert win.ts_packets == 3
    assert len(win.cc_errors) == 0

    # Skip CC 3 -> jump straight to 4 (simulates 1 lost TS packet)
    insp.process_datagram(_make_ts_packet(0x0100, 4), now_mono=1.1)
    win2 = insp.drain_window()
    assert len(win2.cc_errors) == 1
    assert win2.cc_errors[0].pid == 0x0100
    assert win2.cc_errors[0].expected == 3
    assert win2.cc_errors[0].actual == 4


def test_discontinuity_indicator_suppresses_false_cc_error() -> None:
    insp = MpegTsInspector()
    insp.process_datagram(_make_ts_packet(0x0100, 2), now_mono=1.0)
    insp.process_datagram(
        _make_ts_packet(0x0100, 9, afc=3, discontinuity=True),
        now_mono=1.1,
    )
    win = insp.drain_window()
    assert len(win.cc_errors) == 0


def test_tei_and_sync_errors() -> None:
    insp = MpegTsInspector()
    bad_sync = b"\x00" * TS_PACKET_SIZE
    tei_pkt = _make_ts_packet(0x0100, 0, tei=True)
    insp.process_datagram(bad_sync, now_mono=1.0)
    insp.process_datagram(tei_pkt, now_mono=1.1)
    win = insp.drain_window()
    assert win.sync_errors == 1
    assert win.tei_errors == 1


def test_pts_gap_detection() -> None:
    insp = MpegTsInspector(pts_gap_ms=150.0)
    # Normal 33.3ms frame cadence (30fps)
    insp.process_datagram(
        _make_ts_packet(0x0100, 0, pusi=True, payload=_make_pes_video_payload(1000.0)),
        now_mono=1.0,
    )
    insp.process_datagram(
        _make_ts_packet(0x0100, 1, pusi=True, payload=_make_pes_video_payload(1033.3)),
        now_mono=1.03,
    )
    assert len(insp.drain_window().pts_gaps) == 0

    # Encoder stalls for 350ms -> PTS jumps from 1033.3 to 1383.3
    insp.process_datagram(
        _make_ts_packet(0x0100, 2, pusi=True, payload=_make_pes_video_payload(1383.3)),
        now_mono=1.38,
    )
    win = insp.drain_window()
    assert len(win.pts_gaps) == 1
    assert win.pts_gaps[0].kind == "jump"
    assert win.pts_gaps[0].delta_ms > 300.0


def test_audio_pes_bundling_not_flagged_but_real_audio_stall_is() -> None:
    insp = MpegTsInspector(pts_gap_ms=200.0)
    # Normal AAC PES bundling (~235ms per PES packet) should NOT trigger false positives
    insp.process_datagram(
        _make_ts_packet(0x0101, 0, pusi=True, payload=_make_pes_payload(1000.0, stream_id=0xC0)),
        now_mono=1.0,
    )
    insp.process_datagram(
        _make_ts_packet(0x0101, 1, pusi=True, payload=_make_pes_payload(1235.0, stream_id=0xC0)),
        now_mono=1.23,
    )
    assert len(insp.drain_window().pts_gaps) == 0

    # Real 700ms audio stall SHOULD be caught
    insp.process_datagram(
        _make_ts_packet(0x0101, 2, pusi=True, payload=_make_pes_payload(1935.0, stream_id=0xC0)),
        now_mono=1.93,
    )
    win = insp.drain_window()
    assert len(win.pts_gaps) == 1
    assert win.pts_gaps[0].delta_ms > 650.0

