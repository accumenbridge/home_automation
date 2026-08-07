"""Malayalam speech in and out, behind a provider interface.

Sarvam AI is the shipped provider: ``saarika`` for ASR and ``bulbul`` for TTS,
both of which handle Malayalam and the code-switched Manglish people actually
speak. It is not the only possible one, which is why it sits behind
:class:`SpeechProvider` rather than being called directly -- an on-device model,
a different vendor, or a customer site with no internet all plug in here.

WHY THIS FILE OPENS NO SOCKETS
------------------------------
There is no ``requests``, no ``urllib``, no ``http`` import anywhere below.
:class:`SarvamProvider` builds a :class:`Request` -- URL, headers, body -- and
hands it to an injected :class:`Transport`, which is the only thing that touches
a network. Three reasons, in order of how much they matter:

1. **Rule 1.** Control never traverses the cloud. Speech is not a control path
   -- an utterance becomes a :class:`~veyviz_agent.types.Proposal` that a human
   has to approve, and approval happens locally -- but the boundary is only
   credible if the hub's own modules cannot quietly acquire a socket. Keeping
   the transport injected means the network lives at the edge, in ``api.py``
   and ``cloud.py``, where the queueing and back-off policy already lives.
2. **Tests.** No test in this package makes a network call, and that is a
   structural fact rather than a discipline: with no transport, a provider
   raises :class:`SpeechUnavailable` instead of dialling out. A fake transport
   still exercises the request shaping, the auth header and the response
   parsing, which is where the real bugs are.
3. **Failure honesty.** A hub with no internet must say "I cannot hear you
   right now" rather than blocking a request thread for thirty seconds. A
   transport that is absent is a much clearer statement of that than a
   connection error thrown from four frames down.

WHAT A PROVIDER PROMISES
------------------------
:meth:`SpeechProvider.transcribe` returns a :class:`Transcript` -- possibly an
empty one. An ASR that is not confident returns empty text and says why; it
never returns its best guess as though it were heard, because the next thing
that happens to that text is a proposal being drafted from it. Rule 5 applies to
words as much as to numbers.

TIME
----
Nothing here reads a clock. Anything that wants a timestamp on a transcript
passes one in.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import math
import struct
import wave
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from typing import (
    Any,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
)

_LOG = logging.getLogger("veyviz.speech")

__all__ = [
    "SpeechError",
    "SpeechUnavailable",
    "Transcript",
    "Speech",
    "Request",
    "Response",
    "Transport",
    "SpeechProvider",
    "SarvamProvider",
    "FakeProvider",
    "SpeechDesk",
    "MALAYALAM",
    "ENGLISH_INDIA",
    "SARVAM_ASR_URL",
    "SARVAM_TTS_URL",
    "SARVAM_ASR_MODEL",
    "SARVAM_TTS_MODEL",
    "wav_bytes",
    "pcm_of",
]

#: BCP-47 codes Sarvam uses. Malayalam is the default because the product is
#: sold in Kerala and the customer who most needs voice control is the one least
#: likely to want to speak English to a switchboard.
MALAYALAM = "ml-IN"
ENGLISH_INDIA = "en-IN"

SARVAM_ASR_URL = "https://api.sarvam.ai/speech-to-text"
SARVAM_TTS_URL = "https://api.sarvam.ai/text-to-speech"
#: Sarvam's Indic ASR family. Pinned rather than "latest": a model that changes
#: under a shipped hub changes what the house hears, and that should be a
#: deliberate upgrade with a recording set behind it.
SARVAM_ASR_MODEL = "saarika:v2"
SARVAM_TTS_MODEL = "bulbul:v2"
#: Sarvam authenticates with a subscription key in its own header, not Bearer.
SARVAM_KEY_HEADER = "api-subscription-key"

#: 16 kHz mono is what both the ESP32 microphone board and Sarvam want.
DEFAULT_SAMPLE_RATE = 16000


# -------------------------------------------------------------------- errors


class SpeechError(RuntimeError):
    """Speech could not be turned into text, or text into speech."""


class SpeechUnavailable(SpeechError):
    """There is no route to a speech service right now.

    Distinct from :class:`SpeechError` because the answers differ: an unavailable
    service means "try again when the link is back", while a plain speech error
    means the audio itself was no good. A UI that conflated them would tell a
    customer to repeat themselves while the modem was unplugged.
    """


# --------------------------------------------------------------------- audio


def wav_bytes(
    samples: Sequence[int],
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    *,
    channels: int = 1,
) -> bytes:
    """Wrap 16-bit signed PCM in a RIFF/WAVE container.

    Args:
        samples: signed 16-bit sample values.
        sample_rate: samples per second.
        channels: 1 for mono, which is all the hub ever produces.

    Returns:
        A complete WAV file. Used by the fake provider so a test exercises real
        bytes -- a fake that returned ``b"audio"`` would let a length check or a
        header check pass that the real thing would fail.
    """
    buffer = BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(int(sample_rate))
        handle.writeframes(
            b"".join(struct.pack("<h", max(-32768, min(32767, int(s)))) for s in samples)
        )
    return buffer.getvalue()


def pcm_of(audio: bytes) -> Tuple[Tuple[int, ...], int]:
    """Samples and sample rate out of a WAV file.

    Raises:
        SpeechError: the bytes are not a mono 16-bit WAV. Refused rather than
            coerced: resampling a format we did not expect is how a hub ends up
            sending a vendor twelve seconds of noise and being billed for it.
    """
    try:
        with wave.open(BytesIO(audio), "rb") as handle:
            if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
                raise SpeechError(
                    "expected mono 16-bit PCM; refusing to guess at "
                    f"{handle.getnchannels()} channel(s) at "
                    f"{handle.getsampwidth() * 8} bits"
                )
            rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
    except wave.Error as exc:
        raise SpeechError(f"not a WAV file: {exc}") from exc
    count = len(frames) // 2
    return tuple(struct.unpack(f"<{count}h", frames[: count * 2])), rate


def _tone(
    seconds: float,
    hz: float = 440.0,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> Tuple[int, ...]:
    """A deterministic sine, for the fake provider's synthesised audio."""
    total = int(seconds * sample_rate)
    return tuple(
        int(12000 * math.sin(2.0 * math.pi * hz * (n / sample_rate)))
        for n in range(total)
    )


