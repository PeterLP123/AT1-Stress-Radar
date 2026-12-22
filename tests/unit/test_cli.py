"""End-to-end tests for the CLI against the repository sample data."""

from __future__ import annotations

from pathlib import Path

import pytest

from at1radar.cli import main
from tests.conftest import REPO_ROOT

INSTRUMENTS_DIR = str(REPO_ROOT / "data" / "instruments")
SCENARIOS_FILE = str(REPO_ROOT / "data" / "scenarios" / "basic_scenarios.yaml")


def test_validate_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "validate",
            "--scenarios-file",
            SCENARIOS_FILE,
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "2 instrument(s) validated" in captured.out
    assert "4 scenario(s) validated" in captured.out


def test_list_instruments(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["--instruments-dir", INSTRUMENTS_DIR, "list-instruments"])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "synthetic-alpha" in captured.out
    assert "synthetic-beta" in captured.out


def test_price_prints_both_states(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--discount-rate",
            "0.08",
            "--reset-rate",
            "0.03",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "called_at_first_call" in captured.out
    assert "extended_to_next_call" in captured.out
    assert "% of notional" in captured.out


def test_price_unknown_instrument_fails(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "does-not-exist",
            "--valuation-date",
            "2025-06-30",
            "--discount-rate",
            "0.08",
            "--reset-rate",
            "0.03",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "unknown instrument" in captured.err


def test_price_non_finite_rate_fails(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--discount-rate",
            "nan",
            "--reset-rate",
            "0.03",
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "flat_discount_rate must be finite" in captured.err


def test_validate_missing_dir_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            str(tmp_path / "missing"),
            "validate",
            "--scenarios-file",
            SCENARIOS_FILE,
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "error:" in captured.err


def test_list_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(["list-scenarios", "--scenarios-file", SCENARIOS_FILE])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "base_case" in captured.out
    assert "forced_extension" in captured.out


def test_price_decomposed_matches_flat(capsys: pytest.CaptureFixture[str]) -> None:
    exit_flat = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--discount-rate",
            "0.08",
            "--reset-rate",
            "0.03",
        ]
    )
    flat_out = capsys.readouterr().out
    exit_split = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
        ]
    )
    split_out = capsys.readouterr().out
    assert exit_flat == 0
    assert exit_split == 0
    assert "risk-free 3.0000% + credit spread 5.0000% = 8.0000%" in split_out
    # Final two valuation lines match identically.
    assert flat_out.splitlines()[-2:] == split_out.splitlines()[-2:]


def test_price_conflicting_or_missing_rate_flags_fail(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_both = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--discount-rate",
            "0.08",
            "--risk-free-rate",
            "0.03",
            "--reset-rate",
            "0.03",
        ]
    )
    assert exit_both == 1
    assert "not both" in capsys.readouterr().err

    exit_none = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "price",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--reset-rate",
            "0.03",
        ]
    )
    assert exit_none == 1
    assert "provide either" in capsys.readouterr().err


def test_stress_command_and_exports(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    from at1radar.stress.export import reproduce_from_evidence_pack

    json_out = tmp_path / "evidence.json"
    csv_out = tmp_path / "attribution.csv"
    cf_out = tmp_path / "cashflows.csv"

    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "stress",
            "--instrument",
            "synthetic-alpha",
            "--scenario",
            "forced_extension",
            "--scenarios-file",
            SCENARIOS_FILE,
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
            "--export-json",
            str(json_out),
            "--export-csv",
            str(csv_out),
            "--export-cashflows-csv",
            str(cf_out),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "scenario 'forced_extension'" in captured.out
    assert "Factor attribution" in captured.out
    assert "Nonlinear cross-factor interaction" in captured.out
    assert "Informational shocks" in captured.out
    assert "issuer_equity_shock" in captured.out
    assert json_out.is_file()
    assert csv_out.is_file()
    assert cf_out.is_file()

    pack = json.loads(json_out.read_text(encoding="utf-8"))
    replayed = reproduce_from_evidence_pack(pack)
    assert replayed.stressed_valuation.present_value == pytest.approx(
        pack["summary"]["stressed_present_value"], abs=1e-9
    )


def test_stress_unknown_instrument_or_scenario_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    exit_inst = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "stress",
            "--instrument",
            "no-such-bond",
            "--scenario",
            "base_case",
            "--scenarios-file",
            SCENARIOS_FILE,
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
        ]
    )
    assert exit_inst == 1
    assert "unknown instrument" in capsys.readouterr().err

    exit_scen = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "stress",
            "--instrument",
            "synthetic-alpha",
            "--scenario",
            "no-such-scenario",
            "--scenarios-file",
            SCENARIOS_FILE,
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
        ]
    )
    assert exit_scen == 1
    assert "unknown scenario" in capsys.readouterr().err


