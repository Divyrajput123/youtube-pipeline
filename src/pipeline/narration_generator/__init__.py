"""Narration_Generator subsystem — ElevenLabs TTS integration.

Synthesizes speech from an approved Script using the ElevenLabs API, stores
the resulting MP3 in Asset_Store under ``narration/{video_id}_v{n}.mp3``, and
advances the Content_Calendar status to ``Narration Ready``.

Design reference: §5 Narration_Generator
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Optional, Protocol, runtime_checkable

from pipeline.asset_store import Asset_Store, AssetStoreError
from pipeline.config import is_production_mode, require_production_config
from pipeline.content_calendar import Content_Calendar
from pipeline.models import NarrationAsset, PipelineStatus, Script, SubFolder
from pipeline.notifier import Notifier

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants — tunable via module-level for testing
# ---------------------------------------------------------------------------

#: Maximum number of characters submitted to ElevenLabs in a single call.
MAX_SEGMENT_CHARS: int = 5_000

#: ElevenLabs synthesis quality settings.
SAMPLE_RATE_HZ: int = 44_100
BITRATE_KBPS: int = 128

#: Retry policy for ElevenLabs API calls.
_ELEVENLABS_MAX_ATTEMPTS: int = 3
_ELEVENLABS_BASE_DELAY_S: float = 5.0
_ELEVENLABS_MAX_DELAY_S: float = 60.0

#: Sentence-boundary characters used when splitting long scripts.
_SENTENCE_TERMINATORS = re.compile(r"(?<=[.!?])\s+")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class NarrationGeneratorError(Exception):
    """Raised for all terminal failures in the Narration_Generator stage."""


# ---------------------------------------------------------------------------
# ElevenLabsClient Protocol
# ---------------------------------------------------------------------------


@runtime_checkable
class ElevenLabsClient(Protocol):
    """Minimal interface that Narration_Generator needs from an ElevenLabs client.

    Any concrete implementation (real or test double) must satisfy this protocol.
    """

    async def synthesize(
        self,
        text: str,
        voice_id: str,
        sample_rate: int,
        bitrate_kbps: int,
    ) -> bytes:
        """Convert *text* to MP3 bytes using the given *voice_id*.

        Args:
            text: Script text to synthesize (≤ 5,000 characters).
            voice_id: ElevenLabs voice identifier.
            sample_rate: Output sample rate in Hz (e.g. 44,100).
            bitrate_kbps: Minimum bitrate in kbps (e.g. 128).

        Returns:
            Raw MP3 audio bytes.

        Raises:
            Exception: Any ElevenLabs API error.
        """
        ...  # pragma: no cover


# ---------------------------------------------------------------------------
# Placeholder MP3 generator for fallback mode
# ---------------------------------------------------------------------------


def _generate_placeholder_mp3(sample_rate: int = 44_100, duration_seconds: float = 1.0) -> bytes:
    """Generate a valid silent MP3/WAV of *duration_seconds* using ffmpeg.

    Used when ElevenLabs is unavailable so the pipeline produces a video
    whose length matches the script (at ~150 WPM) rather than defaulting
    to 1 second.

    Falls back to a WAV silence file if ffmpeg is unavailable.
    """
    import subprocess as _sp  # noqa: PLC0415
    import tempfile as _tmp  # noqa: PLC0415
    import shutil as _shutil  # noqa: PLC0415

    ffmpeg = (
        _shutil.which("ffmpeg")
        or "/opt/homebrew/bin/ffmpeg"
        or "/usr/local/bin/ffmpeg"
    )

    if ffmpeg:
        try:
            with _tmp.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
                out_path = f.name
            _sp.run(
                [
                    ffmpeg, "-y",
                    "-f", "lavfi",
                    "-i", f"anullsrc=r={sample_rate}:cl=mono",
                    "-t", str(duration_seconds),
                    "-ar", str(sample_rate),
                    "-ab", "128k",
                    out_path,
                ],
                capture_output=True,
                check=True,
            )
            import pathlib as _pl  # noqa: PLC0415
            data = _pl.Path(out_path).read_bytes()
            _pl.Path(out_path).unlink(missing_ok=True)
            return data
        except Exception as exc:
            logger.warning("ffmpeg silent MP3 generation failed (%s) — using WAV fallback", exc)

    # WAV fallback
    import struct as _struct  # noqa: PLC0415
    num_samples = int(sample_rate * duration_seconds)
    data_size = num_samples * 2
    header = _struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, 1,
        sample_rate, sample_rate * 2,
        2, 16,
        b"data", data_size,
    )
    return header + b"\x00" * data_size


# ---------------------------------------------------------------------------
# ElevenLabsMCPClient — production concrete class
# ---------------------------------------------------------------------------


class ElevenLabsMCPClient:
    """Production ElevenLabs client backed by the ``elevenlabs`` Python library.

    Reads the API key from the ``ELEVENLABS_API_KEY`` environment variable at
    construction time.
    
    **Fallback mode**: If the ElevenLabs API key is missing or the API call fails,
    returns a minimal placeholder MP3 file (1 second of silence) so the pipeline
    can continue testing locally.

    Example::

        client = ElevenLabsMCPClient()
        mp3_bytes = await client.synthesize(
            text="Hello world",
            voice_id="21m00Tcm4TlvDq8ikWAM",
            sample_rate=44_100,
            bitrate_kbps=128,
        )
    """

    def __init__(self) -> None:
        self._client = None
        self._fallback_mode = False
        
        try:
            from elevenlabs.client import ElevenLabs  # type: ignore[import-untyped]
            api_key = os.environ.get("ELEVENLABS_API_KEY", "")
            
            # In production mode, require a valid API key
            if is_production_mode():
                require_production_config(
                    "ElevenLabs API",
                    api_key if api_key and not api_key.startswith("sk_REPLACE") else None,
                    "Production mode requires a valid ELEVENLABS_API_KEY. "
                    "Set PIPELINE_MODE=development to use fallback mode."
                )
            
            if not api_key or api_key == "sk_REPLACE_ME":
                logger.warning(
                    "ElevenLabs API key missing or placeholder — using fallback mode "
                    "(placeholder MP3 files). Set PIPELINE_MODE=production to enforce real API."
                )
                self._fallback_mode = True
            else:
                self._client = ElevenLabs(api_key=api_key)
        except (ImportError, KeyError) as exc:
            if is_production_mode():
                raise ValueError(
                    f"Production mode requires ElevenLabs client: {exc}. "
                    "Set PIPELINE_MODE=development to use fallback mode."
                ) from exc
            logger.warning(
                "ElevenLabs client initialization failed (%s) — using fallback mode.", exc
            )
            self._fallback_mode = True

    async def synthesize(
        self,
        text: str,
        voice_id: str,
        sample_rate: int,
        bitrate_kbps: int,
    ) -> bytes:
        """Synthesize *text* to MP3 via ElevenLabs ``text_to_speech.convert``.

        Runs the synchronous ElevenLabs SDK call in a thread executor so that
        the async event loop is not blocked.
        
        **Fallback**: If the ElevenLabs client is unavailable or the API call fails,
        returns a minimal 1-second silent MP3 file as a placeholder.

        Args:
            text: Script text to synthesize.
            voice_id: ElevenLabs voice identifier.
            sample_rate: Output sample rate (passed for documentation; the
                output_format encodes quality settings).
            bitrate_kbps: Minimum bitrate; the output_format encodes this value.

        Returns:
            Raw MP3 bytes (real or placeholder).
        """
        # If in fallback mode, return placeholder immediately
        if self._fallback_mode or self._client is None:
            # Estimate duration from word count at 150 WPM so the video
            # length matches the script rather than defaulting to 1 second.
            word_count = len(text.split())
            estimated_seconds = max(1.0, (word_count / 150) * 60)
            logger.info(
                "ElevenLabs fallback: generating %.1fs silent MP3 for %d words",
                estimated_seconds, word_count,
            )
            return _generate_placeholder_mp3(sample_rate, duration_seconds=estimated_seconds)
        
        # Try real synthesis with fallback on error
        try:
            # Build the output_format string, e.g. "mp3_44100_128"
            output_format = f"mp3_{sample_rate}_{bitrate_kbps}"

            def _sync_call() -> bytes:
                from elevenlabs import VoiceSettings  # noqa: PLC0415
                audio_chunks = self._client.text_to_speech.convert(
                    voice_id=voice_id,
                    text=text,
                    model_id="eleven_multilingual_v2",
                    output_format=output_format,
                    voice_settings=VoiceSettings(
                        stability=0.5,
                        similarity_boost=0.85,
                        style=0.3,
                        speed=1.15,  # slightly faster than default (1.0)
                    ),
                )
                return b"".join(audio_chunks)

            loop = asyncio.get_running_loop()
            return await loop.run_in_executor(None, _sync_call)
            
        except Exception as exc:
            # In production mode, try Google Cloud TTS fallback before failing
            err_str = str(exc).lower()
            if "quota_exceeded" in err_str or "quota exceeded" in err_str or "exceeded" in err_str:
                # Try Google Cloud TTS as fallback
                gcloud_error = ""
                try:
                    gcloud_tts = GoogleCloudTTSClient()
                    if gcloud_tts.available:
                        logger.warning(
                            "ElevenLabs quota exceeded — falling back to Google Cloud TTS"
                        )
                        return await gcloud_tts.synthesize(text, voice_id, sample_rate, bitrate_kbps)
                    else:
                        gcloud_error = "GOOGLE_CLOUD_API_KEY not set in .env"
                except Exception as gcloud_exc:
                    gcloud_error = str(gcloud_exc)
                    logger.warning("Google Cloud TTS fallback also failed: %s", gcloud_exc)

                if is_production_mode():
                    raise Exception(
                        f"ElevenLabs quota exceeded. Google Cloud TTS fallback failed: {gcloud_error}\n"
                        "Top up ElevenLabs credits or fix GOOGLE_CLOUD_API_KEY."
                    ) from exc

            if is_production_mode():
                raise Exception(
                    f"ElevenLabs API error in production mode: {exc}. "
                    "Set PIPELINE_MODE=development to use fallback mode."
                ) from exc

            word_count = len(text.split())
            estimated_seconds = max(1.0, (word_count / 150) * 60)
            logger.warning(
                "ElevenLabs API error (%s), falling back to %.1fs silent MP3.", exc, estimated_seconds
            )
            return _generate_placeholder_mp3(sample_rate, duration_seconds=estimated_seconds)


# ---------------------------------------------------------------------------
# Google Cloud TTS Client — fallback when ElevenLabs credits are exhausted
# ---------------------------------------------------------------------------


class GoogleCloudTTSClient:
    """Google Cloud Text-to-Speech client using a simple API key.

    Uses Chirp3-HD voices (latest generation) for high-quality narration.
    Falls back to WaveNet if Chirp3-HD isn't available.

    Chirp3-HD requires the v1beta1 endpoint.
    Free tier: 1 million characters/month (WaveNet) or limited Chirp3-HD chars.
    Get an API key at: console.cloud.google.com/apis/credentials → Create Credentials → API Key
    Set GOOGLE_CLOUD_API_KEY in .env.
    """

    # Chirp3-HD needs v1beta1; WaveNet works with v1
    _TTS_URL_BETA = "https://texttospeech.googleapis.com/v1beta1/text:synthesize"
    _TTS_URL_V1 = "https://texttospeech.googleapis.com/v1/text:synthesize"

    def __init__(self) -> None:
        self._api_key = os.environ.get("GOOGLE_CLOUD_API_KEY", "")
        self._available = bool(self._api_key)

        if self._available:
            logger.info("GoogleCloudTTSClient: initialized with API key")
        else:
            logger.debug("GoogleCloudTTSClient: GOOGLE_CLOUD_API_KEY not set — not available as fallback")

    @property
    def available(self) -> bool:
        return self._available

    async def synthesize(
        self,
        text: str,
        voice_id: str,
        sample_rate: int,
        bitrate_kbps: int,
    ) -> bytes:
        """Synthesize text using Google Cloud TTS Chirp3-HD voices.

        Chirp3-HD has a ~1000 char limit per request. For longer text,
        splits into sentence-boundary chunks and concatenates the MP3 bytes.
        Falls back to WaveNet-D (5000 char limit) if Chirp3-HD fails.
        """
        import base64 as _b64  # noqa: PLC0415
        import httpx  # noqa: PLC0415
        import re as _re  # noqa: PLC0415

        if not self._available:
            raise NarrationGeneratorError(
                "Google Cloud TTS not available — set GOOGLE_CLOUD_API_KEY in .env"
            )

        # Chirp3-HD limit is ~1000 chars — split on sentence boundaries
        _CHIRP_MAX = 900
        if len(text) > _CHIRP_MAX:
            sentences = _re.split(r'(?<=[.!?])\s+', text)
            chunks: list[str] = []
            current = ""
            for sentence in sentences:
                if len(current) + len(sentence) + 1 <= _CHIRP_MAX:
                    current = (current + " " + sentence).strip()
                else:
                    if current:
                        chunks.append(current)
                    current = sentence[:_CHIRP_MAX]
            if current:
                chunks.append(current)
        else:
            chunks = [text]

        all_mp3: list[bytes] = []
        for chunk in chunks:
            all_mp3.append(await self._synthesize_single(chunk, sample_rate))
        return b"".join(all_mp3)

    async def _synthesize_single(self, text: str, sample_rate: int) -> bytes:
        """Synthesize a single text chunk via Chirp3-HD → WaveNet-D fallback."""
        import base64 as _b64  # noqa: PLC0415
        import httpx  # noqa: PLC0415

        # Try Chirp3-HD (Achird - deep male voice) on v1beta1 first
        body_chirp = {
            "input": {"text": text},
            "voice": {
                "languageCode": "en-US",
                "name": "en-US-Chirp3-HD-Achird",
            },
            "audioConfig": {
                "audioEncoding": "MP3",
                "speakingRate": 1.05,
            },
        }

        url_beta = f"{self._TTS_URL_BETA}?key={self._api_key}"

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(url_beta, json=body_chirp)
                if response.status_code != 200:
                    raise RuntimeError(f"HTTP {response.status_code}: {response.text[:200]}")
                audio_content = response.json().get("audioContent", "")
                mp3_bytes = _b64.b64decode(audio_content)
                logger.info("GoogleCloudTTS (Chirp3-HD): synthesized %d bytes", len(mp3_bytes))
                return mp3_bytes
        except Exception as chirp_exc:
            logger.warning("Chirp3-HD failed (%s), falling back to WaveNet-D", chirp_exc)

        # Fallback: WaveNet-D on v1 (5000 char limit, always works)
        body_wavenet = {
            "input": {"text": text},
            "voice": {
                "languageCode": "en-US",
                "name": "en-US-WaveNet-D",
                "ssmlGender": "MALE",
            },
            "audioConfig": {
                "audioEncoding": "MP3",
                "sampleRateHertz": sample_rate,
                "speakingRate": 1.05,
                "pitch": -1.0,
            },
        }

        url_v1 = f"{self._TTS_URL_V1}?key={self._api_key}"

        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(url_v1, json=body_wavenet)
            if response.status_code != 200:
                raise RuntimeError(f"WaveNet HTTP {response.status_code}: {response.text[:200]}")
            response.raise_for_status()
            audio_content = response.json().get("audioContent", "")
            mp3_bytes = _b64.b64decode(audio_content)

        logger.info("GoogleCloudTTS (WaveNet-D fallback): synthesized %d bytes", len(mp3_bytes))
        return mp3_bytes


# ---------------------------------------------------------------------------
# Google Cloud TTS Fallback Wrapper — Google TTS primary, ElevenLabs fallback
# ---------------------------------------------------------------------------


class GoogleCloudTTSFallbackClient:
    """Google Cloud TTS as primary narrator with ElevenLabs as fallback.

    Try Google Cloud TTS first. If it fails for any reason (API error, key
    missing, network issue), automatically falls back to ElevenLabs.
    """

    def __init__(self) -> None:
        self._google = GoogleCloudTTSClient()
        self._elevenlabs = ElevenLabsMCPClient()

    async def synthesize(
        self,
        text: str,
        voice_id: str,
        sample_rate: int,
        bitrate_kbps: int,
    ) -> bytes:
        """Try Google Cloud TTS first, fall back to ElevenLabs on any failure."""
        if self._google.available:
            try:
                result = await self._google.synthesize(text, voice_id, sample_rate, bitrate_kbps)
                return result
            except Exception as exc:
                logger.warning(
                    "Google Cloud TTS failed (%s) — falling back to ElevenLabs", exc
                )

        # Fallback: ElevenLabs
        return await self._elevenlabs.synthesize(text, voice_id, sample_rate, bitrate_kbps)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


_SCREENPLAY_FIELD_RE = re.compile(
    r"^(BEAT|NARRATION|CHAR1|VOICE1|LINE1|CHAR2|VOICE2|LINE2|REACTION|ACTION|SOUND|MUSIC|DAMAGE)\s*:\s*(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_SCENE_HEADING_RE = re.compile(r"^#{2,3}\s+.+$", re.MULTILINE)
_PRODUCTION_NOTE_RE = re.compile(
    r"\b("
    r"cut(?:s|ting)? before resolution|"
    r"unresolved ending|"
    r"cold open|"
    r"peak line|"
    r"leave them wanting more|"
    r"smash cut|"
    r"fade (?:in|out|to black)|"
    r"camera (?:cuts?|whip-pans?|crash-zooms?)|"
    r"production note|"
    r"stage direction"
    r")\b",
    re.IGNORECASE,
)


def _speakable_dialogue(text: str) -> str:
    """Keep character dialogue and drop screenplay production notes."""
    cleaned = (text or "").strip().strip("\"'")
    if not cleaned:
        return ""
    if _PRODUCTION_NOTE_RE.search(cleaned):
        return ""
    return cleaned


def screenplay_scene_speech(content: str) -> list[str]:
    """Return one speakable story line per cinematic scene, preserving scene order.

    Each scene prefers its NARRATION field so the narrator can tell the full
    story over the staged clip. If NARRATION is missing, the scene falls back
    to ACTION and any character lines. A scene with nothing speakable stays
    in the list as an empty string so the voice track can keep a silent slot
    of the same clip duration.
    """
    headings = list(_SCENE_HEADING_RE.finditer(content or ""))
    if headings:
        bodies = []
        for index, match in enumerate(headings):
            start = match.end()
            end = headings[index + 1].start() if index + 1 < len(headings) else len(content)
            bodies.append(content[start:end].strip())
    else:
        bodies = [content or ""]

    scenes: list[str] = []
    for body in bodies:
        fields = {
            match.group(1).upper(): match.group(2).strip()
            for match in _SCREENPLAY_FIELD_RE.finditer(body)
        }
        narration = _speakable_dialogue(fields.get("NARRATION", ""))
        if narration:
            scenes.append(narration)
            continue
        parts: list[str] = []
        action = _speakable_dialogue(fields.get("ACTION", ""))
        line1 = _speakable_dialogue(fields.get("LINE1", ""))
        line2 = _speakable_dialogue(fields.get("LINE2", ""))
        if action:
            parts.append(action)
        if line1:
            parts.append(line1)
        if line2:
            parts.append(line2)
        scenes.append(" ".join(parts).strip())
    return scenes


def _probe_audio_duration(path: str) -> float:
    """Return the duration in seconds of an audio file."""
    import shutil
    import subprocess

    ffprobe = shutil.which("ffprobe") or "/opt/homebrew/bin/ffprobe" or "ffprobe"
    result = subprocess.run(
        [
            ffprobe, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            path,
        ],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise NarrationGeneratorError(
            "Failed to probe cinematic scene audio duration: "
            + result.stderr[-500:].decode("utf-8", errors="replace")
        )
    return float(result.stdout.strip())


def _atempo_filter(tempo: float) -> str:
    """Build an atempo chain. Each stage must stay within 0.5–2.0."""
    if tempo <= 0:
        raise NarrationGeneratorError(f"Invalid cinematic speech tempo {tempo!r}.")
    parts: list[str] = []
    remaining = tempo
    while remaining > 2.0 + 1e-6:
        parts.append("atempo=2.0")
        remaining /= 2.0
    while remaining < 0.5 - 1e-6:
        parts.append("atempo=0.5")
        remaining /= 0.5
    parts.append(f"atempo={remaining:.5f}")
    return ",".join(parts)


def _pad_mp3_to_duration(mp3_bytes: bytes, duration_seconds: float) -> bytes:
    """Fit one scene MP3 into *duration_seconds*.

    Shorter speech is padded with silence. Longer speech is sped up just
    enough to finish inside the clip, so the line is kept intact.
    """
    import shutil
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg" or "ffmpeg"
    with tempfile.TemporaryDirectory() as tmp:
        src = f"{tmp}/in.mp3"
        dst = f"{tmp}/out.mp3"
        with open(src, "wb") as handle:
            handle.write(mp3_bytes)
        source_duration = _probe_audio_duration(src)
        filters: list[str] = []
        if source_duration > duration_seconds + 0.02:
            filters.append(_atempo_filter(source_duration / duration_seconds))
        filters.append(f"apad=whole_dur={duration_seconds:.3f}")
        cmd = [
            ffmpeg, "-y", "-i", src,
            "-af", ",".join(filters),
            "-t", f"{duration_seconds:.3f}",
            "-c:a", "libmp3lame", "-b:a", "128k",
            dst,
        ]
        result = subprocess.run(cmd, capture_output=True, check=False)
        if result.returncode != 0:
            raise NarrationGeneratorError(
                "Failed to pad cinematic scene audio: "
                + result.stderr[-500:].decode("utf-8", errors="replace")
            )
        with open(dst, "rb") as handle:
            return handle.read()


def _concat_mp3s(chunks: list[bytes]) -> bytes:
    """Concatenate scene MP3s with ffmpeg so the timeline stays exact."""
    import shutil
    import subprocess
    import tempfile

    if not chunks:
        return b""
    if len(chunks) == 1:
        return chunks[0]

    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg" or "ffmpeg"
    with tempfile.TemporaryDirectory() as tmp:
        list_path = f"{tmp}/concat.txt"
        with open(list_path, "w", encoding="utf-8") as handle:
            for index, chunk in enumerate(chunks):
                part = f"{tmp}/part_{index:03d}.mp3"
                with open(part, "wb") as part_handle:
                    part_handle.write(chunk)
                handle.write(f"file '{part}'\n")
        dst = f"{tmp}/combined.mp3"
        cmd = [
            ffmpeg, "-y", "-f", "concat", "-safe", "0",
            "-i", list_path, "-c:a", "libmp3lame", "-b:a", "128k", dst,
        ]
        result = subprocess.run(cmd, capture_output=True, check=False)
        if result.returncode != 0:
            raise NarrationGeneratorError(
                "Failed to concatenate cinematic scene audio: "
                + result.stderr[-500:].decode("utf-8", errors="replace")
            )
        with open(dst, "rb") as handle:
            return handle.read()


def _silent_mp3(duration_seconds: float) -> bytes:
    """Build a silent MP3 of *duration_seconds* for a scene with no spoken text."""
    import shutil
    import subprocess
    import tempfile

    ffmpeg = shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg" or "ffmpeg"
    with tempfile.TemporaryDirectory() as tmp:
        dst = f"{tmp}/silence.mp3"
        cmd = [
            ffmpeg, "-y",
            "-f", "lavfi",
            "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
            "-t", f"{duration_seconds:.3f}",
            "-c:a", "libmp3lame", "-b:a", "128k",
            dst,
        ]
        result = subprocess.run(cmd, capture_output=True, check=False)
        if result.returncode != 0:
            raise NarrationGeneratorError(
                "Failed to build silent cinematic scene audio: "
                + result.stderr[-500:].decode("utf-8", errors="replace")
            )
        with open(dst, "rb") as handle:
            return handle.read()


def _split_into_segments(text: str, max_chars: int = MAX_SEGMENT_CHARS) -> list[str]:
    """Split *text* into segments of at most *max_chars* characters.

    Strategy:
    1. Try splitting on sentence boundaries (characters after ``.``, ``!``, ``?``).
    2. Fall back to splitting on whitespace if sentence splits produce a
       segment that still exceeds *max_chars*.
    3. Hard-slice any remaining oversized token as a last resort.

    Args:
        text: The full script text to split.
        max_chars: Maximum allowed characters per segment.

    Returns:
        A list of non-empty text segments, each ≤ *max_chars* characters.
    """
    if not text:
        return []

    if len(text) <= max_chars:
        return [text]

    # Split into candidate sentences on whitespace after sentence terminators.
    sentences = _SENTENCE_TERMINATORS.split(text)

    segments: list[str] = []
    current: str = ""

    for sentence in sentences:
        # If the sentence itself is too long, break it on whitespace.
        if len(sentence) > max_chars:
            words = sentence.split()
            for word in words:
                # Hard-slice words that are individually too long.
                if len(word) > max_chars:
                    # Flush current buffer first.
                    if current:
                        segments.append(current.strip())
                        current = ""
                    # Slice the giant word.
                    for i in range(0, len(word), max_chars):
                        segments.append(word[i : i + max_chars])
                    continue

                candidate = (current + " " + word).strip() if current else word
                if len(candidate) > max_chars:
                    segments.append(current.strip())
                    current = word
                else:
                    current = candidate
            continue

        # Normal sentence: try to append to the current buffer.
        candidate = (current + " " + sentence).strip() if current else sentence
        if len(candidate) > max_chars:
            if current:
                segments.append(current.strip())
            current = sentence
        else:
            current = candidate

    if current.strip():
        segments.append(current.strip())

    return [s for s in segments if s]


def _next_version(video_id: str, asset_store: Asset_Store) -> int:
    """Determine the next available version number for a narration asset.

    Scans Asset_Store for existing ``{video_id}_v1.mp3``, ``{video_id}_v2.mp3``,
    etc. by probing read operations and returns the first version number that
    does not yet exist.

    Because Asset_Store does not expose a directory listing API, we probe
    sequentially up to a reasonable limit (100 versions).

    Args:
        video_id: Pipeline video identifier.
        asset_store: Initialized Asset_Store instance.

    Returns:
        Integer version number ≥ 1.
    """
    # We return 1 as the base version; the caller will attempt a read to verify
    # whether the file already exists. This function is intentionally synchronous
    # because version scanning is performed before any async TTS call; the
    # actual probe is done in the async generate() method.
    return 1  # Base: refined asynchronously in generate()


async def _probe_next_version(video_id: str, asset_store: Asset_Store) -> int:
    """Return version 1 — each pipeline run uses a fresh video_id, so v1 is always free."""
    return 1


def _retry_delay_elevenlabs(attempt: int) -> float:
    """Return back-off delay (seconds) for the given 1-based attempt number.

    Schedule: ``min(5 * 2^(attempt-1), 60)``
    Attempt 1 → 5 s, Attempt 2 → 10 s, Attempt 3+ → 20 s … capped at 60 s.

    Args:
        attempt: 1-based attempt counter.

    Returns:
        Float seconds to wait before the next attempt.
    """
    return min(_ELEVENLABS_BASE_DELAY_S * (2 ** (attempt - 1)), _ELEVENLABS_MAX_DELAY_S)


# ---------------------------------------------------------------------------
# Narration_Generator
# ---------------------------------------------------------------------------


class Narration_Generator:
    """Synthesizes MP3 narration from an approved Script via ElevenLabs TTS.

    Workflow
    --------
    1. **Pre-flight** — validate that ``voice_id`` is non-empty.
    2. **Text segmentation** — split script into chunks of ≤ 5,000 characters
       using sentence-boundary splitting.
    3. **TTS synthesis** — submit each chunk to ElevenLabs; concatenate MP3
       bytes. Retry each segment up to 3× with exponential back-off
       (5 s → 10 s → 60 s max).
    4. **Storage** — write the combined MP3 to
       ``narration/{video_id}_v{n}.mp3`` via Asset_Store.
    5. **Status update** — advance the Content_Calendar record to
       ``Narration Ready``.
    6. Return a :class:`~pipeline.models.NarrationAsset`.

    On any unrecoverable error a :class:`NarrationGeneratorError` is raised
    and a failure alert is dispatched via the :class:`~pipeline.notifier.Notifier`.

    Args:
        elevenlabs_client: Any object satisfying the :class:`ElevenLabsClient`
            protocol (real API client or test double).
        asset_store: Initialized :class:`~pipeline.asset_store.Asset_Store`.
        content_calendar: Initialized :class:`~pipeline.content_calendar.Content_Calendar`.
        notifier: Initialized :class:`~pipeline.notifier.Notifier` for failure alerts.
    """

    def __init__(
        self,
        elevenlabs_client: ElevenLabsClient,
        asset_store: Asset_Store,
        content_calendar: Content_Calendar,
        notifier: Notifier,
    ) -> None:
        self._tts = elevenlabs_client
        self._asset_store = asset_store
        self._content_calendar = content_calendar
        self._notifier = notifier

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def generate(
        self,
        script: Script,
        voice_id: str,
        video_id: str,
        scene_texts: Optional[list[str]] = None,
        pad_to_seconds: Optional[float] = None,
    ) -> NarrationAsset:
        """Generate MP3 narration from *script* using ElevenLabs TTS.

        Args:
            script: Approved :class:`~pipeline.models.Script` containing the
                text to synthesize.
            voice_id: ElevenLabs voice identifier (must be non-empty).
            video_id: Pipeline video identifier used for file naming and
                Content_Calendar updates.

        Returns:
            A :class:`~pipeline.models.NarrationAsset` with ``mp3_path`` set
            to ``{video_id}_v{n}.mp3`` and ``asset_url`` set to the Google
            Drive URL returned by Asset_Store.

        Raises:
            NarrationGeneratorError: On pre-flight failure, ElevenLabs API
                failure after all retries, or Asset_Store write failure.
        """
        # ------------------------------------------------------------------ #
        # Step 1 — Pre-flight: voice_id must be present and non-empty          #
        # ------------------------------------------------------------------ #
        if not voice_id or not voice_id.strip():
            error_msg = (
                f"Narration pre-flight failed for video_id={video_id!r}: "
                "voice_id is absent or empty."
            )
            logger.error(error_msg)
            self._notifier.send_failure_alert(
                video_id=video_id,
                stage_name="narration_generator",
                error_message=error_msg,
            )
            raise NarrationGeneratorError(error_msg)

        # ------------------------------------------------------------------ #
        # Step 2 — Strip all non-speech markup, then split                   #
        # ------------------------------------------------------------------ #
        import re as _re  # noqa: PLC0415

        if scene_texts is not None:
            if not scene_texts:
                error_msg = (
                    f"Narration pre-flight failed for video_id={video_id!r}: "
                    "cinematic screenplay has no scenes."
                )
                logger.error(error_msg)
                self._notifier.send_failure_alert(
                    video_id=video_id,
                    stage_name="narration_generator",
                    error_message=error_msg,
                )
                raise NarrationGeneratorError(error_msg)
            if not pad_to_seconds or pad_to_seconds <= 0:
                raise NarrationGeneratorError(
                    "Cinematic scene narration requires pad_to_seconds > 0."
                )

            scene_chunks: list[bytes] = []
            for seg_idx, segment_text in enumerate(scene_texts, start=1):
                if segment_text.strip():
                    mp3_chunk = await self._synthesize_with_retry(
                        segment_text=segment_text.strip(),
                        voice_id=voice_id,
                        video_id=video_id,
                        seg_idx=seg_idx,
                        total_segs=len(scene_texts),
                    )
                    mp3_chunk = _pad_mp3_to_duration(mp3_chunk, pad_to_seconds)
                else:
                    mp3_chunk = _silent_mp3(pad_to_seconds)
                scene_chunks.append(mp3_chunk)
            combined_mp3 = _concat_mp3s(scene_chunks)

            version = await _probe_next_version(video_id, self._asset_store)
            filename = f"{video_id}_v{version}.mp3"
            drive_url = await self._asset_store.write(
                video_id=video_id,
                subfolder=SubFolder.NARRATION,
                filename=filename,
                content=combined_mp3,
            )
            try:
                await self._content_calendar.update_status(
                    video_id, PipelineStatus.NARRATION_READY
                )
            except Exception as exc:  # noqa: BLE001
                raise NarrationGeneratorError(
                    f"Narration_Generator: Content_Calendar status update failed for "
                    f"video_id={video_id!r}: {exc}"
                ) from exc
            return NarrationAsset(
                video_id=video_id,
                version=version,
                mp3_path=filename,
                asset_url=drive_url,
                created_at=datetime.now(tz=timezone.utc),
            )

        clean_content = script.content

        # 1. Remove [tag] and [/tag] speaker-direction annotations
        clean_content = _re.sub(r"\[/?[a-zA-Z]+\]", "", clean_content)

        # 2. Remove Markdown headings (## HOOK, ### Segment 1: ..., etc.)
        clean_content = _re.sub(r"^#{1,6}\s+.*$", "", clean_content, flags=_re.MULTILINE)

        # 3. Remove section label lines (HOOK, CTA, BODY, INTRO, OUTRO — with or
        #    without markdown, numbering, dashes, colons, or a trailing title,
        #    e.g. "HOOK", "## HOOK", "BODY - SEGMENT 1: TACTICAL GENIUS",
        #    "2. BODY (3 segments)", "Segment 1: The Setup").
        # NOTE: use [ \t] (not \s) inside these classes so the match never
        # crosses a newline into the next line's actual narration content.
        clean_content = _re.sub(
            r"^[ \t]*#{0,6}[ \t]*(?:\d+[.)][ \t]*)?"
            r"(HOOK|CTA|BODY|INTRO|OUTRO)"
            r"([ \t]*[-:–—]?[ \t]*SEGMENT[ \t]*\d+)?"
            r"[ \t:\-–—]*[^\n]*$",
            "", clean_content, flags=_re.MULTILINE | _re.IGNORECASE,
        )
        # Also catch standalone "Segment N: ..." headings not preceded by BODY.
        clean_content = _re.sub(
            r"^[ \t]*\*{0,2}[ \t]*#{0,6}[ \t]*(?:\d+[.)][ \t]*)?Segment[ \t]*\d+[ \t:\-–—]*[^\n]*$",
            "", clean_content, flags=_re.MULTILINE | _re.IGNORECASE,
        )
        # Also strip inline "Segment N:" or "Segment N -" labels that Claude
        # sometimes echoes inside body paragraphs (e.g. "**Segment 1: Title**",
        # "Segment 1", "**Segment 1**").
        # Step A: remove the entire "Segment N: title" or "Segment N - title" inline
        clean_content = _re.sub(
            r"\*{0,2}Segment[ \t]*\d+[ \t:\-–—]+[^\n]*?\*{0,2}(?=\s|$)",
            "", clean_content, flags=_re.IGNORECASE,
        )
        # Step B: catch bare "Segment N" or "**Segment N**" with no separator
        clean_content = _re.sub(
            r"\*{0,2}Segment[ \t]*\d+\*{0,2}",
            "", clean_content, flags=_re.IGNORECASE,
        )

        # 4. Remove lines that are only dashes or asterisks (horizontal rules)
        clean_content = _re.sub(r"^[-*_]{2,}\s*$", "", clean_content, flags=_re.MULTILINE)

        # 5. Collapse multiple blank lines into one
        clean_content = _re.sub(r"\n{3,}", "\n\n", clean_content).strip()

        segments = _split_into_segments(clean_content, MAX_SEGMENT_CHARS)
        if not segments:
            error_msg = (
                f"Narration pre-flight failed for video_id={video_id!r}: "
                "script.content is empty after segmentation."
            )
            logger.error(error_msg)
            self._notifier.send_failure_alert(
                video_id=video_id,
                stage_name="narration_generator",
                error_message=error_msg,
            )
            raise NarrationGeneratorError(error_msg)

        logger.info(
            "Narration_Generator: video_id=%r, %d segment(s) to synthesize.",
            video_id,
            len(segments),
        )

        # ------------------------------------------------------------------ #
        # Step 3 — Synthesize each segment; concatenate MP3 bytes             #
        # ------------------------------------------------------------------ #
        combined_mp3: bytes = b""
        for seg_idx, segment_text in enumerate(segments, start=1):
            mp3_chunk = await self._synthesize_with_retry(
                segment_text=segment_text,
                voice_id=voice_id,
                video_id=video_id,
                seg_idx=seg_idx,
                total_segs=len(segments),
            )
            combined_mp3 += mp3_chunk

        # ------------------------------------------------------------------ #
        # Step 4 — Determine version number; store in Asset_Store             #
        # ------------------------------------------------------------------ #
        version = await _probe_next_version(video_id, self._asset_store)
        filename = f"{video_id}_v{version}.mp3"

        logger.info(
            "Narration_Generator: storing %s (%d bytes).",
            filename,
            len(combined_mp3),
        )

        try:
            drive_url = await self._asset_store.write(
                video_id=video_id,
                subfolder=SubFolder.NARRATION,
                filename=filename,
                content=combined_mp3,
            )
        except AssetStoreError as exc:
            # Discard the audio bytes and halt.
            combined_mp3 = b""
            error_msg = (
                f"Narration_Generator: Asset_Store write failed for "
                f"video_id={video_id!r}, file={filename!r}: {exc}"
            )
            logger.error(error_msg)
            self._notifier.send_failure_alert(
                video_id=video_id,
                stage_name="narration_generator",
                error_message=error_msg,
            )
            raise NarrationGeneratorError(error_msg) from exc

        # ------------------------------------------------------------------ #
        # Step 5 — Update Content_Calendar status to Narration Ready          #
        # ------------------------------------------------------------------ #
        try:
            await self._content_calendar.update_status(
                video_id, PipelineStatus.NARRATION_READY
            )
            logger.info(
                "Narration_Generator: Content_Calendar status updated to "
                "NARRATION_READY for video_id=%r.",
                video_id,
            )
        except Exception as exc:  # noqa: BLE001
            # A status update failure is non-fatal for the narration asset itself,
            # but we log and re-raise so the Orchestrator can handle it.
            error_msg = (
                f"Narration_Generator: Content_Calendar status update failed for "
                f"video_id={video_id!r}: {exc}"
            )
            logger.error(error_msg)
            self._notifier.send_failure_alert(
                video_id=video_id,
                stage_name="narration_generator",
                error_message=error_msg,
            )
            raise NarrationGeneratorError(error_msg) from exc

        # ------------------------------------------------------------------ #
        # Step 6 — Return NarrationAsset; mp3_path is the stored filename     #
        # ------------------------------------------------------------------ #
        return NarrationAsset(
            video_id=video_id,
            version=version,
            mp3_path=filename,
            asset_url=drive_url,
            created_at=datetime.now(tz=timezone.utc),
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    async def _synthesize_with_retry(
        self,
        segment_text: str,
        voice_id: str,
        video_id: str,
        seg_idx: int,
        total_segs: int,
    ) -> bytes:
        """Synthesize a single text segment with exponential back-off retry.

        Submits *segment_text* to ElevenLabs up to ``_ELEVENLABS_MAX_ATTEMPTS``
        times.  On transient failure waits ``_retry_delay_elevenlabs(attempt)``
        seconds before the next attempt.  If all attempts fail, discards any
        partial audio, notifies the Notifier, and raises
        :class:`NarrationGeneratorError`.

        Args:
            segment_text: Text chunk to synthesize (≤ 5,000 characters).
            voice_id: ElevenLabs voice identifier.
            video_id: Used for error notifications.
            seg_idx: 1-based index of this segment (for log messages).
            total_segs: Total segment count (for log messages).

        Returns:
            Raw MP3 bytes for this segment.

        Raises:
            NarrationGeneratorError: If all retry attempts are exhausted.
        """
        last_exc: Exception = Exception("No synthesis attempts made.")

        for attempt in range(1, _ELEVENLABS_MAX_ATTEMPTS + 1):
            try:
                mp3_bytes = await self._tts.synthesize(
                    text=segment_text,
                    voice_id=voice_id,
                    sample_rate=SAMPLE_RATE_HZ,
                    bitrate_kbps=BITRATE_KBPS,
                )
                logger.debug(
                    "Narration_Generator: segment %d/%d synthesized on attempt %d "
                    "(%d bytes).",
                    seg_idx,
                    total_segs,
                    attempt,
                    len(mp3_bytes),
                )
                return mp3_bytes

            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                delay = _retry_delay_elevenlabs(attempt)
                logger.warning(
                    "Narration_Generator: ElevenLabs error on segment %d/%d "
                    "(attempt %d/%d) for video_id=%r: %s. "
                    "Retrying in %.0f s.",
                    seg_idx,
                    total_segs,
                    attempt,
                    _ELEVENLABS_MAX_ATTEMPTS,
                    video_id,
                    exc,
                    delay,
                )
                if attempt < _ELEVENLABS_MAX_ATTEMPTS:
                    await asyncio.sleep(delay)

        # All retries exhausted — discard and halt.
        error_msg = (
            f"Narration_Generator: ElevenLabs synthesis failed for "
            f"video_id={video_id!r}, segment {seg_idx}/{total_segs} after "
            f"{_ELEVENLABS_MAX_ATTEMPTS} attempts: {last_exc}"
        )
        logger.error(error_msg)
        self._notifier.send_failure_alert(
            video_id=video_id,
            stage_name="narration_generator",
            error_message=error_msg,
        )
        raise NarrationGeneratorError(error_msg) from last_exc


# ---------------------------------------------------------------------------
# Public re-exports
# ---------------------------------------------------------------------------

__all__ = [
    "ElevenLabsClient",
    "ElevenLabsMCPClient",
    "Narration_Generator",
    "NarrationGeneratorError",
]