# ------------------------------------------------------------------ results


@dataclass(frozen=True)
class Transcript:
    """What the ASR heard, and how much of it to believe.

    An empty :attr:`text` is a valid, meaningful answer: it means the service
    did not hear a sentence it was willing to stand behind. Callers must check
    :attr:`heard` rather than truthiness of the object, so "nothing was said"
    and "something was said that I could not place" stay different things.
    """

    text: str
    language: str = MALAYALAM
    #: 0..1 where the provider gives one, else None. Never invented.
    confidence: Optional[float] = None
    provider: str = ""
    at: Optional[datetime] = None
    #: Alternative readings, best first, when the provider offers them.
    alternatives: Tuple[str, ...] = ()
    #: Why the text is empty, when it is.
    reason: str = ""

    @property
    def heard(self) -> bool:
        return bool(self.text.strip())

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "text": self.text,
            "language": self.language,
            "provider": self.provider,
            "heard": self.heard,
        }
        if self.confidence is not None:
            out["confidence"] = round(self.confidence, 3)
        if self.at is not None:
            out["at"] = self.at
        if self.alternatives:
            out["alternatives"] = list(self.alternatives)
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True)
class Speech:
    """Synthesised audio, ready to be handed to a speaker."""

    audio: bytes
    text: str
    language: str = MALAYALAM
    mime: str = "audio/wav"
    sample_rate: int = DEFAULT_SAMPLE_RATE
    provider: str = ""

    def __len__(self) -> int:
        return len(self.audio)

    def as_dict(self) -> Dict[str, Any]:
        # The audio itself is deliberately not in here: this dict goes into logs
        # and the event store, and a megabyte of base64 per utterance would fill
        # an SD card faster than the metering does.
        return {
            "text": self.text,
            "language": self.language,
            "mime": self.mime,
            "sample_rate": self.sample_rate,
            "provider": self.provider,
            "bytes": len(self.audio),
        }


