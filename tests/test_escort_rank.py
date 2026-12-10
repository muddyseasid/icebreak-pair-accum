"""Tests for the reroute-aware executable escort ranking and disposition.

Covers the task contract:

* legs crossing the epoch ban upper limit exit the schedule;
* warning-zone reroute legs are demoted to the alternative tier after every
  primary leg while the within-tier ordering and all statistics are unchanged;
* ranking digests/order are identical across single/micro/shuffled/sharded
  layouts, input permutations, idempotent replay, and file-DB restart;
* replay never rewrites the board or adds commits/checkpoints;
* the result carries an explicit closure-vs-detour disposition in Chinese.
"""

from __future__ import annotations

import json
import pathlib
import tempfile
import unittest

from icebreak_pair_accum.convoy_order_bench import ConvoyOrderBench
from icebreak_pair_accum.convoy_order_bench.facade import build_ranking_scenario
from icebreak_pair_accum.escort_rank import EscortRankPlanner
from icebreak_pair_accum.escort_ranking import build_escort_ranking as compat_build
from icebreak_pair_accum.http_api import PolarApiRouter
from icebreak_pair_accum.polar_epoch_store import DEFAULT_INITIAL_RULE
from icebreak_pair_accum.workflow import PolarConvoyWorkflow


RULE = DEFAULT_INITIAL_RULE
BAN = RULE.max_drift_kpa  # 420.0
WARN = BAN * 0.85         # 357.0


def _by_seq(ranking_dict: dict) -> dict[int, dict]:
    return {entry["leg_seq"]: entry for entry in ranking_dict["entries"]}


