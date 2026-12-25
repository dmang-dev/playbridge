"""The AirPlay receiver: finds, configures and runs shairport-sync, and reads its PCM output.

shairport-sync does the AirPlay 1 (RAOP) protocol work: pairing-free RTSP, decryption, ALAC
decoding and clock sync. It writes raw PCM (S16LE, 44.1 kHz, stereo) to stdout, or to a named
pipe on builds without the stdout backend; playbridge reads it from there.

Where shairport-sync comes from:
  Windows  a build bundled in the win_amd64 wheel (see docs/windows-build.md), copied once to
           the playbridge home so a firewall rule for it survives upgrades.
  macOS    Homebrew:  brew install shairport-sync
  Linux    the distribution package (apt/dnf/pacman install shairport-sync) or a source build.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from playbridge.config import Config
from playbridge.netutil import pick_port

log = logging.getLogger("playbridge.receiver")

EXE = "shairport-sync.exe" if sys.platform == "win32" else "shairport-sync"
COMMON_LOCATIONS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/usr/sbin")


class ReceiverError(RuntimeError):
    pass


# --- finding shairport-sync ----------------------------------------------------------------


@dataclass
class ShairportInfo:
    path: Path
    version: str = ""
    features: list[str] = field(default_factory=list)
    bundled: bool = False

    @property
    def outputs(self) -> list[str]:
        return [b for b in ("stdout", "pipe") if b in self.features]

    @property
    def airplay2(self) -> bool:
        return "AirPlay2" in self.features

    @property
    def mdns(self) -> list[str]:
        known = {"avahi": "avahi", "dns_sd": "dns_sd", "tinysvcmdns": "tinysvcmdns",
                 "external_avahi": "external_avahi", "external_dns_sd": "external_dns_sd"}
        return [known[f.lower()] for f in self.features if f.lower() in known]

    def to_dict(self) -> dict:
        return {"path": str(self.path), "version": self.version, "features": self.features,
                "bundled": self.bundled, "airplay2": self.airplay2, "outputs": self.outputs}


def bundled_dir() -> Path | None:
    """The shairport build shipped inside the Windows wheel, if this is that wheel."""
    try:
        folder = resources.files("playbridge") / "_vendor" / "shairport"
        path = Path(str(folder))
    except (ModuleNotFoundError, TypeError):
        return None
    return path if (path / "shairport-sync.exe").is_file() else None


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def install_bundled(home: Path) -> Path | None:
    """Copy the bundled Windows build to <home>/shairport/ (only if it changed) and return it.

    Windows Firewall rules are tied to a program's path. A pip upgrade replaces the package
    directory, so running from a stable copy keeps the user's one-time firewall rule valid."""
    source = bundled_dir()
    if source is None:
        return None
    target = home / "shairport"
    target.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if item.is_file():
            dest = target / item.name
            if not dest.is_file() or _file_digest(dest) != _file_digest(item):
                try:
                    shutil.copy2(item, dest)
                except PermissionError:
                    # Most likely the old copy is still running; use the copy we have.
                    log.warning("could not update %s (in use?); keeping the existing copy", dest)
    return target / "shairport-sync.exe"


def find_shairport(cfg: Config, home: Path) -> ShairportInfo:
    candidates: list[tuple[Path, bool]] = []
    if cfg.shairport_path:
        candidates.append((Path(cfg.shairport_path).expanduser(), False))
    if sys.platform == "win32":
        installed = install_bundled(home)
        if installed:
            candidates.append((installed, True))
    found = shutil.which(EXE)
    if found:
        candidates.append((Path(found), False))
    candidates += [(Path(d) / EXE, False) for d in COMMON_LOCATIONS]
    for path, bundled in candidates:
        if path.is_file():
            info = probe(path)
            info.bundled = bundled
            return info
    raise ReceiverError(install_hint())


def install_hint() -> str:
    if sys.platform == "darwin":
        how = "Install it with Homebrew:  brew install shairport-sync"
    elif sys.platform == "win32":
        how = ("This install has no bundled build. Install the Windows wheel from the GitHub "
               "release, or build one (docs/windows-build.md) and set shairport_path.")
    else:
        how = ("Install it from your distribution, e.g.  sudo apt install shairport-sync  "
               "(Debian/Ubuntu/Raspberry Pi OS), dnf (Fedora) or pacman (Arch).")
    return f"shairport-sync was not found. {how}"


