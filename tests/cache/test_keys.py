"""Millisecond-accurate clip tags shared by media commands."""

from __future__ import annotations

import pytest

from vidprism.cache import (
    clip_cache_tag,
)
from vidprism.models import ClipRange


@pytest.mark.parametrize(
    ("clip", "expected"),
    [
        (None, "full"),
        (ClipRange(0.0, 10.0), "0s-10s"),
        (ClipRange(83.5, 85.5), "83p5s-85p5s"),
        (ClipRange(84.5, 86.5), "84p5s-86p5s"),
        (ClipRange(83.05, 83.5), "83p05s-83p5s"),
        (ClipRange(83.005, None), "83p005s-end"),
        (ClipRange(59.9999, 60.0), "60s-60s"),
    ],
)
def test_clip_cache_tag_millisecond_accurate_and_dot_free(clip: ClipRange | None, expected: str) -> None:
    tag = clip_cache_tag(clip)
    assert tag == expected
    assert "." not in tag
