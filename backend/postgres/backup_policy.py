"""Plan-only retention and recovery-objective checks for synthetic backup manifests.

This module handles metadata only. It never reads, uploads, encrypts, deletes,
or restores backup artifacts. A production storage/KMS adapter and its access
policy require separate review.
"""
from datetime import datetime, timedelta, timezone
import re

_POLICY_VERSION = "fuelops-backup-policy-v1"
_MAX_ARTIFACTS = 1000
_MAX_BYTES = 2**63 - 1
_MAX_RESTORE_SECONDS = 7 * 24 * 60 * 60
_ID = re.compile(r"backup-[a-z0-9][a-z0-9-]{0,47}\\Z")
_REGION = re.compile(r"[a-z][a-z0-9-]{0,31}\\Z")
_FAILURE_DOMAIN = re.compile(r"[a-z][a-z0-9-]{0,47}\\Z")
_KEY_REF = re.compile(r"key-[a-z0-9][a-z0-9-]{0,47}\\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\\Z")
_TIMESTAMP = re.compile(r"\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}Z\\Z")
_ARTIFACT_FIELDS = frozenset({
    "backup_id", "created_at", "recovery_point_at", "sha256", "size_bytes",
    "region", "failure_domain", "encrypted", "key_ref", "wal_contiguous",
    "restore_verified_at", "restore_duration_seconds",
})


def _utc(value, code):
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError(code)
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except ValueError:
        raise ValueError(code) from None
    return parsed


def _bounded_int(value, minimum, maximum, code):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(code)
    return value


def _validate_artifact(item, now):
    if not isinstance(item, dict) or set(item) != _ARTIFACT_FIELDS:
        raise ValueError("backup_manifest_shape_invalid")
    backup_id = item["backup_id"]
    if not isinstance(backup_id, str) or not _ID.fullmatch(backup_id):
        raise ValueError("backup_manifest_id_invalid")
    created = _utc(item["created_at"], "backup_manifest_created_at_invalid")
    recovery = _utc(item["recovery_point_at"], "backup_manifest_recovery_point_invalid")
    if created > now or recovery > created:
        raise ValueError("backup_manifest_timestamp_order_invalid")
    digest = item["sha256"]
    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
        raise ValueError("backup_manifest_digest_invalid")
    size = _bounded_int(item["size_bytes"], 1, _MAX_BYTES, "backup_manifest_size_invalid")
    region = item["region"]
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise ValueError("backup_manifest_region_invalid")
    domain = item["failure_domain"]
    if not isinstance(domain, str) or not _FAILURE_DOMAIN.fullmatch(domain):
        raise ValueError("backup_manifest_failure_domain_invalid")
    encrypted = item["encrypted"]
    if type(encrypted) is not bool:
        raise ValueError("backup_manifest_encryption_flag_invalid")
    key_ref = item["key_ref"]
    if not isinstance(key_ref, str) or not _KEY_REF.fullmatch(key_ref):
        raise ValueError("backup_manifest_key_reference_invalid")
    wal_contiguous = item["wal_contiguous"]
    if type(wal_contiguous) is not bool:
        raise ValueError("backup_manifest_wal_flag_invalid")

    verified_raw = item["restore_verified_at"]
    duration_raw = item["restore_duration_seconds"]
    if verified_raw is None and duration_raw is None:
        verified = None
        duration = None
    elif verified_raw is None or duration_raw is None:
        raise ValueError("backup_manifest_restore_pair_invalid")
    else:
        verified = _utc(verified_raw, "backup_manifest_restore_time_invalid")
        duration = _bounded_int(
            duration_raw, 0, _MAX_RESTORE_SECONDS,
            "backup_manifest_restore_duration_invalid",
        )
        if verified < created or verified > now:
            raise ValueError("backup_manifest_restore_time_order_invalid")

    return {
        "backup_id": backup_id,
        "created": created,
        "recovery": recovery,
        "sha256": digest,
        "size_bytes": size,
        "region": region,
        "failure_domain": domain,
        "encrypted": encrypted,
        "key_ref": key_ref,
        "wal_contiguous": wal_contiguous,
        "restore_verified": verified,
        "restore_duration_seconds": duration,
    }


def _newest(items):
    return max(items, key=lambda item: (item["created"], item["backup_id"]))


