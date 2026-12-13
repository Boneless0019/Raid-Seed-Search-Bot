"""Builds the raid request command for SysBot raid bots (SVRaidBot and forks).

Story progress comes from the seed file when it has one (the "stage" in a raid
tool's export, where stage 4 means 6★ unlocked, i.e. story progress 6).

Those bots take ``ra <seed> <difficulty 1-7> <story progress 3-6>`` and refuse
combinations the game can't produce:

    story progress 6 -> difficulty 3 to 7
    story progress 5 -> difficulty 3 to 5
    story progress 4 -> difficulty 1 to 4
    story progress 3 -> difficulty 1 to 3
"""

from __future__ import annotations

from typing import Optional

from .data import RaidSeed

ALLOWED_LEVELS = {6: range(3, 8), 5: range(3, 6), 4: range(1, 5), 3: range(1, 4)}
LOW_STAR_REWARDS = {"1 star shiny", "2 star shiny", "3 star shiny"}


def is_compatible(level: int, story_progress: int) -> bool:
    return level in ALLOWED_LEVELS.get(story_progress, ())


def pick_story_progress(seed: RaidSeed) -> Optional[int]:
    """Story progress to request with, or None if the raid has no usable difficulty."""
    level = seed.level
    if level is None:
        return None
    if seed.story_progress is not None and is_compatible(level, seed.story_progress):
        return seed.story_progress
    # Same starting choice the original bot made...
    preferred = 3 if seed.rewards_text.strip().lower() in LOW_STAR_REWARDS else 5
    if is_compatible(level, preferred):
        return preferred
    # ...but never send a combination the raid bot will reject.
    for progress in sorted(ALLOWED_LEVELS, key=lambda p: abs(p - preferred)):
        if is_compatible(level, progress):
            return progress
    return None


def raid_command(seed: RaidSeed, prefix: str = "$") -> Optional[str]:
    progress = pick_story_progress(seed)
    if progress is None:
        return None
    return f"{prefix}ra {seed.seed} {seed.level} {progress}"
