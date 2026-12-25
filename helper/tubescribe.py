#!/usr/bin/env python3
"""Tubescribe helper: yt-dlp + ffmpeg download, TypeWhisper transcription, Markdown output.

Install once:   uv run --no-project --python 3.12 helper/tubescribe.py install
Remove:         uv run --no-project --python 3.12 helper/tubescribe.py uninstall

`install` registers an on-demand launchd agent. Nothing runs while idle: launchd owns the listening socket on
127.0.0.1:8977, starts this script on the first connection, and the script exits once it has been idle (no request,
no running job) for IDLE_S seconds. Jobs run in this process, so they finish even if the tab or Safari is closed.

Every request must carry the header "X-Tubescribe: 1"; browsers cannot send a custom header cross-origin without a CORS
preflight, and this server never answers one, so ordinary web pages cannot drive it.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

DEFINITIONS = (2160, 1440, 1080, 720, 480, 360, 240, 144)
MODES = frozenset({"audio", *map(str, DEFINITIONS)})
LANGUAGES = frozenset({"auto", "en", "fr", "translate"})
VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,99}$")
JOB_ID_RE = re.compile(r"^[0-9a-f]{32}$")
TYPEWHISPER_MAX_BYTES = 256 * 1024 * 1024
TYPEWHISPER_TIMEOUT_S = 3600
DOWNLOAD_TIMEOUT_S = 3600
FFMPEG_TIMEOUT_S = 600
MAX_BODY_BYTES = 10_000
IDLE_S = 60
AGENT_LABEL = "io.github.romain-jochum.tubescribe"
OUTPUT_TEMPLATE = "%(title).150B [%(id)s].%(ext)s"
ACTIVE_STATES = frozenset({"queued", "downloading", "processing", "transcribing"})
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
AUDIO_CONTENT_TYPES = {
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".webm": "audio/webm",
    ".opus": "audio/webm",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
}


def _log(msg: str) -> None:
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    print(f"[{stamp}] [tubescribe] {msg}", file=sys.stderr, flush=True)


class BadRequest(ValueError):
    """Client sent an invalid request."""


class JobError(RuntimeError):
    """A job step failed; the message is shown to the user."""


@dataclass(frozen=True)
class Config:
    port: int
    out_dir: Path
    typewhisper: str
    ytdlp: str
    node: str | None
    state_dir: Path
    ffmpeg: str = "ffmpeg"
    idle_s: int = IDLE_S
    download_timeout_s: int = DOWNLOAD_TIMEOUT_S
    ffmpeg_timeout_s: int = FFMPEG_TIMEOUT_S


@dataclass(frozen=True)
class JobSpec:
    video_id: str
    mode: str
    transcribe: bool
    model: str | None
    language: str

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass
class Job:
    id: str
    spec: JobSpec
    state: str = "queued"  # queued | downloading | processing | transcribing | done | error
    progress: float | None = None
    part: int = 1
    file: str | None = None
    transcript: str | None = None
    error: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def update(self, **changes: object) -> None:
        with self.lock:
            for key, value in changes.items():
                setattr(self, key, value)

    def to_dict(self) -> dict:
        with self.lock:
            data = {name: getattr(self, name) for name in self.__dataclass_fields__ if name not in {"lock", "spec"}}
        data["spec"] = asdict(self.spec)
        return data


# ---------------------------------------------------------------- pure helpers


def parse_job_request(body: object) -> JobSpec:
    if not isinstance(body, dict):
        raise BadRequest("request body must be a JSON object")
    video_id = body.get("video_id")
    if not isinstance(video_id, str) or not VIDEO_ID_RE.match(video_id):
        raise BadRequest("video_id must be an 11-character YouTube id")
    mode = body.get("mode")
    if mode not in MODES:
        raise BadRequest(f"mode must be one of {sorted(MODES)}")
    transcribe = body.get("transcribe")
    if not isinstance(transcribe, bool):
        raise BadRequest("transcribe must be a boolean")
    language = body.get("language", "auto")
    if language not in LANGUAGES:
        raise BadRequest(f"language must be one of {sorted(LANGUAGES)}")
    model = body.get("model")
    if model is not None and (not isinstance(model, str) or not MODEL_RE.match(model)):
        raise BadRequest("model must be a TypeWhisper model id")
    if transcribe and model is None:
        raise BadRequest("model is required when transcribe is true (no ready TypeWhisper model?)")
    return JobSpec(video_id, mode, transcribe, model, language)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text)


def classify_ytdlp_error(raw: str) -> str:
    lower = raw.lower()
    network_tokens = (
        "errno 61",
        "connection refused",
        "nodename nor servname",
        "name or service not known",
        "temporary failure in name resolution",
    )
    if any(tok in lower for tok in network_tokens):
        return f"Cannot reach YouTube (DNS/host block or network refused). {raw}"
    if any(tok in lower for tok in ("sign in to confirm", "not a bot", "cookies", "age-restricted")):
        return f"YouTube requires authentication/cookies or flagged this request. {raw}"
    extract_tokens = (
        "http error 403",
        "forbidden",
        "javascript runtime",
        "ejs",
        "n challenge",
        "signature extraction",
        "unable to extract",
    )
    if any(tok in lower for tok in extract_tokens):
        return f"YouTube extraction failed (403/JS challenge); updating yt-dlp may fix it. {raw}"
    return raw


def audio_content_type(path: Path) -> str:
    return AUDIO_CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def parse_content_length(raw: str | None) -> int:
    if raw is None or raw == "":
        return 0
    try:
        length = int(raw)
    except ValueError as exc:
        raise BadRequest("Content-Length must be an integer") from exc
    if length < 0:
        raise BadRequest("Content-Length must be non-negative")
    if length > MAX_BODY_BYTES:
        raise BadRequest("request body too large")
    return length


def ytdlp_args(spec: JobSpec, out_dir: Path, ytdlp: str, node: str | None) -> list[str]:
    args = [
        ytdlp,
        "--no-playlist",
        "--no-color",
        "--no-simulate",
        "--newline",
        "--progress",
        "--socket-timeout", "30",
        "--retries", "3",
        "--fragment-retries", "3",
        "--file-access-retries", "3",
    ]  # fmt: skip
    if node:
        args += ["--js-runtimes", f"node:{node}"]
    args += [
        "-P", str(out_dir),
        "-o", OUTPUT_TEMPLATE,
        "--progress-template", "download:TSPROG %(progress.downloaded_bytes)s %(progress.total_bytes)s "
        "%(progress.total_bytes_estimate)s",
        "--print", "TSMETA %(.{id,title,channel,upload_date,webpage_url,duration})j",
        "--print", "TSPLAN %(filename)s",
        "--print", "after_move:TSFILE %(filepath)s",
    ]  # fmt: skip
    if spec.mode == "audio":
        args += ["-f", "ba[ext=m4a]/ba/b", "-x", "--audio-format", "m4a"]
    else:
        args += ["-f", "bv*+ba/b", "-S", f"res:{spec.mode},vcodec:h264,acodec:aac", "--merge-output-format", "mp4"]
    return [*args, spec.url]


def _number(token: str) -> float | None:
    try:
        return float(token)
    except ValueError:
        return None


def parse_progress(line: str) -> float | None:
    parts = line.split()
    if len(parts) != 4 or parts[0] != "TSPROG":
        return None
    done, total, estimate = (_number(p) for p in parts[1:])
    total = total or estimate
    if done is None or not total:
        return None
    return min(done / total, 1.0)


def typewhisper_fields(spec: JobSpec) -> list[tuple[str, str]]:
    fields = [("model", spec.model)] if spec.model else []
    if spec.language == "translate":
        fields += [("task", "translate"), ("target_language", "en")]
    elif spec.language != "auto":
        fields.append(("language", spec.language))
    return fields


def summarize_models(raw: dict) -> list[dict]:
    """Every TypeWhisper model, whatever its load status: `not_configured` only means "not loaded right now"."""
    return [
        {
            "id": m["id"],
            "name": m.get("name") or m["id"],
            "engine_name": m.get("engine_name") or m.get("engine"),
            "selected": bool(m.get("selected")),
        }
        for m in raw.get("models", [])
        if m.get("id")
    ]


def transcribe_url(base: str) -> str:
    # Without await_download TypeWhisper answers 409 whenever the engine is not loaded (e.g. Parakeet after idle).
    return f"{base}/v1/transcribe?await_download=1"


def encode_multipart(
    fields: list[tuple[str, str]], file_field: str, filename: str, data: bytes, content_type: str
) -> tuple[bytes, str]:
    boundary = f"tubescribe-{uuid.uuid4().hex}"
    chunks = []
    for name, value in fields:
        chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    safe_name = filename.replace('"', "'").replace("\r", " ").replace("\n", " ")
    chunks.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{safe_name}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode()
    )
    chunks += [data, f"\r\n--{boundary}--\r\n".encode()]
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _clock(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600}:{total % 3600 // 60:02d}:{total % 60:02d}"


def _safe_float(value: object, default: float = 0.0) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def render_markdown(meta: dict, result: dict) -> str:
    meta = meta if isinstance(meta, dict) else {}
    result = result if isinstance(result, dict) else {}
    lines = [f"# {meta.get('title') or meta.get('id') or 'Transcript'}", ""]
    lines.append(f"- Source: <{meta.get('webpage_url')}>")
    if meta.get("channel"):
        lines.append(f"- Channel: {meta['channel']}")
    date = meta.get("upload_date") or ""
    if isinstance(date, str) and len(date) == 8:
        lines.append(f"- Uploaded: {date[:4]}-{date[4:6]}-{date[6:]}")
    duration = _safe_float(meta.get("duration"), -1.0)
    if duration > 0:
        lines.append(f"- Duration: {_clock(duration)}")
    if result.get("engine") or result.get("model"):
        engine = " / ".join(str(result[k]) for k in ("engine", "model") if result.get(k))
        language = f" (language: {result['language']})" if result.get("language") else ""
        lines.append(f"- Transcribed with: {engine}{language}")
    lines += ["", "## Transcript", ""]
    raw_segments = result.get("segments") if isinstance(result.get("segments"), list) else []
    segments = [s for s in raw_segments if isinstance(s, dict) and str(s.get("text", "")).strip()]
    if segments:
        body = "\n\n".join(
            f"[{_clock(_safe_float(s.get('start', 0)))}] {' '.join(str(s['text']).split())}" for s in segments
        )
    else:
        body = " ".join(str(result.get("text", "")).split()) or "_(TypeWhisper returned no text)_"
    lines.append(body)
    return "\n".join(lines) + "\n"


def host_allowed(host: str | None, port: int) -> bool:
    return host in {f"127.0.0.1:{port}", f"localhost:{port}"}


class IdleTracker:
    """Decides when the on-demand helper may exit: no running job and no request for idle_s seconds."""

    def __init__(self, idle_s: float, now: float) -> None:
        self.idle_s = idle_s
        self.last = now
        self.running = 0
        self.lock = threading.Lock()

    def touch(self, now: float) -> None:
        with self.lock:
            self.last = now

    def job_started(self) -> None:
        with self.lock:
            self.running += 1

    def job_finished(self, now: float) -> None:
        with self.lock:
            self.running -= 1
            self.last = now

    def should_exit(self, now: float) -> bool:
        with self.lock:
            return self.running == 0 and now - self.last > self.idle_s


def render_plist(program: list[str], port: int, env: dict[str, str], log: Path) -> str:
    agent = {
        "Label": AGENT_LABEL,
        "ProgramArguments": program,
        "EnvironmentVariables": env,
        "Sockets": {
            "Listeners": {
                "SockNodeName": "127.0.0.1",
                "SockServiceName": str(port),
                "SockType": "stream",
                "SockFamily": "IPv4",
            }
        },
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "ProcessType": "Background",
    }
    return plistlib.dumps(agent).decode()


# ---------------------------------------------------------------- job persistence


def save_job(job: Job, state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = state_dir / f"{job.id}.json.tmp"
    tmp.write_text(json.dumps(job.to_dict()), encoding="utf-8")
    tmp.replace(state_dir / f"{job.id}.json")


def load_job(job_id: str, state_dir: Path) -> dict | None:
    if not JOB_ID_RE.match(job_id):
        return None
    try:
        return json.loads((state_dir / f"{job_id}.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


# ---------------------------------------------------------------- launchd


def activated_socket() -> socket.socket | None:
    """The listening socket launchd created for this agent, or None when not started by launchd."""
    if sys.platform != "darwin":
        return None
    libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    activate = libsystem.launch_activate_socket
    activate.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.POINTER(ctypes.c_int)), ctypes.POINTER(ctypes.c_size_t)]
    activate.restype = ctypes.c_int
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t(0)
    if activate(b"Listeners", ctypes.byref(fds), ctypes.byref(count)) != 0 or count.value == 0:
        return None
    try:
        for i in range(1, count.value):
            os.close(fds[i])
        return socket.socket(fileno=fds[0])
    finally:
        libsystem.free(fds)


# ---------------------------------------------------------------- side effects


def _resolve_skipped_file(planned_path: Path | None, out_dir: Path, mode: str) -> Path | None:
    if planned_path is None:
        return None
    base = planned_path if planned_path.is_absolute() else out_dir / planned_path
    expected_ext = ".m4a" if mode == "audio" else ".mp4"
    for candidate in (base, base.with_suffix(expected_ext)):
        if candidate.exists():
            return candidate
    return None


def _kill_proc(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


@dataclass
class _DownloadState:
    tail: deque[str] = field(default_factory=lambda: deque(maxlen=30))
    errors: deque[str] = field(default_factory=lambda: deque(maxlen=10))
    warnings: deque[str] = field(default_factory=lambda: deque(maxlen=10))
    file_path: Path | None = None
    planned_path: Path | None = None
    meta: dict | None = None
    last_pct: float = 0.0


def _record_progress(line: str, state: _DownloadState, job: Job) -> None:
    pct = parse_progress(line)
    if pct is None:
        return
    if state.last_pct > 0.05 and pct + 0.1 < state.last_pct:
        job.update(part=job.part + 1)
    state.last_pct = pct
    job.update(progress=pct)


def _record_log_line(line: str, state: _DownloadState) -> None:
    state.tail.append(line)
    if line.startswith("ERROR"):
        state.errors.append(line)
    elif line.startswith("WARNING"):
        state.warnings.append(line)


def _consume_ytdlp_line(line: str, state: _DownloadState, job: Job, state_dir: Path) -> None:
    if line.startswith("TSPROG"):
        _record_progress(line, state, job)
    elif line.startswith("TSFILE "):
        state.file_path = Path(line.removeprefix("TSFILE "))
    elif line.startswith("TSPLAN "):
        state.planned_path = Path(line.removeprefix("TSPLAN "))
    elif line.startswith("TSMETA "):
        parsed = json.loads(line.removeprefix("TSMETA "))
        if not isinstance(parsed, dict):
            raise JobError("yt-dlp returned non-object metadata")
        state.meta = parsed
    elif line.startswith(("[Merger]", "[ExtractAudio]", "[Fixup")):
        _update_job_state(job, state_dir, state="processing")
    elif line.startswith("[download] Destination:") and state.last_pct > 0.05:
        job.update(part=job.part + 1)
        state.last_pct = 0.0
    elif line:
        _record_log_line(line, state)


def _update_job_state(job: Job, state_dir: Path, **changes: object) -> None:
    job.update(**changes)
    try:
        save_job(job, state_dir)
    except OSError as exc:
        _log(f"could not save job {job.id}: {exc}")


def run_download(job: Job, config: Config) -> tuple[Path, dict]:
    config.out_dir.mkdir(parents=True, exist_ok=True)
    args = ytdlp_args(job.spec, config.out_dir, config.ytdlp, config.node)
    dl = _DownloadState()
    timed_out = threading.Event()
    _update_job_state(job, config.state_dir, state="downloading", progress=0.0)
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1) as proc:
        timer = threading.Timer(config.download_timeout_s, lambda: (timed_out.set(), _kill_proc(proc)))
        timer.daemon = True
        timer.start()
        try:
            for raw in proc.stdout or ():
                _consume_ytdlp_line(strip_ansi(raw).strip(), dl, job, config.state_dir)
        except json.JSONDecodeError as exc:
            _kill_proc(proc)
            raise JobError(f"yt-dlp returned invalid metadata JSON: {exc}") from exc
        except Exception:
            _kill_proc(proc)
            raise
        finally:
            timer.cancel()
    if timed_out.is_set():
        raise JobError(f"yt-dlp timed out after {config.download_timeout_s}s")
    if proc.returncode == 0 and dl.file_path is None:
        dl.file_path = _resolve_skipped_file(dl.planned_path, config.out_dir, job.spec.mode)
    if proc.returncode == 0 and dl.file_path is not None and not dl.file_path.is_absolute():
        dl.file_path = config.out_dir / dl.file_path
    if proc.returncode != 0 or dl.file_path is None or dl.meta is None:
        error_lines = list(dl.errors) or list(dl.warnings) or list(dl.tail)[-3:]
        raw_msg = " | ".join(error_lines) or f"exit code {proc.returncode}"
        raise JobError(f"yt-dlp failed: {classify_ytdlp_error(raw_msg)}")
    return dl.file_path, dl.meta


def extract_audio(video: Path, workdir: Path, ffmpeg: str = "ffmpeg", timeout: int = FFMPEG_TIMEOUT_S) -> Path:
    workdir.mkdir(parents=True, exist_ok=True)
    target = workdir / f"{video.stem}.m4a"
    base = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(video), "-vn"]
    try:
        proc = subprocess.run(
            [*base, "-c:a", "copy", str(target)],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        if proc.returncode != 0:
            proc = subprocess.run(
                [*base, "-c:a", "aac", "-b:a", "128k", str(target)],
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
    except subprocess.TimeoutExpired as exc:
        raise JobError(f"ffmpeg audio extraction timed out after {timeout}s") from exc
    if proc.returncode != 0 or not target.exists() or target.stat().st_size == 0:
        raise JobError(f"ffmpeg audio extraction failed: {proc.stderr.strip()[-300:] or 'empty output'}")
    return target


def http_json(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: float = 15) -> dict:
    request = urllib.request.Request(url, data=data, headers=headers or {}, method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise JobError(f"TypeWhisper HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise JobError(f"TypeWhisper not reachable at {url}: {exc}") from exc
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JobError(f"TypeWhisper returned invalid JSON from {url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise JobError(f"TypeWhisper returned unexpected JSON type ({type(payload).__name__}) from {url}")
    return payload


def transcribe(audio: Path, spec: JobSpec, config: Config) -> dict:
    size = audio.stat().st_size
    if size > TYPEWHISPER_MAX_BYTES:
        raise JobError(f"audio is {size / 2**20:.0f} MiB; TypeWhisper accepts at most 256 MiB")
    body, content_type = encode_multipart(
        typewhisper_fields(spec), "file", audio.name, audio.read_bytes(), audio_content_type(audio)
    )
    return http_json(
        transcribe_url(config.typewhisper),
        data=body,
        headers={"Content-Type": content_type},
        timeout=TYPEWHISPER_TIMEOUT_S,
    )


def run_job(job: Job, config: Config, tracker: IdleTracker, *, started: bool = False) -> None:
    if not started:
        tracker.job_started()
    try:
        media, meta = run_download(job, config)
        _update_job_state(job, config.state_dir, state="processing", file=str(media), progress=1.0)
        if job.spec.transcribe:
            _update_job_state(job, config.state_dir, state="transcribing", progress=None)
            with tempfile.TemporaryDirectory(prefix="tubescribe-") as tmp:
                audio = (
                    media
                    if job.spec.mode == "audio"
                    else extract_audio(media, Path(tmp), ffmpeg=config.ffmpeg, timeout=config.ffmpeg_timeout_s)
                )
                result = transcribe(audio, job.spec, config)
            transcript = media.with_suffix(".md")
            transcript.write_text(render_markdown(meta, result), encoding="utf-8")
            job.update(transcript=str(transcript))
        job.update(state="done")
    except JobError as exc:
        job.update(state="error", error=str(exc))
        _log(f"job {job.id} failed: {exc}")
    except Exception as exc:
        job.update(state="error", error=f"unexpected error: {exc}")
        _log(f"job {job.id} crashed: {exc!r}")
    finally:
        try:
            save_job(job, config.state_dir)
        except OSError as exc:
            _log(f"could not save job {job.id}: {exc}")
        tracker.job_finished(time.monotonic())


# ---------------------------------------------------------------- HTTP server


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, config: Config, sock: socket.socket | None = None) -> None:
        if sock is None:
            super().__init__(("127.0.0.1", config.port), Handler)
        else:
            super().__init__(sock.getsockname(), Handler, bind_and_activate=False)
            self.socket.close()
            self.socket = sock
        self.config = config
        self.jobs: dict[str, Job] = {}
        self.tracker = IdleTracker(config.idle_s, time.monotonic())


class Handler(BaseHTTPRequestHandler):
    server: Server
    server_version = "tubescribe"

    def log_message(self, fmt: str, *args: object) -> None:
        if os.environ.get("TUBESCRIBE_VERBOSE"):
            super().log_message(fmt, *args)

    def send_json(self, status: int, payload: object) -> None:
        if status >= 400:
            _log(f"{self.command} {urlsplit(self.path).path} -> {int(status)}: {payload}")
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authorised(self) -> bool:
        self.server.tracker.touch(time.monotonic())
        if (
            not host_allowed(self.headers.get("Host"), self.server.config.port)
            or self.headers.get("X-Tubescribe") != "1"
        ):
            self.send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
            return False
        return True

    def do_GET(self) -> None:
        if not self.authorised():
            return
        url = urlsplit(self.path)
        try:
            status, payload = self.route_get(url.path)
        except BadRequest as exc:
            status, payload = HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        except JobError as exc:
            status, payload = HTTPStatus.BAD_GATEWAY, {"error": str(exc)}
        except Exception as exc:
            _log(f"unexpected GET {url.path} error: {exc!r}")
            status, payload = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal server error"}
        self.send_json(status, payload)

    def route_get(self, path: str) -> tuple[int, object]:
        config = self.server.config
        if path == "/health":
            return HTTPStatus.OK, {
                "ok": True,
                "out_dir": str(config.out_dir),
                "node": bool(config.node),
                "ffmpeg": bool(shutil.which(config.ffmpeg)),
                "ytdlp": bool(shutil.which(config.ytdlp)),
            }
        if path == "/models":
            # Proxied because TypeWhisper rejects requests that carry a web page's Origin (Safari adds one).
            return HTTPStatus.OK, {"models": summarize_models(http_json(f"{config.typewhisper}/v1/models"))}
        if path.startswith("/jobs/"):
            job_id = path.removeprefix("/jobs/")
            job = self.server.jobs.get(job_id)
            if job is not None:
                return HTTPStatus.OK, job.to_dict()
            data = load_job(job_id, config.state_dir)
            if data is None:
                return HTTPStatus.NOT_FOUND, {"error": "unknown job"}
            if data.get("state") in ACTIVE_STATES:
                data["state"] = "error"
                data["error"] = "Helper restarted before the job finished (interrupted)."
                try:
                    target = config.state_dir / f"{job_id}.json"
                    tmp = config.state_dir / f"{job_id}.json.tmp"
                    tmp.write_text(json.dumps(data), encoding="utf-8")
                    tmp.replace(target)
                except OSError as exc:
                    _log(f"could not update stale job {job_id}: {exc}")
            return HTTPStatus.OK, data
        return HTTPStatus.NOT_FOUND, {"error": "not found"}

    def do_POST(self) -> None:
        if not self.authorised():
            return
        if urlsplit(self.path).path != "/jobs":
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        try:
            length = parse_content_length(self.headers.get("Content-Length"))
            try:
                body = json.loads(self.rfile.read(length) or b"null")
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BadRequest(f"invalid JSON: {exc}") from exc
            spec = parse_job_request(body)
        except BadRequest as exc:
            self.send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        except Exception as exc:
            _log(f"unexpected POST /jobs error: {exc!r}")
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal server error"})
            return
        job = Job(id=uuid.uuid4().hex, spec=spec)
        self.server.jobs[job.id] = job
        try:
            save_job(job, self.server.config.state_dir)
        except OSError as exc:
            _log(f"could not save new job {job.id}: {exc}")
        self.server.tracker.job_started()
        try:
            threading.Thread(
                target=run_job,
                args=(job, self.server.config, self.server.tracker),
                kwargs={"started": True},
                daemon=True,
            ).start()
        except Exception as exc:
            self.server.tracker.job_finished(time.monotonic())
            job.update(state="error", error=f"failed to start job: {exc}")
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "failed to start job"})
            return
        self.send_json(HTTPStatus.ACCEPTED, {"id": job.id})


def make_server(config: Config, sock: socket.socket | None = None) -> Server:
    return Server(config, sock)


def config_from_env() -> Config:
    ytdlp = os.environ.get("TUBESCRIBE_YTDLP") or shutil.which("yt-dlp") or str(Path.home() / ".local/bin/yt-dlp")
    ffmpeg = os.environ.get("TUBESCRIBE_FFMPEG") or shutil.which("ffmpeg") or "ffmpeg"
    return Config(
        port=int(os.environ.get("TUBESCRIBE_PORT", "8977")),
        out_dir=Path(os.environ.get("TUBESCRIBE_OUT_DIR", Path.home() / "Downloads")).expanduser(),
        typewhisper=os.environ.get("TUBESCRIBE_TYPEWHISPER", "http://127.0.0.1:8978").rstrip("/"),
        ytdlp=ytdlp,
        ffmpeg=ffmpeg,
        node=os.environ.get("TUBESCRIBE_NODE") or shutil.which("node"),
        state_dir=Path.home() / "Library/Caches/tubescribe/jobs",
    )


def plist_path() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{AGENT_LABEL}.plist"


AGENT_SETTINGS = (
    "TUBESCRIBE_PORT",
    "TUBESCRIBE_OUT_DIR",
    "TUBESCRIBE_TYPEWHISPER",
    "TUBESCRIBE_YTDLP",
    "TUBESCRIBE_NODE",
    "TUBESCRIBE_FFMPEG",
    "TUBESCRIBE_VERBOSE",
)


def agent_env(binary_dirs: list[str], environ: Mapping[str, str]) -> dict[str, str]:
    """launchd starts agents with a bare PATH: record the tool folders and the settings given at install time."""
    path = [*dict.fromkeys(binary_dirs), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return {"PATH": os.pathsep.join(path)} | {key: environ[key] for key in AGENT_SETTINGS if environ.get(key)}


def launchctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True, check=False)


def install(config: Config) -> None:
    binaries = {
        "uv": shutil.which("uv"),
        "ffmpeg": config.ffmpeg,
        "node": config.node or shutil.which("node"),
        "yt-dlp": config.ytdlp,
    }
    missing = [name for name, path in binaries.items() if not path or not shutil.which(path)]
    if missing:
        sys.exit(f"[tubescribe] missing required binaries on PATH: {', '.join(missing)}")
    dirs = [str(Path(path).parent) for path in binaries.values() if path]
    env = agent_env(dirs, os.environ)
    # launchd hands its socket only to the process it spawned, so the agent must exec Python directly, not `uv run`.
    found = subprocess.run(
        [binaries["uv"], "python", "find", "--no-project", "3.12"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode != 0:
        sys.exit(f"[tubescribe] uv found no Python 3.12: {found.stderr.strip()}")
    program = [found.stdout.strip(), "-I", str(Path(__file__).resolve())]
    log = Path.home() / "Library/Logs/tubescribe.log"
    target = plist_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_plist(program, config.port, env, log), encoding="utf-8")
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{AGENT_LABEL}")  # fails harmlessly when not loaded yet
    result = launchctl("bootstrap", domain, str(target))
    if result.returncode != 0:
        sys.exit(f"[tubescribe] launchctl bootstrap failed: {result.stderr.strip()}")
    print(f"[tubescribe] installed {target}; starts on demand at http://127.0.0.1:{config.port}, log: {log}")


def uninstall() -> None:
    launchctl("bootout", f"gui/{os.getuid()}/{AGENT_LABEL}")
    plist_path().unlink(missing_ok=True)
    print("[tubescribe] uninstalled")


def serve(config: Config) -> None:
    sock = activated_socket()
    if sock is None:
        sys.exit(
            "[tubescribe] not started by launchd; install the agent once with:\n"
            "  uv run --no-project --python 3.12 helper/tubescribe.py install"
        )
    server = make_server(config, sock)

    def exit_when_idle() -> None:
        while not server.tracker.should_exit(time.monotonic()):
            time.sleep(5)
        server.shutdown()

    threading.Thread(target=exit_when_idle, daemon=True).start()
    _log(
        f"started on demand, out_dir={config.out_dir}, "
        f"ytdlp={bool(shutil.which(config.ytdlp))}, "
        f"ffmpeg={bool(shutil.which(config.ffmpeg))}, "
        f"node={bool(config.node)}"
    )
    try:
        server.serve_forever()
    finally:
        server.server_close()
    _log("idle, exiting")


def main() -> None:
    config = config_from_env()
    command = sys.argv[1] if len(sys.argv) > 1 else "serve"
    if command == "install":
        install(config)
    elif command == "uninstall":
        uninstall()
    elif command == "serve":
        serve(config)
    else:
        sys.exit("usage: tubescribe.py [install|uninstall]")


if __name__ == "__main__":
    main()
