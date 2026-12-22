"""Versioned result envelope carrying provenance, units, and assumptions."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from at1radar import __version__

RESULT_ENVELOPE_SCHEMA_VERSION = "0.3.0"


@dataclass(frozen=True)
class ResultEnvelope:
    """Versioned, self-describing wrapper for auditable AT1 research outputs.

    Every exported payload records the schema version, package model version,
    analytical kind, as-of date, source provenance, explicit units, input
    assumptions, and the structured result payload.
    """

    kind: str
    as_of_date: date
    source: dict[str, Any]
    units: dict[str, str]
    assumptions: dict[str, Any]
    payload: dict[str, Any]
    schema_version: str = RESULT_ENVELOPE_SCHEMA_VERSION
    model_version: str = __version__

    def to_dict(self) -> dict[str, Any]:
        """Serialize the envelope into a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "model_version": self.model_version,
            "kind": self.kind,
            "as_of_date": self.as_of_date.isoformat(),
            "source": dict(self.source),
            "units": dict(self.units),
            "assumptions": dict(self.assumptions),
            "payload": dict(self.payload),
        }

    def to_json(self) -> str:
        """Serialize the envelope to formatted JSON."""
        return json.dumps(self.to_dict(), indent=2) + "\n"

    def write_json(self, path: Path) -> Path:
        """Write the envelope as formatted JSON to ``path``."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.to_json(), encoding="utf-8")
        return path