class TestEscortRankTiering(unittest.TestCase):
    def setUp(self) -> None:
        self.planner = EscortRankPlanner()
        self.legs = build_ranking_scenario("mixed", rule=RULE)
        self.ranking = self.planner.plan_candidates(self.legs, RULE, batch_key="unit-mixed")

    def test_ban_limit_legs_exit_schedule(self) -> None:
        by_seq = _by_seq(self.ranking.to_dict())
        exited = self.ranking.exited
        self.assertEqual([e.leg_seq for e in exited], [5])
        self.assertEqual(by_seq[5]["tier"], "exited")
        self.assertEqual(by_seq[5]["reason_code"], "floe_drift_over_ban_limit")
        self.assertIsNone(by_seq[5]["rank"])
        self.assertEqual(by_seq[5]["action"], "exit_schedule")
        # The over-ban leg had the second-highest raw score; it must not appear
        # in the executable rank sequence at all.
        self.assertNotIn(5, [e.leg_seq for e in self.ranking.ranks])

    def test_warning_zone_legs_are_demoted_to_alternatives(self) -> None:
        by_seq = _by_seq(self.ranking.to_dict())
        # seq 3 carries the highest score in the whole batch (12.0) and sits in
        # the warning zone: the naive board would rank it first.
        self.assertEqual(by_seq[3]["tier"], "alternative")
        self.assertTrue(by_seq[3]["reroute_recommended"])
        self.assertEqual(by_seq[3]["action"], "standby_detour")
        alt_seqs = [e.leg_seq for e in self.ranking.alternatives]
        self.assertEqual(alt_seqs, [3, 4])  # score desc within the tier

        ranks = self.ranking.ranks
        self.assertEqual([(e.rank, e.tier, e.leg_seq) for e in ranks], [
            (1, "primary", 2),   # score 9.5, safe
            (2, "primary", 1),   # score 2.0, safe
            (3, "primary", 6),   # score -3.0, safe
            (4, "alternative", 3),
            (5, "alternative", 4),
        ])
        # Every alternative ranks after every primary regardless of raw score.
        self.assertGreater(min(e.rank for e in self.ranking.alternatives),
                           max(e.rank for e in self.ranking.primary))

    def test_masked_and_future_legs_are_not_executable(self) -> None:
        by_seq = _by_seq(self.ranking.to_dict())
        self.assertEqual({e.leg_seq for e in self.ranking.blocked}, {7, 8})
        self.assertEqual(by_seq[7]["reason_code"], "ice_locked_corridor")
        self.assertEqual(by_seq[8]["reason_code"], "zero_tonnage")
        # seq 9 is a future observation and is fenced before evaluation.
        self.assertEqual(self.ranking.future_leaked_count, 1)
        self.assertNotIn(9, by_seq)
        self.assertEqual(self.ranking.counts["total_received"], 9)

    def test_boundary_threshold_semantics(self) -> None:
        from icebreak_pair_accum.packice_leg_intake import LegCandidate

        def leg(seq: int, drift: float) -> LegCandidate:
            return LegCandidate(
                voyage_id="BOUND", leg_seq=seq, vessel_id=f"V{seq}", corridor="ross_east",
                observed_ts=RULE.watermark_ts - 100, ice_resistance_kpa=1e9 + 1.0,
                hull_class_score=6.0, available_tonnage=1000.0, floe_drift_kpa=drift,
                raw_rank_logit=1.0, target_priority=0.6,
            )

        ranking = self.planner.plan_candidates(
            [leg(1, WARN), leg(2, BAN), leg(3, BAN + 0.01), leg(4, WARN - 0.01)],
            RULE, batch_key="boundary",
        )
        tiers = {e.leg_seq: e.tier for e in ranking.entries}
        self.assertEqual(tiers[1], "alternative")  # drift == warn -> reroute
        self.assertEqual(tiers[2], "alternative")  # drift == ban (strict >) -> still alt
        self.assertEqual(tiers[3], "exited")      # just over ban -> exit
        self.assertEqual(tiers[4], "primary")    # just under warn -> primary

    def test_within_tier_order_matches_raw_score_desc(self) -> None:
        # Restricting the naive raw-logit ordering to the primary tier must equal
        # the planner's primary order ("其余排序不变").
        primary = self.ranking.primary
        expected = sorted(
            [
                leg for leg in self.legs
                if leg.observed_ts <= RULE.watermark_ts
                and leg.floe_drift_kpa < WARN
                and not leg.ice_locked and leg.available_tonnage > 0
                and leg.floe_drift_kpa <= BAN
            ],
            key=lambda c: (-c.raw_rank_logit, c.voyage_id, c.leg_seq, c.vessel_id),
        )
        self.assertEqual([e.canonical_key for e in primary],
                         [c.canonical_key for c in expected])

    def test_input_permutation_is_board_invariant(self) -> None:
        import random
        shuffled = list(self.legs)
        random.Random(7).shuffle(shuffled)
        other = self.planner.plan_candidates(shuffled, RULE, batch_key="unit-mixed-shuffled")
        self.assertEqual(other.ranking_digest, self.ranking.ranking_digest)
        self.assertEqual(
            [e.canonical_key for e in other.ranks],
            [e.canonical_key for e in self.ranking.ranks],
        )

    def test_five_mode_ranking_parity(self) -> None:
        bench = ConvoyOrderBench()
        legs = bench.generate_synthetic_legs(24, seed=42, rule=RULE, include_edge_cases=True)
        report = bench.verify_ranking_mode_parity(legs, rule=RULE, seed=42)
        self.assertTrue(report["all_passed"], report)
        self.assertEqual(len(set(report["mode_digests"].values())), 1)

    def test_disposition_explains_closure_vs_detour_tradeoff(self) -> None:
        payload = json.dumps(self.ranking.to_dict(), ensure_ascii=False)
        disp = self.ranking.disposition
        self.assertEqual(disp.mode, "tiered_escort")
        self.assertFalse(disp.full_line_closure_recommended)
        # The result itself must state the polar-day supply / ice-trap tradeoff.
        self.assertIn("极昼补给", disp.supply_assessment)
        self.assertIn("封航", disp.supply_assessment)
        self.assertIn("绕航", disp.ice_trap_assessment)
        self.assertIn("冰困", disp.ice_trap_assessment)
        self.assertIn("极昼补给", payload)
        self.assertIn("冰困", payload)
        self.assertTrue(disp.instructions)

        closure = ConvoyOrderBench().run_rank_scenario("closure")
        self.assertEqual(closure["disposition"]["mode"], "closure_supply_emergency")
        self.assertTrue(closure["disposition"]["full_line_closure_recommended"])
        self.assertEqual(set(closure["disposition"]["closure_corridors"]),
                         {"ross_east", "prydz_bay", "weddell_arc"})
        closure_text = json.dumps(closure, ensure_ascii=False)
        self.assertIn("封航", closure_text)
        self.assertIn("极昼补给", closure_text)

        detour = ConvoyOrderBench().run_rank_scenario("detour")
        self.assertEqual(detour["disposition"]["mode"], "controlled_detour")
        self.assertEqual(len(detour["alternatives"]), 3)
        self.assertEqual(detour["ranks"][0]["tier"], "alternative")

    def test_compatibility_import_path(self) -> None:
        ranking = compat_build(self.legs, RULE, batch_key="compat")
        self.assertEqual(ranking.ranking_digest, self.ranking.ranking_digest)


