"""Text-to-speech with four local/cloud backends:
- Deepgram (cloud, neural Aura-2 voices, streaming-capable)
- Piper (local, neural ONNX voices, file-based)
- Pocket TTS (local, neural, via a `pocket-tts serve` HTTP server, streaming-capable)
- macOS `say` (local, classic system voices, file-based)

The synthesize chain walks `[cfg.primary_tts, cfg.fallback_tts]` in order
and returns the first backend that produces audio. Each backend
short-circuits gracefully if its prerequisites are missing (no API key,
binary not on PATH, model file missing, etc.) so callers can list any
combination without worrying about install state.
"""
from __future__ import annotations
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable

from scripts.log import get_logger, voice_home

DEEPGRAM_URL = "https://api.deepgram.com/v1/speak"
DEEPGRAM_TIMEOUT_SECONDS = 15
# Size of each read() from the Deepgram response. Small enough that the first
# write to ffplay's stdin happens within ~one TTFB; large enough that we don't
# spin in tight loops over tiny TCP packets.
_STREAM_CHUNK_BYTES = 4096


def _tmp_dir() -> Path:
    d = voice_home() / "tmp"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_env_file_into_os() -> None:
    """If DEEPGRAM_API_KEY isn't already set, read it from ~/.claude/voice/.env."""
    if os.environ.get("DEEPGRAM_API_KEY"):
        return
    env_path = voice_home() / ".env"
    if not env_path.exists():
        return
    try:
        text = env_path.read_text()
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip().strip('"').strip("'")
        # Only set if not already set; never overwrite real env.
        os.environ.setdefault(k.strip(), v)


_load_env_file_into_os()


def _synthesize_deepgram(
    *,
    text: str,
    voice: str,
    api_key: str,
    speech_rate: float,
    max_chars: int,
) -> Path | None:
    """Return path to written mp3 on success, or None on any failure."""
    log = get_logger()
    if not api_key:
        return None

    if len(text) > max_chars:
        log.info("deepgram input %d chars exceeds %d; truncating", len(text), max_chars)
        text = text[:max_chars]

    qs = urllib.parse.urlencode({
        "model": voice,
        "encoding": "mp3",
        "speed": f"{speech_rate:.2f}",
    })
    url = f"{DEEPGRAM_URL}?{qs}"
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": "application/json",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=DEEPGRAM_TIMEOUT_SECONDS) as resp:
            audio = resp.read()
    except urllib.error.HTTPError as e:
        log.warning("deepgram returned %d: %s", e.code, e.reason)
        return None
    except urllib.error.URLError as e:
        log.warning("deepgram network error: %s", e.reason)
        return None
    except Exception as e:
        log.warning("deepgram unexpected error: %s", e)
        return None

    try:
        out = _tmp_dir() / f"{uuid.uuid4().hex}.mp3"
        out.write_bytes(audio)
        return out
    except OSError as e:
        log.warning("deepgram could not write tmp file: %s", e)
        return None


PIPER_TIMEOUT_SECONDS = 30


