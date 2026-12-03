"""Pocket TTS → ffplay streaming."""
import io
import shutil
import subprocess
import threading
import urllib.error
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

RATE = 24000


class _Unseekable(io.RawIOBase):
    """Write-only sink without tell()/seek(), like an HTTP response body."""

    def __init__(self):
        self.buf = bytearray()

    def writable(self):
        return True

    def write(self, b):
        self.buf += b
        return len(b)


def make_stream_wav(pcm: bytes) -> bytes:
    """A WAV as `pocket-tts serve` streams it: Python's wave module on an
    unseekable sink with a placeholder length of 1e9 frames."""
    sink = _Unseekable()
    w = wave.open(sink, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(RATE)
    w.setnframes(1_000_000_000)
    w.writeframesraw(pcm)
    # The header keeps the placeholder length, as Pocket's stream does; stop
    # close() from trying to seek back and patch it.
    w._datawritten = w._datalength
    w.close()
    return bytes(sink.buf)


class _TrickleResponse:
    """HTTP response whose read() returns at most `step` bytes at a time."""

    def __init__(self, body: bytes, step: int = 7):
        self._body = body
        self._pos = 0
        self._step = step

    def read(self, n=-1):
        n = len(self._body) if n is None or n < 0 else n
        n = min(n, self._step)
        out = self._body[self._pos:self._pos + n]
        self._pos += len(out)
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakePlayer:
    pid = 4242

    def __init__(self, fail_after: int | None = None):
        self.written = bytearray()
        self._fail_after = fail_after
        self.stdin = self

    def write(self, b):
        if self._fail_after is not None and len(self.written) + len(b) > self._fail_after:
            raise BrokenPipeError("ffplay gone")
        self.written += b

    def flush(self):
        pass

    def close(self):
        pass

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def _chunks(*texts):
    items = list(texts)
    calls = {"n": 0}

    def get_next():
        calls["n"] += 1
        return items.pop(0) if items else None
    return get_next, calls


@pytest.fixture
def stream_env(voice_home, monkeypatch):
    from scripts import tts

    player = _FakePlayer()
    spawned = []
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffplay")
    monkeypatch.setattr(tts.subprocess, "Popen",
                        lambda *a, **kw: spawned.append(a) or player)
    monkeypatch.setattr(tts, "_pocket_tts_healthy", lambda url: True)
    return tts, player, spawned


# ---------- WAV header parsing ----------

def test_read_wav_header_parses_pocket_style_stream(voice_home):
    from scripts import tts

    pcm = bytes(range(200))
    resp = _TrickleResponse(make_stream_wav(pcm))
    header = tts._read_wav_header(resp)
    assert header is not None and len(header) == 44
    assert header[36:40] == b"data"
    assert resp.read(1000) + resp.read(1000) == pcm[:7] + pcm[7:14]  # trickles 7 at a time


def test_read_wav_header_skips_chunks_before_data(voice_home):
    from scripts import tts

    wav = make_stream_wav(b"\x01\x02")
    odd_list = b"LIST" + (3).to_bytes(4, "little") + b"abc" + b"\x00"  # word-aligned pad
    wav = wav[:36] + odd_list + wav[36:]
    resp = _TrickleResponse(wav)
    header = tts._read_wav_header(resp)
    assert header is not None and header.endswith(wav[36 + len(odd_list):44 + len(odd_list)])
    assert resp.read(10) == b"\x01\x02"


@pytest.mark.parametrize("body", [b"", b"ID3 not a wav at all", b"RIFF\x00\x00\x00\x00WAVEfmt "])
def test_read_wav_header_rejects_bad_input(voice_home, body):
    from scripts import tts
    assert tts._read_wav_header(_TrickleResponse(body)) is None


# ---------- streaming relay ----------

def test_two_chunks_share_one_player_and_one_header(stream_env, monkeypatch):
    tts, player, spawned = stream_env
    pcm = {"one": b"\x01\x00" * 50, "two": b"\x02\x00" * 30}
    sent = []

    def fake_urlopen(req, timeout):
        text = dict(p.split("=") for p in req.data.decode().split("&"))["text"]
        sent.append(text)
        return _TrickleResponse(make_stream_wav(pcm[text]))

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    get_next, _ = _chunks("one", "two")
    pids = []
    ok = tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://localhost:8000",
        voice="", on_player_pid=pids.append)

    assert ok is True
    assert sent == ["one", "two"]
    assert len(spawned) == 1 and pids == [player.pid]
    header = make_stream_wav(b"")
    assert bytes(player.written) == header + pcm["one"] + pcm["two"]