def test_ladder_command_pre_call_seasoned_and_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    envelope_out = tmp_path / "ladder_envelope.json"
    exit_pre = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "ladder",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
            "--horizons",
            "4",
            "--settlement-days",
            "2",
            "--export-json",
            str(envelope_out),
        ]
    )
    out_pre = capsys.readouterr().out
    assert exit_pre == 0
    assert "extension ladder" in out_pre
    assert "Break-even reset benchmark" in out_pre
    assert "Refinancing spread threshold" in out_pre
    assert "T+2" in out_pre
    assert envelope_out.is_file()

    envelope = json.loads(envelope_out.read_text(encoding="utf-8"))
    assert envelope["kind"] == "extension_ladder"
    assert len(envelope["payload"]["horizons"]) == 4

    # Seasoned post-first-call valuation works cleanly.
    exit_seasoned = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "ladder",
            "--instrument",
            "synthetic-alpha",
            "--valuation-date",
            "2028-06-01",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
            "--horizons",
            "3",
        ]
    )
    out_seasoned = capsys.readouterr().out
    assert exit_seasoned == 0
    assert "2032-03-15" in out_seasoned


def test_ladder_unknown_instrument_fails(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "ladder",
            "--instrument",
            "missing-bond",
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
        ]
    )
    assert exit_code == 1
    assert "unknown instrument" in capsys.readouterr().err


def test_capital_and_replay_cli_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    issuers_file = str(REPO_ROOT / "data" / "capital" / "synthetic_issuers.yaml")
    paths_file = str(REPO_ROOT / "data" / "capital" / "synthetic_stress_paths.yaml")
    cap_json = tmp_path / "capital_envelope.json"
    rep_json = tmp_path / "replay_envelope.json"

    exit_cap = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "capital",
            "--instrument",
            "synthetic-beta",
            "--issuers-file",
            issuers_file,
            "--export-json",
            str(cap_json),
        ]
    )
    cap_out = capsys.readouterr().out
    assert exit_cap == 0
    assert "Reconciliation: reconciled" in cap_out
    assert "AT1/T2 shortfall 0.55%" in cap_out
    assert "fully discretionary" in cap_out
    assert cap_json.is_file()
    assert json.loads(cap_json.read_text(encoding="utf-8"))["kind"] == "capital_ladder"

    exit_rep = main(
        [
            "--instruments-dir",
            INSTRUMENTS_DIR,
            "replay",
            "--instrument",
            "synthetic-alpha",
            "--path",
            "synthetic_adverse_mda",
            "--issuers-file",
            issuers_file,
            "--stress-paths-file",
            paths_file,
            "--valuation-date",
            "2025-06-30",
            "--risk-free-rate",
            "0.03",
            "--credit-spread",
            "0.05",
            "--reset-rate",
            "0.03",
            "--export-json",
            str(rep_json),
        ]
    )
    rep_out = capsys.readouterr().out
    assert exit_rep == 0
    assert "Counterfactual supervisory stress scenario only" in rep_out
    assert "Triggered state: coupon_cancellation" in rep_out
    assert rep_json.is_file()
    assert json.loads(rep_json.read_text(encoding="utf-8"))["kind"] == "capital_stress_path_replay"
