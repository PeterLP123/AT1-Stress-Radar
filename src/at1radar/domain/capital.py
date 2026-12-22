"""Typed domain models for issuer entity identity, capital disclosures, and stress paths.

Design principles (see ``docs/roadmap.md``)
-------------------------------------------
- **Entity basis is part of the number:** every issuer capital state records
  its LEI, parent LEI (if any), prudential consolidation scope, trigger entity,
  trigger basis, resolution entity, and reference date.
- **Evidence before estimation:** every capital state and stress path carries
  checksummed provenance metadata (source, SHA-256 hash, retrieval timestamp,
  transformations, and revision).
- **Missing data stays missing:** undisclosed regulatory requirements or
  capital-stack layers remain ``None`` rather than being defaulted, allowing
  downstream calculators to block incomplete MDA metrics explicitly.
- **Counterfactuals, never forecasts:** stress-test capital paths must be
  explicitly flagged as counterfactual scenarios and record whether management
  actions are already embedded.
"""

from __future__ import annotations

from datetime import date
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from at1radar.domain.instruments import TriggerBasis

LEI_PATTERN = r"^[A-Z0-9]{18}[0-9]{2}$"
SHA256_PATTERN = r"^[0-9a-f]{64}$"


class PrudentialScope(StrEnum):
    """Prudential consolidation perimeter for reported capital ratios."""

    CONSOLIDATED = "consolidated"
    SOLO = "solo"
    SUB_CONSOLIDATED = "sub_consolidated"


class EntityIdentity(BaseModel):
    """Legal-entity and prudential-scope identity for an AT1 issuer."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    issuer_id: str = Field(min_length=1, description="Internal stable issuer identifier.")
    issuer_name: str = Field(min_length=1, description="Display name of the issuer.")
    issuer_lei: str = Field(
        pattern=LEI_PATTERN,
        description="20-character ISO 17442 LEI of the issuing legal entity.",
    )
    parent_lei: str | None = Field(
        default=None,
        pattern=LEI_PATTERN,
        description="20-character LEI of the consolidating parent entity, if distinct.",
    )
    prudential_scope: PrudentialScope = Field(
        description="Consolidation perimeter of the reported capital ratios."
    )
    trigger_entity: str = Field(
        min_length=1,
        description="Legal or prudential entity referenced by the contractual trigger.",
    )
    trigger_basis: TriggerBasis = Field(
        description="Consolidation scope referenced by the contractual trigger."
    )
    resolution_entity: str = Field(
        min_length=1,
        description="Resolution entity under the group's resolution strategy.",
    )
    reference_date: date = Field(description="As-of reference date for this entity mapping.")


class DataProvenance(BaseModel):
    """Auditable provenance record for an external or synthetic capital dataset."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    source_name: str = Field(min_length=1, description="Originating source or fixture name.")
    source_url: str | None = Field(
        default=None,
        pattern=r"^https?://\S+$",
        description="Authoritative source URL (required for non-synthetic disclosures).",
    )
    snapshot_sha256: str = Field(
        pattern=SHA256_PATTERN,
        description="Lowercase SHA-256 hex digest of the immutable raw snapshot.",
    )
    retrieved_at_utc: str = Field(
        min_length=1,
        description="ISO-8601 UTC retrieval timestamp.",
    )
    reference_date: date = Field(description="Disclosure reference date reported by the source.")
    transformations: tuple[str, ...] = Field(
        default=(),
        description="Ordered log of transformations applied to raw source data.",
    )
    revision: str = Field(default="1", min_length=1)
    is_synthetic: bool = Field(description="Must be explicitly true for synthetic fixtures.")

    @model_validator(mode="after")
    def _validate_non_synthetic_url(self) -> DataProvenance:
        if not self.is_synthetic and self.source_url is None:
            raise ValueError("non-synthetic capital provenance requires source_url")
        return self


