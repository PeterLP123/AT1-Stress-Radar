"""Streamlit AppTest smoke tests for app/streamlit_app.py."""

from __future__ import annotations

from streamlit.testing.v1 import AppTest

from tests.conftest import REPO_ROOT

APP_PATH = str(REPO_ROOT / "app" / "streamlit_app.py")


def test_streamlit_app_renders_default_view() -> None:
    at = AppTest.from_file(APP_PATH, default_timeout=15)
    at.run()
    assert not at.exception
    assert len(at.metric) >= 6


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
