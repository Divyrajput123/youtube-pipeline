"""Seedance 2.5 can be selected as the pipeline video provider."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from pipeline.models import (
    NarrationTone,
    Pacing,
    PipelineConfig,
    SegmentStructure,
    StyleProfile,
    ThumbnailComposition,
    TopicEntry,
    VisualStyle,
)
from pipeline.script_writer import _build_cinematic_generation_prompt
from pipeline.visual_generator import (
    ViewmaxMCPClient,
    _cinematic_shot_timestamps,
    _drive_direct_image_url,
    _seedance_request_input,
)


def test_seedance_provider_uses_30_second_clips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNPOD_API_KEY", "test-key")
    monkeypatch.delenv("SEEDANCE_RESOLUTION", raising=False)

    client = ViewmaxMCPClient(provider="seedance")

    assert client._provider == "seedance"
    assert client.CLIP_DURATION == 30
    assert client._seedance_resolution == "720p"
    assert client.CLIP_WIDTH == 1280
    assert client.CLIP_HEIGHT == 720


def test_seedance_resolution_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUNPOD_API_KEY", "test-key")
    monkeypatch.setenv("SEEDANCE_RESOLUTION", "480p")

    client = ViewmaxMCPClient(provider="seedance")

    assert client._seedance_resolution == "480p"
    assert client.CLIP_WIDTH == 854
    assert client.CLIP_HEIGHT == 480


def test_minimax_provider_still_uses_short_clips() -> None:
    client = ViewmaxMCPClient(provider="minimax_h3")

    assert client._provider == "minimax_h3"
    assert client.CLIP_DURATION == 6


def test_config_accepts_seedance_toggle() -> None:
    config = PipelineConfig(
        reference_channel_url="https://youtube.com/@test",
        voice_id="voice",
        topic_research_provider="perplexity",
        visual_video_provider="seedance",
        style_profile_cache_days=7,
    )

    assert config.visual_video_provider == "seedance"


def test_seedance_cinematic_shot_times_span_30_seconds() -> None:
    shot2, shot3 = _cinematic_shot_timestamps(30)

    assert shot2 == "00:10.000"
    assert shot3 == "00:20.000"


def test_h3_cinematic_shot_times_stay_short() -> None:
    shot2, shot3 = _cinematic_shot_timestamps(6)

    assert shot2 == "00:02.000"
    assert shot3 == "00:04.000"


def test_seedance_cinematic_prompt_uses_30_second_scenes() -> None:
    topic = TopicEntry(
        title="A rooftop duel",
        composite_score=0.9,
        recency_hours=4.0,
        source_query_timestamp=datetime.now(tz=timezone.utc),
        search_volume_signal=100.0,
    )
    style = StyleProfile(
        doc_id="sp-seedance",
        version=1,
        created_at=datetime.now(tz=timezone.utc),
        channel_url="https://youtube.com/@test",
        narration_tone=NarrationTone(sentiment_polarity=0.4),
        pacing=Pacing(avg_words_per_minute=150, avg_sentence_length_words=12.0),
        segment_structure=SegmentStructure(
            intro_present=True,
            hook_present=True,
            body_segment_count_avg=4.0,
            cta_present=True,
        ),
        visual_style=VisualStyle(composition_patterns=["wide shot"]),
        thumbnail_composition=ThumbnailComposition(
            dominant_colors=["#111111"],
            text_overlay_position="bottom-left",
            subject_framing="center",
            sample_count=5,
            lookback_days=30,
        ),
    )

    prompt = _build_cinematic_generation_prompt(
        topic,
        style,
        min_words=250,
        max_words=300,
        clip_duration_seconds=30,
    )

    assert "one 30-second clip" in prompt
    assert "Write 4 scenes" in prompt


def test_seedance_first_clip_omits_references() -> None:
    payload = _seedance_request_input("A rooftop fight.", 30, "720p", -1)
    assert "reference_images" not in payload
    assert "reference_videos" not in payload
    assert payload["prompt"] == "A rooftop fight."
    assert payload["duration"] == 30
    assert payload["resolution"] == "720p"
    assert payload["seed"] == -1


def test_seedance_later_clip_sends_image_and_video_references() -> None:
    image = "https://lh3.googleusercontent.com/d/abc123"
    video = "https://example.runpod.net/clip1.mp4"
    payload = _seedance_request_input(
        "Continue the fight.",
        30,
        "720p",
        -1,
        reference_images=[image],
        reference_videos=[video],
    )
    assert payload["reference_images"] == [image]
    assert payload["reference_videos"] == [video]
    assert "[Image1]" in payload["prompt"]
    assert "[Video1]" in payload["prompt"]
    assert payload["prompt"].startswith("Continue the fight.")


def test_drive_share_url_becomes_direct_image_url() -> None:
    assert (
        _drive_direct_image_url("https://drive.google.com/file/d/FILEID123/view")
        == "https://lh3.googleusercontent.com/d/FILEID123"
    )
    assert _drive_direct_image_url("") is None
