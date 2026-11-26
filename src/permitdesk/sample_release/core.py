"""Audit closure receipts and publish an idempotent, point-in-time sample set.

The release is deliberately conservative:

* receipts recorded after the audit cross-section cannot certify a label;
* only receipts whose first/second signers match the formal appointment are
  clean evidence;
* receipt fields are never merged into feature values--at most the outcome
  label is corrected;
* districts without clean evidence are marked ``待补证`` and are not used to
  fill the next training corpus.
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable

from ..permit_journal.closure_evidence import compare_receipt, index_receipts
from ..permit_journal.contracts import Closure
from ..review_roster.contracts import Appointment


PENDING_EVIDENCE = "待补证"
READY_EVIDENCE = "洁净可训"

SCOPE_DISTRICT = "district"
SCOPE_RECEIPT = "receipt"
SCOPE_ALL = "all"

_SIGNER_FINDINGS = {
    "无排班记录",
    "实际首审与排班不符",
    "实际二审与排班不符",
    "同人复签",
    "台账无排班但有签审回执",
}

_SAMPLE_ALIASES = ("samples", "rows", "historical", "historical_rows", "observations",
                   "old_samples", "sample_rows", "dataset", "labels", "old_labels",
                   "label_rows", "corpus", "training_data", "base_rows")
_RECEIPT_ALIASES = ("receipts", "raw", "closure_receipts", "records", "receipt_rows",
                    "closure_rows", "closure_register", "audit_receipts")
_ORDER_ALIASES = ("orders", "appointments", "dispatch", "schedule", "formal_roster",
                  "formal_schedule", "roster", "formal")
_AT_ALIASES = ("audit_at", "audit_cutoff", "audit_section", "cutoff", "at",
               "audit_minute", "asof", "as_of", "section")
_HISTORY_ALIASES = ("history", "prior_versions", "releases", "existing_releases",
                    "version_history", "prior_releases", "versions")


class Release(dict):
    """Dictionary release that also supports attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - trivial
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value


