import urllib.error
import urllib.parse

import pytest


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_pocket_tts_posts_form_and_writes_wav(voice_home, monkeypatch):
    from scripts import tts

    captured = {}

    def fake_urlopen(req, timeout):
        captured["url"] = req.full_url
        captured["body"] = urllib.parse.parse_qs(req.data.decode())
        captured["ctype"] = req.get_header("Content-type")
        return _FakeResponse(b"RIFF....WAVEfake")

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)

    path = tts._synthesize_pocket_tts(
        text="hello world", base_url="http://localhost:8000/", voice="alba",
    )
    assert path is not None and path.exists() and path.suffix == ".wav"
    assert path.read_bytes().startswith(b"RIFF")
    assert captured["url"] == "http://localhost:8000/tts"
    assert captured["body"] == {"text": ["hello world"], "voice_url": ["alba"]}
    assert captured["ctype"] == "application/x-www-form-urlencoded"


def test_pocket_tts_omits_voice_when_unset(voice_home, monkeypatch):
    from scripts import tts

    captured = {}

    def fake_urlopen(req, timeout):
        captured["body"] = urllib.parse.parse_qs(req.data.decode())
        return _FakeResponse(b"RIFF")

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    assert tts._synthesize_pocket_tts(text="hi", base_url="http://x", voice="") is not None
    assert "voice_url" not in captured["body"]


@pytest.mark.parametrize("exc", [
    urllib.error.URLError("connection refused"),
    urllib.error.HTTPError("http://x/tts", 500, "boom", {}, None),
])
def test_pocket_tts_returns_none_on_error(voice_home, monkeypatch, exc):
    from scripts import tts

    def fake_urlopen(req, timeout):
        raise exc

    monkeypatch.setattr(tts.urllib.request, "urlopen", fake_urlopen)
    assert tts._synthesize_pocket_tts(text="hi", base_url="http://x", voice="") is None


def test_pocket_tts_skips_when_unconfigured(voice_home):
    from scripts import tts
    assert tts._synthesize_pocket_tts(text="hi", base_url="", voice="") is None


def test_pocket_tts_is_a_valid_chain_backend():
    from scripts import tts
    from scripts.config import Config

    cfg = Config(primary_tts="pocket_tts", fallback_tts="say")
    assert tts._backend_chain(cfg) == ["pocket_tts", "say"]
