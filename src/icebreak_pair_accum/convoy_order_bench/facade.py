"""Facade service for 5-mode batch parity checks, fault replay, and tracemalloc benchmarks."""

from __future__ import annotations

import math
import random
import time
import tracemalloc
from typing import Any, Sequence

from icebreak_pair_accum.cargo_weight_step.facade import CargoWeightStepper, config_from_rule
from icebreak_pair_accum.convoy_rank_merge.facade import ConvoyRankMerger
from icebreak_pair_accum.convoy_rank_merge.schemas import ShardAccumulator
from icebreak_pair_accum.escort_rank import EscortRankPlanner
from icebreak_pair_accum.floe_drift_arbiter.facade import FloeDriftArbiter
from icebreak_pair_accum.floe_drift_arbiter.schemas import ArbiterConfig
from icebreak_pair_accum.hull_escort_align.facade import HullEscortAligner
from icebreak_pair_accum.hull_escort_align.schemas import HullNormConfig
from icebreak_pair_accum.packice_leg_intake.facade import LegIntakeFacade
from icebreak_pair_accum.packice_leg_intake.schemas import IntakePolicy, LegCandidate
from icebreak_pair_accum.polar_epoch_store.facade import DEFAULT_INITIAL_RULE, PolarEpochStore
from icebreak_pair_accum.polar_epoch_store.schemas import PolarEpochRule, VersionConflictError

from .schemas import BenchReport, FaultReplayReport, ParityCheckResult


CORRIDORS = ("ross_east", "prydz_bay", "weddell_arc", "amundsen_pass")
VESSELS = ("XUELONG-2", "POLARSTERN", "NORDEN-7", "AURORA-4", "SIRIUS-9")


def build_ranking_scenario(
    scenario: str = "mixed",
    rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
) -> tuple[LegCandidate, ...]:
    """Crafted deterministic legs exercising every escort-ranking tier.

    ``mixed`` contains a highest-score warning-zone leg that a naive score
    ranking would put first (the reported failure), a ban-limit leg that must
    exit, masked legs, and a future observation.  ``detour`` has only
    warning-zone alternatives; ``closure`` has only over-ban legs; ``clear`` is
    a normal all-primary batch.
    """
    ban = float(rule.max_drift_kpa)
    warn = ban * 0.85
    ts = rule.watermark_ts - 600

    def _leg(
        seq: int, vessel: str, corridor: str, drift: float, logit: float,
        *, voyage: str = "RANK-SCENARIO", tonnage: float = 1800.0,
        ice_locked: bool = False, observed_ts: int = ts, priority: float = 0.82,
    ) -> LegCandidate:
        return LegCandidate(
            voyage_id=voyage, leg_seq=seq, vessel_id=vessel, corridor=corridor,
            observed_ts=observed_ts,
            ice_resistance_kpa=rule.baseline_resistance_kpa + 5.0,
            hull_class_score=7.2, available_tonnage=tonnage,
            floe_drift_kpa=drift, raw_rank_logit=logit,
            target_priority=priority, ice_locked=ice_locked,
        )

    if scenario == "clear":
        return (
            _leg(1, "XUELONG-2", "ross_east", 120.0, 4.2),
            _leg(2, "POLARSTERN", "prydz_bay", 90.0, 2.1),
            _leg(3, "NORDEN-7", "weddell_arc", 210.0, -0.8),
        )
    if scenario == "detour":
        return (
            _leg(1, "XUELONG-2", "ross_east", warn, 3.0),
            _leg(2, "POLARSTERN", "prydz_bay", ban - 20.0, 5.0),
            _leg(3, "NORDEN-7", "weddell_arc", warn + 8.0, 1.2),
        )
    if scenario == "closure":
        return (
            _leg(1, "XUELONG-2", "ross_east", ban + 10.0, 4.0),
            _leg(2, "POLARSTERN", "prydz_bay", ban + 80.0, 8.0),
            _leg(3, "NORDEN-7", "weddell_arc", ban + 200.0, -2.0),
        )
    if scenario != "mixed":
        raise ValueError(f"Unknown ranking scenario: {scenario!r}")

    return (
        _leg(1, "XUELONG-2", "ross_east", 120.0, 2.0),
        _leg(2, "POLARSTERN", "prydz_bay", 90.0, 9.5),
        # Highest raw score overall, but inside the warning zone: the naive
        # board ranks this critical corridor first; the fixed board demotes it.
        _leg(3, "NORDEN-7", "ross_east", warn + 23.0, 12.0),
        _leg(4, "AURORA-4", "weddell_arc", warn + 3.0, 1.0),
        # Crosses the ban upper limit: must exit the schedule.
        _leg(5, "SIRIUS-9", "amundsen_pass", ban + 40.0, 11.0),
        _leg(6, "XUELONG-2", "prydz_bay", 200.0, -3.0),
        _leg(7, "POLARSTERN", "weddell_arc", 150.0, 0.5, ice_locked=True),
        _leg(8, "NORDEN-7", "ross_east", 130.0, 0.9, tonnage=0.0),
        _leg(9, "SIRIUS-9", "amundsen_pass", 100.0, 0.2, observed_ts=rule.watermark_ts + 120),
    )