def test_pocket_ffplay_omits_nobuffer(stream_env, monkeypatch):
    """`-fflags nobuffer` drops the PCM read while probing; Pocket must not use it."""
    tts, _, spawned = stream_env
    monkeypatch.setattr(tts.urllib.request, "urlopen",
                        lambda req, timeout: _TrickleResponse(make_stream_wav(b"\x00\x00")))
    get_next, _ = _chunks("one")
    tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    argv = spawned[0][0]
    assert "nobuffer" not in argv
    assert argv[argv.index("-f") + 1] == "wav"


def test_header_comes_from_first_successful_chunk(stream_env, monkeypatch):
    tts, player, _ = stream_env
    responses = [
        urllib.error.HTTPError("http://x/tts", 500, "boom", {}, None),
        _TrickleResponse(make_stream_wav(b"\x05\x00" * 4)),
    ]

    def fake_urlopen(req, timeout):
        r = responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    get_next, _ = _chunks("bad", "good")
    assert tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    assert bytes(player.written) == make_stream_wav(b"\x05\x00" * 4)


def test_stream_cut_mid_sample_is_padded(stream_env, monkeypatch):
    tts, player, _ = stream_env

    class _Cut(_TrickleResponse):
        def read(self, n=-1):
            out = super().read(n)
            if not out and self._pos >= len(self._body):
                raise ConnectionResetError("server died")
            return out

    wav_one = make_stream_wav(b"\x01\x00\x01")  # odd: cut inside a sample
    bodies = [_Cut(wav_one), _TrickleResponse(make_stream_wav(b"\x02\x00"))]
    monkeypatch.setattr(tts.urllib.request, "urlopen", lambda req, timeout: bodies.pop(0))
    get_next, _ = _chunks("one", "two")
    tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)

    pcm = bytes(player.written[44:])
    assert pcm == b"\x01\x00\x01\x00" + b"\x02\x00"
    assert len(pcm) % 2 == 0


def test_broken_pipe_stops_writing_but_drains_queue(voice_home, monkeypatch):
    from scripts import tts

    player = _FakePlayer(fail_after=60)
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffplay")
    monkeypatch.setattr(tts.subprocess, "Popen", lambda *a, **kw: player)
    monkeypatch.setattr(tts, "_pocket_tts_healthy", lambda url: True)
    opened = []

    def fake_urlopen(req, timeout):
        opened.append(req)
        return _TrickleResponse(make_stream_wav(b"\x00" * 100))

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    get_next, calls = _chunks("one", "two", "three")
    tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    assert len(opened) == 1      # no requests after ffplay died
    assert calls["n"] == 4       # but every chunk was taken off the queue


def test_server_down_takes_no_chunks(voice_home, monkeypatch):
    from scripts import tts

    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/ffplay")
    monkeypatch.setattr(tts, "_pocket_tts_healthy", lambda url: False)
    get_next, calls = _chunks("one")
    assert not tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    assert calls["n"] == 0


def test_no_ffplay_takes_no_chunks(voice_home, monkeypatch):
    from scripts import tts

    monkeypatch.setattr(tts.shutil, "which", lambda name: None)
    get_next, calls = _chunks("one")
    assert not tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    assert calls["n"] == 0


def test_health_check(voice_home, monkeypatch):
    from scripts import tts

    class _Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(tts.urllib.request, "urlopen", lambda url, timeout: _Resp())
    assert tts._pocket_tts_healthy("http://x/")

    def refuse(url, timeout):
        raise urllib.error.URLError("refused")
    monkeypatch.setattr(tts.urllib.request, "urlopen", refuse)
    assert not tts._pocket_tts_healthy("http://x")


# ---------- routing ----------

def test_session_routes_pocket_to_streaming(voice_home, monkeypatch, write_config):
    from scripts import tts

    write_config({"enabled": True, "primary_tts": "pocket_tts", "pocket_tts_voice": "alba",
                  "speech_rate": 1.4})
    seen = {}

    def fake_stream(*, get_next_text, base_url, voice, on_player_pid, speech_rate):
        seen["texts"] = [get_next_text(), get_next_text(), get_next_text()]
        seen["voice"] = voice
        seen["rate"] = speech_rate
        return True

    monkeypatch.setattr(tts, "_stream_pocket_tts_to_ffplay", fake_stream)
    get_next, _ = _chunks("one", "two")
    assert tts.synthesize_and_play_session(get_next, on_player_pid=lambda p: None)
    assert seen == {"texts": ["one", "two", None], "voice": "alba", "rate": 1.4}