class TestWorkflowRankingReplayAndRestart(unittest.TestCase):
    def setUp(self) -> None:
        self.bench = ConvoyOrderBench()
        self.legs = build_ranking_scenario("mixed", rule=RULE)
        self.payload = [leg.to_dict() for leg in self.legs]

    def tearDown(self) -> None:
        if hasattr(self, "wf"):
            self.wf.close()

    def test_submit_response_carries_ranking_and_replay_is_identical(self) -> None:
        self.wf = PolarConvoyWorkflow(":memory:")
        router = PolarApiRouter(self.wf)

        req = json.dumps({"batch_key": "rank-batch-1", "legs": self.payload}).encode()
        st1, body1 = router.dispatch("POST", "/api/v1/polar/convoys", req)
        self.assertEqual(st1, 200)
        self.assertFalse(body1["idempotent_replay"])
        rank1 = body1["escort_ranking"]
        self.assertEqual(rank1["ranking_digest"], body1["ranking"]["ranking_digest"])
        self.assertEqual(rank1["counts"]["primary"], 3)
        self.assertEqual(rank1["counts"]["alternative"], 2)
        self.assertEqual(rank1["counts"]["exited"], 1)
        # The disposition explanation is hoisted to the submit result envelope.
        self.assertEqual(body1["disposition"]["mode"], "tiered_escort")
        envelope_text = json.dumps(body1, ensure_ascii=False)
        self.assertIn("极昼补给", envelope_text)
        self.assertIn("冰困", envelope_text)
        digest = rank1["ranking_digest"]
        rev_after_first = self.wf.store.get_latest_checkpoint().revision

        st2, body2 = router.dispatch("POST", "/api/v1/polar/convoys", req)
        self.assertEqual(st2, 200)
        self.assertTrue(body2["idempotent_replay"])
        self.assertEqual(body2["escort_ranking"], rank1)
        self.assertEqual(body2["escort_ranking"]["ranking_digest"], digest)

        # Replay must not add commits or checkpoint revisions ("不得二次改榜").
        audit = self.wf.get_audit(limit=10)
        self.assertEqual(len(audit["recent_commits"]), 1)
        self.assertEqual(self.wf.store.get_latest_checkpoint().revision, rev_after_first)

        # Persisted ranking is fetchable through the dedicated route.
        st_get, got = router.dispatch(
            "GET", "/api/v1/polar/ranking?batch_key=rank-batch-1"
        )
        self.assertEqual(st_get, 200)
        self.assertEqual(got["ranking_digest"], digest)
        st_404, missing = router.dispatch(
            "GET", "/api/v1/polar/ranking?batch_key=missing"
        )
        self.assertEqual(st_404, 404)
        self.assertEqual(missing["error"], "escort_ranking_not_found")

    def test_preview_endpoint_is_stateless(self) -> None:
        self.wf = PolarConvoyWorkflow(":memory:")
        router = PolarApiRouter(self.wf)
        before = self.wf.get_state()["stepper_state"]["step_count"]
        req = json.dumps({"legs": self.payload, "batch_key": "preview"}).encode()
        st, body = router.dispatch("POST", "/api/v1/polar/ranking/preview", req)
        self.assertEqual(st, 200)
        self.assertEqual(body["counts"]["executable"], 5)
        after = self.wf.get_state()["stepper_state"]["step_count"]
        self.assertEqual(before, after)
        self.assertIsNone(self.wf.get_escort_ranking("preview"))

    def test_restart_recomputes_same_board_and_replay_returns_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = str(pathlib.Path(tmpdir) / "rank-restart.db")
            wf1 = PolarConvoyWorkflow(db_path=db_path)
            r1 = wf1.submit_convoy_batch("rank-restart", self.payload, flush=True)
            rank1 = r1["escort_ranking"]
            digest = rank1["ranking_digest"]
            wf1.close()

            wf2 = PolarConvoyWorkflow(db_path=db_path)
            try:
                fetched = wf2.get_escort_ranking("rank-restart")
                self.assertIsNotNone(fetched)
                self.assertEqual(fetched["ranking_digest"], digest)

                r2 = wf2.submit_convoy_batch("rank-restart", self.payload, flush=True)
                self.assertTrue(r2["idempotent_replay"])
                self.assertEqual(r2["escort_ranking"], rank1)

                # Same legs under the same rule but a new batch key -> same board.
                r3 = wf2.submit_convoy_batch("rank-restart-2", self.payload, flush=True)
                self.assertFalse(r3["idempotent_replay"])
                self.assertEqual(r3["escort_ranking"]["ranking_digest"], digest)
            finally:
                wf2.close()

    def test_ranking_projection_does_not_change_corridor_statistics(self) -> None:
        self.wf = PolarConvoyWorkflow(":memory:")
        result = self.wf.submit_convoy_batch("rank-stats", self.legs, flush=True)
        bench = ConvoyOrderBench()
        shard, _, _, _ = bench._process_chunk(self.legs, RULE, (0.35, 0.30, 0.20, 0.15))
        # The ranking layer is a projection: accumulated corridor stats match the
        # standalone numeric pipeline exactly.
        self.assertEqual(result["corridor_stats"], shard.to_stats_dict())


if __name__ == "__main__":
    unittest.main()