def _synthesize_piper(
    *, text: str, voice_path: str, speech_rate: float = 1.0,
) -> Path | None:
    """Synthesize `text` via the local Piper TTS binary.

    Piper voice models are an `.onnx` file plus a sibling `.onnx.json`
    config file. `voice_path` points to the `.onnx`. Tilde is expanded
    so `~/piper-voices/...` works.

    Returns a wav path on success. Returns None — and logs why — on:
      - empty `voice_path` (Piper not configured)
      - missing `piper` binary (not installed / not on PATH)
      - missing model file
      - non-zero exit / timeout / unexpected error

    `speech_rate` maps to Piper's `--length-scale` inversely (rate=1.0 →
    length-scale=1.0; rate=2.0 → length-scale=0.5; etc.). Clamped to a
    sane range so a typo doesn't produce silence.
    """
    log = get_logger()
    if not voice_path:
        log.info("piper: piper_voice not configured; skipping")
        return None

    expanded = Path(voice_path).expanduser()
    if not expanded.exists():
        log.warning("piper: voice model not found at %s", expanded)
        return None

    if shutil.which("piper") is None:
        log.warning("piper: `piper` binary not found on PATH")
        return None

    try:
        out = _tmp_dir() / f"{uuid.uuid4().hex}.wav"
    except OSError as e:
        log.warning("piper: could not create tmp dir: %s", e)
        return None

    # Piper's --length-scale is the duration multiplier. To speed up speech
    # we shrink durations, so length_scale = 1 / speech_rate.
    safe_rate = max(0.5, min(speech_rate or 1.0, 2.0))
    length_scale = 1.0 / safe_rate

    try:
        result = subprocess.run(
            [
                "piper",
                "--model", str(expanded),
                "--output_file", str(out),
                "--length-scale", f"{length_scale:.4f}",
            ],
            input=text,
            text=True,
            check=False,
            capture_output=True,
            timeout=PIPER_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            log.warning("piper: rc=%d stderr=%s", result.returncode, result.stderr[:200])
            return None
        if not out.exists() or out.stat().st_size == 0:
            log.warning("piper: returned 0 but produced no audio at %s", out)
            return None
        return out
    except subprocess.TimeoutExpired:
        log.warning("piper: timed out after %ds", PIPER_TIMEOUT_SECONDS)
        return None
    except Exception as e:
        log.warning("piper: unexpected error: %s", e)
        return None


POCKET_TTS_TIMEOUT_SECONDS = 30
POCKET_TTS_HEALTH_TIMEOUT_SECONDS = 1


def _pocket_tts_request(*, text: str, base_url: str, voice: str) -> urllib.request.Request:
    """Build the form POST to `{base_url}/tts` that `pocket-tts serve` expects."""
    fields = {"text": text}
    if voice:
        fields["voice_url"] = voice
    return urllib.request.Request(
        base_url.rstrip("/") + "/tts",
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )


def _pocket_tts_healthy(base_url: str) -> bool:
    """True if `{base_url}/health` answers 200 within a second."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/health",
                                    timeout=POCKET_TTS_HEALTH_TIMEOUT_SECONDS) as resp:
            return getattr(resp, "status", 200) == 200
    except Exception:
        return False


def _synthesize_pocket_tts(*, text: str, base_url: str, voice: str) -> Path | None:
    """Synthesize `text` via a local `pocket-tts serve` HTTP server.

    Kyutai Pocket TTS needs no phonemizer (SentencePiece tokenizer), so
    unlike Piper/Kokoro it pulls in no GPL espeak-ng. Start the server once
    with e.g. `uvx pocket-tts serve`; keeping it resident avoids paying the
    model-load cost on every utterance.

    This is the file-based path, used when `ffplay` is unavailable or as a
    fallback backend. With `ffplay` installed and `pocket_tts` as primary,
    `_stream_pocket_tts_to_ffplay` streams instead.

    POSTs form fields to `{base_url}/tts` and writes the returned WAV.
    Returns None (and logs why) if unconfigured, unreachable, or empty.
    Pocket TTS has no speed control, so `speech_rate` is not applied here; the
    streaming path applies it on playback.
    """
    log = get_logger()
    if not base_url:
        log.info("pocket_tts: pocket_tts_url not configured; skipping")
        return None

    req = _pocket_tts_request(text=text, base_url=base_url, voice=voice)

    try:
        with urllib.request.urlopen(req, timeout=POCKET_TTS_TIMEOUT_SECONDS) as resp:
            audio = resp.read()
    except urllib.error.HTTPError as e:
        log.warning("pocket_tts returned %d: %s", e.code, e.reason)
        return None
    except urllib.error.URLError as e:
        log.warning("pocket_tts unreachable at %s: %s", base_url, e.reason)
        return None
    except Exception as e:
        log.warning("pocket_tts unexpected error: %s", e)
        return None

    if not audio:
        log.warning("pocket_tts returned empty body")
        return None
    try:
        out = _tmp_dir() / f"{uuid.uuid4().hex}.wav"
        out.write_bytes(audio)
    except OSError as e:
        log.warning("pocket_tts could not write tmp file: %s", e)
        return None
    return out


SAY_TIMEOUT_SECONDS = 15


def _synthesize_say(*, text: str, voice_name: str) -> Path | None:
    log = get_logger()
    try:
        out = _tmp_dir() / f"{uuid.uuid4().hex}.aiff"
    except OSError as e:
        log.warning("say could not create tmp dir: %s", e)
        return None
    try:
        result = subprocess.run(
            ["say", "-v", voice_name, "-o", str(out), text],
            check=False,
            capture_output=True,
            timeout=SAY_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            log.warning("say failed: rc=%d stderr=%s", result.returncode, result.stderr[:200])
            return None
        if not out.exists():
            log.warning("say returned 0 but produced no file at %s", out)
            return None
        return out
    except FileNotFoundError:
        log.warning("`say` binary not found on PATH")
        return None
    except subprocess.TimeoutExpired:
        log.warning("say timed out")
        return None
    except Exception as e:
        log.warning("say unexpected error: %s", e)
        return None


_VALID_BACKENDS = ("deepgram", "piper", "pocket_tts", "say")


def _try_backend(backend: str, *, text: str, cfg, api_key: str) -> Path | None:
    """Attempt one synthesis backend. Returns None on any failure (missing
    prerequisites, network error, etc.) so the caller can move on to the
    next backend in the chain."""
    log = get_logger()
    if backend == "deepgram":
        if not api_key:
            log.info("deepgram: no DEEPGRAM_API_KEY set; skipping")
            return None
        return _synthesize_deepgram(
            text=text,
            voice=cfg.voice,
            api_key=api_key,
            speech_rate=cfg.speech_rate,
            max_chars=cfg.max_deepgram_chars,
        )
    if backend == "piper":
        return _synthesize_piper(
            text=text,
            voice_path=cfg.piper_voice,
            speech_rate=cfg.speech_rate,
        )
    if backend == "pocket_tts":
        return _synthesize_pocket_tts(
            text=text,
            base_url=cfg.pocket_tts_url,
            voice=cfg.pocket_tts_voice,
        )
    if backend == "say":
        say_voice = cfg.say_voice_map.get(cfg.voice, "Samantha")
        return _synthesize_say(text=text, voice_name=say_voice)
    log.warning("unknown TTS backend %r; skipping", backend)
    return None


def _backend_chain(cfg) -> list[str]:
    """Build the ordered list of backends to try: primary, then fallback if
    distinct. Unknown backend names are logged and dropped."""
    log = get_logger()
    chain: list[str] = []
    for slot, name in (("primary_tts", cfg.primary_tts),
                        ("fallback_tts", cfg.fallback_tts)):
        if not name:
            continue
        if name not in _VALID_BACKENDS:
            log.warning("config.%s: %r is not a known backend %s; skipping",
                        slot, name, _VALID_BACKENDS)
            continue
        if name not in chain:
            chain.append(name)
    return chain


def synthesize(text: str) -> Path | None:
    """Synthesize `text` to an audio file using the configured TTS chain.

    Walks `[cfg.primary_tts, cfg.fallback_tts]` in order, returning the
    first backend that produces a playable file. Returns None if every
    backend failed. Never raises.
    """
    log = get_logger()
    from scripts.config import load as load_config
    cfg = load_config()
    api_key = os.environ.get("DEEPGRAM_API_KEY", "")

    for backend in _backend_chain(cfg):
        path = _try_backend(backend, text=text, cfg=cfg, api_key=api_key)
        if path is not None:
            return path
        log.info("%s synthesis failed; trying next backend", backend)

    log.warning("all TTS backends failed; speech will be silent")
    return None


_AFPLAY_TIMEOUT_SECONDS = 60


def _stream_deepgram_to_ffplay(
    *,
    text: str,
    voice: str,
    api_key: str,
    speech_rate: float,
    max_chars: int,
    on_player_pid: Callable[[int], None],
) -> bool:
    """Pipe Deepgram TTS bytes directly into ffplay stdin. Blocks until playback ends.

    Returns True on success, False on any setup or transport failure (caller
    should fall back to file-based synth + afplay). Never raises.

    `on_player_pid(pid)` is invoked once with the spawned ffplay's pid so the
    caller can record it for `clear_and_kill`.
    """
    log = get_logger()

    if not api_key:
        return False
    if shutil.which("ffplay") is None:
        log.info("ffplay not on PATH; streaming disabled")
        return False

    if len(text) > max_chars:
        log.info("deepgram-stream input %d chars exceeds %d; truncating",
                 len(text), max_chars)
        text = text[:max_chars]

    qs = urllib.parse.urlencode({
        "model": voice,
        "encoding": "mp3",
        "speed": f"{speech_rate:.2f}",
    })
    url = f"{DEEPGRAM_URL}?{qs}"
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")

    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": "application/json",
        },
    )

    # Spawn ffplay first so we can pipe into it. Flags chosen for low latency:
    #   -nodisp / -autoexit / -loglevel error — quiet, headless, exits on EOF
    #   -fflags nobuffer        — disable input format buffering
    #   -probesize 32           — minimum bytes to detect the stream format
    #   -analyzeduration 0      — don't analyze duration before playback
    # Without these, ffplay buffers ~3-5s of audio before producing sound.
    # bufsize=0 makes Python's stdin a raw stream so each write hits the pipe
    # immediately rather than sitting in a BufferedWriter; we also flush after
    # each write as a belt-and-suspenders defense against buffering anywhere.
    # start_new_session puts ffplay in its own process group so the caller can
    # SIGTERM the group cleanly.
    try:
        player = subprocess.Popen(
            [
                "ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
                "-fflags", "nobuffer",
                "-probesize", "32",
                "-analyzeduration", "0",
                "-i", "pipe:0",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
    except FileNotFoundError:
        log.info("ffplay disappeared between which() and Popen; falling back")
        return False
    except Exception as e:
        log.warning("could not spawn ffplay: %s", e)
        return False

    try:
        on_player_pid(player.pid)
    except Exception as e:
        log.warning("on_player_pid callback raised: %s", e)

    try:
        with urllib.request.urlopen(req, timeout=DEEPGRAM_TIMEOUT_SECONDS) as resp:
            while True:
                chunk = resp.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                try:
                    player.stdin.write(chunk)
                    player.stdin.flush()
                except (BrokenPipeError, OSError) as e:
                    log.warning("ffplay stdin closed mid-stream: %s", e)
                    break
    except urllib.error.HTTPError as e:
        log.warning("deepgram-stream returned %d: %s", e.code, e.reason)
        _kill_quietly(player)
        return False
    except urllib.error.URLError as e:
        log.warning("deepgram-stream network error: %s", e.reason)
        _kill_quietly(player)
        return False
    except Exception as e:
        log.warning("deepgram-stream unexpected error: %s", e)
        _kill_quietly(player)
        return False

    try:
        if player.stdin is not None:
            player.stdin.close()
    except Exception:
        pass

    try:
        player.wait()
    except Exception as e:
        log.warning("ffplay wait failed: %s", e)
        return False

    return True


def _kill_quietly(player) -> None:
    try:
        player.kill()
    except Exception:
        pass
    try:
        player.wait(timeout=2)
    except Exception:
        pass


def _stream_chunks_through_ffplay(
    *,
    get_next_text: Callable[[], "str | None"],
    voice: str,
    api_key: str,
    speech_rate: float,
    max_chars: int,
    on_player_pid: Callable[[int], None],
) -> bool:
    """Pipe several Deepgram TTS chunks into a single ffplay process.

    Pulls chunks via `get_next_text`; each call returns the next text chunk
    or None when there are no more. All chunks share one ffplay stdin, so
    audio plays gaplessly across chunk boundaries (the next chunk's bytes
    arrive while the previous chunk's audio is still draining out of ffplay's
    own buffer).

    Returns True if at least one chunk was successfully streamed; False if
    ffplay couldn't be spawned or no chunks arrived. Never raises.
    """
    if not api_key:
        return False

    def stream_chunk(text: str, player) -> str:
        return _stream_one_chunk_to_player(
            text=text,
            player=player,
            voice=voice,
            api_key=api_key,
            speech_rate=speech_rate,
            max_chars=max_chars,
        )

    return _stream_chunks_to_ffplay(
        get_next_text=get_next_text,
        stream_chunk=stream_chunk,
        on_player_pid=on_player_pid,
    )


# ffplay input flags for low-latency MP3 streaming (Deepgram). See the comment
# in `_stream_deepgram_to_ffplay` for what each flag does.
_FFPLAY_MP3_INPUT_ARGS = ("-fflags", "nobuffer", "-probesize", "32", "-analyzeduration", "0")

# ffplay input flags for Pocket TTS's streamed WAV. No `-fflags nobuffer`: it
# discards the packets read while probing, which for PCM is real audio (2048
# samples, ~85 ms, measured with ffplay 6.1). Forcing `-f wav` skips format
# probing; the small probesize/analyzeduration still keep startup fast.
_FFPLAY_WAV_INPUT_ARGS = ("-f", "wav", "-probesize", "32", "-analyzeduration", "0")

# ffmpeg's `atempo` filter accepts 0.5-2.0 in every release; outside that
# range it would need chaining.
_ATEMPO_MIN, _ATEMPO_MAX = 0.5, 2.0


def _atempo_args(speech_rate: float) -> "tuple[str, ...]":
    """ffplay arguments that change playback speed without changing pitch.

    Pocket TTS has no server-side speed control, so `speech_rate` is applied
    on playback. Empty at rate 1.0 so the default path adds no filter.
    """
    rate = max(_ATEMPO_MIN, min(speech_rate or 1.0, _ATEMPO_MAX))
    if rate == 1.0:
        return ()
    return ("-af", f"atempo={rate:.2f}")


def _stream_chunks_to_ffplay(
    *,
    get_next_text: Callable[[], "str | None"],
    stream_chunk: Callable[[str, "subprocess.Popen"], str],
    on_player_pid: Callable[[int], None],
    input_args: "tuple[str, ...]" = _FFPLAY_MP3_INPUT_ARGS,
) -> bool:
    """Backend-neutral core of `_stream_chunks_through_ffplay`.

    Spawns one ffplay (with `input_args` before `-i pipe:0`) and calls
    `stream_chunk(text, player)` for each chunk. `stream_chunk` writes that
    chunk's audio bytes to `player.stdin` and returns "ok", "skip"
    (recoverable failure; try the next chunk) or "broken_pipe" (ffplay's
    stdin died; stop writing).

    Returns True if at least one chunk streamed. Never raises.
    """
    log = get_logger()

    if shutil.which("ffplay") is None:
        log.info("ffplay not on PATH; streaming disabled")
        return False

    # Peek at the first chunk before spawning ffplay — if there's nothing
    # to play, don't bother starting a player.
    first = get_next_text()
    if first is None:
        return False

    try:
        player = subprocess.Popen(
            [
                "ffplay", "-nodisp", "-autoexit", "-loglevel", "error",
                *input_args,
                "-i", "pipe:0",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            start_new_session=True,
        )
    except FileNotFoundError:
        log.info("ffplay disappeared between which() and Popen; falling back")
        return False
    except Exception as e:
        log.warning("could not spawn ffplay: %s", e)
        return False

    try:
        on_player_pid(player.pid)
    except Exception as e:
        log.warning("on_player_pid callback raised: %s", e)

    text: "str | None" = first
    any_streamed = False
    stdin_alive = True
    while text is not None:
        if stdin_alive:
            ok_chunk = stream_chunk(text, player)
            if ok_chunk == "broken_pipe":
                # ffplay died; we can't push any more bytes. Drain the queue
                # by pulling remaining chunks (so the caller's queue empties)
                # but stop writing.
                stdin_alive = False
            elif ok_chunk == "ok":
                any_streamed = True
            # ok_chunk == "skip" (synthesis failure): try the next chunk.
        text = get_next_text()

    try:
        if player.stdin is not None:
            player.stdin.close()
    except Exception:
        pass

    try:
        player.wait()
    except Exception as e:
        log.warning("ffplay wait failed: %s", e)

    return any_streamed


def _stream_one_chunk_to_player(
    *,
    text: str,
    player,
    voice: str,
    api_key: str,
    speech_rate: float,
    max_chars: int,
) -> str:
    """Stream one Deepgram synthesis into an already-running ffplay's stdin.

    Returns "ok" on success, "skip" on a recoverable Deepgram failure (caller
    should try the next chunk), "broken_pipe" if ffplay's stdin died (caller
    should stop writing).
    """
    log = get_logger()

    if len(text) > max_chars:
        log.info("deepgram-stream input %d chars exceeds %d; truncating",
                 len(text), max_chars)
        text = text[:max_chars]

    qs = urllib.parse.urlencode({
        "model": voice,
        "encoding": "mp3",
        "speed": f"{speech_rate:.2f}",
    })
    url = f"{DEEPGRAM_URL}?{qs}"
    body = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={
            "Authorization": f"Token {api_key}",
            "Content-Type": "application/json",
        },
    )

    pipe_broken = False
    try:
        with urllib.request.urlopen(req, timeout=DEEPGRAM_TIMEOUT_SECONDS) as resp:
            while True:
                chunk = resp.read(_STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                try:
                    player.stdin.write(chunk)
                    player.stdin.flush()
                except (BrokenPipeError, OSError) as e:
                    log.warning("ffplay stdin closed mid-stream: %s", e)
                    pipe_broken = True
                    break
    except urllib.error.HTTPError as e:
        log.warning("deepgram-stream returned %d: %s", e.code, e.reason)
        return "skip"
    except urllib.error.URLError as e:
        log.warning("deepgram-stream network error: %s", e.reason)
        return "skip"
    except Exception as e:
        log.warning("deepgram-stream unexpected error: %s", e)
        return "skip"

    return "broken_pipe" if pipe_broken else "ok"


class _PlayerGone(Exception):
    """ffplay's stdin closed while audio was being written to it."""


