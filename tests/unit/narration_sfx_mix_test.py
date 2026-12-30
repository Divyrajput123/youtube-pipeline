"""Narration mix keeps the ElevenLabs voice clear over quiet H3 effects."""

from __future__ import annotations

import math
import shutil
import subprocess
import tempfile
from pathlib import Path

from pipeline.visual_generator import _NARRATION_SFX_VOLUME


def _ffmpeg() -> str:
    return shutil.which("ffmpeg") or "ffmpeg"


def _band_db(path: Path, freq: float, start: float, duration: float) -> float:
    raw = path.with_suffix(".f32")
    subprocess.run(
        [
            _ffmpeg(), "-y", "-ss", f"{start:.2f}", "-t", f"{duration:.2f}",
            "-i", str(path), "-ac", "1", "-ar", "8000", "-f", "f32le", str(raw),
        ],
        check=True,
        capture_output=True,
    )
    samples = memoryview(raw.read_bytes()).cast("f")
    if not samples:
        return -120.0
    omega = 2.0 * math.pi * freq / 8000.0
    coeff = 2.0 * math.cos(omega)
    s0 = s1 = s2 = 0.0
    for sample in samples:
        s0 = sample + coeff * s1 - s2
        s2 = s1
        s1 = s0
    power = s1 * s1 + s2 * s2 - coeff * s1 * s2
    mag = math.sqrt(max(power, 0.0)) / max(len(samples), 1)
    return 20.0 * math.log10(max(mag, 1e-12))


def test_narration_mix_keeps_voice_above_sound_effects() -> None:
    ffmpeg = _ffmpeg()
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        clip = tmp_path / "clip.mp4"
        voice = tmp_path / "voice.wav"
        mixed = tmp_path / "mixed.mp4"

        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "color=c=black:s=320x240:d=2",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(clip),
            ],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                ffmpeg, "-y",
                "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                str(voice),
            ],
            check=True,
            capture_output=True,
        )

        filter_complex = (
            "[0:v]scale=320:240,setsar=1[v0];"
            "[v0]concat=n=1:v=1:a=0[vconcat];"
            "[vconcat]tpad=stop_mode=clone:stop_duration=600[vout];"
            f"[0:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume={_NARRATION_SFX_VOLUME:.2f},apad=whole_dur=2.00,"
            "atrim=duration=2.00,asetpts=PTS-STARTPTS[sfx0];"
            "[sfx0]concat=n=1:v=0:a=1[sfx];"
            "[1:a]aformat=sample_rates=44100:channel_layouts=stereo,apad,asplit=2[voice_sc][voice_mix];"
            "[sfx][voice_sc]sidechaincompress=threshold=0.02:ratio=8:attack=8:release=220:makeup=1[ducked];"
            "[voice_mix][ducked]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
        )
        subprocess.run(
            [
                ffmpeg, "-y", "-i", str(clip), "-i", str(voice),
                "-filter_complex", filter_complex,
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-c:a", "aac", "-shortest",
                str(mixed),
            ],
            check=True,
            capture_output=True,
        )

        voice_db = _band_db(mixed, 880.0, 0.4, 1.0)
        sfx_db = _band_db(mixed, 440.0, 0.4, 1.0)
        assert voice_db > sfx_db + 8.0
