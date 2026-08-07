"""Tests for :mod:`veyviz_agent.speech`.

Not one of these opens a socket, and that is a structural fact rather than a
discipline: :class:`~veyviz_agent.speech.SarvamProvider` builds a
:class:`~veyviz_agent.speech.Request` and hands it to an injected transport, so
a test can assert on the URL, the auth header and the base64 envelope -- which
is where the vendor-integration bugs actually live -- without a network.

``test_speech_makes_no_network_call`` reads the module's own AST to prove the
file could not dial out even if a test wanted it to, and
``test_no_transport_means_unavailable_not_slow`` covers the case that matters on
a real site: the uplink is down, and the answer has to be an immediate "voice is
not available" rather than a request thread parked for thirty seconds.
"""

from __future__ import annotations

import ast
import base64
import inspect
import json
from datetime import datetime, timedelta
from typing import Any, Dict, List

import pytest

from veyviz_agent import speech as speech_module
from veyviz_agent.clock import IST
from veyviz_agent.speech import (
    ENGLISH_INDIA,
    MALAYALAM,
    SARVAM_ASR_MODEL,
    SARVAM_ASR_URL,
    SARVAM_KEY_HEADER,
    SARVAM_TTS_URL,
    FakeProvider,
    Request,
    Response,
    SarvamProvider,
    Speech,
    SpeechDesk,
    SpeechError,
    SpeechUnavailable,
    Transcript,
    pcm_of,
    wav_bytes,
)

#: A fixed instant. Nothing in speech.py reads a clock, so every timestamp in
#: these tests is one the test chose.
AT = datetime(2025, 6, 10, 20, 15, tzinfo=IST)

#: "Switch the bedroom fan on" -- the sentence the voice flow exists for.
MALAYALAM_SENTENCE = "ബെഡ്റൂം ഫാൻ ഓൺ ചെയ്യണം"


# --------------------------------------------------------------- transports


class RecordingTransport:
    """A transport that answers from a script and remembers what it was asked."""

    def __init__(self, *responses: Response) -> None:
        self.responses: List[Response] = list(responses)
        self.sent: List[Request] = []

    def send(self, request: Request) -> Response:
        self.sent.append(request)
        if not self.responses:
            raise AssertionError("the provider sent more requests than expected")
        return self.responses.pop(0)


class ExplodingTransport:
    """Fails if it is ever used. Proves a code path never reaches the network."""

    def send(self, request: Request) -> Response:  # pragma: no cover - must not run
        raise AssertionError(f"a test tried to reach {request.url}")


def _asr_response(transcript: str, **extra: Any) -> Response:
    payload: Dict[str, Any] = {"transcript": transcript, "language_code": MALAYALAM}
    payload.update(extra)
    return Response(status=200, body=json.dumps(payload).encode("utf-8"))


def _tts_response(audio: bytes) -> Response:
    payload = {"audios": [base64.b64encode(audio).decode("ascii")]}
    return Response(status=200, body=json.dumps(payload).encode("utf-8"))


# ------------------------------------------------------------------ the AST