def _read_exact(resp, n: int) -> bytes | None:
    """Read exactly `n` bytes from `resp`, or None if it ends first."""
    buf = b""
    while len(buf) < n:
        part = resp.read(n - len(buf))
        if not part:
            return None
        buf += part
    return buf


def _read_wav_header(resp) -> bytes | None:
    """Read a RIFF/WAVE header from the front of `resp`.

    Consumes everything up to and including the `data` chunk's 8-byte
    header, so the next read returns PCM samples. Returns the consumed
    header bytes, or None if the stream is not a well-formed WAV.
    """
    head = _read_exact(resp, 12)
    if head is None or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    header = head
    for _ in range(16):  # bound the walk over chunks before `data`
        chunk_head = _read_exact(resp, 8)
        if chunk_head is None:
            return None
        header += chunk_head
        if chunk_head[:4] == b"data":
            return header
        size = int.from_bytes(chunk_head[4:], "little")
        body = _read_exact(resp, size + (size & 1))  # chunks are word-aligned
        if body is None:
            return None
        header += body
    return None


def _stream_pocket_tts_to_ffplay(
    *,
    get_next_text: Callable[[], "str | None"],
    base_url: str,
    voice: str,
    on_player_pid: Callable[[int], None],
    speech_rate: float = 1.0,
) -> bool:
    """Stream Pocket TTS audio for each chunk into a single ffplay.

    `pocket-tts serve` answers each request with a streamed 16-bit mono WAV
    whose header declares a huge length. ffplay gets the first response's
    header once; for later chunks the header is stripped and only PCM is
    forwarded, so ffplay sees one continuous WAV and plays it gaplessly.

    Checks `{base_url}/health` before taking any chunk, so a stopped server
    leaves every chunk for the file-based fallback. `speech_rate` is applied
    by ffplay's `atempo` filter. Returns True if at least one chunk streamed.
    Never raises.
    """
    log = get_logger()
    if not base_url:
        return False
    if shutil.which("ffplay") is None:
        log.info("ffplay not on PATH; pocket_tts streaming disabled")
        return False
    if not _pocket_tts_healthy(base_url):
        log.info("pocket_tts: no server at %s; streaming disabled", base_url)
        return False

    header_sent = False

    def stream_chunk(text: str, player) -> str:
        nonlocal header_sent

        def put(data: bytes) -> None:
            try:
                player.stdin.write(data)
                player.stdin.flush()
            except (BrokenPipeError, OSError) as e:
                raise _PlayerGone(e) from e

        req = _pocket_tts_request(text=text, base_url=base_url, voice=voice)
        written = 0
        try:
            with urllib.request.urlopen(req, timeout=POCKET_TTS_TIMEOUT_SECONDS) as resp:
                header = _read_wav_header(resp)
                if header is None:
                    log.warning("pocket_tts-stream: response is not a WAV stream")
                    return "skip"
                if not header_sent:
                    put(header)
                    header_sent = True
                while True:
                    data = resp.read(_STREAM_CHUNK_BYTES)
                    if not data:
                        break
                    put(data)
                    written += len(data)
            status = "ok" if written else "skip"
        except _PlayerGone as e:
            log.warning("ffplay stdin closed mid-stream: %s", e)
            return "broken_pipe"
        except urllib.error.HTTPError as e:
            log.warning("pocket_tts-stream returned %d: %s", e.code, e.reason)
            status = "skip"
        except urllib.error.URLError as e:
            log.warning("pocket_tts-stream unreachable: %s", e.reason)
            status = "skip"
        except Exception as e:
            log.warning("pocket_tts-stream error: %s", e)
            status = "skip"

        if written % 2:
            # A stream cut mid-sample would shift every later sample by one
            # byte and turn the rest of the reply into noise. Pad it out.
            try:
                put(b"\x00")
            except _PlayerGone:
                return "broken_pipe"
        return status

    return _stream_chunks_to_ffplay(
        get_next_text=get_next_text,
        stream_chunk=stream_chunk,
        on_player_pid=on_player_pid,
        input_args=_FFPLAY_WAV_INPUT_ARGS + _atempo_args(speech_rate),
    )