def _windows_env(exe: Path) -> dict:
    """The bundled build needs its MSYS2 DLLs; put only its own folder on PATH so a different
    msys-2.0.dll (from Git for Windows or MSYS2) can't be loaded alongside."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in ("PATH", "MSYSTEM")}
    env["PATH"] = str(exe.parent) + os.pathsep + os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    return env


def child_env(exe: Path) -> dict:
    return _windows_env(exe) if sys.platform == "win32" else dict(os.environ)


def probe(path: Path) -> ShairportInfo:
    """Run `shairport-sync -V`; output looks like 3.3.9-OpenSSL-tinysvcmdns-stdout-sysconfdir:/etc"""
    try:
        done = subprocess.run([str(path), "-V"], capture_output=True, text=True, timeout=10,
                              env=child_env(path), **_no_window())
    except (OSError, subprocess.TimeoutExpired) as err:
        raise ReceiverError(f"could not run {path}: {err}") from err
    text = (done.stdout or done.stderr).strip().splitlines()
    line = text[0] if text else ""
    parts = [p for p in line.split("-") if p and not p.startswith("sysconfdir")]
    if not parts or not re.match(r"\d+\.\d+", parts[0]):
        raise ReceiverError(f"{path} -V gave unexpected output: {line!r}")
    return ShairportInfo(path=path, version=parts[0], features=parts[1:])


def _no_window() -> dict:
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# --- PCM buffer ------------------------------------------------------------------------------

RATE, CHANNELS, SAMPLE_BYTES = 44100, 2, 2
FRAME = CHANNELS * SAMPLE_BYTES
BYTES_PER_SECOND = RATE * FRAME


class PcmBuffer:
    """Thread-safe byte queue between the receiver's reader thread and the sender.

    shairport's stdout is not clock-paced: at the start of play it delivers the phone's buffered
    audio faster than real time. Keeping at most cap_ms queued (oldest dropped) holds playback
    close to "now", which is what keeps pause and volume responsive."""

    def __init__(self, cap_ms: int = 250) -> None:
        self._buf = bytearray()
        self._lock = threading.Lock()
        self.set_cap(cap_ms)
        self.dropped = 0          # bytes thrown away by the cap
        self.received = 0         # bytes ever written
        self.last_write = 0.0     # time.monotonic() of the last write
        self.closed = False

    def set_cap(self, cap_ms: int) -> None:
        cap = int(BYTES_PER_SECOND * cap_ms / 1000)
        self.cap = max(FRAME, cap - cap % FRAME)

    def write(self, data: bytes) -> None:
        with self._lock:
            self._buf += data
            self.received += len(data)
            self.last_write = time.monotonic()
            excess = len(self._buf) - self.cap
            if excess > 0:
                excess += (-excess) % FRAME  # whole frames only
                del self._buf[:excess]
                self.dropped += excess

    def read(self, max_bytes: int) -> bytes:
        with self._lock:
            n = min(max_bytes, len(self._buf))
            n -= n % FRAME
            data = bytes(self._buf[:n])
            del self._buf[:n]
            return data

    def clear(self) -> None:
        with self._lock:
            self._buf.clear()

    @property
    def depth_ms(self) -> float:
        with self._lock:
            return len(self._buf) / BYTES_PER_SECOND * 1000

    def idle_for(self) -> float:
        return time.monotonic() - self.last_write if self.last_write else float("inf")


# --- running shairport-sync ------------------------------------------------------------------


def write_config(path: Path, cfg: Config, output: str, pipe_path: Path | None = None) -> None:
    def q(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines = [
        "// Written by playbridge on every start; edit the settings in the dashboard instead.",
        "general = {",
        f"  name = {q(cfg.name)};",
        f"  output_backend = {q(output)};",
        f"  audio_backend_latency_offset_in_seconds = {cfg.sps_latency_offset:.3f};",
        f"  audio_backend_buffer_desired_length_in_seconds = {cfg.sps_buffer:.3f};",
        "};",
    ]
    if output == "pipe" and pipe_path is not None:
        lines += ["pipe = {", f"  name = {q(str(pipe_path))};", "};"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- keeping track of the child process ------------------------------------------------------


def _process_image(pid: int) -> str:
    """Executable path (or name) of a running process, or "" if it is gone or unknown."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return buf.value
            return ""
        finally:
            kernel32.CloseHandle(handle)
    try:
        return os.readlink(f"/proc/{pid}/exe")
    except OSError:
        pass
    try:
        return subprocess.run(["ps", "-p", str(pid), "-o", "comm="], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def stop_stale(pidfile: Path) -> None:
    """Stop a shairport-sync that an earlier playbridge run started and did not stop (it was
    killed, or the machine slept through it). Only a process that is still shairport-sync is
    touched, so a reused PID is left alone."""
    try:
        pid = int(pidfile.read_text().strip())
    except (OSError, ValueError):
        return
    image = _process_image(pid)
    if "shairport-sync" in Path(image).name:
        log.info("stopping shairport-sync left over from an earlier run (pid %d)", pid)
        try:
            if sys.platform == "win32":
                subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, timeout=10)
            else:
                import signal

                os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
        except (OSError, subprocess.TimeoutExpired) as err:
            log.warning("could not stop pid %d: %s", pid, err)
    try:
        pidfile.unlink()
    except OSError:
        pass


