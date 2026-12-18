"""Unit tests for srt-live-transmit JSON statistics parsing."""

from srt_logger.srt_runner import parse_srt_json_line

SAMPLE_JSON = (
    '{"sid":297567476,"timepoint":"2026-12-18T01:46:42.434228+0100","time":137,'
    '"window":{"flow":8192,"congestion":8192,"flight":0},'
    '"link":{"rtt":18.45,"bandwidth":12.144,"maxBandwidth":1000},'
    '"send":{"packets":0},'
    '"recv":{"packets":500,"packetsUnique":495,"packetsLost":7,"packetsDropped":2,'
    '"packetsRetransmitted":5,"packetsBelated":1,"bytes":658000,"bytesDropped":2632,'
    '"msBuf":95,"mbitRate":5.25,"msTsbPdDelay":120}}'
)


def test_parse_valid_json_snapshot() -> None:
    snap = parse_srt_json_line(SAMPLE_JSON, now_mono=10.0)
    assert snap is not None
    assert snap.sid == 297567476
    assert snap.rtt_ms == 18.45
    assert snap.recv_packets == 500
    assert snap.recv_packets_lost == 7
    assert snap.recv_packets_dropped == 2
    assert snap.recv_packets_retrans == 5
    assert snap.recv_packets_belated == 1
    assert snap.recv_buf_ms == 95
    assert snap.latency_ms == 120
    assert snap.recv_bitrate_mbps == 5.25


def test_parse_non_json_returns_none() -> None:
    assert parse_srt_json_line("Accepted SRT source connection") is None
    assert parse_srt_json_line("") is None
    assert parse_srt_json_line("{broken json") is None