def synthesize_and_play_session(
    get_next_text: Callable[[], "str | None"],
    *,
    on_player_pid: Callable[[int], None],
) -> bool:
    """Stream multiple text chunks through one ffplay process for gapless playback.

    Tries the streaming path first. If ffplay/streaming is unavailable, falls
    back to per-chunk file-based playback (slower, but at least audible).
    """
    log = get_logger()
    from scripts.config import load as load_config
    cfg = load_config()
    api_key = os.environ.get("DEEPGRAM_API_KEY", "")

    # Streaming path: one ffplay for all chunks.
    if cfg.primary_tts == "deepgram" and api_key:
        # We need to peek-and-replay if streaming bails before consuming any
        # chunks. Use a small lookahead buffer.
        first_holder: list["str | None"] = []
        called = {"n": 0}

        def peek_get_next() -> "str | None":
            if first_holder:
                return first_holder.pop(0)
            return get_next_text()

        ok = _stream_chunks_through_ffplay(
            get_next_text=peek_get_next,
            voice=cfg.voice,
            api_key=api_key,
            speech_rate=cfg.speech_rate,
            max_chars=cfg.max_deepgram_chars,
            on_player_pid=on_player_pid,
        )
        if ok:
            return True
        log.info("streaming TTS unavailable; falling back per-chunk")
    elif cfg.primary_tts == "pocket_tts":
        if _stream_pocket_tts_to_ffplay(
            get_next_text=get_next_text,
            base_url=cfg.pocket_tts_url,
            voice=cfg.pocket_tts_voice,
            on_player_pid=on_player_pid,
            speech_rate=cfg.speech_rate,
        ):
            return True
        log.info("pocket_tts streaming unavailable; falling back per-chunk")

    # Fallback: pull chunks one by one and play each via the file-based chain.
    any_played = False
    while True:
        text = get_next_text()
        if text is None:
            return any_played
        if synthesize_and_play(text, on_player_pid=on_player_pid):
            any_played = True