def test_speech_makes_no_network_call() -> None:
    """No HTTP client is importable from this file, so no test can accidentally use one.

    The transport is injected precisely so that the socket lives at the edge of
    the system, in ``api.py`` and ``cloud.py``, where the queueing and back-off
    policy already exists. A provider that opened its own connection would put
    a vendor's latency inside the hub's request path.
    """
    tree = ast.parse(inspect.getsource(speech_module))
    forbidden = {
        "socket",
        "http",
        "urllib",
        "requests",
        "httpx",
        "aiohttp",
        "ssl",
        "asyncio",
        "subprocess",
        "sim",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [(node.module or "").split(".")[0]]
        else:
            continue
        for name in names:
            assert name not in forbidden, f"speech.py imports {name}"


def test_speech_never_reads_wall_time() -> None:
    """A transcript is stamped with a time the caller supplies, or with none."""
    tree = ast.parse(inspect.getsource(speech_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"now", "utcnow", "today", "sleep", "monotonic"}, (
                f"speech.py calls {node.func.attr}() at line {node.lineno}"
            )


def test_speech_never_actuates() -> None:
    """Hearing a sentence must not be able to switch anything on its own."""
    tree = ast.parse(inspect.getsource(speech_module))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {
                "command",
                "send_command",
                "switch_command",
                "execute_service",
            }, f"speech.py calls {node.func.attr}()"


# ------------------------------------------------------------------- audio


def test_wav_round_trip() -> None:
    """The fake returns real WAV bytes, so a caller that parses them is exercised."""
    samples = tuple(range(-100, 100))
    decoded, rate = pcm_of(wav_bytes(samples, 16000))
    assert decoded == samples
    assert rate == 16000


def test_a_format_we_did_not_expect_is_refused() -> None:
    """Resampling a guess is how a hub sends a vendor twelve seconds of noise."""
    with pytest.raises(SpeechError, match="not a WAV"):
        pcm_of(b"this is not audio")
    stereo = wav_bytes([0, 0, 0, 0], 16000, channels=2)
    with pytest.raises(SpeechError, match="mono 16-bit"):
        pcm_of(stereo)


# --------------------------------------------------------------- the vendor


def test_sarvam_asr_request_is_shaped_the_way_the_vendor_wants() -> None:
    """URL, pinned model, language code, and the audio as base64 JSON.

    This is the part of a vendor integration that breaks, and it is testable
    without a network exactly because the request is a value rather than a side
    effect.
    """
    audio = wav_bytes([1, 2, 3], 16000)
    provider = SarvamProvider("secret-key", transport=ExplodingTransport())
    request = provider.asr_request(audio, language=MALAYALAM)

    assert request.method == "POST"
    assert request.url == SARVAM_ASR_URL
    assert request.headers[SARVAM_KEY_HEADER] == "secret-key"
    body = json.loads(request.body.decode("utf-8"))
    assert body["model"] == SARVAM_ASR_MODEL
    assert body["language_code"] == MALAYALAM
    assert base64.b64decode(body["audio"]) == audio


def test_the_api_key_never_appears_in_a_log_line() -> None:
    """Support bundles get shared. Keys in them do not get un-shared."""
    provider = SarvamProvider("secret-key", transport=ExplodingTransport())
    redacted = provider.asr_request(b"", language=MALAYALAM).redacted()
    assert redacted["headers"][SARVAM_KEY_HEADER] == "<redacted>"
    assert "secret-key" not in json.dumps(redacted)


def test_sarvam_transcribes() -> None:
    transport = RecordingTransport(_asr_response(MALAYALAM_SENTENCE, confidence=0.91))
    provider = SarvamProvider("k", transport=transport)
    transcript = provider.transcribe(wav_bytes([0] * 16, 16000), at=AT)

    assert transcript.text == MALAYALAM_SENTENCE
    assert transcript.heard
    assert transcript.language == MALAYALAM
    assert transcript.confidence == pytest.approx(0.91)
    assert transcript.at == AT
    assert len(transport.sent) == 1


def test_an_unrecognised_utterance_comes_back_empty_with_a_reason() -> None:
    """Not a best guess. The next thing that happens to this text is a proposal.

    Rule 5 applies to words as much as to numbers: an invented sentence here
    becomes an automation nobody asked for, drafted from something nobody said.
    """
    provider = SarvamProvider("k", transport=RecordingTransport(_asr_response("")))
    transcript = provider.transcribe(b"", at=AT)
    assert not transcript.heard
    assert transcript.text == ""
    assert transcript.reason


def test_sarvam_synthesises() -> None:
    audio = wav_bytes([5, 6, 7], 16000)
    transport = RecordingTransport(_tts_response(audio))
    provider = SarvamProvider("k", transport=transport)
    speech = provider.synthesise("ശരി", language=MALAYALAM)

    assert speech.audio == audio
    assert speech.text == "ശരി"
    assert transport.sent[0].url == SARVAM_TTS_URL
    body = json.loads(transport.sent[0].body.decode("utf-8"))
    assert body["target_language_code"] == MALAYALAM
    assert body["inputs"] == ["ശരി"]


def test_a_refusal_from_the_service_is_unavailable_not_a_crash() -> None:
    """429 and 503 are "try again later", not "the audio was bad"."""
    provider = SarvamProvider(
        "k", transport=RecordingTransport(Response(status=429, body=b"slow down"))
    )
    with pytest.raises(SpeechUnavailable, match="429"):
        provider.transcribe(b"")


def test_an_unreadable_body_is_a_speech_error() -> None:
    """Distinct from unavailable: retrying will not fix a malformed response."""
    provider = SarvamProvider(
        "k", transport=RecordingTransport(Response(status=200, body=b"<html>"))
    )
    with pytest.raises(SpeechError, match="unreadable"):
        provider.transcribe(b"")


def test_no_transport_means_unavailable_not_slow() -> None:
    """A hub with no uplink answers immediately, and says what still works.

    "I cannot hear you right now, every switch still works" is a support call
    that ends. A thirty-second hang is one that does not.
    """
    provider = SarvamProvider("k", transport=None)
    with pytest.raises(SpeechUnavailable) as raised:
        provider.transcribe(b"")
    assert "still works" in str(raised.value)


def test_no_api_key_is_refused_before_anything_is_sent() -> None:
    transport = ExplodingTransport()
    provider = SarvamProvider("", transport=transport)
    with pytest.raises(SpeechUnavailable, match="API key"):
        provider.synthesise("hello")


# --------------------------------------------------------------- the fake


def test_the_fake_provider_is_deterministic() -> None:
    """Same audio, same sentence, every time, with no vendor account."""
    audio = wav_bytes([1] * 32, 16000)
    provider = FakeProvider({audio: MALAYALAM_SENTENCE})
    first = provider.transcribe(audio, at=AT)
    second = provider.transcribe(audio, at=AT)
    assert first == second
    assert first.text == MALAYALAM_SENTENCE
    assert provider.transcribed == [audio, audio]


def test_the_fake_does_not_pretend_to_hear_things() -> None:
    """A fake that always heard something would leave every failure path untested."""
    provider = FakeProvider()
    transcript = provider.transcribe(b"unscripted", at=AT)
    assert not transcript.heard
    assert transcript.reason


def test_the_fake_returns_real_audio() -> None:
    """Real WAV bytes, so a caller that parses a header is exercised not humoured."""
    provider = FakeProvider()
    speech = provider.synthesise("ഒരു നിമിഷം")
    samples, rate = pcm_of(speech.audio)
    assert rate == 16000 and len(samples) > 0
    assert speech.provider == "fake"
    assert provider.spoken == ["ഒരു നിമിഷം"]


def test_a_longer_answer_is_longer_audio() -> None:
    provider = FakeProvider()
    short = provider.synthesise("ശരി")
    long = provider.synthesise("ശരി " * 40)
    assert len(long) > len(short)


# ---------------------------------------------------------------- the desk


def test_the_desk_defaults_to_malayalam() -> None:
    """Kerala. The customer who most needs voice is least likely to want English."""
    provider = FakeProvider()
    desk = SpeechDesk(provider)
    desk.speak("ശരി")
    assert desk.language == MALAYALAM
    assert desk.snapshot()["language"] == MALAYALAM


def test_the_desk_can_be_asked_for_another_language() -> None:
    audio = wav_bytes([2] * 16, 16000)
    provider = FakeProvider({audio: "switch the bedroom fan on"}, language=ENGLISH_INDIA)
    desk = SpeechDesk(provider)
    transcript = desk.listen(audio, language=ENGLISH_INDIA, at=AT)
    assert transcript.language == ENGLISH_INDIA
    assert transcript.text == "switch the bedroom fan on"


def test_a_hub_with_no_microphone_says_what_still_works() -> None:
    desk = SpeechDesk(None)
    assert not desk.available
    with pytest.raises(SpeechUnavailable) as raised:
        desk.listen(b"")
    assert "at the wall and in the app" in str(raised.value)


def test_the_desk_refuses_to_synthesise_silence() -> None:
    """Silence played through a speaker is indistinguishable from a dead speaker."""
    desk = SpeechDesk(FakeProvider())
    with pytest.raises(ValueError, match="empty utterance"):
        desk.speak("   ")


def test_the_history_keeps_text_and_never_audio() -> None:
    """An SD card in an electrical cupboard cannot hold a month of recordings."""
    desk = SpeechDesk(FakeProvider(), history=3)
    for index in range(5):
        desk.speak(f"answer {index}")
    history = desk.history()
    assert len(history) == 3
    assert [entry["text"] for entry in history] == ["answer 2", "answer 3", "answer 4"]
    assert not any("audio" in entry for entry in history)


def test_the_desk_is_not_an_agent_module() -> None:
    """No hooks, so ``agent.register`` would give it nothing and it wants nothing.

    Composing speech with :mod:`veyviz_agent.llm` is the local API server's job.
    A speech module that scheduled its own work would be a second place where
    timing lives, and there is exactly one clock in this hub.
    """
    desk = SpeechDesk(FakeProvider())
    for hook in ("start", "stop", "on_state", "tick"):
        assert not hasattr(desk, hook)


def test_a_transcript_is_data() -> None:
    """It goes in a log and over a websocket, so it has to be plain."""
    transcript = Transcript(
        text=MALAYALAM_SENTENCE, provider="fake", confidence=0.9, at=AT
    )
    payload = transcript.as_dict()
    assert payload["heard"] is True
    assert payload["confidence"] == 0.9
    assert payload["at"] == AT
    assert json.dumps({k: v for k, v in payload.items() if k != "at"})


def test_speech_metadata_leaves_the_audio_behind() -> None:
    speech = Speech(audio=b"\x00" * 4096, text="ok", provider="fake")
    payload = speech.as_dict()
    assert payload["bytes"] == 4096
    assert "audio" not in payload


def test_the_transcript_timestamp_is_the_callers() -> None:
    """Handed in, never read from a clock, so a scenario can place it anywhere."""
    desk = SpeechDesk(FakeProvider(default="hello"))
    later = AT + timedelta(days=400)
    assert desk.listen(b"x", at=later).at == later
    assert desk.listen(b"x", at=None).at is None
