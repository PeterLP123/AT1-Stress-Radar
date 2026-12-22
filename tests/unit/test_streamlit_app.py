"""Streamlit AppTest smoke tests for app/streamlit_app.py."""

from __future__ import annotations

from datetime import date

from streamlit.testing.v1 import AppTest

from tests.conftest import REPO_ROOT

APP_PATH = str(REPO_ROOT / "app" / "streamlit_app.py")


def test_streamlit_app_renders_default_view() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.metric) >= 10


def test_streamlit_app_runs_forced_extension_and_flat_mode() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # Switch scenario selectbox (index 1 in sidebar) to forced_extension.
    scenario_box = at.sidebar.selectbox[1]
    scenario_box.select("forced_extension").run()
    assert not at.exception
    assert any("Informational scenario shocks" in info.value for info in at.info)

    # Switch discounting mode radio to Flat rate (v0.1 comparison).
    mode_radio = at.sidebar.radio[0]
    mode_radio.set_value("Flat rate (v0.1 comparison)").run()
    assert not at.exception


def test_streamlit_app_handles_seasoned_post_first_call_date() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception

    # Move valuation date past Alpha's first call date (2027-03-15).
    at.sidebar.date_input[0].set_value(date(2028, 6, 1)).run()
    assert not at.exception
    assert any("Extension Cliff tab" in info.value for info in at.info)
    assert any("fully discretionary" in info.value for info in at.info)
