"""Unit tests for the SRT + MPEG-TS health state machine and incident detector."""

from srt_logger.analyzer import HealthState, StreamAnalyzer
from srt_logger.config import Thresholds
from srt_logger.mpegts import CcError, TimestampGap, TsWindowStats
from srt_logger.srt_runner import SrtSnapshot


def _snap(
    *,
    sid: int = 1,
    t: float = 10.0,
    pkts: int = 100,
    lost: int = 0,
    retrans: int = 0,
    dropped: int = 0,
    belated: int = 0,
    rtt: float = 12.0,
    buf: int = 110,
    latency: int = 120,
    bitrate: float = 6.0,
) -> SrtSnapshot:
    return SrtSnapshot(
        sid=sid,
        timestamp_mono=t,
        timepoint="2026-12-18T01:50:00+0100",
        uptime_ms=int(t * 1000),
        rtt_ms=rtt,
        link_bandwidth_mbps=20.0,
        recv_packets=pkts,
        recv_packets_unique=pkts,
        recv_packets_lost=lost,
        recv_packets_dropped=dropped,
        recv_packets_retrans=retrans,
        recv_packets_belated=belated,
        recv_bytes=pkts * 1316,
        recv_bytes_dropped=dropped * 1316,
        recv_buf_ms=buf,
        recv_bitrate_mbps=bitrate,
        latency_ms=latency,
    )


def test_healthy_then_srt_drop_and_upstream_cc() -> None:
    analyzer = StreamAnalyzer(Thresholds())

    # Tick 1: Healthy
    analyzer.on_srt_snapshot(_snap(t=10.0, pkts=100))
    tick1, ev1 = analyzer.evaluate_tick(TsWindowStats(datagrams=100), "00:00:01.000", now_mono=11.0)
    assert tick1.state == HealthState.HEALTHY
    assert ev1 == []

    # Tick 2: 2 SRT dropped packets -> DROP state + SRT_DROP event
    analyzer.on_srt_snapshot(_snap(t=12.0, pkts=200, lost=3, retrans=1, dropped=2))
    tick2, ev2 = analyzer.evaluate_tick(TsWindowStats(datagrams=100), "00:00:02.000", now_mono=12.0)
    assert tick2.state == HealthState.DROP
    assert tick2.delta_dropped == 2
    assert any(e.category == "SRT_DROP" and e.severity == "ERROR" for e in ev2)

    # Tick 3: 0 SRT drops, but 1 MPEG-TS CC error -> upstream/pre-SRT drop!
    analyzer.on_srt_snapshot(_snap(t=13.0, pkts=300, lost=3, retrans=1, dropped=2))
    ts_win = TsWindowStats(
        datagrams=100,
        cc_errors=[CcError(pid=0x0100, label="H.264 video (0x0100)", expected=4, actual=6)],
    )
    tick3, ev3 = analyzer.evaluate_tick(ts_win, "00:00:03.000", now_mono=13.0)
    assert tick3.state == HealthState.DROP
    cc_events = [e for e in ev3 if e.category == "TS_CC_ERROR"]
    assert len(cc_events) == 1
    assert cc_events[0].details["upstream_likely"] is True


def test_stall_and_recovery_and_reconnect_sid_reset() -> None:
    analyzer = StreamAnalyzer(Thresholds(stall_timeout_sec=3.0))
    analyzer.on_srt_snapshot(_snap(sid=10, t=10.0, pkts=100))
    analyzer.evaluate_tick(TsWindowStats(datagrams=50), "00:00:01.000", now_mono=10.5)

    # 4 seconds later with no datagrams -> SIGNAL_STALL
    tick_stall, ev_stall = analyzer.evaluate_tick(TsWindowStats(), "00:00:05.000", now_mono=14.5)
    assert tick_stall.state == HealthState.SIGNAL_LOST
    assert any(e.category == "SIGNAL_STALL" for e in ev_stall)

    # Reconnect with new SID=11 and fresh counters (pkts=50 < previous 100)
    analyzer.on_srt_snapshot(_snap(sid=11, t=15.0, pkts=50))
    tick_rec, ev_rec = analyzer.evaluate_tick(TsWindowStats(datagrams=50), "00:00:06.000", now_mono=15.5)
    assert tick_rec.state == HealthState.HEALTHY
    assert tick_rec.delta_packets == 50
    assert tick_rec.total_packets == 150
    assert any(e.category == "SIGNAL_RECOVERED" for e in ev_rec)


