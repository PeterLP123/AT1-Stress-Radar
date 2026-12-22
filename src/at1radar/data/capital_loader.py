"""Defensive YAML loaders for issuer capital states and counterfactual stress paths."""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from at1radar.data.yaml_io import read_yaml
from at1radar.domain.capital import CapitalStressPath, IssuerState

DEFAULT_ISSUERS_FILE = Path("data") / "capital" / "synthetic_issuers.yaml"
DEFAULT_STRESS_PATHS_FILE = Path("data") / "capital" / "synthetic_stress_paths.yaml"


class CapitalLoadError(ValueError):
    """Raised when an issuer capital or stress-path YAML file cannot be loaded."""


def load_issuer_states(path: Path = DEFAULT_ISSUERS_FILE) -> list[IssuerState]:
    """Load and validate all issuer capital states in a YAML file."""
    raw = read_yaml(path, error_cls=CapitalLoadError, kind="issuer capital")
    if not isinstance(raw, dict) or not isinstance(raw.get("issuers"), list):
        raise CapitalLoadError(f"{path}: expected a mapping with a top-level 'issuers' list")

    states: list[IssuerState] = []
    for idx, entry in enumerate(raw["issuers"]):
        try:
            states.append(IssuerState.model_validate(entry))
        except ValidationError as exc:
            raise CapitalLoadError(
                f"invalid issuer state at index {idx} in {path}:\n{exc}"
            ) from exc

    seen: set[tuple[str, str]] = set()
    duplicates: set[tuple[str, str]] = set()
    for state in states:
        key = (state.identity.issuer_id, state.identity.prudential_scope.value)
        if key in seen:
            duplicates.add(key)
        else:
            seen.add(key)
    if duplicates:
        raise CapitalLoadError(
            f"duplicate (issuer_id, prudential_scope) entries in {path}: {sorted(duplicates)}"
        )
    return states


def load_capital_stress_paths(
    path: Path = DEFAULT_STRESS_PATHS_FILE,
) -> list[CapitalStressPath]:
    """Load and validate all counterfactual capital stress paths in a YAML file."""
    raw = read_yaml(path, error_cls=CapitalLoadError, kind="capital stress path")
    if not isinstance(raw, dict) or not isinstance(raw.get("stress_paths"), list):
        raise CapitalLoadError(f"{path}: expected a mapping with a top-level 'stress_paths' list")

    paths: list[CapitalStressPath] = []
    for idx, entry in enumerate(raw["stress_paths"]):
        try:
            paths.append(CapitalStressPath.model_validate(entry))
        except ValidationError as exc:
            raise CapitalLoadError(f"invalid stress path at index {idx} in {path}:\n{exc}") from exc

    seen: set[tuple[str, str, str]] = set()
    duplicates: set[tuple[str, str, str]] = set()
    for sp in paths:
        key = (sp.scenario_name, sp.issuer_id, sp.prudential_scope.value)
        if key in seen:
            duplicates.add(key)
        else:
            seen.add(key)
    if duplicates:
        raise CapitalLoadError(
            f"duplicate (scenario_name, issuer_id, prudential_scope) in {path}: "
            f"{sorted(duplicates)}"
        )
    return paths
