"""HLS playlist rendering.

The master playlist is the single entry point. In the healthy state it lists
both variant playlists. The high variant is only published while the high
tier has fully fetched every segment of the low tier's latest-three window
(the engine decides ``healthy``/``dropped``).

Both media playlists are rendered from the SAME window indices, the same
segment duration and the same program-time epoch, so the windows opened from
one master are guaranteed consistent.
"""
from __future__ import annotations

import math
from typing import Iterable

from .media import RENDITIONS, WINDOW_SIZE, iso_for_program_time, window_indices

MASTER_PATH = "/hls/master.m3u8"
LOW_PLAYLIST_PATH = "/hls/low.m3u8"
HIGH_PLAYLIST_PATH = "/hls/high.m3u8"


def _extinf(duration: float) -> str:
    # HLS EXTINF values are decimal seconds; keep three decimals.
    return f"#EXTINF:{duration:.3f},"


def render_master(*, edge: int, status: str, drop_reason: str | None = None,
                  missing: Iterable[int] = ()) -> str:
    """Render the master (main) playlist.

    The low variant is always present because the low progression is the
    control clock and never faults. The high variant line is included only when
    the high tier completely covers the current low last-3 window. While the
    high tier is dropped it exits the master entirely (an explicit drill
    signal; details live in /api/state).
    """
    win_start, win_end = window_indices(edge, WINDOW_SIZE)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f"# Drill: edge={edge} window=[{win_start},{win_end}) high={status}",
    ]
    if status == "dropped":
        miss = ",".join(str(i) for i in missing) or "-"
        lines.append(f"# Drill: high variant EXITED (missing=[{miss}] "
                     f"reason={drop_reason or 'incomplete_window'})")
    # Low first: a default HLS client lands on the healthy tier.
    low = RENDITIONS["low"]
    lines.append(
        f'#EXT-X-STREAM-INF:BANDWIDTH={low.bandwidth},'
        f'RESOLUTION={low.resolution},NAME="{low.label}"'
    )
    lines.append("low.m3u8")
    if status == "healthy":
        high = RENDITIONS["high"]
        lines.append(
            f'#EXT-X-STREAM-INF:BANDWIDTH={high.bandwidth},'
            f'RESOLUTION={high.resolution},NAME="{high.label}"'
        )
        lines.append("high.m3u8")
    return "\n".join(lines) + "\n"


def render_media_playlist(rendition: str, *, edge: int,
                         segment_duration: float,
                         window_size: int = WINDOW_SIZE) -> str:
    """Render a variant media playlist for the current shared window."""
    if rendition not in RENDITIONS:
        raise ValueError(f"unknown rendition {rendition!r}")
    start, end = window_indices(edge, window_size)
    target = max(1, int(math.ceil(segment_duration - 1e-9)))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target}",
        f"#EXT-X-MEDIA-SEQUENCE:{start}",
        f"#EXT-X-PROGRAM-DATE-TIME:{iso_for_program_time(start * segment_duration)}",
        f"# Drill: rendition={rendition} window=[{start},{end}) "
        f"program_time=[{start * segment_duration:.1f}s,"
        f"{end * segment_duration:.1f}s)",
    ]
    for index in range(start, end):
        lines.append(_extinf(segment_duration))
        lines.append(f"segments/{rendition}/seg_{index:03d}.ts")
    # The drill is a manually advanced live edge, so no ENDLIST (sliding window).
    return "\n".join(lines) + "\n"


def parse_media_window(text: str) -> dict:
    """Tiny parser used by verification: extract sequence + segment URIs + PDT."""
    sequence = None
    pdt = None
    uris: list[str] = []
    durations: list[float] = []
    pending_dur: float | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
            sequence = int(line.split(":", 1)[1])
        elif line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            pdt = line.split(":", 1)[1]
        elif line.startswith("#EXTINF:"):
            pending_dur = float(line.split(":", 1)[1].rstrip(","))
        elif line and not line.startswith("#"):
            uris.append(line)
            if pending_dur is not None:
                durations.append(pending_dur)
                pending_dur = None
    return {"sequence": sequence, "pdt": pdt, "uris": uris, "durations": durations}