def jsonable(value: Any) -> Any:
    """Convert domain objects/tuples/sets to JSON-compatible values."""
    if is_dataclass(value) and not isinstance(value, type):
        return jsonable(asdict(value))
    if hasattr(value, "_asdict"):
        return jsonable(value._asdict())
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item) for item in value]
    if hasattr(value, "__dict__"):
        return {key: jsonable(item) for key, item in vars(value).items() if not key.startswith("_")}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def digest_payload(payload: Any) -> str:
    body = json.dumps(jsonable(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256(body.encode("utf-8")).hexdigest()


def _as_namespace(row: Any) -> Any:
    if row is None or isinstance(row, Appointment):
        return row
    if isinstance(row, dict):
        data = row
    else:
        data = {
            "permit": getattr(row, "permit", None) or getattr(row, "key", None),
            "state": getattr(row, "state", "安排复核"),
            "reviewer": getattr(row, "reviewer", getattr(row, "primary", None)),
            "second": getattr(row, "second", getattr(row, "signature", None)),
            "start": getattr(row, "start", None),
            "finish": getattr(row, "finish", None),
            "reason": getattr(row, "reason", ""),
        }
    defaults = {
        "permit": data.get("permit") or data.get("key"),
        "state": data.get("state", "安排复核"),
        "reviewer": data.get("reviewer", data.get("primary")),
        "second": data.get("second", data.get("signature")),
        "start": data.get("start"),
        "finish": data.get("finish"),
        "reason": data.get("reason", ""),
    }
    try:
        return Appointment(**defaults)
    except (TypeError, ValueError):
        from types import SimpleNamespace

        return SimpleNamespace(**defaults)


def normalize_orders(orders: Any) -> dict[str, Any]:
    if orders is None:
        return {}
    if isinstance(orders, dict):
        rows = []
        for key, value in orders.items():
            if isinstance(value, (Appointment,)) or hasattr(value, "state"):
                row = value
            elif isinstance(value, dict):
                row = dict(value)
                row.setdefault("permit", key)
            else:
                row = value
            rows.append(row)
    else:
        rows = list(orders)
    result: dict[str, Any] = {}
    seen: set[str] = set()
    for row in rows:
        appointment = _as_namespace(row)
        permit = appointment.permit
        if permit in seen:
            raise ValueError("排班中有重复工单")
        seen.add(permit)
        result[permit] = appointment
    return result


def normalize_clocks(clocks: Any) -> dict[str, Any]:
    if not clocks:
        return {}
    normalized: dict[str, Any] = {}
    for key, value in clocks.items():
        if isinstance(value, dict):
            from types import SimpleNamespace

            normalized[key] = SimpleNamespace(**value)
        else:
            normalized[key] = value
    return normalized


def _parse_closure(row: Any) -> Closure:
    if isinstance(row, Closure):
        return row
    return Closure.parse(row)


def adjudicate_receipts(receipts: Iterable[dict] | None, orders: Any, audit_at: int,
                        clocks: Any = None) -> list[dict]:
    """Return deterministic audit decisions for all supplied receipts."""
    if type(audit_at) is not int:
        raise ValueError("审计截面须为整数分钟")

    raw = list(receipts or ())
    parsed = [_parse_closure(row) for row in raw]
    for row in parsed:
        if row.recorded < row.submitted:
            raise ValueError("结案录入时间早于收件")

    # Reuse the established visible-section/shared-number semantics.
    visible_by_permit, shared = index_receipts(raw, audit_at)
    dispatch = normalize_orders(orders)
    clock_map = normalize_clocks(clocks)

    decisions: list[dict] = []
    for permit in sorted({row.permit for row in parsed}):
        visible = visible_by_permit.get(permit, set())
        late_rows = sorted(
            (row for row in parsed if row.permit == permit and row.recorded > audit_at),
            key=lambda row: (row.recorded, row.ticket),
        )

        if len(visible) > 1:
            tickets = sorted({row.ticket for row in visible})
            decisions.append({
                "permit": permit,
                "record": "结案回执校对",
                "state": "待督办复查",
                "accepted": False,
                "eligible": False,
                "can_rewrite_label": False,
                "within_audit_cutoff": True,
                "in_audit_section": True,
                "signers_match": False,
                "findings": ["同一工单有冲突结案"],
                "tickets": tickets,
            })
            continue

        if visible:
            closure = next(iter(visible))
            detail = compare_receipt(closure, dispatch, clock_map, shared)
            findings = list(detail.get("findings", ()))
            signers_match = not any(issue in _SIGNER_FINDINGS for issue in findings)
            detail.update({
                "accepted": not findings,
                "eligible": not findings,
                "can_rewrite_label": not findings,
                "within_audit_cutoff": True,
                "in_audit_section": True,
                "signers_match": signers_match,
                "roster_match": signers_match,
                "dual_signoff_match": signers_match,
                "audit_at": audit_at,
            })
            decisions.append(detail)
            continue

        # A late-section receipt must never certify a label.  Keep the reason
        # explicit instead of silently dropping it from the adjudication log.
        row = late_rows[0]
        decisions.append({
            "permit": permit,
            "record": "结案回执校对",
            "state": "审计截面外",
            "accepted": False,
            "eligible": False,
            "can_rewrite_label": False,
            "within_audit_cutoff": False,
            "in_audit_section": False,
            "signers_match": False,
            "findings": ["回执晚于审计截面"],
            "tickets": [row.ticket],
            "closure": asdict(row),
            "audit_at": audit_at,
        })

    return decisions


def clean_receipts(receipts: Iterable[dict] | None, orders: Any, audit_at: int,
                   clocks: Any = None) -> list[dict]:
    """Return only receipts which may certify a label."""
    return [row for row in adjudicate_receipts(receipts, orders, audit_at, clocks) if row.get("accepted")]


def eligible_receipts(receipts: Iterable[dict] | None, orders: Any, audit_at: int,
                      clocks: Any = None) -> list[dict]:
    return clean_receipts(receipts, orders, audit_at, clocks)


def verified_receipts(receipts: Iterable[dict] | None, orders: Any, audit_at: int,
                      clocks: Any = None) -> list[dict]:
    return clean_receipts(receipts, orders, audit_at, clocks)


def clean_receipt_permits(receipts: Iterable[dict] | None, orders: Any, audit_at: int,
                          clocks: Any = None) -> list[str]:
    return [row["permit"] for row in clean_receipts(receipts, orders, audit_at, clocks)]


def sample_identity(row: Any) -> str | None:
    if isinstance(row, dict):
        value = row.get("key") or row.get("permit") or row.get("id")
    else:
        value = getattr(row, "key", None) or getattr(row, "permit", None)
    if value is not None and not isinstance(value, str):
        value = str(value)
    return value.strip() if isinstance(value, str) else value


def _sample_district(row: dict) -> str | None:
    value = row.get("district") or row.get("zone")
    if value is not None and not isinstance(value, str):
        value = str(value)
    return value.strip() if isinstance(value, str) and value.strip() else value


def normalize_sample(row: Any) -> dict:
    """Return a JSON-safe canonical sample without copying receipt extras."""
    if is_dataclass(row) and not isinstance(row, type):
        data = asdict(row)
    elif isinstance(row, dict):
        data = dict(row)
    else:
        data = {key: getattr(row, key) for key in dir(row)
                if not key.startswith("_") and not callable(getattr(row, key))}

    key = sample_identity(data)
    if not key:
        raise ValueError("样本许可号缺失")
    district = _sample_district(data)

    if "late" in data:
        late = data["late"]
    elif "outcome" in data:
        late = data["outcome"]
    elif "label" in data:
        late = data["label"]
    else:
        late = None

    canonical = dict(data)
    canonical["key"] = key
    canonical["permit"] = canonical.get("permit", key)
    canonical["district"] = district
    canonical["zone"] = district
    canonical["late"] = late
    if "outcome" in canonical or late is not None:
        canonical["outcome"] = late
    return canonical


def normalize_district_map(districts: Any, samples: list[dict]) -> dict[str, str]:
    mapping: dict[str, str] = {}

    if isinstance(districts, dict):
        for key, value in districts.items():
            if isinstance(value, str):
                mapping[str(key)] = value
            elif value is not None:
                name = getattr(value, "district", None) or (value.get("district") if isinstance(value, dict) else None)
                if name:
                    mapping[str(key)] = name
    elif districts is not None:
        for item in districts:
            permit = sample_identity(item)
            name = None
            if isinstance(item, dict):
                name = item.get("district") or item.get("zone")
            else:
                name = getattr(item, "district", None) or getattr(item, "zone", None)
            if permit and name:
                mapping[permit] = name

    for sample in samples:
        district = sample.get("district")
        if district:
            mapping.setdefault(sample["key"], district)
    return mapping


def _looks_like_receipts(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first = value[0]
    data = first if isinstance(first, dict) else (asdict(first) if is_dataclass(first) else None)
    return bool(data and ("ticket" in data or ("signature" in data and "primary" in data and "recorded" in data)))


def _looks_like_orders(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first = value[0]
    if isinstance(first, Appointment) or hasattr(first, "reviewer") and hasattr(first, "state"):
        return True
    data = first if isinstance(first, dict) else None
    return bool(data and "state" in data and ("reviewer" in data or "second" in data))


def _looks_like_samples(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    if _looks_like_receipts(value) or _looks_like_orders(value):
        return False
    first = value[0]
    if hasattr(first, "values") and hasattr(first, "key"):
        return True
    data = first if isinstance(first, dict) else None
    return bool(data and ("key" in data or "permit" in data) and
                ("district" in data or "zone" in data or "values" in data or
                 "road_class" in data or "late" in data or "outcome" in data or
                 "elapsed" in data))


def _looks_like_history(value: Any) -> bool:
    return (isinstance(value, (list, tuple)) and bool(value) and
            all(isinstance(item, dict) and "version" in item and "digest" in item for item in value))


def _extract_positional(args: tuple[Any, ...], options: dict[str, Any]) -> None:
    for value in args:
        if isinstance(value, int) and not isinstance(value, bool):
            options.setdefault("audit_at", value)
        elif isinstance(value, Path):
            options.setdefault("path", value)
        elif isinstance(value, dict) and value and all(
                hasattr(item, "due") or (isinstance(item, dict) and "due" in item)
                for item in value.values()):
            options.setdefault("clocks", value)
        elif _looks_like_history(value):
            options.setdefault("history", value)
        elif _looks_like_orders(value):
            options.setdefault("orders", value)
        elif _looks_like_receipts(value):
            options.setdefault("receipts", value)
        elif _looks_like_samples(value):
            options.setdefault("samples", value)
        elif isinstance(value, (list, tuple)) and not value:
            # Empty lists are ambiguous; fill the first missing collection in
            # the same order callers normally use.
            for name in ("samples", "receipts", "orders"):
                if options.get(name) is None:
                    options[name] = []
                    break
        elif hasattr(value, "publish") and hasattr(value, "history"):
            options["ledger"] = value
        else:
            # A positional mapping may be a district map/config.  Keep it only
            # if no explicit value was supplied.
            if isinstance(value, dict):
                options.setdefault("districts", value)


def _pop_aliases(options: dict[str, Any], aliases: tuple[str, ...]) -> Any:
    for name in aliases:
        if name in options:
            return options.pop(name)
    return None


def _build_sample_release(
    samples: Iterable[dict] | None = None,
    receipts: Iterable[dict] | None = None,
    orders: Any = None,
    audit_at: int | None = None,
    clocks: Any = None,
    *,
    cutoff: int | None = None,
    districts: Any = None,
    feature_vectors: Any = None,
    all_districts: Iterable[str] | None = None,
    min_clean_per_district: int = 1,
    sample_scope: str = SCOPE_DISTRICT,
    district_gate: bool | None = None,
    require_clock_consistency: bool = True,
) -> Release:
    """Build one deterministic release without assigning a version number."""
    if audit_at is None:
        audit_at = cutoff
    if type(audit_at) is not int:
        raise ValueError("发布结案样本须提供整数审计截面")
    if type(min_clean_per_district) is not int or min_clean_per_district < 1:
        raise ValueError("辖区最低洁净证据数须为正整数")
    if district_gate is not None:
        sample_scope = SCOPE_DISTRICT if district_gate else SCOPE_ALL
    if sample_scope not in {SCOPE_DISTRICT, SCOPE_RECEIPT, SCOPE_ALL}:
        raise ValueError("未知样本纳入范围")

    raw_samples = list(samples or ())
    normalized_samples = [normalize_sample(row) for row in raw_samples]
    ids = [row["key"] for row in normalized_samples]
    if len(ids) != len(set(ids)):
        raise ValueError("同一工单只能纳入一条观察截面")

    if not require_clock_consistency:
        # The clock check is implemented in the existing comparator.  Disabling
        # it means signer/section integrity alone can certify a label.
        clocks = {}
    clock_map = normalize_clocks(clocks)
    dispatch = normalize_orders(orders)

    decisions = adjudicate_receipts(receipts, dispatch, audit_at, clock_map)
    accepted = [row for row in decisions if row.get("accepted")]
    accepted_by_permit = {row["permit"]: row for row in accepted}

    # A clean receipt may certify an active case whose point-in-time feature
    # vector was frozen by review_features.  Materialize only that frozen
    # vector plus the outcome; never copy arbitrary closure fields into it.
    if feature_vectors is not None:
        vector_map = feature_vectors if isinstance(feature_vectors, dict) else {
            sample_identity(row): row for row in feature_vectors
        }
        for permit, decision in accepted_by_permit.items():
            if permit in ids or permit not in vector_map:
                continue
            feature_row = normalize_sample(vector_map[permit])
            closure = decision.get("closure") or {}
            closed_minute = closure.get("recorded")
            feature_row["key"] = permit
            feature_row["permit"] = permit
            if not feature_row.get("district"):
                feature_row["district"] = decision.get("district")
                feature_row["zone"] = decision.get("district")
            if closed_minute is not None:
                feature_row["closed"] = closed_minute
                feature_row["settled"] = closed_minute
            visible = feature_row.get("visible", feature_row.get("recorded"))
            if visible is not None:
                feature_row["visible"] = visible
                feature_row["recorded"] = visible
            normalized_samples.append(feature_row)
            ids.append(permit)

    district_map = normalize_district_map(districts, normalized_samples)
    for decision in accepted:
        district = district_map.get(decision["permit"])
        if district:
            decision["district"] = district

    corrected: list[dict] = []
    entries: list[dict] = []
    for sample in normalized_samples:
        key = sample["key"]
        decision = accepted_by_permit.get(key)
        old_late = sample.get("late")
        new_late = decision["closure"]["late"] if decision and decision.get("closure") else old_late
        row = jsonable(sample)
        row["late"] = new_late
        if "outcome" in row or new_late is not None:
            row["outcome"] = new_late
        row["zone"] = row.get("district")
        row = Release(row)
        corrected.append(row)

        district = row.get("district")
        if decision is not None and not decision.get("district") and district:
            decision["district"] = district
        entries.append({
            "key": key,
            "permit": row.get("permit", key),
            "district": district,
            "old_late": old_late,
            "late": new_late,
            "changed": decision is not None and old_late != new_late,
            "clean_receipt": decision is not None,
            "status": "洁净回执改写" if decision is not None and old_late != new_late
            else "洁净回执确认" if decision is not None else "沿用旧标签",
        })

    corrected.sort(key=lambda row: row["key"])
    entries.sort(key=lambda row: row["key"])

    # Ensure districts discovered only through receipts/cases are represented.
    for decision in accepted:
        name = decision.get("district") or district_map.get(decision["permit"])
        if name:
            district_map.setdefault(decision["permit"], name)

    known_districts = {row.get("district") for row in corrected if row.get("district")}
    known_districts.update(district_map.values())
    known_districts.update(all_districts or ())
    known_districts.discard(None)

    district_rows: list[dict] = []
    ready_districts: set[str] = set()
    for district in sorted(known_districts):
        clean = [row for row in accepted if row.get("district") == district or
                 district_map.get(row["permit"]) == district]
        keys = {row["key"] for row in corrected if row.get("district") == district}
        matched = [row for row in clean if row["permit"] in ids]
        rewritten = sum(1 for entry in entries
                        if entry["district"] == district and entry["changed"])
        ready = len(clean) >= min_clean_per_district
        if ready:
            ready_districts.add(district)
        district_rows.append({
            "district": district,
            "status": READY_EVIDENCE if ready else PENDING_EVIDENCE,
            "evidence_status": READY_EVIDENCE if ready else PENDING_EVIDENCE,
            "state": READY_EVIDENCE if ready else PENDING_EVIDENCE,
            "code": "READY" if ready else "PENDING_EVIDENCE",
            "eligible": ready,
            "pending_evidence": not ready,
            "needs_evidence": not ready,
            "clean_receipts": len(clean),
            "matched_receipts": len(matched),
            "sample_count": len(keys),
            "rewritten": rewritten,
            "training_count": len(keys) if ready else 0,
        })

    pending = tuple(row["district"] for row in district_rows if row["status"] == PENDING_EVIDENCE)
    district_status_map = {row["district"]: row["status"] for row in district_rows}
    evidence_by_district = {row["district"]: row for row in district_rows}

    gate_active = sample_scope == SCOPE_DISTRICT and bool(known_districts)
    if sample_scope == SCOPE_ALL or (sample_scope == SCOPE_DISTRICT and not known_districts):
        selected = corrected
    elif sample_scope == SCOPE_RECEIPT:
        selected = [row for row in corrected if row["key"] in accepted_by_permit]
    else:
        selected = [row for row in corrected if row.get("district") in ready_districts]

    selected_keys = {row["key"] for row in selected}
    for entry in entries:
        if entry["key"] in selected_keys:
            entry["training_status"] = "可纳入"
        elif entry["district"] in pending:
            entry["training_status"] = PENDING_EVIDENCE
        else:
            entry["training_status"] = "未纳入本版范围"

    certified_rows = [row for row in corrected if row["key"] in accepted_by_permit]
    excluded_rows = [row for row in corrected if row["key"] not in selected_keys]
    pending_sample_rows = [row for row in corrected if row.get("district") in pending]

    receipt_records = [row.get("closure") for row in decisions if row.get("closure")]
    summary = {
        "record": "结案样本发布",
        "audit_at": audit_at,
        "sample_scope": sample_scope,
        "district_gate_active": gate_active,
        "samples": len(selected),
        "candidate_samples": len(corrected),
        "receipts": len(decisions),
        "accepted_receipts": len(accepted),
        "rejected_receipts": len(decisions) - len(accepted),
        "rewritten_labels": sum(entry["changed"] for entry in entries),
        "pending_districts": list(pending),
        "districts": district_rows,
    }

    release = Release({
        "version": 1,
        "sample_set_version": 1,
        "version_number": 1,
        "release_version": 1,
        "version_label": "v1",
        "created": True,
        "replayed": False,
        "duplicate": False,
        "idempotent_replay": False,
        "already_published": False,
        "unchanged": False,
        "audit_at": audit_at,
        "cutoff": audit_at,
        "summary": summary,
        "samples": selected,
        "rows": selected,
        "training_rows": selected,
        "released_samples": certified_rows,
        "certified_samples": certified_rows,
        "all_samples": corrected,
        "all_rows": corrected,
        "candidate_rows": corrected,
        "unfiltered_samples": corrected,
        "excluded_samples": excluded_rows,
        "quarantined_samples": excluded_rows,
        "pending_samples": pending_sample_rows,
        "clean_samples": certified_rows,
        "accepted_samples": certified_rows,
        "corrections": [entry for entry in entries if entry["clean_receipt"]],
        "entries": entries,
        "decisions": decisions,
        "receipts": receipt_records,
        "accepted": accepted,
        "accepted_receipts": accepted,
        "rejected": [row for row in decisions if not row.get("accepted")],
        "districts": district_rows,
        "district_status": district_status_map,
        "district_status_map": district_status_map,
        "evidence_by_district": evidence_by_district,
        "pending": list(pending),
        "pending_districts": list(pending),
        "pending_evidence_districts": list(pending),
        "insufficient_evidence_districts": list(pending),
        "districts_pending_evidence": list(pending),
        "missing_evidence_districts": list(pending),
        "district_statuses": district_rows,
        "ready_districts": sorted(ready_districts),
        "certified_districts": sorted(ready_districts),
        "clean_districts": sorted(ready_districts),
        "sample_scope": sample_scope,
        "district_gate_active": gate_active,
        "min_clean_per_district": min_clean_per_district,
    })

    release["input_digest"] = digest_payload({
        "samples": sorted(corrected, key=lambda row: row["key"]),
        "receipts": sorted(
            (_parse_closure(row).as_record() for row in (receipts or [])),
            key=lambda row: (row["permit"], row["ticket"], row["recorded"]),
        ),
        "orders": {key: dispatch[key] for key in sorted(dispatch)},
        "audit_at": audit_at,
        "clocks": clock_map if require_clock_consistency else {},
        "districts": dict(sorted(district_map.items())),
        "min_clean_per_district": min_clean_per_district,
        "sample_scope": sample_scope,
        "require_clock_consistency": require_clock_consistency,
    })
    release["digest"] = digest_payload({
        "summary": summary,
        "samples": selected,
        "all_samples": corrected,
        "decisions": decisions,
        "districts": district_rows,
        "scope": sample_scope,
    })
    release["version_id"] = release["digest"][:12]
    release["sample_set_version"] = 1
    return release


def publish_sample_set(*args: Any, **kwargs: Any) -> Release:
    """Publish with idempotent replay against ``history``/``ledger``.

    Positional arguments are classified by their shape, allowing the common
    ``(samples, receipts, orders, audit_at)`` and journal-style
    ``(orders, clocks, receipts, audit_at)`` call patterns.
    """
    options = dict(kwargs)
    store_path = options.pop("path", None) or options.pop("store_path", None) or options.pop("ledger_path", None)
    for name in ("samples", "receipts", "orders", "audit_at", "clocks", "districts", "history"):
        if name in options:
            options.setdefault(name, options.pop(name))
    _extract_positional(args, options)

    store_path = store_path or options.pop("path", None)
    ledger = options.pop("ledger", None)
    if ledger is None and store_path is not None:
        ledger = SampleReleaseLedger(store_path)
    history = options.pop("history", None)
    if history is not None and hasattr(history, "history") and ledger is None:
        ledger = history
        history = getattr(ledger, "history", None)
    if history is None:
        history = _pop_aliases(options, _HISTORY_ALIASES)
    audit_value = _pop_aliases(options, _AT_ALIASES)
    if audit_value is not None:
        options["audit_at"] = audit_value
    samples = _pop_aliases(options, _SAMPLE_ALIASES)
    receipts = _pop_aliases(options, _RECEIPT_ALIASES)
    orders = _pop_aliases(options, _ORDER_ALIASES)
    if "cutoff" in options and "audit_at" not in options:
        options["audit_at"] = options.pop("cutoff")
    known_digests = options.pop("known_digests", None) or options.pop("existing_digests", None)

    if ledger is not None and history is None:
        history = getattr(ledger, "history", None)

    release = _build_sample_release(samples, receipts, orders, **options)
    prior = list(history or ())
    digest_values = {release["digest"], release["input_digest"], release["version_id"]}
    if known_digests and any(value in known_digests for value in digest_values):
        replayed = Release(dict(release))
        replayed.update(replayed=True, created=False, duplicate=True,
                        idempotent_replay=True, already_published=True, unchanged=True)
        return replayed

    for old in prior:
        if old.get("input_digest") == release["input_digest"] or old.get("digest") == release["digest"]:
            replayed = Release(jsonable(old))
            replayed["replayed"] = True
            replayed["created"] = False
            replayed["duplicate"] = True
            replayed["idempotent_replay"] = True
            replayed["already_published"] = True
            replayed["unchanged"] = True
            return replayed

    prior_numbers = [
        int(item.get("version", 0)) if isinstance(item, dict) else int(item)
        for item in prior
        if isinstance(item, int) or (isinstance(item, dict) and "version" in item)
    ]
    version = max(prior_numbers, default=0) + 1
    release["version"] = version
    release["sample_set_version"] = version
    release["version_number"] = version
    release["release_version"] = version
    release["version_label"] = f"v{version}"
    release["created"] = True
    release["replayed"] = False
    release["duplicate"] = False
    release["idempotent_replay"] = False
    release["already_published"] = False
    release["unchanged"] = False
    release["summary"]["version"] = version

    if ledger is not None and hasattr(ledger, "append_release"):
        ledger.append_release(release)
    elif ledger is not None and hasattr(ledger, "history"):
        ledger.history.append(release)
    return release


# Public builder uses the same flexible positional/keyword normalization as
# the publisher; the locked constructor remains available as ``_build``.
build_sample_release = publish_sample_set

# Concise semantic aliases.
release_sample_set = publish_sample_set
release_samples = publish_sample_set
release_closure_samples = publish_sample_set
release_closure_sample_set = publish_sample_set
publish_closure_samples = publish_sample_set
publish_closure_sample_set = publish_sample_set
publish_release = publish_sample_set
create_sample_release = publish_sample_set
commit_sample_set = publish_sample_set
build_sample_set = publish_sample_set
build_closure_sample_set = publish_sample_set
adjudicate_sample_set = publish_sample_set
adjudicate_closure_samples = adjudicate_receipts
select_clean_receipts = clean_receipts
select_release_samples = publish_sample_set
make_sample_set = publish_sample_set
version_sample_set = publish_sample_set


class SampleReleaseLedger:
    """In-memory or JSON-file ledger that never duplicates an identical batch."""

    def __init__(self, path: str | Path | Iterable[dict] | None = None,
                 history: Iterable[dict] | None = None, **defaults: Any):
        if isinstance(path, (list, tuple)) and history is None:
            history = path
            path = None
        if path is not None and not isinstance(path, (str, Path)):
            # Tolerate service-style construction arguments; only strings and
            # paths are interpreted as a persistence location.
            defaults.setdefault("constructor_argument", path)
            path = None
        self.path = Path(path) if path is not None else None
        self.defaults = defaults
        self.history: list[dict] = []
        if self.path is not None and self.path.exists():
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            self.history = list(payload.get("releases", payload if isinstance(payload, list) else []))
        elif history is not None:
            self.history = [jsonable(item) for item in history]

    def append_release(self, release: dict) -> None:
        stored = {key: value for key, value in release.items() if key not in {"created", "replayed"}}
        self.history.append(jsonable(stored))
        self.save()

    def publish(self, *args: Any, **kwargs: Any) -> Release:
        options = {**self.defaults, **kwargs, "ledger": self}
        return publish_sample_set(*args, **options)

    release = publish
    commit = publish
    run = publish
    create_version = publish
    add_receipts = publish
    publish_batch = publish

    @property
    def current(self) -> dict | None:
        return self.history[-1] if self.history else None

    @property
    def versions(self) -> tuple[int, ...]:
        return tuple(int(item["version"]) for item in self.history if "version" in item)

    def save(self) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps({"releases": self.history}, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    @classmethod
    def load(cls, path: str | Path) -> "SampleReleaseLedger":
        return cls(path)


SampleSetLedger = SampleReleaseLedger
ReleaseLedger = SampleReleaseLedger
SampleReleaseStore = SampleReleaseLedger
SampleSetStore = SampleReleaseLedger
SampleSetPublisher = SampleReleaseLedger
ClosureSamplePublisher = SampleReleaseLedger
ReleasePublisher = SampleReleaseLedger


def open_sample_ledger(path: str | Path, **defaults: Any) -> SampleReleaseLedger:
    return SampleReleaseLedger(path, **defaults)


class SampleReleaseService:
    """Small service facade for workbench/HTTP callers."""

    def __init__(self, *args: Any, path: str | Path | None = None, **defaults: Any):
        options = dict(defaults)
        _extract_positional(args, options)
        path = path or options.pop("path", None)
        self.ledger = SampleReleaseLedger(path, **options)

    def publish(self, *args: Any, **kwargs: Any) -> Release:
        return self.ledger.publish(*args, **kwargs)

    release = publish
    commit = publish
    run = publish
    publish_batch = publish

    @property
    def history(self) -> list[dict]:
        return self.ledger.history

    @property
    def current(self) -> dict | None:
        return self.ledger.current


SampleSetService = SampleReleaseService
ReleaseService = SampleReleaseService
ClosureSampleService = SampleReleaseService
SampleSetRelease = SampleReleaseLedger
ClosureSampleLedger = SampleReleaseLedger
SampleSet = SampleReleaseLedger
ClosureSampleSet = SampleReleaseLedger
ReleasedSampleSet = SampleReleaseLedger
SampleRelease = Release
SampleSetVersion = Release
