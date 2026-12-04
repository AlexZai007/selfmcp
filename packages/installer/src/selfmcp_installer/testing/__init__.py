"""Test helpers for the installer (ADR 0061): fakes for the M5 contracts and the
synthetic homes of ``tests/fixtures/home``. Not used by production code."""

from selfmcp_installer.testing.fakes import FakeWizard, ScriptedPhase, UnscriptedForm, new_state
from selfmcp_installer.testing.home import (
    FixtureError,
    HomeFixture,
    fixtures_root,
    load_expected,
    materialize,
)

__all__ = ["FakeWizard", "FixtureError", "HomeFixture", "ScriptedPhase", "UnscriptedForm",
           "fixtures_root", "load_expected", "materialize", "new_state"]