class ConvoyOrderBench:
    """Verifies 5-mode numerical equivalence, fault isolation, and linear memory scaling."""

    def __init__(self) -> None:
        self._intake = LegIntakeFacade()
        self._aligner = HullEscortAligner()
        self._arbiter = FloeDriftArbiter()
        self._merger = ConvoyRankMerger(self._arbiter)

    def generate_synthetic_legs(
        self, count: int, seed: int = 42, rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
        include_edge_cases: bool = True,
    ) -> tuple[LegCandidate, ...]:
        """Generate realistic polar icebreaker supply legs including high-baseline and extreme logits."""
        rng = random.Random(seed)
        legs: list[LegCandidate] = []
        for idx in range(count):
            observed_ts = rule.watermark_ts - rng.randint(10, 3600)
            resistance = rule.baseline_resistance_kpa + rng.uniform(-28.0, 42.0)
            tonnage = rng.uniform(450.0, 3200.0)
            drift_kpa = rng.uniform(45.0, rule.max_drift_kpa * 0.92)
            raw_logit = rng.uniform(-4.0, 4.0)
            ice_locked = False
            if include_edge_cases:
                if idx == 1:
                    raw_logit = 1180.0
                elif idx == 2:
                    raw_logit = -1180.0
                elif idx == 5:
                    drift_kpa = rule.max_drift_kpa + 160.0
                elif idx == 7:
                    observed_ts = rule.watermark_ts + 900
                elif idx == 9:
                    ice_locked = True
                elif idx == 11:
                    tonnage = 0.0
            legs.append(
                LegCandidate(
                    voyage_id=f"ANT-26-{idx // 4:03d}", leg_seq=idx,
                    vessel_id=VESSELS[idx % len(VESSELS)], corridor=CORRIDORS[idx % len(CORRIDORS)],
                    observed_ts=observed_ts, ice_resistance_kpa=resistance,
                    hull_class_score=rng.uniform(2.5, 8.5), available_tonnage=tonnage,
                    floe_drift_kpa=drift_kpa, raw_rank_logit=raw_logit,
                    target_priority=rng.uniform(0.15, 0.95), ice_locked=ice_locked,
                )
            )
        return tuple(legs)

    def _process_chunk(
        self, chunk: Sequence[LegCandidate], rule: PolarEpochRule,
        weights: tuple[float, float, float, float],
    ) -> tuple[ShardAccumulator, tuple[Any, ...], int, int]:
        batch = self._intake.filter_and_order(chunk, IntakePolicy(rule.epoch_id, rule.watermark_ts))
        alignment = self._aligner.align_batch(batch, HullNormConfig(rule.epoch_id, rule.baseline_resistance_kpa))
        drift = self._arbiter.arbitrate_batch(batch, ArbiterConfig(rule.epoch_id, rule.max_drift_kpa, rule.temperature))
        contribs = self._merger.build_contributions(alignment, drift, weights, rule.baseline_resistance_kpa)
        shard = self._merger.reduce_contributions(rule.epoch_id, contribs)
        return shard, contribs, drift.quarantined_count, batch.summary.future_leaked_count

    def _build_mode_chunks(
        self,
        legs: Sequence[LegCandidate],
        mode: str,
        micro_size: int = 3,
        shard_count: int = 4,
        seed: int = 42,
    ) -> list[Sequence[LegCandidate]]:
        """Partition one batch into the five canonical execution layouts."""
        if mode == "full":
            return [legs]
        if mode == "single":
            return [(leg,) for leg in legs]
        if mode == "micro":
            return [legs[i : i + micro_size] for i in range(0, len(legs), micro_size)]
        if mode == "shuffled":
            shuffled = list(legs)
            random.Random(seed + 17).shuffle(shuffled)
            return [shuffled[i : i + micro_size] for i in range(0, len(shuffled), micro_size)]
        if mode == "sharded":
            return list(self._intake.split_into_shards(legs, shard_count))
        raise ValueError(f"Unsupported parity mode: {mode}")

    def _run_mode(
        self, legs: Sequence[LegCandidate], rule: PolarEpochRule, mode: str,
        micro_size: int = 3, shard_count: int = 4, seed: int = 42,
    ) -> tuple[tuple[float, float, float, float], dict[str, dict[str, Any]], int, int, int]:
        stepper = CargoWeightStepper(config_from_rule(rule))
        ref_weights = stepper.weights
        chunks = self._build_mode_chunks(legs, mode, micro_size=micro_size, shard_count=shard_count, seed=seed)

        shards: list[ShardAccumulator] = []
        total_q, total_f = 0, 0
        for chunk in chunks:
            shard, _, q_cnt, f_cnt = self._process_chunk(chunk, rule, ref_weights)
            shards.append(shard)
            total_q += q_cnt
            total_f += f_cnt
            if mode != "sharded":
                stepper.accumulate_shard(shard)
        merged = self._merger.merge_shards(shards, rule.epoch_id)
        if mode == "sharded":
            stepper.accumulate_shard(merged)
        res = stepper.flush_step()
        return res.updated_weights, merged.to_stats_dict(), merged.total_active, total_q, total_f

    def _compare_outputs(
        self, bw: tuple[float, float, float, float], bs: dict[str, dict[str, Any]],
        cw: tuple[float, float, float, float], cs: dict[str, dict[str, Any]],
    ) -> tuple[float, float, float]:
        w_delta = max(abs(a - b) for a, b in zip(bw, cw))
        m_delta, p_delta = 0.0, 0.0
        for cor in sorted(set(bs) | set(cs)):
            m_delta = max(
                m_delta,
                abs(bs[cor]["mean_resistance_kpa"] - cs[cor]["mean_resistance_kpa"]),
                abs(bs[cor]["variance_kpa2"] - cs[cor]["variance_kpa2"]),
            )
            p_delta = max(p_delta, abs(bs[cor]["weighted_priority"] - cs[cor]["weighted_priority"]))
        return w_delta, m_delta, p_delta

    def verify_five_mode_parity(
        self, legs: Sequence[LegCandidate], rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
        tolerance: float = 1e-12, seed: int = 42,
    ) -> ParityCheckResult:
        """Verify numerical parity across full, single, micro, shuffled, sharded, and padded modes."""
        full_w, full_stats, active_cnt, q_cnt, f_cnt = self._run_mode(legs, rule, mode="full", seed=seed)
        modes = ("full", "single", "micro", "shuffled", "sharded")
        max_w = max_m = max_p = 0.0
        mode_deltas: dict[str, dict[str, float]] = {}
        for mode in modes[1:]:
            cw, cstats, _, _, _ = self._run_mode(legs, rule, mode=mode, seed=seed)
            wd, md, pd = self._compare_outputs(full_w, full_stats, cw, cstats)
            max_w, max_m, max_p = max(max_w, wd), max(max_m, md), max(max_p, pd)
            mode_deltas[mode] = {"weight_delta": wd, "moment_delta": md, "priority_delta": pd}

        padding = tuple(
            LegCandidate(
                voyage_id=f"PAD-{i}", leg_seq=9000 + i, vessel_id="PAD-SLOT",
                corridor=CORRIDORS[i % len(CORRIDORS)], observed_ts=rule.watermark_ts - 50,
                ice_resistance_kpa=rule.baseline_resistance_kpa + 5000.0, hull_class_score=1.0,
                available_tonnage=0.0 if i % 2 == 0 else 900.0, floe_drift_kpa=120.0,
                raw_rank_logit=999.0, target_priority=1.0, ice_locked=(i % 3 == 0), is_padding=(i % 2 == 1),
            )
            for i in range(6)
        )
        pad_w, pad_stats, _, _, _ = self._run_mode(tuple(legs) + padding, rule, mode="micro", seed=seed)
        padded_delta = max(self._compare_outputs(full_w, full_stats, pad_w, pad_stats))
        return ParityCheckResult(
            all_passed=max(max_w, max_m, max_p, padded_delta) <= tolerance,
            max_weight_delta=max_w, max_moment_delta=max_m, max_priority_delta=max_p,
            padded_delta=padded_delta, modes_checked=modes + ("padded",),
            active_legs=active_cnt, quarantined_legs=q_cnt, future_leaked_legs=f_cnt, details=mode_deltas,
        )

    @staticmethod
    def _ranking_board_signature(ranking: Any) -> tuple[Any, ...]:
        """Structural board fingerprint ignoring auxiliary softmax weights."""
        return tuple(
            (
                entry.tier,
                entry.rank,
                entry.tier_rank,
                entry.canonical_key,
                entry.reason_code,
            )
            for entry in ranking.entries
        )

    def verify_ranking_mode_parity(
        self,
        legs: Sequence[LegCandidate],
        rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
        seed: int = 42,
    ) -> dict[str, Any]:
        """Verify the escort ranking board is identical across all 5 modes.

        Two equivalent execution paths are checked:

        1. Each mode's chunk layout is reassembled and projected through the
           full canonical planner (input order/shard layout invariance).
        2. Non-full modes are arbitrated per chunk and their verdicts merged via
           the pure planner (streaming/sharded reduction invariance of the
           tiered board; chunk-local corridor softmax weights are auxiliary and
           intentionally not part of the rank board).
        """
        planner = EscortRankPlanner()
        full_ranking = planner.plan_candidates(legs, rule, batch_key="ranking-parity-full")
        full_signature = self._ranking_board_signature(full_ranking)
        mode_digests: dict[str, str] = {"full": full_ranking.ranking_digest}
        signatures: dict[str, tuple[Any, ...]] = {"full": full_signature}
        pair_merge_passed = True

        for mode in ("single", "micro", "shuffled", "sharded"):
            chunks = self._build_mode_chunks(legs, mode, seed=seed)

            # Path 1: reassemble the layout and run the whole canonical projection.
            reassembled = tuple(leg for chunk in chunks for leg in chunk)
            layout_ranking = planner.plan_candidates(
                reassembled, rule, batch_key=f"ranking-parity-layout-{mode}"
            )
            mode_digests[mode] = layout_ranking.ranking_digest
            signatures[mode] = self._ranking_board_signature(layout_ranking)

            # Path 2: per-chunk intake/arbitration then merge verdicts.
            pairs: list[tuple[Any, Any]] = []
            future_total = 0
            for chunk in chunks:
                batch = self._intake.filter_and_order(
                    chunk, IntakePolicy(rule.epoch_id, rule.watermark_ts)
                )
                future_total += batch.summary.future_leaked_count
                report = self._arbiter.arbitrate_batch(
                    batch, ArbiterConfig(rule.epoch_id, rule.max_drift_kpa, rule.temperature)
                )
                pairs.extend(zip(batch.legs, report.decisions))
            merged = planner.plan_pairs(
                pairs,
                rule,
                batch_key=f"ranking-parity-merge-{mode}",
                total_received=len(legs),
                future_leaked_count=future_total,
            )
            if self._ranking_board_signature(merged) != full_signature:
                pair_merge_passed = False

        layout_passed = len(set(mode_digests.values())) == 1 and all(
            sig == full_signature for sig in signatures.values()
        )
        all_passed = bool(layout_passed and pair_merge_passed)
        return {
            "all_passed": all_passed,
            "layout_parity_passed": layout_passed,
            "chunk_merge_parity_passed": bool(pair_merge_passed),
            "ranking_digest": full_ranking.ranking_digest,
            "mode_digests": mode_digests,
            "rank_order_full": [list(entry.canonical_key) for entry in full_ranking.ranks],
            "counts": full_ranking.counts,
            "disposition_mode": full_ranking.disposition.mode,
        }

    def run_rank_scenario(
        self,
        scenario: str = "mixed",
        rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
    ) -> dict[str, Any]:
        """Build a crafted ranking scenario and return its full ranking dict."""
        legs = build_ranking_scenario(scenario, rule=rule)
        ranking = EscortRankPlanner().plan_candidates(legs, rule, batch_key=f"rank-scenario-{scenario}")
        return ranking.to_dict()

    def run_memory_throughput_bench(
        self, items: int = 400, batches: int = 4, seed: int = 42,
        rule: PolarEpochRule = DEFAULT_INITIAL_RULE,
    ) -> BenchReport:
        """Benchmark streaming throughput, P95 latency, and tracemalloc peak memory."""
        batch_count = max(1, int(batches))
        per_batch = max(1, max(batch_count, int(items)) // batch_count)
        stepper = CargoWeightStepper(config_from_rule(rule))
        latencies_ms: list[float] = []
        running_acc = ShardAccumulator(epoch_id=rule.epoch_id)

        tracemalloc.start()
        t_start = time.perf_counter()
        try:
            for b_idx in range(batch_count):
                legs = self.generate_synthetic_legs(per_batch, seed=seed + b_idx * 31, rule=rule, include_edge_cases=(b_idx == 0))
                b_start = time.perf_counter()
                shard, _, _, _ = self._process_chunk(legs, rule, stepper.weights)
                running_acc = self._merger.merge_shards((running_acc, shard), rule.epoch_id)
                stepper.accumulate_shard(shard)
                stepper.flush_step()
                latencies_ms.append((time.perf_counter() - b_start) * 1000.0)
            elapsed = max(time.perf_counter() - t_start, 1e-9)
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

        latencies_ms.sort()
        p95_idx = min(len(latencies_ms) - 1, int(math.ceil(0.95 * len(latencies_ms))) - 1)
        processed = per_batch * batch_count
        return BenchReport(
            total_items=processed, batches=batch_count, elapsed_seconds=elapsed,
            items_per_second=processed / elapsed, p95_batch_ms=latencies_ms[p95_idx],
            peak_memory_bytes=peak_bytes, bytes_per_item=peak_bytes / max(1, processed),
            active_corridors=len(running_acc.corridors),
        )

    def run_fault_replay(self, seed: int = 42) -> FaultReplayReport:
        """Exercise 5-mode parity, optimistic lock, idempotency, retraction, and rollback isolation."""
        store = PolarEpochStore(":memory:")
        try:
            rule_v1 = store.get_active_epoch()
            legs = self.generate_synthetic_legs(28, seed=seed, rule=rule_v1)
            parity = self.verify_five_mode_parity(legs, rule=rule_v1, seed=seed)
            ranking_parity = self.verify_ranking_mode_parity(legs, rule=rule_v1, seed=seed)

            rule_v2 = PolarEpochRule(
                epoch_id="polar-ep-002", version=2, watermark_ts=rule_v1.watermark_ts + 1800,
                baseline_resistance_kpa=rule_v1.baseline_resistance_kpa, max_drift_kpa=380.0,
                temperature=1.1, learning_rate=0.06, max_grad_norm=2.0, decay_rate=0.95,
                parent_epoch_id=rule_v1.epoch_id, activation_reason="winter_ridge_update",
            )
            store.publish_epoch(rule_v2, expected_version=1, activate=True)
            optimistic_lock_caught = False
            try:
                store.publish_epoch(
                    PolarEpochRule(
                        epoch_id="polar-ep-003-stale", version=3, watermark_ts=rule_v1.watermark_ts + 2400,
                        baseline_resistance_kpa=rule_v1.baseline_resistance_kpa, max_drift_kpa=390.0,
                        temperature=1.2, learning_rate=0.05, max_grad_norm=2.0, decay_rate=0.95,
                    ),
                    expected_version=1, activate=True,
                )
            except VersionConflictError:
                optimistic_lock_caught = True

            _, first_applied = store.record_convoy_commit("fault-batch-1", rule_v2.epoch_id, "abc", 8, 1, 1, 1)
            _, replay_applied = store.record_convoy_commit("fault-batch-1", rule_v2.epoch_id, "abc", 8, 1, 1, 1)
            idempotent_ok = (not first_applied) and replay_applied

            stepper = CargoWeightStepper(config_from_rule(rule_v1))
            acc_base, _, _, _ = self._process_chunk(legs[:14], rule_v1, stepper.weights)
            acc_late, late_contribs, _, _ = self._process_chunk(legs[14:22], rule_v1, stepper.weights)
            retracted_acc, _ = self._merger.retract_contributions(
                self._merger.merge_shards((acc_base, acc_late), rule_v1.epoch_id), late_contribs
            )
            _, retraction_delta, _ = self._compare_outputs(
                stepper.weights, acc_base.to_stats_dict(), stepper.weights, retracted_acc.to_stats_dict()
            )

            stepper_v2 = CargoWeightStepper(config_from_rule(rule_v2))
            shard_v2, _, _, _ = self._process_chunk(legs[:10], rule_v2, stepper_v2.weights)
            stepper_v2.accumulate_shard(shard_v2)
            switch_summary = stepper_v2.switch_epoch(
                store.rollback_to_epoch(rule_v1.epoch_id, reason="fault_replay_rollback")
            )
            cleared = switch_summary.cleared_pending_samples
            return FaultReplayReport(
                all_passed=parity.all_passed
                and ranking_parity["all_passed"]
                and optimistic_lock_caught and idempotent_ok
                and retraction_delta <= 1e-12 and cleared > 0,
                parity_passed=parity.all_passed, optimistic_lock_caught=optimistic_lock_caught,
                idempotent_replay_verified=idempotent_ok, retraction_exact_delta=retraction_delta,
                rollback_cleared_pending=cleared,
                details={
                    "parity": parity.to_dict(),
                    "ranking_parity": ranking_parity,
                    "switch_summary": switch_summary.to_dict(),
                },
            )
        finally:
            store.close()
