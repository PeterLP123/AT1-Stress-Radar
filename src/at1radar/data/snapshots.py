"""Immutable, checksummed raw snapshot storage and official-format EBA/ECB adapters.

All external regulatory disclosures (EBA Pillar 3 Data Hub, ECB bank-specific
P2R disclosures, and EBA EU-wide stress-test paths) are retained as immutable,
SHA-256 checksummed raw files with explicit revision lineage before parsing.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from at1radar.domain.capital import (
    CapitalRequirements,
    CapitalStressPath,
    CapitalStressPoint,
    DataProvenance,
    EntityIdentity,
    IssuerState,
    PrudentialScope,
)
from at1radar.domain.instruments import TriggerBasis


class SnapshotIntegrityError(ValueError):
    """Raised when a raw snapshot is missing, corrupted, or fails SHA-256 verification."""


class AdapterParseError(ValueError):
    """Raised when an official-format disclosure snapshot cannot be parsed cleanly."""


@dataclass(frozen=True)
class SnapshotRecord:
    """Metadata manifest for one immutable raw snapshot revision."""

    snapshot_key: str
    revision: str
    source_name: str
    source_url: str | None
    reference_date: date
    retrieved_at_utc: str
    sha256: str
    byte_size: int
    raw_path: Path
    manifest_path: Path


def sha256_bytes(data: bytes) -> str:
    """Return lowercase SHA-256 hex digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


