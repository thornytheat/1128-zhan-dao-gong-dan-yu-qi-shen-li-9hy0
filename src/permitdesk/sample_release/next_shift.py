"""Recompute the next shift after a sample-set release."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from ..deadline_classifier.service import classify_cases
from ..review_features.contracts import EncodedSamples, ReviewVector
from ..review_features.service import build_features
from ..review_features.snapshot import historical_rows, predict_rows
from ..review_roster.service import prepare_roster
from .core import Release, publish_sample_set


def _release_rows(release: Any) -> list[dict]:
    if isinstance(release, dict):
        for key in ("training_rows", "samples", "rows"):
            if release.get(key) is not None:
                return list(release[key])
    if isinstance(release, (list, tuple)):
        return list(release)
    raise ValueError("下一班重算需要已发布样本集")


def encode_release_rows(rows: list[dict], split: int, at: int) -> EncodedSamples:
    """Encode full observation rows and frozen vector rows with one clock."""
    raw_rows = [row for row in rows if "values" not in row]
    encoded = historical_rows(raw_rows, split, at) if raw_rows else EncodedSamples((), (), ())

    history = list(encoded.history)
    calibration = list(encoded.calibration)
    held_back = list(encoded.held_back)

    for row in rows:
        if "values" not in row:
            continue
        key = row["key"]
        visible = row.get("visible", row.get("recorded", at))
        settled = row.get("settled", row.get("closed"))
        outcome = row.get("late", row.get("outcome"))
        vector = ReviewVector(
            key=key,
            zone=row.get("district") or row.get("zone"),
            values=tuple(row["values"]),
            outcome=outcome,
            visible=visible,
            settled=settled,
        )
        if settled is None or settled >= at:
            held_back.append(key)
            continue
        if settled < visible:
            raise ValueError("结果记录早于工单观察截点")
        if outcome is None:
            raise ValueError("缺少已结案训练标签")
        if settled < split:
            history.append(vector)
        else:
            calibration.append(vector)

    return EncodedSamples(
        tuple(sorted(history, key=lambda item: (item.settled, item.key))),
        tuple(sorted(calibration, key=lambda item: (item.settled, item.key))),
        tuple(sorted(set(held_back))),
    )


def recompute_next_shift(
    release: Any,
    *,
    cases: Any,
    clocks: Any,
    config: dict,
    capacity: int = 8,
    at: int | None = None,
    training_at: int | None = None,
    current_vectors: dict | None = None,
    missing: dict | None = None,
) -> Release:
    """Fit on the released rows and rescore/re-roster the active cases."""
    if type(capacity) is not int or not 1 <= capacity <= 100:
        raise ValueError("审理席位配额须在 1 至 100")

    snapshot_at = config["at"] if at is None else at
    fit_at = snapshot_at if training_at is None else training_at
    shift_config = {**config, "at": snapshot_at}
    rows = _release_rows(release)
    observations = encode_release_rows(rows, config["split"], fit_at)
    version = release.get("version", 1) if isinstance(release, dict) else getattr(release, "version", 1)

    if current_vectors is None or missing is None:
        current_vectors, missing = predict_rows(
            cases, clocks, config["road_classes"], config["required"], snapshot_at
        )

    pending_districts = tuple(release.get("pending_districts", ())) if isinstance(release, dict) else ()
    if not observations.history or any(
        row.outcome is None for row in (*observations.history, *observations.calibration)
    ):
        pending = Release({
            "sample_set_version": version,
            "at": snapshot_at,
            "training_at": fit_at,
            "capacity": capacity,
            "training_state": "待补证",
            "state": "待补证",
            "pending_districts": list(pending_districts),
            "observations": observations,
            "model": None,
            "scores": {},
            "missing": missing,
            "roster": (),
            "appointments": (),
            "history_count": len(observations.history),
            "calibration_count": len(observations.calibration),
            "held_back": observations.held_back,
            "reason": "缺少洁净结案样本，下一班评分和排班待补证后重算",
            "evidence": {
                "record": "下一班重算",
                "state": "待补证",
                "sample_set_version": version,
                "at": snapshot_at,
                "training_at": fit_at,
                "capacity": capacity,
                "history_count": len(observations.history),
                "calibration_count": len(observations.calibration),
                "held_back": list(observations.held_back),
                "pending_districts": list(pending_districts),
                "roster": [],
                "scores": {},
            },
        })
        return pending

    model, predictions = classify_cases(observations, current_vectors, config["model"])
    appointments = prepare_roster(cases, clocks, predictions, missing, shift_config, capacity)

    result = Release({
        "sample_set_version": version,
        "at": snapshot_at,
        "training_at": fit_at,
        "capacity": capacity,
        "observations": observations,
        "model": model,
        "scores": predictions,
        "missing": missing,
        "roster": appointments,
        "appointments": appointments,
        "history_count": len(observations.history),
        "calibration_count": len(observations.calibration),
        "held_back": observations.held_back,
        "evidence": {
            "sample_set_version": version,
            "at": snapshot_at,
            "training_at": fit_at,
            "capacity": capacity,
            "history_count": len(observations.history),
            "calibration_count": len(observations.calibration),
            "held_back": list(observations.held_back),
            "model_key": model.policy.key,
            "roster": [asdict(row) for row in appointments],
            "scores": {key: asdict(note) for key, note in sorted(predictions.items())},
        },
    })
    return result


def release_and_recompute(*args: Any, cases: Any = None, clocks: Any = None,
                          config: dict | None = None, capacity: int = 8,
                          at: int | None = None, **kwargs: Any) -> Release:
    if config is None:
        raise ValueError("下一班重算需要业务配置")
    release = publish_sample_set(*args, **kwargs)
    shift = recompute_next_shift(
        release, cases=cases, clocks=clocks, config=config, capacity=capacity, at=at
    )
    return Release({"release": release, **shift})


recalculate_next_shift = recompute_next_shift
republish_and_recompute = release_and_recompute
recompute_after_release = release_and_recompute
next_shift_from_receipts = release_and_recompute
refresh_after_release = release_and_recompute
to_encoded_samples = encode_release_rows
build_encoded_samples = encode_release_rows