def synthesize_and_play(
    text: str,
    *,
    on_player_pid: Callable[[int], None],
) -> bool:
    """Synthesize `text` and play it. Blocks until audio finishes.

    Tries (in order):
      1. Streaming into ffplay (low time-to-first-audio): Deepgram when
         primary_tts is "deepgram" and a key is configured, or Pocket TTS
         when primary_tts is "pocket_tts" and its server answers.
      2. The file-based backend chain from `synthesize()` (deepgram, piper,
         pocket_tts or say depending on primary/fallback config) → afplay.

    Returns True if anything actually played, False otherwise. Never raises.
    `on_player_pid(pid)` is called whenever a playback subprocess is spawned,
    so the caller can record it for `clear_and_kill`.
    """
    log = get_logger()
    from scripts.config import load as load_config
    cfg = load_config()
    api_key = os.environ.get("DEEPGRAM_API_KEY", "")

    # Path 1: streaming Deepgram → ffplay (low TTFB).
    if cfg.primary_tts == "deepgram" and api_key:
        ok = _stream_deepgram_to_ffplay(
            text=text,
            voice=cfg.voice,
            api_key=api_key,
            speech_rate=cfg.speech_rate,
            max_chars=cfg.max_deepgram_chars,
            on_player_pid=on_player_pid,
        )
        if ok:
            return True
        log.info("streaming TTS unavailable; falling back to file-based synth")
    elif cfg.primary_tts == "pocket_tts":
        remaining = [text]
        if _stream_pocket_tts_to_ffplay(
            get_next_text=lambda: remaining.pop() if remaining else None,
            base_url=cfg.pocket_tts_url,
            voice=cfg.pocket_tts_voice,
            on_player_pid=on_player_pid,
            speech_rate=cfg.speech_rate,
        ):
            return True
        log.info("pocket_tts streaming unavailable; falling back to file-based synth")

    # Path 2: file-based chain (deepgram → piper → pocket_tts → say, per cfg).
    path = synthesize(text)
    if path is None:
        return False

    return _play_file_with_afplay(path, on_player_pid=on_player_pid)


def _play_file_with_afplay(
    path: Path,
    *,
    on_player_pid: Callable[[int], None],
) -> bool:
    """Block on `afplay path`. Returns True if afplay exited 0."""
    log = get_logger()
    try:
        proc = subprocess.Popen(
            ["afplay", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        log.warning("afplay missing; cannot play %s", path)
        return False
    except Exception as e:
        log.warning("afplay spawn failed: %s", e)
        return False

    try:
        on_player_pid(proc.pid)
    except Exception as e:
        log.warning("on_player_pid callback raised: %s", e)

    try:
        rc = proc.wait(timeout=_AFPLAY_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        log.warning("afplay timed out on %s", path)
        _kill_quietly(proc)
        return False
    except Exception as e:
        log.warning("afplay wait error on %s: %s", path, e)
        return False
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass
    return rc == 0