def test_pts_gap_marks_degraded() -> None:
    analyzer = StreamAnalyzer(Thresholds())
    analyzer.on_srt_snapshot(_snap(t=10.0, pkts=100))
    ts_win = TsWindowStats(
        datagrams=50,
        pts_gaps=[TimestampGap(pid=0x0100, label="H.264 video (0x0100)", delta_ms=350.0, kind="jump")],
    )
    # Past default 3.0s connect grace window
    tick, ev = analyzer.evaluate_tick(ts_win, "00:00:04.000", now_mono=14.0)
    assert tick.state == HealthState.DEGRADED
    assert any(e.category == "TS_PTS_GAP" for e in ev)


def test_belated_only_packets_do_not_trigger_srt_drop() -> None:
    analyzer = StreamAnalyzer(Thresholds(connect_grace_sec=0.0))

    # Baseline healthy tick
    analyzer.on_srt_snapshot(_snap(t=10.0, pkts=1000))
    tick1, ev1 = analyzer.evaluate_tick(TsWindowStats(datagrams=100), "00:00:01.000", now_mono=11.0)
    assert tick1.state == HealthState.HEALTHY
    assert ev1 == []

    # Belated packets with 0 dropped and small loss (< 5 retrans, < 1% loss) -> stays HEALTHY, no SRT_DROP
    analyzer.on_srt_snapshot(_snap(t=12.0, pkts=2000, lost=3, retrans=3, dropped=0, belated=2))
    tick2, ev2 = analyzer.evaluate_tick(TsWindowStats(datagrams=100), "00:00:02.000", now_mono=12.0)
    assert tick2.state == HealthState.HEALTHY
    assert tick2.delta_dropped == 0
    assert tick2.delta_belated == 2
    assert analyzer.total_belated == 2
    assert not any(e.category == "SRT_DROP" for e in ev2)

    # Belated packets alongside a larger recovered retransmit burst -> WARN SRT_RETRANS_SPIKE, still not SRT_DROP
    analyzer.on_srt_snapshot(_snap(t=13.0, pkts=3000, lost=23, retrans=23, dropped=0, belated=5))
    tick3, ev3 = analyzer.evaluate_tick(TsWindowStats(datagrams=100), "00:00:03.000", now_mono=13.0)
    assert tick3.state == HealthState.DEGRADED
    assert not any(e.category == "SRT_DROP" for e in ev3)
    assert any(e.category == "SRT_RETRANS_SPIKE" and e.severity == "WARN" for e in ev3)


def test_connect_grace_suppresses_startup_noise_and_alerts_after_grace() -> None:
    analyzer = StreamAnalyzer(Thresholds(connect_grace_sec=3.0))

    # Initial connect burst at t=10.0 -> evaluated at t=11.0 (inside 3.0s grace window)
    analyzer.on_srt_snapshot(_snap(sid=1, t=10.0, pkts=1000, lost=50, retrans=48, dropped=0, buf=10, latency=500))
    startup_ts = TsWindowStats(
        datagrams=100,
        cc_errors=[CcError(pid=0x0020, label="PMT", expected=2, actual=8)],
        pts_gaps=[TimestampGap(pid=0x0041, label="H.264 video (0x0041)", delta_ms=247684.6, kind="jump")],
    )
    tick1, ev1 = analyzer.evaluate_tick(startup_ts, "00:00:01.000", now_mono=11.0)
    assert tick1.state == HealthState.HEALTHY
    assert ev1 == []
    assert analyzer.total_cc_errors == 0
    assert analyzer.total_pts_gaps == 0
    assert analyzer.min_buf_ms is None

    # After grace window elapses (t=14.0 >= 10.0 + 3.0), real anomalies ARE reported
    analyzer.on_srt_snapshot(_snap(sid=1, t=14.0, pkts=2000, lost=75, retrans=73, dropped=0, buf=495, latency=500))
    steady_ts = TsWindowStats(
        datagrams=100,
        cc_errors=[CcError(pid=0x0041, label="H.264 video (0x0041)", expected=1, actual=3)],
    )
    tick2, ev2 = analyzer.evaluate_tick(steady_ts, "00:00:04.000", now_mono=14.0)
    assert tick2.state == HealthState.DROP
    assert analyzer.total_cc_errors == 1
    assert analyzer.min_buf_ms == 495
    assert any(e.category == "TS_CC_ERROR" for e in ev2)
    assert any(e.category == "SRT_RETRANS_SPIKE" for e in ev2)
