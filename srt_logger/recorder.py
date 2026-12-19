"""Zero-transcoding FFmpeg recorder (`-c copy`) and optional ffplay preview."""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass
class RecorderStatus:
    """Live recording metrics parsed from FFmpeg `-progress pipe:1`."""

    recording: bool = False
    output_path: str = ""
    out_time_us: int = 0
    total_size_bytes: int = 0
    bitrate_kbps: float = 0.0
    speed: str = ""

    @property
    def timecode(self) -> str:
        """Format `out_time_us` as HH:MM:SS.mmm."""
        if self.out_time_us <= 0:
            return "00:00:00.000"
        total_ms = self.out_time_us // 1000
        ms = total_ms % 1000
        total_sec = total_ms // 1000
        sec = total_sec % 60
        total_min = total_sec // 60
        minute = total_min % 60
        hour = total_min // 60
        return f"{hour:02d}:{minute:02d}:{sec:02d}.{ms:03d}"


class FfmpegRecorder:
    """Runs `ffmpeg -f mpegts -i pipe:0 -c copy` fed via a non-blocking byte queue.

    Feeding FFmpeg over stdin (`pipe:0`) instead of a second UDP hop guarantees:
      1. Zero local UDP packet drops between Python and FFmpeg.
      2. Instant, clean container finalization on stop (closing stdin sends EOF,
         even when the upstream SRT feed has gone silent).
    """

    def __init__(
        self,
        ffmpeg_bin: Path,
        output_path: Path,
        segment_minutes: float | None = None,
        extra_args: list[str] | None = None,
        on_warning: Callable[[str], None] | None = None,
    ) -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.output_path = output_path
        self.segment_minutes = segment_minutes
        self.extra_args = list(extra_args or [])
        self.on_warning = on_warning

        self._lock = threading.Lock()
        self._status = RecorderStatus(recording=False, output_path=str(self.resolved_output_path()))
        self._started_wall: float = 0.0
        self._proc: subprocess.Popen[bytes] | None = None
        self._queue: queue.Queue[bytes | None] = queue.Queue(maxsize=4096)
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

    def resolved_output_path(self) -> Path:
        """Return the actual FFmpeg output path (adds `_%03d` when segmenting)."""
        if self.segment_minutes is None or self.segment_minutes <= 0:
            return self.output_path
        if "%" in self.output_path.stem:
            return self.output_path
        suffix = self.output_path.suffix or ".ts"
        return self.output_path.with_name(f"{self.output_path.stem}_%03d{suffix}")

    def build_command(self) -> list[str]:
        cmd = [
            str(self.ffmpeg_bin),
            "-hide_banner",
            "-y",
            "-loglevel",
            "warning",
            "-nostats",
            "-progress",
            "pipe:1",
            "-fflags",
            "+genpts+discardcorrupt",
            "-analyzeduration",
            "1000000",
            "-probesize",
            "1000000",
            "-f",
            "mpegts",
            "-i",
            "pipe:0",
            "-map",
            "0",
            "-c",
            "copy",
        ]
        suffix = self.output_path.suffix.lower()
        if self.segment_minutes is not None and self.segment_minutes > 0:
            seg_seconds = self.segment_minutes * 60.0
            seg_str = f"{seg_seconds:.3f}".rstrip("0").rstrip(".")
            seg_fmt_map = {
                ".ts": "mpegts",
                ".m2ts": "mpegts",
                ".mkv": "matroska",
                ".mp4": "mp4",
            }
            seg_fmt = seg_fmt_map.get(suffix, "mpegts")
            cmd += [
                "-f",
                "segment",
                "-segment_format",
                seg_fmt,
                "-segment_time",
                seg_str,
                "-reset_timestamps",
                "1",
            ]
            if seg_fmt == "mpegts":
                # Ensure every .ts segment begins with inline SPS/PPS headers so strict
                # NLEs (e.g. DaVinci Resolve) recognize _001.ts, _002.ts, etc. cleanly.
                cmd += ["-bsf:v", "dump_extra=freq=keyframe"]
            elif seg_fmt == "mp4":
                cmd += [
                    "-segment_format_options",
                    "movflags=+frag_keyframe+empty_moov+default_base_moof",
                ]
        elif suffix == ".mp4":
            # If the user explicitly chooses .mp4, make it crash-resilient with fragmented moov
            cmd += ["-movflags", "+frag_keyframe+empty_moov+default_base_moof"]

        cmd += self.extra_args
        cmd.append(str(self.resolved_output_path()))
        return cmd

    def start(self) -> None:
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self._started_wall = time.time()
        cmd = self.build_command()
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        with self._lock:
            self._status.recording = True

        t_in = threading.Thread(target=self._write_stdin, name="ffmpeg-stdin", daemon=True)
        t_prog = threading.Thread(target=self._read_progress, name="ffmpeg-progress", daemon=True)
        t_err = threading.Thread(target=self._read_stderr, name="ffmpeg-stderr", daemon=True)
        self._threads = [t_in, t_prog, t_err]
        t_in.start()
        t_prog.start()
        t_err.start()

    def feed(self, data: bytes) -> None:
        """Enqueue raw MPEG-TS bytes for FFmpeg without blocking the UDP receiver."""
        if self._stop_event.is_set() or not data:
            return
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            if self.on_warning is not None:
                self.on_warning("Local recorder queue full — disk write may be falling behind")

    def _write_stdin(self) -> None:
        assert self._proc is not None and self._proc.stdin is not None
        stdin = self._proc.stdin
        try:
            while True:
                chunk = self._queue.get()
                if chunk is None:
                    break
                try:
                    stdin.write(chunk)
                except OSError:
                    break
        finally:
            try:
                stdin.flush()
            except OSError:
                pass
            try:
                stdin.close()
            except OSError:
                pass

    def _read_progress(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        for raw_bytes in self._proc.stdout:
            if self._stop_event.is_set():
                break
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            val = val.strip()
            with self._lock:
                if key == "out_time_us" and val.lstrip("-").isdigit():
                    self._status.out_time_us = max(0, int(val))
                elif key == "total_size" and val.isdigit():
                    self._status.total_size_bytes = int(val)
                elif key == "bitrate" and val.endswith("kbits/s"):
                    try:
                        self._status.bitrate_kbps = float(val.replace("kbits/s", "").strip())
                    except ValueError:
                        pass
                elif key == "speed":
                    self._status.speed = val

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        for raw_bytes in self._proc.stderr:
            if self._stop_event.is_set():
                break
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if line and self.on_warning is not None:
                self.on_warning(line)

    def _segment_disk_bytes(self) -> int:
        """Sum on-disk sizes of segment files created during this recording session."""
        suffix = self.output_path.suffix or ".ts"
        pattern = f"{self.output_path.stem}_*{suffix}"
        total = 0
        try:
            for path in self.output_path.parent.glob(pattern):
                try:
                    st = path.stat()
                    if st.st_mtime >= self._started_wall - 1.0:
                        total += st.st_size
                except OSError:
                    continue
        except OSError:
            pass
        return total

    def status(self) -> RecorderStatus:
        with self._lock:
            total_size = self._status.total_size_bytes
            recording = self._status.recording and self.is_running()
            out_path = self._status.output_path
            out_time_us = self._status.out_time_us
            bitrate_kbps = self._status.bitrate_kbps
            speed = self._status.speed

        # FFmpeg's `-f segment` reports `total_size=N/A` in -progress, so sum segment files on disk.
        if self.segment_minutes is not None and self.segment_minutes > 0 and self._started_wall > 0:
            total_size = self._segment_disk_bytes()

        return RecorderStatus(
            recording=recording,
            output_path=out_path,
            out_time_us=out_time_us,
            total_size_bytes=total_size,
            bitrate_kbps=bitrate_kbps,
            speed=speed,
        )

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        self._stop_event.set()
        # Signal EOF to FFmpeg stdin writer so FFmpeg finalizes container cleanly
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            # Drain one item to guarantee sentinel fits
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(None)
            except queue.Empty:
                pass

        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=3.0)
                except (OSError, subprocess.TimeoutExpired):
                    self._proc.kill()
        with self._lock:
            self._status.recording = False
        for t in self._threads:
            t.join(timeout=1.5)


class FfplayPreview:
    """Optional low-latency live preview window using `ffplay` (no transcoding)."""

    def __init__(self, ffplay_bin: Path, udp_port: int, title: str = "SRT Logger Preview") -> None:
        self.ffplay_bin = ffplay_bin
        self.udp_port = udp_port
        self.title = title
        self._proc: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        input_url = f"udp://127.0.0.1:{self.udp_port}?fifo_size=100000&overrun_nonfatal=1"
        cmd = [
            str(self.ffplay_bin),
            "-hide_banner",
            "-nostats",
            "-loglevel",
            "error",
            "-fflags",
            "nobuffer",
            "-flags",
            "low_delay",
            "-window_title",
            self.title,
            input_url,
        ]
        # Detach ffplay from the parent Windows console so SDL2/console polling
        # cannot make the Rich terminal dashboard blink or flash.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

    def stop(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except (OSError, subprocess.TimeoutExpired):
                self._proc.kill()
