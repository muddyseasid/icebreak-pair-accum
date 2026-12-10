"""Schemas for the executable escort ranking with reroute tiering and disposition.

The ranking is a *pure read-only projection* over the intake batch and the floe
drift arbitration verdict.  It never feeds back into normalization, reduction or
gradient accumulation, so the existing five-mode numerical invariants and all
corridor statistics stay exactly unchanged.

Tier rules (the reroute advisory must change the ranking):

* ``primary``     -- drift below the warning line: executable escort ranks,
                     ordered by the existing canonical rank score
                     (``raw_rank_logit``) descending with canonical-key ties.
* ``alternative`` -- drift at/above the warning line but at/below the ban upper
                     limit and still eligible: rerouted legs are *demoted to the
                     alternative tier*, ordered by the same score key after every
                     primary leg.
* ``exited``      -- drift strictly above the epoch ``max_drift_kpa`` ban upper
                     limit (or otherwise quarantined): the leg exits the
                     schedule and receives no executable rank.
* ``blocked``     -- intake-masked legs (padding, ice-locked, zero tonnage, ...)
                     that never entered the numeric pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

RANKING_SCHEMA_VERSION = 1

# Tier identifiers (stable wire values).
TIER_PRIMARY = "primary"
TIER_ALTERNATIVE = "alternative"
TIER_EXITED = "exited"
TIER_BLOCKED = "blocked"

TIER_ORDER: tuple[str, ...] = (
    TIER_PRIMARY,
    TIER_ALTERNATIVE,
    TIER_EXITED,
    TIER_BLOCKED,
)

TIER_LABELS_ZH: dict[str, str] = {
    TIER_PRIMARY: "主榜执行",
    TIER_ALTERNATIVE: "备选改道",
    TIER_EXITED: "退出船期",
    TIER_BLOCKED: "不予排期",
}

# Per-leg lifecycle status / action codes.
STATUS_ESCORT_NOW = "escort_now"
STATUS_REROUTE_ALTERNATIVE = "reroute_alternative"
STATUS_WITHDRAWN_BAN_LIMIT = "withdrawn_ban_limit"
STATUS_WITHDRAWN_QUARANTINE = "withdrawn_quarantine"
STATUS_INTAKE_MASKED = "intake_masked"

ACTION_ESCORT_NOW = "escort_immediately"
ACTION_STANDBY_DETOUR = "standby_detour"
ACTION_EXIT_SCHEDULE = "exit_schedule"
ACTION_HOLD_NOT_SCHEDULED = "do_not_schedule"

# Disposition modes for the whole batch / corridor.
MODE_STANDARD_ESCORT = "standard_escort"
MODE_TIERED_ESCORT = "tiered_escort"
MODE_CONTROLLED_DETOUR = "controlled_detour"
MODE_CLOSURE_SUPPLY_EMERGENCY = "closure_supply_emergency"
MODE_NO_EXECUTABLE_SCHEDULE = "no_executable_schedule"

CORRIDOR_OPEN_ESCORTED = "open_escorted"
CORRIDOR_DETOUR_ESCORTED = "detour_escorted"
CORRIDOR_CLOSED_BAN = "closed_ban"
CORRIDOR_BLOCKED = "blocked"
CORRIDOR_EMPTY = "empty"

# Default warning ratio shared with ``floe_drift_arbiter.ArbiterConfig``.
DEFAULT_DRIFT_WARN_RATIO = 0.85

BAN_LIMIT_REASON = "floe_drift_over_ban_limit"


def _round9(value: float) -> float:
    try:
        return round(float(value), 9)
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class EscortRankEntry:
    """One leg in the executable escort ranking (or in a non-ranked tier)."""

    canonical_key: tuple[str, int, str]
    voyage_id: str
    leg_seq: int
    vessel_id: str
    corridor: str
    tier: str
    status: str
    action: str
    rank: int | None
    tier_rank: int | None
    score: float
    group_weight: float
    floe_drift_kpa: float
    warn_line_kpa: float
    ban_limit_kpa: float
    reroute_recommended: bool
    reason_code: str | None
    rationale: str

    @property
    def key_list(self) -> list[str | int]:
        return [self.voyage_id, self.leg_seq, self.vessel_id]

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "tier_rank": self.tier_rank,
            "tier": self.tier,
            "tier_label": TIER_LABELS_ZH.get(self.tier, self.tier),
            "status": self.status,
            "action": self.action,
            "canonical_key": list(self.canonical_key),
            "voyage_id": self.voyage_id,
            "leg_seq": self.leg_seq,
            "vessel_id": self.vessel_id,
            "corridor": self.corridor,
            "rank_score": _round9(self.score),
            "group_weight": _round9(self.group_weight),
            "floe_drift_kpa": _round9(self.floe_drift_kpa),
            "warn_line_kpa": _round9(self.warn_line_kpa),
            "ban_limit_kpa": _round9(self.ban_limit_kpa),
            "reroute_recommended": self.reroute_recommended,
            "reason_code": self.reason_code,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class CorridorDisposition:
    """Corridor-scoped operational disposition."""

    corridor: str
    status: str
    status_label: str
    primary_count: int
    alternative_count: int
    exited_count: int
    blocked_count: int
    full_closure: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "corridor": self.corridor,
            "status": self.status,
            "status_label": self.status_label,
            "primary_count": self.primary_count,
            "alternative_count": self.alternative_count,
            "exited_count": self.exited_count,
            "blocked_count": self.blocked_count,
            "full_closure": self.full_closure,
            "note": self.note,
        }


@dataclass(frozen=True)
class EscortDisposition:
    """Human-readable operational disposition balancing closure vs detour."""

    mode: str
    mode_label: str
    headline: str
    policy: str
    full_line_closure_recommended: bool
    open_corridors: tuple[str, ...]
    detour_corridors: tuple[str, ...]
    closure_corridors: tuple[str, ...]
    corridor_dispositions: tuple[CorridorDisposition, ...]
    supply_assessment: str
    ice_trap_assessment: str
    instructions: tuple[str, ...]
    counts: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "mode_label": self.mode_label,
            "headline": self.headline,
            "policy": self.policy,
            "full_line_closure_recommended": self.full_line_closure_recommended,
            "open_corridors": list(self.open_corridors),
            "detour_corridors": list(self.detour_corridors),
            "closure_corridors": list(self.closure_corridors),
            "corridor_dispositions": [item.to_dict() for item in self.corridor_dispositions],
            "supply_assessment": self.supply_assessment,
            "ice_trap_assessment": self.ice_trap_assessment,
            "instructions": list(self.instructions),
            "counts": dict(self.counts),
        }


@dataclass(frozen=True)
class EscortRanking:
    """Deterministic, replay-stable escort ranking report for one batch."""

    batch_key: str | None
    epoch_id: str
    schema_version: int
    ban_limit_kpa: float
    warn_line_kpa: float
    warn_ratio: float
    active_digest: str | None
    ranking_digest: str
    total_received: int
    future_leaked_count: int
    entries: tuple[EscortRankEntry, ...]
    ranks: tuple[EscortRankEntry, ...]
    primary: tuple[EscortRankEntry, ...]
    alternatives: tuple[EscortRankEntry, ...]
    exited: tuple[EscortRankEntry, ...]
    blocked: tuple[EscortRankEntry, ...]
    disposition: EscortDisposition

    @property
    def counts(self) -> dict[str, int]:
        return {
            "total_received": self.total_received,
            "future_leaked": self.future_leaked_count,
            "primary": len(self.primary),
            "alternative": len(self.alternatives),
            "exited": len(self.exited),
            "blocked": len(self.blocked),
            "executable": len(self.ranks),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "batch_key": self.batch_key,
            "epoch_id": self.epoch_id,
            "ban_limit_kpa": _round9(self.ban_limit_kpa),
            "warn_line_kpa": _round9(self.warn_line_kpa),
            "warn_ratio": self.warn_ratio,
            "active_digest": self.active_digest,
            "ranking_digest": self.ranking_digest,
            "total_received": self.total_received,
            "future_leaked_count": self.future_leaked_count,
            "counts": self.counts,
            # Canonical executable escort order: primary ranks first, demoted
            # reroute alternatives after every primary leg.
            "ranks": [item.to_dict() for item in self.ranks],
            # Compatibility aliases for callers expecting a list-style key.
            "rankings": [item.to_dict() for item in self.ranks],
            "ranked_legs": [item.to_dict() for item in self.ranks],
            "rank_list": [item.to_dict() for item in self.ranks],
            "primary": [item.to_dict() for item in self.primary],
            "alternatives": [item.to_dict() for item in self.alternatives],
            "exited": [item.to_dict() for item in self.exited],
            "blocked": [item.to_dict() for item in self.blocked],
            # Every watermark-accepted evaluated leg in canonical intake order.
            "entries": [item.to_dict() for item in self.entries],
            "disposition": self.disposition.to_dict(),
        }