def test_session_falls_back_to_files_when_streaming_unavailable(
        voice_home, monkeypatch, write_config, tmp_path):
    from scripts import tts

    write_config({"enabled": True, "primary_tts": "pocket_tts", "fallback_tts": "say"})
    monkeypatch.setattr(tts, "_stream_pocket_tts_to_ffplay", lambda **kw: False)
    synthesized, played = [], []

    def fake_pocket(*, text, base_url, voice):
        synthesized.append(text)
        p = tmp_path / f"{len(synthesized)}.wav"
        p.write_bytes(b"RIFF")
        return p

    monkeypatch.setattr(tts, "_synthesize_pocket_tts", fake_pocket)
    monkeypatch.setattr(tts, "_play_file_with_afplay",
                        lambda path, on_player_pid: played.append(path) or True)
    get_next, _ = _chunks("one", "two")
    assert tts.synthesize_and_play_session(get_next, on_player_pid=lambda p: None)
    assert synthesized == ["one", "two"] and len(played) == 2


def test_single_text_routes_pocket_to_streaming(voice_home, monkeypatch, write_config):
    from scripts import tts

    write_config({"enabled": True, "primary_tts": "pocket_tts"})
    got = []

    def fake_stream(*, get_next_text, base_url, voice, on_player_pid, speech_rate):
        got.extend([get_next_text(), get_next_text()])
        return True

    monkeypatch.setattr(tts, "_stream_pocket_tts_to_ffplay", fake_stream)
    assert tts.synthesize_and_play("hello", on_player_pid=lambda p: None)
    assert got == ["hello", None]


# ---------- integration: real HTTP server and real ffmpeg demuxer ----------

@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_relayed_stream_decodes_to_exact_pcm(voice_home, monkeypatch, tmp_path):
    """Serve Pocket-style chunked WAV over real HTTP, relay it, and decode the
    relay with ffmpeg using ffplay's exact input flags. The decoded samples
    must equal the concatenated PCM: no header bytes leak into the audio."""
    from scripts import tts

    pcm = {"one": bytes(range(256)) * 40, "two": bytes(reversed(range(256))) * 30}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            body = b'{"status":"healthy"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            form = self.rfile.read(int(self.headers["Content-Length"])).decode()
            text = dict(p.split("=") for p in form.split("&"))["text"]
            body = make_stream_wav(pcm[text])
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(0, len(body), 1000):
                part = body[i:i + 1000]
                self.wfile.write(b"%x\r\n%s\r\n" % (len(part), part))
            self.wfile.write(b"0\r\n\r\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    out = tmp_path / "decoded.raw"
    real_popen = subprocess.Popen

    def ffmpeg_instead_of_ffplay(args, **kw):
        assert args[0] == "ffplay"
        i = args.index("-i")
        input_flags = [a for a in args[1:i] if a not in ("-nodisp", "-autoexit")]
        return real_popen(["ffmpeg", *input_flags, "-i", "pipe:0",
                           "-f", "s16le", "-y", str(out)], **kw)

    monkeypatch.setattr(tts.subprocess, "Popen", ffmpeg_instead_of_ffplay)
    try:
        get_next, _ = _chunks("one", "two")
        ok = tts._stream_pocket_tts_to_ffplay(
            get_next_text=get_next, base_url=f"http://127.0.0.1:{server.server_port}",
            voice="", on_player_pid=lambda p: None)
    finally:
        server.shutdown()

    assert ok is True
    assert out.read_bytes() == pcm["one"] + pcm["two"]


# ---------- playback speed ----------

@pytest.mark.parametrize("rate, expected", [
    (1.0, ()),
    (1.25, ("-af", "atempo=1.25")),
    (3.0, ("-af", "atempo=2.00")),
    (0.1, ("-af", "atempo=0.50")),
])
def test_atempo_args(voice_home, rate, expected):
    from scripts import tts
    assert tts._atempo_args(rate) == expected


def test_pocket_ffplay_applies_speech_rate(stream_env, monkeypatch):
    tts, _, spawned = stream_env
    monkeypatch.setattr(tts.urllib.request, "urlopen",
                        lambda req, timeout: _TrickleResponse(make_stream_wav(b"\x00\x00")))
    get_next, _ = _chunks("one")
    tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="",
        on_player_pid=lambda p: None, speech_rate=1.5)
    argv = spawned[0][0]
    assert argv[argv.index("-af") + 1] == "atempo=1.50"
    assert argv.index("-af") < argv.index("-i")


def test_pocket_ffplay_default_rate_has_no_filter(stream_env, monkeypatch):
    tts, _, spawned = stream_env
    monkeypatch.setattr(tts.urllib.request, "urlopen",
                        lambda req, timeout: _TrickleResponse(make_stream_wav(b"\x00\x00")))
    get_next, _ = _chunks("one")
    tts._stream_pocket_tts_to_ffplay(
        get_next_text=get_next, base_url="http://x", voice="", on_player_pid=lambda p: None)
    assert "-af" not in spawned[0][0]