class CapitalRequirements(BaseModel):
    """Disclosed CRD V / CRR2 prudential capital requirements and buffers (decimals).

    Undisclosed components remain ``None`` so the MDA calculator blocks the
    calculation instead of guessing missing buffers or Pillar 2 add-ons.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    pillar1_cet1: float = Field(default=0.045, ge=0.0, le=0.5)
    pillar1_at1_bucket: float = Field(default=0.015, ge=0.0, le=0.5)
    pillar1_t2_bucket: float = Field(default=0.020, ge=0.0, le=0.5)
    p2r_total: float | None = Field(
        default=None,
        ge=0.0,
        le=0.5,
        description="Disclosed Pillar 2 Requirement (P2R) total ratio, e.g. 0.020.",
    )
    p2r_cet1_share: float = Field(
        default=0.5625,
        ge=0.0,
        le=1.0,
        description="Minimum share of P2R met with CET1 (CRD V Art. 104a default 56.25%).",
    )
    p2r_at1_share: float = Field(
        default=0.1875,
        ge=0.0,
        le=1.0,
        description="Maximum share of P2R met with AT1 (default 18.75%).",
    )
    p2r_t2_share: float = Field(
        default=0.25,
        ge=0.0,
        le=1.0,
        description="Maximum share of P2R met with Tier 2 (default 25.0%).",
    )
    capital_conservation_buffer: float | None = Field(
        default=None, ge=0.0, le=0.5, description="Capital Conservation Buffer (CCoB)."
    )
    countercyclical_buffer: float | None = Field(
        default=None, ge=0.0, le=0.5, description="Institution-specific CCyB."
    )
    systemic_buffer: float | None = Field(
        default=None,
        ge=0.0,
        le=0.5,
        description="Applicable G-SII / O-SII / Systemic Risk Buffer combined add-on.",
    )
    p2g_guidance: float | None = Field(
        default=None,
        ge=0.0,
        le=0.5,
        description="Non-binding Pillar 2 Guidance (kept strictly outside binding MDA).",
    )

    @model_validator(mode="after")
    def _validate_p2r_shares(self) -> CapitalRequirements:
        total = self.p2r_cet1_share + self.p2r_at1_share + self.p2r_t2_share
        if abs(total - 1.0) > 1e-9:
            raise ValueError(f"P2R shares (cet1 + at1 + t2) must sum to 1.0, got {total:.9f}")
        return self


class IssuerState(BaseModel):
    """As-of-dated prudential capital snapshot for one bank entity and scope."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    identity: EntityIdentity
    as_of_date: date
    reported_cet1_ratio: float = Field(ge=0.0, le=1.0)
    reported_at1_ratio: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="AT1 capital layer as a fraction of RWA (needed for AT1 shortfall spillover).",
    )
    reported_t2_ratio: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Tier 2 capital layer as a fraction of RWA (for T2 shortfall spillover).",
    )
    requirements: CapitalRequirements
    available_distributable_items_eur: float | None = Field(
        default=None,
        ge=0.0,
        description="Disclosed Available Distributable Items (ADIs) in EUR, if reported.",
    )
    provenance: DataProvenance


class CapitalStressPoint(BaseModel):
    """Single chronological observation along a counterfactual stress capital path."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    year: int = Field(ge=0, le=30)
    reference_date: date
    cet1_ratio: float = Field(ge=0.0, le=1.0)
    at1_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    t2_ratio: float | None = Field(default=None, ge=0.0, le=1.0)


class CapitalStressPath(BaseModel):
    """Counterfactual multi-year bank capital trajectory (e.g. EBA adverse stress path)."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    scenario_name: str = Field(min_length=1)
    scenario_label: str = Field(min_length=1)
    is_counterfactual: bool = Field(
        default=True,
        description="Must be true: official stress paths are counterfactuals, never forecasts.",
    )
    includes_management_actions: bool = Field(
        description="Whether published path already incorporates management actions."
    )
    issuer_id: str = Field(min_length=1)
    issuer_lei: str = Field(pattern=LEI_PATTERN)
    prudential_scope: PrudentialScope
    points: tuple[CapitalStressPoint, ...] = Field(min_length=1)
    provenance: DataProvenance

    @model_validator(mode="after")
    def _validate_path(self) -> CapitalStressPath:
        if not self.is_counterfactual:
            raise ValueError(
                "CapitalStressPath must set is_counterfactual=True; official stress paths "
                "are counterfactual scenarios, never forecasts"
            )
        dates = [p.reference_date for p in self.points]
        if dates != sorted(dates) or len(set(dates)) != len(dates):
            raise ValueError("stress path points must have strictly increasing reference_date")
        return self