# --------------------------------------------------------------- transport


@dataclass(frozen=True)
class Request:
    """One outbound HTTP request, described but not sent.

    A value object on purpose. It can be logged, asserted on in a test, queued
    by ``cloud.py`` when the link is down, or redacted before it goes anywhere
    near a support bundle -- none of which is possible if the provider reaches
    for a socket itself.
    """

    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    #: Seconds. A speech call that has not answered in this long has failed;
    #: waiting longer only makes the customer repeat themselves twice.
    timeout_s: float = 10.0

    def redacted(self) -> Dict[str, Any]:
        """Loggable form. The API key never appears in a log line."""
        headers = {
            key: ("<redacted>" if key.lower() == SARVAM_KEY_HEADER else value)
            for key, value in self.headers.items()
        }
        return {
            "method": self.method,
            "url": self.url,
            "headers": headers,
            "bytes": len(self.body),
            "timeout_s": self.timeout_s,
        }


@dataclass(frozen=True)
class Response:
    """What came back."""

    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def json(self) -> Dict[str, Any]:
        try:
            payload = json.loads(self.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SpeechError(f"speech service returned unreadable body: {exc}") from exc
        if not isinstance(payload, dict):
            raise SpeechError("speech service returned a non-object body")
        return payload


class Transport(Protocol):
    """Whatever actually performs a :class:`Request`.

    Implemented outside the hub's control path. Anything satisfying this can be
    dropped in: a thread-pooled HTTP client, a queue, or a test double.
    """

    def send(self, request: Request) -> Response: ...


# --------------------------------------------------------------- providers


class SpeechProvider(Protocol):
    """ASR and TTS for one vendor."""

    name: str

    def transcribe(
        self,
        audio: bytes,
        *,
        language: str = MALAYALAM,
        at: Optional[datetime] = None,
    ) -> Transcript: ...

    def synthesise(
        self,
        text: str,
        *,
        language: str = MALAYALAM,
        speaker: Optional[str] = None,
    ) -> Speech: ...


class SarvamProvider:
    """Sarvam AI, for Malayalam ASR and TTS.

    Args:
        api_key: the subscription key. Never logged -- :meth:`Request.redacted`
            is what goes into a support bundle.
        transport: performs the request. ``None`` means this hub has no route to
            the service, and every call raises :class:`SpeechUnavailable`
            immediately rather than failing slowly somewhere else.
        asr_model: pinned ASR model.
        tts_model: pinned TTS model.
        speaker: default TTS voice.
        timeout_s: per-request budget.

    The class owns the vendor's wire format -- URLs, headers, the base64
    envelope, the shape of the response -- and nothing else. That is the part
    worth unit-testing, and it is testable here without a network because the
    transport is injected.
    """

    name = "sarvam"

    def __init__(
        self,
        api_key: str = "",
        *,
        transport: Optional[Transport] = None,
        asr_model: str = SARVAM_ASR_MODEL,
        tts_model: str = SARVAM_TTS_MODEL,
        speaker: str = "anushka",
        timeout_s: float = 10.0,
    ) -> None:
        self.api_key = api_key
        self.transport = transport
        self.asr_model = asr_model
        self.tts_model = tts_model
        self.speaker = speaker
        self.timeout_s = float(timeout_s)

    # ------------------------------------------------------------- requests

    def asr_request(self, audio: bytes, *, language: str = MALAYALAM) -> Request:
        """The ASR call, as data. Exposed so a test can assert on it."""
        body = {
            "model": self.asr_model,
            "language_code": language,
            # Base64 rather than multipart: the payload is a few hundred
            # kilobytes and JSON keeps the request queueable by cloud.py, which
            # cannot replay a streamed multipart body.
            "audio": base64.b64encode(audio).decode("ascii"),
        }
        return Request(
            method="POST",
            url=SARVAM_ASR_URL,
            headers=self._headers(),
            body=json.dumps(body).encode("utf-8"),
            timeout_s=self.timeout_s,
        )

    def tts_request(
        self,
        text: str,
        *,
        language: str = MALAYALAM,
        speaker: Optional[str] = None,
    ) -> Request:
        """The TTS call, as data."""
        body = {
            "model": self.tts_model,
            "target_language_code": language,
            "speaker": speaker or self.speaker,
            "inputs": [text],
        }
        return Request(
            method="POST",
            url=SARVAM_TTS_URL,
            headers=self._headers(),
            body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            timeout_s=self.timeout_s,
        )

    def _headers(self) -> Dict[str, str]:
        return {
            "Content-Type": "application/json",
            SARVAM_KEY_HEADER: self.api_key,
        }

    # -------------------------------------------------------------- calls

    def transcribe(
        self,
        audio: bytes,
        *,
        language: str = MALAYALAM,
        at: Optional[datetime] = None,
    ) -> Transcript:
        """Malayalam audio to text.

        Returns:
            A :class:`Transcript`. An unrecognised utterance comes back empty
            with a reason rather than as the service's best guess -- the next
            thing that happens to this text is an automation being drafted from
            it, and a hallucinated sentence there is an automation nobody asked
            for.

        Raises:
            SpeechUnavailable: no transport, or the service refused.
            SpeechError: the response was not something we can read.
        """
        response = self._send(self.asr_request(audio, language=language))
        payload = response.json()
        text = str(payload.get("transcript") or "").strip()
        confidence = payload.get("confidence")
        return Transcript(
            text=text,
            language=str(payload.get("language_code") or language),
            confidence=float(confidence) if isinstance(confidence, (int, float)) else None,
            provider=self.name,
            at=at,
            reason="" if text else "the service returned no transcript",
        )

    def synthesise(
        self,
        text: str,
        *,
        language: str = MALAYALAM,
        speaker: Optional[str] = None,
    ) -> Speech:
        """Text to Malayalam audio.

        Raises:
            SpeechUnavailable: no transport, or the service refused.
            SpeechError: the response carried no readable audio.
        """
        response = self._send(self.tts_request(text, language=language, speaker=speaker))
        payload = response.json()
        audios = payload.get("audios")
        if not isinstance(audios, list) or not audios:
            raise SpeechError("text-to-speech returned no audio")
        try:
            audio = base64.b64decode(str(audios[0]), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise SpeechError(f"text-to-speech returned unreadable audio: {exc}") from exc
        return Speech(
            audio=audio,
            text=text,
            language=language,
            provider=self.name,
        )

    def _send(self, request: Request) -> Response:
        transport = self.transport
        if transport is None:
            raise SpeechUnavailable(
                "no speech transport is configured on this hub, so there is no "
                "route to Sarvam. Voice is unavailable; every switch in the "
                "house still works, at the wall and in the app."
            )
        if not self.api_key:
            raise SpeechUnavailable("no Sarvam API key is configured on this hub")
        response = transport.send(request)
        if not response.ok:
            _LOG.warning("sarvam refused: %s %s", response.status, request.redacted())
            raise SpeechUnavailable(
                f"the speech service answered {response.status}"
            )
        return response


class FakeProvider:
    """A deterministic provider for tests and for a demo with no internet.

    Args:
        script: audio bytes to the text they stand for. Keys are matched
            exactly, so a test can hand in a known WAV and get a known sentence.
        default: what to return for audio that is not in the script. Empty by
            default, which is the honest answer -- a fake that always "heard"
            something would make every ASR failure path untested.
        language: what to claim it heard.
        confidence: what to report.

    Ships in the module rather than in the test file on purpose: an installer
    commissioning a site with no uplink should be able to demonstrate the voice
    flow end to end, and a field engineer should be able to reproduce a bug
    without a vendor account.
    """

    name = "fake"

    def __init__(
        self,
        script: Optional[Mapping[bytes, str]] = None,
        *,
        default: str = "",
        language: str = MALAYALAM,
        confidence: float = 0.95,
    ) -> None:
        self.script: Dict[bytes, str] = dict(script or {})
        self.default = default
        self.language = language
        self.confidence = confidence
        #: Everything asked of it, so a test can assert the hub called it once.
        self.transcribed: List[bytes] = []
        self.spoken: List[str] = []

    def say(self, audio: bytes, text: str) -> None:
        """Teach the fake that this audio means this sentence."""
        self.script[audio] = text

    def transcribe(
        self,
        audio: bytes,
        *,
        language: str = MALAYALAM,
        at: Optional[datetime] = None,
    ) -> Transcript:
        self.transcribed.append(audio)
        text = self.script.get(audio, self.default)
        return Transcript(
            text=text,
            language=language or self.language,
            confidence=self.confidence if text else None,
            provider=self.name,
            at=at,
            reason="" if text else "the fake provider has no script for this audio",
        )

    def synthesise(
        self,
        text: str,
        *,
        language: str = MALAYALAM,
        speaker: Optional[str] = None,
    ) -> Speech:
        self.spoken.append(text)
        # Length proportional to the text, so a test can tell a long answer
        # from a short one, and real WAV bytes so a caller that parses the
        # header is exercised rather than accommodated.
        seconds = max(0.05, min(10.0, len(text) * 0.06))
        return Speech(
            audio=wav_bytes(_tone(seconds)),
            text=text,
            language=language,
            provider=self.name,
        )


# ------------------------------------------------------------------- desk


class SpeechDesk:
    """Holds the provider, so the rest of the hub does not have to.

    Deliberately thin, and deliberately not an agent module: it has no clock, no
    timers and no state beyond the provider and a small log. Whatever composes
    voice with :mod:`veyviz_agent.llm` -- the local API server -- owns that
    flow; this only owns "which provider, and what happened".

    Args:
        provider: the speech provider. ``None`` means voice is not fitted, and
            every call raises :class:`SpeechUnavailable` with a sentence saying
            so.
        language: default language for both directions.
        history: how many exchanges to keep for the diagnostics page.
    """

    def __init__(
        self,
        provider: Optional[SpeechProvider] = None,
        *,
        language: str = MALAYALAM,
        history: int = 20,
    ) -> None:
        self.provider = provider
        self.language = language
        self._history = int(history)
        self._log: List[Dict[str, Any]] = []

    @property
    def available(self) -> bool:
        return self.provider is not None

    def listen(
        self,
        audio: bytes,
        *,
        language: Optional[str] = None,
        at: Optional[datetime] = None,
    ) -> Transcript:
        """Audio to a :class:`Transcript`.

        Raises:
            SpeechUnavailable: no provider is fitted.
        """
        provider = self._require()
        transcript = provider.transcribe(
            audio, language=language or self.language, at=at
        )
        self._remember({"direction": "in", **transcript.as_dict()})
        return transcript

    def speak(
        self,
        text: str,
        *,
        language: Optional[str] = None,
        speaker: Optional[str] = None,
    ) -> Speech:
        """Text to :class:`Speech`.

        Raises:
            SpeechUnavailable: no provider is fitted.
            ValueError: empty text. Synthesising silence and playing it is
                indistinguishable from a broken speaker, and a customer who
                cannot tell those apart will report the wrong fault.
        """
        if not text.strip():
            raise ValueError("refusing to synthesise an empty utterance")
        provider = self._require()
        speech = provider.synthesise(
            text, language=language or self.language, speaker=speaker
        )
        self._remember({"direction": "out", **speech.as_dict()})
        return speech

    def history(self) -> Tuple[Dict[str, Any], ...]:
        """Recent exchanges, oldest first. Text only; audio is never kept."""
        return tuple(self._log)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "provider": getattr(self.provider, "name", None),
            "language": self.language,
            "exchanges": len(self._log),
        }

    def _require(self) -> SpeechProvider:
        provider = self.provider
        if provider is None:
            raise SpeechUnavailable(
                "no speech provider is fitted on this hub. Every switch still "
                "works at the wall and in the app; only voice is missing."
            )
        return provider

    def _remember(self, entry: Mapping[str, Any]) -> None:
        self._log.append(dict(entry))
        if len(self._log) > self._history:
            del self._log[: len(self._log) - self._history]

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<SpeechDesk provider={getattr(self.provider, 'name', None)!r}>"
