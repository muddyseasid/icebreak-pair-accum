"""Facade service turning drift verdicts into an executable escort ranking.

The planner is stateless and pure: the same candidate batch and epoch rule
always produce identical ranking data, regardless of whether the upstream
numeric reduction ran item-by-item, in micro-batches, fully merged, shuffled,
sharded, or after a process restart.  Replaying a committed ``batch_key``
returns the persisted ranking and never rebuilds or rewrites the board.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import replace
from typing import Any, Sequence

from icebreak_pair_accum.floe_drift_arbiter.facade import FloeDriftArbiter
from icebreak_pair_accum.floe_drift_arbiter.schemas import ArbiterConfig, DriftAuditReport, FloeWeightDecision
from icebreak_pair_accum.packice_leg_intake.facade import LegIntakeFacade
from icebreak_pair_accum.packice_leg_intake.schemas import (
    EvaluatedLeg,
    FilteredLegBatch,
    IntakePolicy,
    LegCandidate,
)
from icebreak_pair_accum.polar_epoch_store.schemas import PolarEpochRule

from .schemas import (
    ACTION_ESCORT_NOW,
    ACTION_EXIT_SCHEDULE,
    ACTION_HOLD_NOT_SCHEDULED,
    ACTION_STANDBY_DETOUR,
    BAN_LIMIT_REASON,
    CORRIDOR_BLOCKED,
    CORRIDOR_CLOSED_BAN,
    CORRIDOR_DETOUR_ESCORTED,
    CORRIDOR_EMPTY,
    CORRIDOR_OPEN_ESCORTED,
    DEFAULT_DRIFT_WARN_RATIO,
    MODE_CLOSURE_SUPPLY_EMERGENCY,
    MODE_CONTROLLED_DETOUR,
    MODE_NO_EXECUTABLE_SCHEDULE,
    MODE_STANDARD_ESCORT,
    MODE_TIERED_ESCORT,
    RANKING_SCHEMA_VERSION,
    STATUS_ESCORT_NOW,
    STATUS_INTAKE_MASKED,
    STATUS_REROUTE_ALTERNATIVE,
    STATUS_WITHDRAWN_BAN_LIMIT,
    STATUS_WITHDRAWN_QUARANTINE,
    TIER_ALTERNATIVE,
    TIER_BLOCKED,
    TIER_EXITED,
    TIER_ORDER,
    TIER_PRIMARY,
    CorridorDisposition,
    EscortDisposition,
    EscortRankEntry,
    EscortRanking,
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def rank_sort_key(entry: EscortRankEntry) -> tuple[Any, ...]:
    """Deterministic within-tier order: rank score desc, canonical key asc."""
    return (
        -_safe_float(entry.score, float("-inf")) if math.isfinite(entry.score) else float("inf"),
        entry.canonical_key[0],
        entry.canonical_key[1],
        entry.canonical_key[2],
        entry.corridor,
    )


def _canonical_leg_sort_key(leg: EvaluatedLeg) -> tuple[Any, ...]:
    cand = leg.candidate
    return (
        cand.voyage_id,
        cand.leg_seq,
        cand.vessel_id,
        cand.corridor,
        cand.observed_ts,
        1 if cand.is_padding else 0,
    )


class _MergedFiltered:
    """Structural stand-in for a merged chunk ``FilteredLegBatch``."""

    def __init__(
        self,
        epoch_id: str,
        legs: tuple[EvaluatedLeg, ...],
        active_digest: str | None,
        total_received: int,
        future_leaked_count: int,
    ) -> None:
        self.epoch_id = epoch_id
        self.legs = legs
        self.active_digest = active_digest
        self.total_received = total_received
        self.future_leaked_count = future_leaked_count


class _MergedDrift:
    """Structural stand-in for a merged chunk ``DriftAuditReport``."""

    def __init__(self, epoch_id: str, decisions: tuple[FloeWeightDecision, ...]) -> None:
        self.epoch_id = epoch_id
        self.decisions = decisions


class EscortRankPlanner:
    """Builds tiered, executable escort rankings and operational dispositions."""

    def __init__(self, warn_ratio: float = DEFAULT_DRIFT_WARN_RATIO) -> None:
        ratio = float(warn_ratio)
        if not 0.0 < ratio <= 1.0:
            raise ValueError("warn_ratio must lie in (0, 1]")
        self._warn_ratio = ratio
        self._intake = LegIntakeFacade()
        self._arbiter = FloeDriftArbiter()

    # ------------------------------------------------------------------ inputs
    def thresholds(
        self,
        rule: PolarEpochRule | None = None,
        ban_limit_kpa: float | None = None,
        warn_ratio: float | None = None,
    ) -> tuple[float, float, float]:
        ban = _safe_float(
            ban_limit_kpa if ban_limit_kpa is not None
            else (rule.max_drift_kpa if rule is not None else ArbiterConfig.max_drift_kpa),
            default=ArbiterConfig.max_drift_kpa,
        )
        ratio = float(warn_ratio if warn_ratio is not None else self._warn_ratio)
        if ban < 0.0:
            raise ValueError("ban_limit_kpa must be non-negative")
        return ban, ban * ratio, ratio

    def plan_candidates(
        self,
        candidates: Sequence[LegCandidate | dict[str, Any]],
        rule: PolarEpochRule,
        *,
        batch_key: str | None = None,
        warn_ratio: float | None = None,
    ) -> EscortRanking:
        """Run canonical intake + drift arbitration, then project the ranking.

        Accepts ``LegCandidate`` objects or raw payload dicts.  Intake applies
        the causal watermark and canonical ordering, so the result is invariant
        to caller input order or chunking.
        """
        if candidates and isinstance(candidates[0], dict):
            legs = self._intake.parse_candidates(candidates)  # type: ignore[arg-type]
        else:
            legs = tuple(item for item in candidates if isinstance(item, LegCandidate))
        policy = IntakePolicy(epoch_id=rule.epoch_id, watermark_ts=rule.watermark_ts)
        filtered = self._intake.filter_and_order(legs, policy)
        config = ArbiterConfig(
            epoch_id=rule.epoch_id,
            max_drift_kpa=rule.max_drift_kpa,
            temperature=rule.temperature,
            drift_warn_ratio=float(warn_ratio if warn_ratio is not None else self._warn_ratio),
        )
        drift = self._arbiter.arbitrate_batch(filtered, config)
        return self.plan(filtered, drift, rule=rule, batch_key=batch_key, warn_ratio=warn_ratio)

    def plan_pairs(
        self,
        pairs: Sequence[tuple[EvaluatedLeg, FloeWeightDecision]],
        rule: PolarEpochRule,
        *,
        batch_key: str | None = None,
        active_digest: str | None = None,
        total_received: int | None = None,
        future_leaked_count: int = 0,
        warn_ratio: float | None = None,
    ) -> EscortRanking:
        """Merge per-chunk ``(EvaluatedLeg, Decision)`` pairs into one board.

        Used by the five-mode parity harness where each chunk is processed
        separately.  Pairs are re-canonicalized here, making the merged board
        identical to a full-batch projection.
        """
        ordered = sorted(pairs, key=lambda pair: _canonical_leg_sort_key(pair[0]))
        merged_filtered = _MergedFiltered(
            epoch_id=rule.epoch_id,
            legs=tuple(leg for leg, _ in ordered),
            active_digest=active_digest,
            total_received=len(ordered) if total_received is None else int(total_received),
            future_leaked_count=int(future_leaked_count),
        )
        merged_drift = _MergedDrift(
            epoch_id=rule.epoch_id,
            decisions=tuple(decision for _, decision in ordered),
        )
        return self._build(
            merged_filtered,  # type: ignore[arg-type]
            merged_drift,  # type: ignore[arg-type]
            rule=rule,
            batch_key=batch_key,
            ban_limit_kpa=None,
            warn_ratio=warn_ratio,
        )

    def plan(
        self,
        filtered: FilteredLegBatch,
        drift: DriftAuditReport,
        rule: PolarEpochRule | None = None,
        *,
        batch_key: str | None = None,
        ban_limit_kpa: float | None = None,
        warn_ratio: float | None = None,
    ) -> EscortRanking:
        """Project an already-filtered batch and drift report into a ranking."""
        return self._build(
            filtered,
            drift,
            rule=rule,
            batch_key=batch_key,
            ban_limit_kpa=ban_limit_kpa,
            warn_ratio=warn_ratio,
        )

    # ------------------------------------------------------------- classification
    def _classify(
        self,
        leg: EvaluatedLeg,
        decision: FloeWeightDecision | None,
        ban: float,
        warn: float,
    ) -> EscortRankEntry:
        cand = leg.candidate
        drift_value = _safe_float(cand.floe_drift_kpa)
        raw_drift = float(cand.floe_drift_kpa) if isinstance(cand.floe_drift_kpa, (int, float)) else 0.0
        finite_drift = math.isfinite(raw_drift)
        score_value = float(cand.raw_rank_logit) if math.isfinite(float(cand.raw_rank_logit)) else 0.0
        reroute_flag = bool(decision.reroute_recommended if decision is not None else False)
        weight = _safe_float(decision.group_weight if decision is not None else 0.0)

        common: dict[str, Any] = dict(
            canonical_key=leg.canonical_key,
            voyage_id=cand.voyage_id,
            leg_seq=cand.leg_seq,
            vessel_id=cand.vessel_id,
            corridor=cand.corridor,
            score=score_value,
            group_weight=weight,
            floe_drift_kpa=drift_value,
            warn_line_kpa=warn,
            ban_limit_kpa=ban,
            reroute_recommended=reroute_flag,
        )

        if leg.is_masked:
            reason = leg.mask_reason or "intake_masked"
            return EscortRankEntry(
                **common,
                tier=TIER_BLOCKED,
                status=STATUS_INTAKE_MASKED,
                action=ACTION_HOLD_NOT_SCHEDULED,
                rank=None,
                tier_rank=None,
                reason_code=reason,
                rationale="航段在接入阶段被掩码（%s），不进入船期名次与任何统计。" % reason,
            )

        over_ban = (not finite_drift) or raw_drift > ban
        quarantined = bool(decision is not None and decision.quarantined)
        if quarantined or over_ban:
            if finite_drift and raw_drift > ban:
                reason_code = BAN_LIMIT_REASON
                status = STATUS_WITHDRAWN_BAN_LIMIT
                rationale = (
                    f"浮冰漂移挤压 {raw_drift:.1f} kPa 越过禁航上限 {ban:.1f} kPa，"
                    "该航段退出本期船期，不得硬闯。"
                )
            else:
                reason_code = (
                    decision.quarantine_reason
                    if decision is not None and decision.quarantine_reason
                    else "quarantined"
                )
                status = STATUS_WITHDRAWN_QUARANTINE
                rationale = (
                    f"航段被浮冰裁决隔离（{reason_code}），零权重且退出本期船期。"
                )
            return EscortRankEntry(
                **common,
                tier=TIER_EXITED,
                status=status,
                action=ACTION_EXIT_SCHEDULE,
                rank=None,
                tier_rank=None,
                reason_code=reason_code,
                rationale=rationale,
            )

        in_warning_zone = reroute_flag or (finite_drift and raw_drift >= warn)
        if in_warning_zone:
            return EscortRankEntry(
                **common,
                tier=TIER_ALTERNATIVE,
                status=STATUS_REROUTE_ALTERNATIVE,
                action=ACTION_STANDBY_DETOUR,
                rank=None,
                tier_rank=None,
                reason_code="reroute_warning_zone",
                rationale=(
                    f"浮冰漂移 {raw_drift:.1f} kPa 已触及/越过警戒线 {warn:.1f} kPa"
                    f"（未越禁航上限 {ban:.1f} kPa）：改道提示生效，"
                    "该航段降为备选，排在全部主榜航段之后，"
                    "待改道方案确认并配破冰护航后启用。"
                ),
            )

        return EscortRankEntry(
            **common,
            tier=TIER_PRIMARY,
            status=STATUS_ESCORT_NOW,
            action=ACTION_ESCORT_NOW,
            rank=None,
            tier_rank=None,
            reason_code=None,
            rationale=(
                f"浮冰漂移 {raw_drift:.1f} kPa 低于警戒线 {warn:.1f} kPa，"
                "冰情在禁航裕度内，按既有拼配排序进入主榜，可执行护航。"
            ),
        )

    # ------------------------------------------------------------------- build
    def _build(
        self,
        filtered: FilteredLegBatch | _MergedFiltered,
        drift: DriftAuditReport | _MergedDrift,
        rule: PolarEpochRule | None,
        batch_key: str | None,
        ban_limit_kpa: float | None,
        warn_ratio: float | None,
    ) -> EscortRanking:
        ban, warn, ratio = self.thresholds(rule, ban_limit_kpa, warn_ratio)
        epoch_id = getattr(filtered, "epoch_id", None) or (rule.epoch_id if rule else "unknown")

        # The arbiter emits one decision per evaluated leg in the same order.
        decisions = tuple(drift.decisions)
        by_key: dict[tuple[str, int, str], FloeWeightDecision] = {}
        for decision in decisions:
            by_key.setdefault(decision.canonical_key, decision)

        entries: list[EscortRankEntry] = []
        for index, leg in enumerate(filtered.legs):
            decision = decisions[index] if index < len(decisions) else by_key.get(leg.canonical_key)
            entries.append(self._classify(leg, decision, ban, warn))

        tier_indices: dict[str, list[int]] = {tier: [] for tier in TIER_ORDER}
        for idx, entry in enumerate(entries):
            tier_indices[entry.tier].append(idx)

        sorted_by_tier: dict[str, list[int]] = {}
        overrides: dict[int, tuple[int | None, int | None]] = {}
        global_rank = 0
        for tier in TIER_ORDER:
            idxs = tier_indices[tier]
            if tier in (TIER_PRIMARY, TIER_ALTERNATIVE):
                ordered = sorted(idxs, key=lambda i: rank_sort_key(entries[i]))
            else:
                ordered = sorted(
                    idxs,
                    key=lambda i: (
                        entries[i].canonical_key[0],
                        entries[i].canonical_key[1],
                        entries[i].canonical_key[2],
                        entries[i].corridor,
                    ),
                )
            sorted_by_tier[tier] = ordered
            for tier_rank, position in enumerate(ordered, start=1):
                if tier in (TIER_PRIMARY, TIER_ALTERNATIVE):
                    global_rank += 1
                    overrides[position] = (global_rank, tier_rank)
                else:
                    overrides[position] = (None, tier_rank)

        final_entries = tuple(
            replace(entry, rank=overrides[i][0], tier_rank=overrides[i][1])
            for i, entry in enumerate(entries)
        )
        primary = tuple(final_entries[i] for i in sorted_by_tier[TIER_PRIMARY])
        alternatives = tuple(final_entries[i] for i in sorted_by_tier[TIER_ALTERNATIVE])
        exited = tuple(final_entries[i] for i in sorted_by_tier[TIER_EXITED])
        blocked = tuple(final_entries[i] for i in sorted_by_tier[TIER_BLOCKED])
        ranks = primary + alternatives

        counts = {
            "primary": len(primary),
            "alternative": len(alternatives),
            "exited": len(exited),
            "blocked": len(blocked),
        }
        corridor_dispositions = self._build_corridor_dispositions(final_entries)
        disposition = self._build_disposition(
            counts=counts,
            corridors=corridor_dispositions,
            primary=primary,
            alternatives=alternatives,
            exited=exited,
        )

        total_received = getattr(filtered, "total_received", None)
        if total_received is None:
            summary = getattr(filtered, "summary", None)
            total_received = getattr(summary, "total_received", len(entries)) if summary else len(entries)
        future_leaked = getattr(filtered, "future_leaked_count", None)
        if future_leaked is None:
            summary = getattr(filtered, "summary", None)
            future_leaked = getattr(summary, "future_leaked_count", 0) if summary else 0
        active_digest = getattr(filtered, "active_digest", None)

        digest = self._compute_digest(epoch_id, ban, warn, final_entries, active_digest)

        return EscortRanking(
            batch_key=batch_key,
            epoch_id=epoch_id,
            schema_version=RANKING_SCHEMA_VERSION,
            ban_limit_kpa=ban,
            warn_line_kpa=warn,
            warn_ratio=ratio,
            active_digest=active_digest,
            ranking_digest=digest,
            total_received=int(total_received),
            future_leaked_count=int(future_leaked),
            entries=final_entries,
            ranks=ranks,
            primary=primary,
            alternatives=alternatives,
            exited=exited,
            blocked=blocked,
            disposition=disposition,
        )

    # ------------------------------------------------------------- disposition
    def _build_corridor_dispositions(
        self, entries: Sequence[EscortRankEntry]
    ) -> tuple[CorridorDisposition, ...]:
        buckets: dict[str, dict[str, int]] = {}
        for entry in entries:
            bucket = buckets.setdefault(
                entry.corridor,
                {"primary": 0, "alternative": 0, "exited": 0, "blocked": 0},
            )
            bucket[entry.tier] += 1

        result: list[CorridorDisposition] = []
        for corridor in sorted(buckets):
            c = buckets[corridor]
            p, a, e, b = c["primary"], c["alternative"], c["exited"], c["blocked"]
            if p > 0:
                status, label, closure = CORRIDOR_OPEN_ESCORTED, "主榜护航", False
                note = f"{p} 个航段在警戒线内，按名次立即护航；改道/退出航段不改变本航道主序与统计。"
            elif a > 0:
                status, label, closure = CORRIDOR_DETOUR_ESCORTED, "受控绕航备选", False
                note = (
                    f"本航道 {a} 个航段处于警戒区但未越禁航上限，降为备选；"
                    "须在破冰护航下按改道预案绕航，警惕冰困。"
                )
            elif e > 0:
                status, label, closure = CORRIDOR_CLOSED_BAN, "越限封航", True
                note = f"{e} 个航段越过禁航上限退出船期，本航道按封航处置，禁止硬闯。"
            elif b > 0:
                status, label, closure = CORRIDOR_BLOCKED, "接入掩码/封冻", True
                note = f"{b} 个航段因封冻禁航、零舱位或占位等掩码未入船期。"
            else:
                status, label, closure = CORRIDOR_EMPTY, "无候选", False
                note = "本航道无候选航段。"
            result.append(
                CorridorDisposition(
                    corridor=corridor,
                    status=status,
                    status_label=label,
                    primary_count=p,
                    alternative_count=a,
                    exited_count=e,
                    blocked_count=b,
                    full_closure=closure,
                    note=note,
                )
            )
        return tuple(result)

    def _build_disposition(
        self,
        counts: dict[str, int],
        corridors: tuple[CorridorDisposition, ...],
        primary: tuple[EscortRankEntry, ...],
        alternatives: tuple[EscortRankEntry, ...],
        exited: tuple[EscortRankEntry, ...],
    ) -> EscortDisposition:
        p, a, e = counts["primary"], counts["alternative"], counts["exited"]
        open_corridors = tuple(c.corridor for c in corridors if c.status == CORRIDOR_OPEN_ESCORTED)
        detour_corridors = tuple(c.corridor for c in corridors if c.status == CORRIDOR_DETOUR_ESCORTED)
        closure_corridors = tuple(c.corridor for c in corridors if c.full_closure)

        if p > 0 and a == 0 and e == 0:
            mode = MODE_STANDARD_ESCORT
            mode_label = "主榜正常护航"
            headline = f"本批 {p} 个主榜航段全部低于警戒线，按既有排序给出可执行护航名次，无需改道或封航。"
            policy = "按名次逐段编入破冰护航序列，保持规范航速与通信值守。"
            closure_recommended = False
        elif p > 0:
            mode = MODE_TIERED_ESCORT
            mode_label = "分层护航：主榜执行＋改道备选＋越限退出"
            parts = [f"{p} 个主榜航段按原排序立即执行护航"]
            if a:
                parts.append(f"{a} 个警戒航段降为备选改道")
            if e:
                parts.append(f"{e} 个越禁航上限航段退出船期")
            headline = "；".join(parts) + "。改道提示已影响名次：临界航道不再占据主榜前列。"
            policy = (
                "主榜相对排序与全部统计保持不变；警戒区航段整体降入备选，"
                "仅在主榜运力不足或冰情继续发展时按预案启用；越限航段一律退出。"
            )
            closure_recommended = False
        elif a > 0:
            mode = MODE_CONTROLLED_DETOUR
            mode_label = "无主榜航段：受控绕航保供"
            headline = (
                f"主榜已无可立即执行航段，{a} 个警戒航段降为备选；"
                "建议在破冰船护航与冰困预案下实施绕航以保障极昼补给。"
            )
            policy = (
                "不整线封航、也不无护航硬闯：启用备选改道航段，逐段确认漂移趋势，"
                "护航船前置、限速通过并保留折返与救援余量。"
            )
            closure_recommended = False
        elif e > 0:
            mode = MODE_CLOSURE_SUPPLY_EMERGENCY
            mode_label = "越限封航＋极昼补给应急"
            closed = "、".join(closure_corridors) or "相关航道"
            headline = (
                f"{e} 个航段越过禁航上限且无主榜/备选航段，建议对 {closed} 执行封航；"
                "同步启动极昼补给应急，避免封航误了科考站补给窗口。"
            )
            policy = (
                "安全优先执行航道封航，禁止越过禁航上限硬闯；"
                "同时调度替代航道、前置补给或顺延下一窗口，并向科考站同步供给计划。"
            )
            closure_recommended = True
        else:
            mode = MODE_NO_EXECUTABLE_SCHEDULE
            mode_label = "本批无可执行航段"
            headline = "本批没有通过水位与接入校验的可执行航段（候选均为未来观测或掩码项），暂不生成护航序列。"
            policy = "补齐有效船期或等待下一观测水位后重新提交；不据此实施封航。"
            closure_recommended = False

        instructions: list[str] = []
        for entry in primary[:12]:
            instructions.append(
                f"主榜第 {entry.rank} 名：{entry.voyage_id}#{entry.leg_seq} {entry.vessel_id} "
                f"（{entry.corridor}）排序分 {entry.score:.3f}、漂移 {entry.floe_drift_kpa:.1f} kPa"
                "——立即编入护航序列执行。"
            )
        if len(primary) > 12:
            instructions.append(f"主榜其余 {len(primary) - 12} 个航段按名次顺序依次执行。")
        for entry in alternatives[:12]:
            instructions.append(
                f"备选第 {entry.tier_rank} 位（总名次 {entry.rank}）：{entry.voyage_id}#{entry.leg_seq} "
                f"{entry.vessel_id}（{entry.corridor}）漂移 {entry.floe_drift_kpa:.1f} kPa 处警戒区——"
                "暂不进入主榜；改道方案确认后由破冰船护航启用，漂移触及禁航上限即撤回。"
            )
        if len(alternatives) > 12:
            instructions.append(f"备选其余 {len(alternatives) - 12} 个航段按同序待命。")
        for entry in exited[:12]:
            instructions.append(
                f"退出：{entry.voyage_id}#{entry.leg_seq} {entry.vessel_id}（{entry.corridor}）"
                f"漂移 {entry.floe_drift_kpa:.1f} kPa > 禁航上限 {entry.ban_limit_kpa:.1f} kPa——"
                "移出本期船期并通知调度与补给站，禁止硬闯。"
            )
        closure_bits: list[str] = []
        if closure_corridors:
            closure_bits.append("封航 " + "、".join(closure_corridors))
        if open_corridors:
            closure_bits.append("主榜护航 " + "、".join(open_corridors))
        if detour_corridors:
            closure_bits.append("受控绕航 " + "、".join(detour_corridors))
        if closure_bits:
            instructions.append("航道处置：" + "；".join(closure_bits) + "。")
        if not instructions:
            instructions.append("无具体航段指令：本批缺少可排期候选，请核对输入后重新提交。")

        supply_assessment = (
            "极昼补给窗口有限，全线封航虽最稳妥却会延误科考站补给；"
            "本处置优先以主榜护航和受控绕航保住供给，仅在所有航段均越过禁航上限时才封航，"
            "并同步启动替代航线/前置补给等应急安排。"
        )
        ice_trap_assessment = (
            "绕航保供与冰困风险并存：警戒区改道航段仍可能遭遇浮冰挤压，"
            "必须由破冰船护航、限速通过、设置冰情检查点与折返/救援预案；"
            "若漂移继续上升至禁航上限，立即放弃绕航并撤回，不得抱侥幸硬闯。"
        )

        return EscortDisposition(
            mode=mode,
            mode_label=mode_label,
            headline=headline,
            policy=policy,
            full_line_closure_recommended=closure_recommended,
            open_corridors=open_corridors,
            detour_corridors=detour_corridors,
            closure_corridors=closure_corridors,
            corridor_dispositions=corridors,
            supply_assessment=supply_assessment,
            ice_trap_assessment=ice_trap_assessment,
            instructions=tuple(instructions),
            counts=counts,
        )

    # ----------------------------------------------------------------- digest
    def _compute_digest(
        self,
        epoch_id: str,
        ban: float,
        warn: float,
        entries: Sequence[EscortRankEntry],
        active_digest: str | None,
    ) -> str:
        rows = [
            [
                entry.tier,
                entry.rank,
                entry.tier_rank,
                list(entry.canonical_key),
                round(entry.score, 9),
                round(entry.floe_drift_kpa, 9),
                entry.reason_code,
            ]
            for entry in entries
        ]
        payload = {
            "schema": RANKING_SCHEMA_VERSION,
            "epoch_id": epoch_id,
            "ban_limit_kpa": round(ban, 9),
            "warn_line_kpa": round(warn, 9),
            "active_digest": active_digest,
            "rows": rows,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_escort_ranking(
    legs: Sequence[LegCandidate | dict[str, Any]],
    rule: PolarEpochRule,
    *,
    batch_key: str | None = None,
    planner: EscortRankPlanner | None = None,
) -> EscortRanking:
    """Convenience functional entry point for deterministic ranking projection."""
    return (planner or EscortRankPlanner()).plan_candidates(legs, rule, batch_key=batch_key)


# Role-name aliases for callers that prefer a ranker/facade naming.
EscortRanker = EscortRankPlanner
EscortRankFacade = EscortRankPlanner

