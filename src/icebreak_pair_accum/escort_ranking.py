"""Compatibility module for the executable escort ranking feature.

The canonical implementation lives in :mod:`icebreak_pair_accum.escort_rank`;
this flat module re-exports its public API for callers that prefer
``icebreak_pair_accum.escort_ranking`` as the import path.
"""

from __future__ import annotations

from .escort_rank import (
    DEFAULT_DRIFT_WARN_RATIO,
    RANKING_SCHEMA_VERSION,
    TIER_ALTERNATIVE,
    TIER_BLOCKED,
    TIER_EXITED,
    TIER_PRIMARY,
    CorridorDisposition,
    EscortDisposition,
    EscortRankEntry,
    EscortRankFacade,
    EscortRankPlanner,
    EscortRanker,
    EscortRanking,
    build_escort_ranking,
)

__all__ = [
    "EscortRankPlanner",
    "EscortRanker",
    "EscortRankFacade",
    "EscortRanking",
    "EscortRankEntry",
    "EscortDisposition",
    "CorridorDisposition",
    "build_escort_ranking",
    "RANKING_SCHEMA_VERSION",
    "DEFAULT_DRIFT_WARN_RATIO",
    "TIER_PRIMARY",
    "TIER_ALTERNATIVE",
    "TIER_EXITED",
    "TIER_BLOCKED",
]