class _KillOnCloseJob:
    """Windows: a job object that ends its processes when playbridge exits, however it exits."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(n, ctypes.c_ulonglong) for n in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64),
                        ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class EXTENDED(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.CreateJobObjectW.restype = wintypes.HANDLE
        self._k32.OpenProcess.restype = wintypes.HANDLE
        self.handle = self._k32.CreateJobObjectW(None, None)
        if not self.handle:
            raise OSError(ctypes.get_last_error(), "CreateJobObject failed")
        info = EXTENDED()
        info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self._k32.SetInformationJobObject(wintypes.HANDLE(self.handle), 9,  # Extended
                                                 ctypes.byref(info), ctypes.sizeof(info)):
            raise OSError(ctypes.get_last_error(), "SetInformationJobObject failed")

    def add(self, pid: int) -> None:
        from ctypes import wintypes

        proc = self._k32.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not proc:
            return
        try:
            self._k32.AssignProcessToJobObject(wintypes.HANDLE(self.handle), wintypes.HANDLE(proc))
        finally:
            self._k32.CloseHandle(wintypes.HANDLE(proc))


_job: _KillOnCloseJob | None = None


def _adopt_child(pid: int) -> None:
    global _job
    if sys.platform != "win32":
        return
    try:
        if _job is None:
            _job = _KillOnCloseJob()
        _job.add(pid)
    except OSError as err:
        log.debug("could not tie shairport-sync to playbridge's lifetime: %s", err)


class Receiver:
    """Runs shairport-sync and pumps its PCM into a PcmBuffer. Restarts it if it dies."""

    LOG_LINES = 300

    def __init__(self, cfg: Config, home: Path, buffer: PcmBuffer, info: ShairportInfo | None = None,
                 port: int | None = None) -> None:
        self.cfg, self.home, self.buffer = cfg, home, buffer
        self.info = info or find_shairport(cfg, home)
        if not self.info.outputs:
            raise ReceiverError(
                f"{self.info.path} ({self.info.version}) has neither the stdout nor the pipe audio "
                "backend; rebuild it with --with-stdout or --with-pipe")
        self.output = "stdout" if "stdout" in self.info.outputs else "pipe"
        if self.output == "pipe" and sys.platform == "win32":
            raise ReceiverError("the Windows build needs the stdout backend")
        self.pidfile = home / "shairport.pid"
        stop_stale(self.pidfile)
        self.port = port or pick_port(cfg.airplay_port)
        self.log_lines: deque[str] = deque(maxlen=self.LOG_LINES)
        self.proc: subprocess.Popen | None = None
        self.restarts = 0
        self.started_at = 0.0
        self.last_error = ""
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.conf_path = home / "shairport.conf"
        self.pipe_path = home / "shairport.pcm" if self.output == "pipe" else None

    # Windows build: tinysvcmdns is patched out (it binds mDNS on the wrong adapter on
    # multi-homed hosts), so playbridge announces the service itself.
    @property
    def needs_python_advertiser(self) -> bool:
        # On macOS/Linux shairport announces itself (Bonjour/Avahi) with the real MAC, and a
        # second announcement of the same name would conflict, so "python" is Windows-only.
        if self.cfg.advertise == "shairport":
            return False
        return sys.platform == "win32" or not self.info.mdns

    def command(self) -> list[str]:
        cmd = [str(self.info.path), "-c", str(self.conf_path), "-o", self.output,
               "-a", self.cfg.name, "-p", str(self.port), "-u"]
        return cmd

    def start(self) -> None:
        write_config(self.conf_path, self.cfg, self.output, self.pipe_path)
        if self.pipe_path is not None:
            self._make_fifo()
        self._stop.clear()
        supervisor = threading.Thread(target=self._supervise, name="shairport", daemon=True)
        supervisor.start()
        self._threads = [supervisor]

    def _make_fifo(self) -> None:
        assert self.pipe_path is not None
        if self.pipe_path.exists() and not self.pipe_path.is_fifo():
            self.pipe_path.unlink()
        if not self.pipe_path.exists():
            os.mkfifo(self.pipe_path, 0o600)

    def _spawn(self) -> subprocess.Popen:
        cmd = self.command()
        log.info("starting %s", " ".join(cmd))
        self.started_at = time.monotonic()
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if self.output == "stdout" else subprocess.DEVNULL,
            stderr=subprocess.PIPE, env=child_env(self.info.path), cwd=str(self.home),
            bufsize=0, **_no_window())
        _adopt_child(proc.pid)
        try:
            self.pidfile.write_text(str(proc.pid))
        except OSError:
            pass
        return proc

    def _supervise(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self.proc = self._spawn()
            except OSError as err:
                self.last_error = f"could not start shairport-sync: {err}"
                log.error("%s", self.last_error)
                if self._stop.wait(backoff):
                    return
                backoff = min(backoff * 2, 30)
                continue
            stderr = threading.Thread(target=self._read_stderr, args=(self.proc,), daemon=True)
            stderr.start()
            pcm = threading.Thread(target=self._read_pcm, args=(self.proc,), daemon=True)
            pcm.start()
            rc = self.proc.wait()
            if self._stop.is_set():
                return
            ran = time.monotonic() - self.started_at
            tail = " | ".join(list(self.log_lines)[-3:])
            self.last_error = f"shairport-sync exited with code {rc} after {ran:.0f}s: {tail}"
            log.warning("%s", self.last_error)
            self.restarts += 1
            backoff = 1.0 if ran > 30 else min(backoff * 2, 30)
            if self._stop.wait(backoff):
                return

    def _read_pcm(self, proc: subprocess.Popen) -> None:
        if self.output == "stdout":
            stream = proc.stdout
            assert stream is not None
            while True:
                chunk = stream.read(16384)
                if not chunk:
                    return
                self.buffer.write(chunk)
        else:
            # A FIFO open blocks until shairport opens its end, which it does when play starts.
            while proc.poll() is None and not self._stop.is_set():
                try:
                    with open(self.pipe_path, "rb", buffering=0) as stream:  # type: ignore[arg-type]
                        while chunk := stream.read(16384):
                            self.buffer.write(chunk)
                except OSError as err:
                    log.debug("pipe read: %s", err)
                    time.sleep(0.5)

    def _read_stderr(self, proc: subprocess.Popen) -> None:
        stream = proc.stderr
        assert stream is not None
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").rstrip()
            if not line:
                continue
            self.log_lines.append(line)
            log.debug("shairport: %s", line)

    def stop(self) -> None:
        self._stop.set()
        proc = self.proc
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)
        try:
            self.pidfile.unlink()
        except OSError:
            pass
        if self.pipe_path is not None and self.pipe_path.exists():
            # Unblock a reader waiting in open() on the FIFO.
            try:
                fd = os.open(self.pipe_path, os.O_WRONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        return {
            "running": self.running, "pid": self.proc.pid if self.running and self.proc else None,
            "port": self.port, "output": self.output, "restarts": self.restarts,
            "last_error": self.last_error, "shairport": self.info.to_dict(),
            "receiving": self.buffer.idle_for() < 1.0,
        }