def plan_backup_retention(
    artifacts,
    *,
    now,
    required_regions=("region-a", "region-b"),
    minimum_copies=2,
    hourly_hours=24,
    daily_days=7,
    weekly_weeks=4,
    monthly_months=12,
    max_rpo_seconds=3600,
    max_rto_seconds=14400,
    max_restore_test_age_seconds=30 * 24 * 60 * 60,
):
    """Return a deterministic, non-destructive retention/readiness plan.

    sha256 is validated as manifest metadata only; this function cannot verify
    artifact bytes. encrypted and key_ref are attestations supplied by a
    separately trusted storage adapter, not proof of KMS operation.
    """
    current = _utc(now, "backup_policy_now_invalid")
    if not isinstance(artifacts, (list, tuple)) or len(artifacts) > _MAX_ARTIFACTS:
        raise ValueError("backup_policy_artifacts_invalid")
    if type(required_regions) not in (tuple, list) or not required_regions:
        raise ValueError("backup_policy_regions_invalid")
    regions = []
    for region in required_regions:
        if not isinstance(region, str) or not _REGION.fullmatch(region) or region in regions:
            raise ValueError("backup_policy_regions_invalid")
        regions.append(region)

    minimum_copies = _bounded_int(minimum_copies, 1, 10, "backup_policy_minimum_copies_invalid")
    hourly_hours = _bounded_int(hourly_hours, 0, 168, "backup_policy_hourly_window_invalid")
    daily_days = _bounded_int(daily_days, 0, 90, "backup_policy_daily_window_invalid")
    weekly_weeks = _bounded_int(weekly_weeks, 0, 104, "backup_policy_weekly_window_invalid")
    monthly_months = _bounded_int(monthly_months, 0, 120, "backup_policy_monthly_window_invalid")
    max_rpo_seconds = _bounded_int(max_rpo_seconds, 1, 90 * 24 * 3600, "backup_policy_rpo_invalid")
    max_rto_seconds = _bounded_int(max_rto_seconds, 1, 30 * 24 * 3600, "backup_policy_rto_invalid")
    max_restore_test_age_seconds = _bounded_int(
        max_restore_test_age_seconds, 1, 365 * 24 * 3600,
        "backup_policy_restore_age_invalid",
    )

    parsed = []
    seen = set()
    for raw in artifacts:
        item = _validate_artifact(raw, current)
        if item["backup_id"] in seen:
            raise ValueError("backup_manifest_id_duplicate")
        seen.add(item["backup_id"])
        parsed.append(item)
    parsed.sort(key=lambda item: (item["created"], item["backup_id"]))

    usable = [item for item in parsed if item["encrypted"] and item["wal_contiguous"]]
    issues = set()
    if not parsed:
        issues.add("backup_inventory_empty")
    if any(not item["encrypted"] for item in parsed):
        issues.add("backup_encryption_unverified")
    if not usable:
        issues.add("no_recoverable_backup")

    if len({item["failure_domain"] for item in usable}) < minimum_copies:
        issues.add("minimum_failure_domain_copies_missing")
    available_regions = {item["region"] for item in usable}
    if any(region not in available_regions for region in regions):
        issues.add("required_region_copy_missing")

    rpo_age = None
    if usable:
        latest_recovery = max(item["recovery"] for item in usable)
        rpo_age = max(0, int((current - latest_recovery).total_seconds()))
        if rpo_age > max_rpo_seconds:
            issues.add("rpo_objective_exceeded")

    restore_tests = [item for item in usable if item["restore_verified"] is not None]
    rto_seconds = None
    restore_test_age = None
    if not restore_tests:
        issues.add("restore_test_missing")
    else:
        latest_test = max(
            restore_tests,
            key=lambda item: (item["restore_verified"], item["backup_id"]),
        )
        rto_seconds = latest_test["restore_duration_seconds"]
        restore_test_age = max(
            0, int((current - latest_test["restore_verified"]).total_seconds())
        )
        if restore_test_age > max_restore_test_age_seconds:
            issues.add("restore_test_stale")
        if rto_seconds > max_rto_seconds:
            issues.add("rto_objective_exceeded")

    retained = set()
    if usable:
        retained.add(_newest(usable)["backup_id"])

    for region in regions:
        regional = [item for item in usable if item["region"] == region]
        if regional:
            retained.add(_newest(regional)["backup_id"])

    by_domain = {}
    for item in usable:
        current_item = by_domain.get(item["failure_domain"])
        if current_item is None or (item["created"], item["backup_id"]) > (
            current_item["created"], current_item["backup_id"]
        ):
            by_domain[item["failure_domain"]] = item
    for item in sorted(
        by_domain.values(),
        key=lambda entry: (entry["created"], entry["backup_id"]),
        reverse=True,
    )[:minimum_copies]:
        retained.add(item["backup_id"])

    hourly_cutoff = current - timedelta(hours=hourly_hours)
    daily_cutoff = current - timedelta(days=daily_days)
    weekly_cutoff = current - timedelta(weeks=weekly_weeks)
    monthly_cutoff = current - timedelta(days=monthly_months * 31)
    hourly, daily, weekly, monthly = {}, {}, {}, {}

    for item in usable:
        created = item["created"]
        if hourly_hours and created >= hourly_cutoff:
            key = created.replace(minute=0, second=0, microsecond=0)
            hourly[key] = item if key not in hourly else _newest([hourly[key], item])
        if daily_days and created >= daily_cutoff:
            key = created.date()
            daily[key] = item if key not in daily else _newest([daily[key], item])
        week_start = created.date() - timedelta(days=created.weekday())
        if weekly_weeks and created >= weekly_cutoff:
            weekly[week_start] = item if week_start not in weekly else _newest([weekly[week_start], item])
        month_age = (current.year - created.year) * 12 + current.month - created.month
        if monthly_months and created >= monthly_cutoff and month_age < monthly_months:
            key = (created.year, created.month)
            monthly[key] = item if key not in monthly else _newest([monthly[key], item])

    for bucket in (hourly, daily, weekly, monthly):
        retained.update(item["backup_id"] for item in bucket.values())

    expiry_candidates = []
    if not issues:
        expiry_candidates = [
            item["backup_id"] for item in parsed
            if item["backup_id"] not in retained and item["created"] < monthly_cutoff
        ]

    return {
        "policy_version": _POLICY_VERSION,
        "status": "ready" if not issues else "blocked",
        "issues": sorted(issues),
        "artifact_count": len(parsed),
        "recoverable_copy_count": len(usable),
        "failure_domain_count": len({item["failure_domain"] for item in usable}),
        "region_count": len(available_regions),
        "rpo_age_seconds": rpo_age,
        "rto_seconds": rto_seconds,
        "restore_test_age_seconds": restore_test_age,
        "retained_backup_ids": sorted(retained),
        "expiry_candidates": sorted(expiry_candidates),
        "deletion_performed": False,
    }