class SnapshotStore:
    """Local filesystem store that preserves immutable, checksummed raw snapshots.

    Re-ingesting identical bytes for the same ``snapshot_key`` returns the
    existing revision. Ingesting different bytes creates a new revision
    directory (``rev-1``, ``rev-2``, ...) without overwriting history.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def _safe_key(self, snapshot_key: str) -> str:
        cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in snapshot_key)
        if not cleaned:
            raise ValueError("snapshot_key must contain at least one alphanumeric character")
        return cleaned

    def ingest_bytes(
        self,
        snapshot_key: str,
        raw_bytes: bytes,
        *,
        source_name: str,
        reference_date: date,
        filename: str = "raw.csv",
        source_url: str | None = None,
        retrieved_at_utc: str | None = None,
    ) -> SnapshotRecord:
        """Persist immutable ``raw_bytes`` with SHA-256 manifest and revision tracking."""
        key = self._safe_key(snapshot_key)
        digest = sha256_bytes(raw_bytes)
        key_dir = self.root / key
        key_dir.mkdir(parents=True, exist_ok=True)

        existing_revs = sorted(
            (p for p in key_dir.iterdir() if p.is_dir() and p.name.startswith("rev-")),
            key=lambda p: int(p.name.split("-", 1)[1]),
        )
        if existing_revs:
            latest_manifest_path = existing_revs[-1] / "manifest.json"
            if latest_manifest_path.is_file():
                latest = json.loads(latest_manifest_path.read_text(encoding="utf-8"))
                if latest["sha256"] == digest:
                    return self._record_from_manifest(latest_manifest_path)
            next_rev_num = int(existing_revs[-1].name.split("-", 1)[1]) + 1
        else:
            next_rev_num = 1

        rev_label = str(next_rev_num)
        rev_dir = key_dir / f"rev-{rev_label}"
        rev_dir.mkdir(parents=True, exist_ok=False)

        raw_path = rev_dir / filename
        raw_path.write_bytes(raw_bytes)
        timestamp = retrieved_at_utc or datetime.now(UTC).isoformat().replace("+00:00", "Z")
        manifest_path = rev_dir / "manifest.json"
        manifest = {
            "snapshot_key": key,
            "revision": rev_label,
            "source_name": source_name,
            "source_url": source_url,
            "reference_date": reference_date.isoformat(),
            "retrieved_at_utc": timestamp,
            "sha256": digest,
            "byte_size": len(raw_bytes),
            "filename": filename,
        }
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        return self._record_from_manifest(manifest_path)

    def _record_from_manifest(self, manifest_path: Path) -> SnapshotRecord:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return SnapshotRecord(
            snapshot_key=str(data["snapshot_key"]),
            revision=str(data["revision"]),
            source_name=str(data["source_name"]),
            source_url=data.get("source_url"),
            reference_date=date.fromisoformat(str(data["reference_date"])),
            retrieved_at_utc=str(data["retrieved_at_utc"]),
            sha256=str(data["sha256"]),
            byte_size=int(data["byte_size"]),
            raw_path=manifest_path.parent / str(data["filename"]),
            manifest_path=manifest_path,
        )

    def read_verified_bytes(self, record: SnapshotRecord) -> bytes:
        """Read snapshot bytes and verify SHA-256 matches the immutable manifest."""
        if not record.raw_path.is_file():
            raise SnapshotIntegrityError(f"snapshot payload missing: {record.raw_path}")
        raw = record.raw_path.read_bytes()
        actual = sha256_bytes(raw)
        if actual != record.sha256:
            raise SnapshotIntegrityError(
                f"SHA-256 mismatch for {record.raw_path}: expected {record.sha256}, got {actual}"
            )
        return raw


def _parse_optional_ratio(raw: str | None, *, scale_from_pct: bool) -> float | None:
    if raw is None or raw.strip() == "":
        return None
    val = float(raw.strip())
    return val / 100.0 if scale_from_pct else val


def _parse_required_ratio(raw: str | None, field_name: str, *, scale_from_pct: bool) -> float:
    parsed = _parse_optional_ratio(raw, scale_from_pct=scale_from_pct)
    if parsed is None:
        raise AdapterParseError(f"missing required ratio field '{field_name}'")
    return parsed


def parse_ecb_p2r_csv(
    raw_bytes: bytes,
    *,
    snapshot_sha256: str | None = None,
    ratios_in_percent: bool = True,
) -> dict[str, tuple[CapitalRequirements, tuple[str, ...]]]:
    """Parse ECB bank-specific SREP Pillar 2 Requirement CSV rows keyed by LEI.

    Rows where ``consent_status`` is not ``"disclosed"`` preserve ``p2r_total=None``
    so downstream MDA calculations explicitly block rather than guessing.
    """
    digest = snapshot_sha256 or sha256_bytes(raw_bytes)
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8")))
    required_cols = {"lei", "p2r_total", "consent_status"}
    if reader.fieldnames is None or not required_cols.issubset(set(reader.fieldnames)):
        raise AdapterParseError(
            f"ECB P2R CSV missing required columns {sorted(required_cols)}; "
            f"found {reader.fieldnames}"
        )

    out: dict[str, tuple[CapitalRequirements, tuple[str, ...]]] = {}
    for idx, row in enumerate(reader):
        lei = (row.get("lei") or "").strip()
        if not lei:
            raise AdapterParseError(f"ECB P2R CSV row {idx}: missing lei")
        consent = (row.get("consent_status") or "").strip().lower()
        transforms = [f"ecb_p2r_snapshot_sha256:{digest}"]
        if ratios_in_percent:
            transforms.append("converted_percent_to_decimal(/100)")

        if consent != "disclosed":
            p2r_total = None
            transforms.append(f"p2r_withheld:consent_status={consent or 'missing'}")
        else:
            p2r_total = _parse_optional_ratio(
                row.get("p2r_total"), scale_from_pct=ratios_in_percent
            )

        p2g = _parse_optional_ratio(row.get("p2g_guidance"), scale_from_pct=ratios_in_percent)
        p2r_cet1 = _parse_optional_ratio(row.get("p2r_cet1_share"), scale_from_pct=False) or 0.5625
        p2r_at1 = _parse_optional_ratio(row.get("p2r_at1_share"), scale_from_pct=False) or 0.1875
        p2r_t2 = _parse_optional_ratio(row.get("p2r_t2_share"), scale_from_pct=False) or 0.25

        req = CapitalRequirements(
            p2r_total=p2r_total,
            p2r_cet1_share=p2r_cet1,
            p2r_at1_share=p2r_at1,
            p2r_t2_share=p2r_t2,
            p2g_guidance=p2g,
        )
        out[lei] = (req, tuple(transforms))
    return out


def parse_eba_pillar3_km1_csv(
    raw_bytes: bytes,
    *,
    source_name: str = "EBA Pillar 3 Data Hub (KM1)",
    source_url: str | None = None,
    retrieved_at_utc: str = "1970-01-01T00:00:00Z",
    is_synthetic: bool = False,
    ratios_in_percent: bool = True,
    p2r_by_lei: dict[str, tuple[CapitalRequirements, tuple[str, ...]]] | None = None,
    revision: str = "1",
) -> list[IssuerState]:
    """Parse EBA Pillar 3 KM1-style CSV rows into validated :class:`IssuerState` records."""
    digest = sha256_bytes(raw_bytes)
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8")))
    required_cols = {
        "issuer_id",
        "issuer_name",
        "lei",
        "prudential_scope",
        "reference_date",
        "cet1_ratio",
    }
    if reader.fieldnames is None or not required_cols.issubset(set(reader.fieldnames)):
        raise AdapterParseError(
            f"EBA Pillar 3 KM1 CSV missing required columns {sorted(required_cols)}; "
            f"found {reader.fieldnames}"
        )

    states: list[IssuerState] = []
    for idx, row in enumerate(reader):
        try:
            lei = (row.get("lei") or "").strip()
            ref_date = date.fromisoformat((row.get("reference_date") or "").strip())
            scope = PrudentialScope((row.get("prudential_scope") or "").strip().lower())
            trigger_basis_raw = (row.get("trigger_basis") or scope.value).strip().lower()
            trigger_basis = TriggerBasis(trigger_basis_raw)

            cet1 = _parse_required_ratio(
                row.get("cet1_ratio"), "cet1_ratio", scale_from_pct=ratios_in_percent
            )
            at1 = _parse_optional_ratio(row.get("at1_ratio"), scale_from_pct=ratios_in_percent)
            t2 = _parse_optional_ratio(row.get("t2_ratio"), scale_from_pct=ratios_in_percent)
            ccob = _parse_optional_ratio(row.get("ccob"), scale_from_pct=ratios_in_percent)
            ccyb = _parse_optional_ratio(row.get("ccyb"), scale_from_pct=ratios_in_percent)
            sys_buf = _parse_optional_ratio(
                row.get("systemic_buffer"), scale_from_pct=ratios_in_percent
            )
            adi_raw = (row.get("adi_eur") or "").strip()
            adi_eur = float(adi_raw) if adi_raw else None

            transforms = ["parsed_eba_pillar3_km1_csv"]
            if ratios_in_percent:
                transforms.append("converted_percent_to_decimal(/100)")

            p2r_req: CapitalRequirements | None = None
            if p2r_by_lei and lei in p2r_by_lei:
                p2r_req, p2r_transforms = p2r_by_lei[lei]
                transforms.extend(p2r_transforms)

            requirements = CapitalRequirements(
                p2r_total=p2r_req.p2r_total if p2r_req is not None else None,
                p2r_cet1_share=p2r_req.p2r_cet1_share if p2r_req is not None else 0.5625,
                p2r_at1_share=p2r_req.p2r_at1_share if p2r_req is not None else 0.1875,
                p2r_t2_share=p2r_req.p2r_t2_share if p2r_req is not None else 0.25,
                capital_conservation_buffer=ccob,
                countercyclical_buffer=ccyb,
                systemic_buffer=sys_buf,
                p2g_guidance=p2r_req.p2g_guidance if p2r_req is not None else None,
            )

            parent_lei_raw = (row.get("parent_lei") or "").strip() or None
            issuer_name = (row.get("issuer_name") or "").strip()
            identity = EntityIdentity(
                issuer_id=(row.get("issuer_id") or "").strip(),
                issuer_name=issuer_name,
                issuer_lei=lei,
                parent_lei=parent_lei_raw,
                prudential_scope=scope,
                trigger_entity=(row.get("trigger_entity") or issuer_name).strip(),
                trigger_basis=trigger_basis,
                resolution_entity=(row.get("resolution_entity") or issuer_name).strip(),
                reference_date=ref_date,
            )
            provenance = DataProvenance(
                source_name=source_name,
                source_url=source_url,
                snapshot_sha256=digest,
                retrieved_at_utc=retrieved_at_utc,
                reference_date=ref_date,
                transformations=tuple(transforms),
                revision=revision,
                is_synthetic=is_synthetic,
            )
            states.append(
                IssuerState(
                    identity=identity,
                    as_of_date=ref_date,
                    reported_cet1_ratio=cet1,
                    reported_at1_ratio=at1,
                    reported_t2_ratio=t2,
                    requirements=requirements,
                    available_distributable_items_eur=adi_eur,
                    provenance=provenance,
                )
            )
        except Exception as exc:
            raise AdapterParseError(f"EBA Pillar 3 KM1 CSV row {idx}: {exc}") from exc
    return states


def parse_eba_stress_path_csv(
    raw_bytes: bytes,
    *,
    source_name: str = "EBA EU-Wide Stress Test",
    source_url: str | None = None,
    retrieved_at_utc: str = "1970-01-01T00:00:00Z",
    is_synthetic: bool = False,
    ratios_in_percent: bool = True,
    revision: str = "1",
) -> list[CapitalStressPath]:
    """Parse EBA bank-level stress-test trajectory CSV rows into :class:`CapitalStressPath`s."""
    digest = sha256_bytes(raw_bytes)
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8")))
    required_cols = {
        "scenario_name",
        "scenario_label",
        "issuer_id",
        "lei",
        "prudential_scope",
        "year",
        "reference_date",
        "cet1_ratio",
        "includes_management_actions",
    }
    if reader.fieldnames is None or not required_cols.issubset(set(reader.fieldnames)):
        raise AdapterParseError(
            f"EBA stress-path CSV missing required columns {sorted(required_cols)}; "
            f"found {reader.fieldnames}"
        )

    grouped: dict[tuple[str, str, str], list[dict[str, str]]] = {}
    for row in reader:
        key = (
            (row.get("scenario_name") or "").strip(),
            (row.get("lei") or "").strip(),
            (row.get("prudential_scope") or "").strip().lower(),
        )
        grouped.setdefault(key, []).append(row)

    paths: list[CapitalStressPath] = []
    for (scenario_name, lei, scope_raw), rows in grouped.items():
        try:
            first = rows[0]
            scope = PrudentialScope(scope_raw)
            mgmt_raw = (first.get("includes_management_actions") or "").strip().lower()
            if mgmt_raw not in ("true", "false"):
                raise ValueError(
                    f"includes_management_actions must be true/false, got '{mgmt_raw}'"
                )
            includes_mgmt = mgmt_raw == "true"

            points: list[CapitalStressPoint] = []
            for r in rows:
                points.append(
                    CapitalStressPoint(
                        year=int((r.get("year") or "").strip()),
                        reference_date=date.fromisoformat((r.get("reference_date") or "").strip()),
                        cet1_ratio=_parse_required_ratio(
                            r.get("cet1_ratio"), "cet1_ratio", scale_from_pct=ratios_in_percent
                        ),
                        at1_ratio=_parse_optional_ratio(
                            r.get("at1_ratio"), scale_from_pct=ratios_in_percent
                        ),
                        t2_ratio=_parse_optional_ratio(
                            r.get("t2_ratio"), scale_from_pct=ratios_in_percent
                        ),
                    )
                )
            points.sort(key=lambda p: p.reference_date)
            transforms = ["parsed_eba_stress_path_csv", "flagged_counterfactual_only"]
            if ratios_in_percent:
                transforms.append("converted_percent_to_decimal(/100)")

            provenance = DataProvenance(
                source_name=source_name,
                source_url=source_url,
                snapshot_sha256=digest,
                retrieved_at_utc=retrieved_at_utc,
                reference_date=points[0].reference_date,
                transformations=tuple(transforms),
                revision=revision,
                is_synthetic=is_synthetic,
            )
            paths.append(
                CapitalStressPath(
                    scenario_name=scenario_name,
                    scenario_label=(first.get("scenario_label") or "").strip(),
                    is_counterfactual=True,
                    includes_management_actions=includes_mgmt,
                    issuer_id=(first.get("issuer_id") or "").strip(),
                    issuer_lei=lei,
                    prudential_scope=scope,
                    points=tuple(points),
                    provenance=provenance,
                )
            )
        except Exception as exc:
            raise AdapterParseError(
                f"EBA stress-path CSV group ({scenario_name}, {lei}): {exc}"
            ) from exc
    return paths
