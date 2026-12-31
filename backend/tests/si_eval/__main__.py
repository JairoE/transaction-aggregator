"""Run the synthetic detector evaluator from the repository root."""

from __future__ import annotations

import argparse
import json
import subprocess
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from app.subscriptions.detection import ALGORITHM_VERSION, DetectionConfig
from tests.si_data import SEEDS, VERSION, generate

from .adapter import evaluate_case
from .metrics import score


THRESHOLDS = {
    "high_confidence_precision": 0.98,
    "eligible_recall": 0.90,
    "monthly_portfolio_relative_error": 0.03,
    "monthly_renewal_median_days": 2,
}


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()


def _gates(primary: dict) -> dict:
    automatic = primary["automatic"]
    precision = automatic["precision"]["rate"]
    recall = automatic["eligible_recall"]["rate"]
    monthly = primary["portfolio"]["monthly"]
    monthly_errors = {
        currency: amount["relative_error"] for currency, amount in monthly.items()
    }
    median_monthly = (
        primary["renewals"]["by_cadence"].get("monthly", {}).get("median_days")
    )
    results = {
        "high_confidence_precision": precision is not None
        and precision >= THRESHOLDS["high_confidence_precision"],
        "eligible_recall": recall is not None
        and recall >= THRESHOLDS["eligible_recall"],
        "monthly_portfolio_relative_error": bool(monthly_errors)
        and all(
            error is not None
            and error <= THRESHOLDS["monthly_portfolio_relative_error"]
            for error in monthly_errors.values()
        ),
        "monthly_renewal_median_days": median_monthly is not None
        and median_monthly <= THRESHOLDS["monthly_renewal_median_days"],
    }
    return {
        "results": results,
        "passed": all(results.values()),
        "observed_monthly_errors": monthly_errors,
        "observed_monthly_median_days": median_monthly,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=tuple(SEEDS), default="development")
    parser.add_argument(
        "--output", type=Path, help="write the full JSON result to a file"
    )
    args = parser.parse_args()
    config = DetectionConfig()
    cases = generate(args.split, SEEDS[args.split])
    observations = tuple(
        observation for case in cases for observation in evaluate_case(case, config)
    )
    metrics = score(observations)
    report = {
        "evaluated_at_utc": datetime.now(UTC).isoformat(),
        "git_sha": _git("rev-parse", "HEAD"),
        "dirty": bool(_git("status", "--porcelain")),
        "dataset_version": VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "config": asdict(config),
        "split": args.split,
        "seed": SEEDS[args.split],
        "thresholds": THRESHOLDS,
        "case_ids": sorted(case.id for case in cases),
        "metrics": metrics,
        "gates": _gates(metrics["primary"]),
    }
    output = json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n"
    if args.output is None:
        print(output, end="")
    else:
        args.output.write_text(output)


if __name__ == "__main__":
    main()
