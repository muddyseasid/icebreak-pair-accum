"""Command-line interface for demo, benchmark, fault-replay, and HTTP server."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any, Sequence

from .convoy_order_bench import ConvoyOrderBench
from .http_api import create_http_server
from .workflow import PolarConvoyWorkflow


def _ranking_brief(ranking: dict[str, Any] | None) -> dict[str, Any] | None:
    """Compact but human-actionable ranking summary for the demo diagnostic."""
    if not ranking:
        return None
    return {
        "batch_key": ranking.get("batch_key"),
        "epoch_id": ranking.get("epoch_id"),
        "ranking_digest": ranking.get("ranking_digest"),
        "thresholds": {
            "ban_limit_kpa": ranking.get("ban_limit_kpa"),
            "warn_line_kpa": ranking.get("warn_line_kpa"),
        },
        "counts": ranking.get("counts"),
        "ranks": [
            {
                "rank": entry["rank"],
                "tier": entry["tier"],
                "tier_label": entry["tier_label"],
                "voyage_id": entry["voyage_id"],
                "leg_seq": entry["leg_seq"],
                "vessel_id": entry["vessel_id"],
                "corridor": entry["corridor"],
                "rank_score": entry["rank_score"],
                "floe_drift_kpa": entry["floe_drift_kpa"],
                "action": entry["action"],
            }
            for entry in ranking.get("ranks", [])
        ],
        "exited": [
            {
                "voyage_id": entry["voyage_id"],
                "leg_seq": entry["leg_seq"],
                "vessel_id": entry["vessel_id"],
                "corridor": entry["corridor"],
                "floe_drift_kpa": entry["floe_drift_kpa"],
                "reason_code": entry["reason_code"],
                "rationale": entry["rationale"],
            }
            for entry in ranking.get("exited", [])
        ],
        "disposition": ranking.get("disposition"),
    }


def run_demo(db_path: str = ":memory:", seed: int = 42) -> dict[str, Any]:
    """Run full polar convoy workflow + 5-mode parity check and return structured JSON summary."""
    bench = ConvoyOrderBench()
    workflow = PolarConvoyWorkflow(db_path=db_path)
    try:
        rule = workflow.store.get_active_epoch()
        legs = bench.generate_synthetic_legs(24, seed=seed, rule=rule, include_edge_cases=True)
        parity = bench.verify_five_mode_parity(legs, rule=rule, seed=seed)
        ranking_parity = bench.verify_ranking_mode_parity(legs, rule=rule, seed=seed)
        first_res = workflow.submit_convoy_batch("demo-batch-001", legs[:12], flush=False)
        second_res = workflow.submit_convoy_batch("demo-batch-002", legs[12:], flush=True)
        ckpt = second_res.get("checkpoint") or {}
        return {
            "command": "demo",
            "active_epoch": rule.epoch_id,
            "active_version": rule.version,
            "watermark_ts": rule.watermark_ts,
            "batch_parity_passed": parity.all_passed,
            "max_weight_delta": parity.max_weight_delta,
            "max_moment_delta": parity.max_moment_delta,
            "padded_delta": parity.padded_delta,
            "ranking_parity_passed": ranking_parity["all_passed"],
            "ranking_parity": {
                "ranking_digest": ranking_parity["ranking_digest"],
                "mode_digests": ranking_parity["mode_digests"],
                "disposition_mode": ranking_parity["disposition_mode"],
                "counts": ranking_parity["counts"],
            },
            "escort_rankings": {
                "demo-batch-001": _ranking_brief(first_res.get("escort_ranking")),
                "demo-batch-002": _ranking_brief(second_res.get("escort_ranking")),
            },
            # Full executable board + Chinese disposition for the flushed batch.
            "escort_ranking": second_res.get("escort_ranking"),
            "isolated_counts": {
                "masked": first_res["intake"]["masked_count"] + second_res["intake"]["masked_count"],
                "quarantined": first_res["drift"]["quarantined_count"]
                + second_res["drift"]["quarantined_count"],
                "future_leaked": first_res["intake"]["future_leaked_count"]
                + second_res["intake"]["future_leaked_count"],
            },
            "updated_weights": second_res["stepper_state"]["weights"],
            "checkpoint_digest": ckpt.get("checkpoint_digest"),
        }
    finally:
        workflow.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="icebreak-pair-accum",
        description="Polar icebreaker convoy pairing micro-batch gradient accumulation CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run full polar convoy pipeline on synthetic telemetry")
    p_demo.add_argument("--db", default=":memory:", help="SQLite database path")
    p_demo.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")

    p_rank = sub.add_parser(
        "rank",
        aliases=["escort-rank", "escort-ranking"],
        help="Print the deterministic tiered escort ranking and closure/detour disposition",
    )
    p_rank.add_argument(
        "--scenario",
        choices=("mixed", "detour", "closure", "clear"),
        default="mixed",
        help="Crafted ice scenario: mixed tiers, detour-only, closure-only, or clear",
    )

    p_bench = sub.add_parser("bench", help="Run throughput, latency, and tracemalloc benchmark")
    p_bench.add_argument("--items", type=int, default=400, help="Total leg items to process")
    p_bench.add_argument("--batches", type=int, default=4, help="Number of streaming batches")
    p_bench.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")

    for name in ("fault-replay", "fuzz"):
        p_fault = sub.add_parser(
            name,
            help="Verify 5-mode parity, optimistic locking, idempotency, retraction, and rollback",
        )
        p_fault.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")

    p_serve = sub.add_parser("serve", help="Run built-in stdlib HTTP API server")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host")
    p_serve.add_argument("--port", type=int, default=8000, help="Bind port")
    p_serve.add_argument("--db", default=":memory:", help="SQLite database path")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        payload = run_demo(db_path=args.db, seed=args.seed)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if payload["batch_parity_passed"] and payload["ranking_parity_passed"] else 1

    if args.command in ("rank", "escort-rank", "escort-ranking"):
        bench = ConvoyOrderBench()
        payload = bench.run_rank_scenario(args.scenario)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "bench":
        bench = ConvoyOrderBench()
        report = bench.run_memory_throughput_bench(
            items=args.items,
            batches=args.batches,
            seed=args.seed,
        )
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command in ("fault-replay", "fuzz"):
        bench = ConvoyOrderBench()
        report = bench.run_fault_replay(seed=args.seed)
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0 if report.all_passed else 1

    if args.command == "serve":
        workflow = PolarConvoyWorkflow(db_path=args.db)
        server = create_http_server(host=args.host, port=args.port, workflow=workflow)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            workflow.close()
        return 0

    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
