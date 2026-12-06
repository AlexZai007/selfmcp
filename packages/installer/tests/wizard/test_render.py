"""Wizard HTML (render.py): panel-style choice groups, the compact placement rows, fields
shown only for one choice, and the last screen with its sections and next steps."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from selfmcp_installer.contracts import Choice, Form, FormField
from selfmcp_installer.contracts.state import Target
from selfmcp_installer.summary import summary_lines
from selfmcp_installer.testing import new_state
from selfmcp_installer.wizard.owner import password_form
from selfmcp_installer.wizard.render import CSS, render_done, render_form

pytestmark = pytest.mark.m5


def test_choice_groups_have_no_browser_frame() -> None:
    assert "fieldset{border:0" in CSS and "legend{font-weight:600" in CSS


def _placement() -> Form:
    move = Choice(value="server", label="Server")
    return Form(id="upload.placement", phase="upload", title="Where?", layout="rows",
                fields=(
                    FormField(name="e0", kind="choice", required=False, default="server",
                              label="fetch (Claude Code)", help="Nothing in it needs it",
                              choices=(Choice(value="device", label="This computer"), move)),
                    FormField(name="e1", kind="choice", required=False, default="device",
                              label="blender <x> (Codex)", help="Cannot run on a server: app",
                              choices=(Choice(value="device", label="This computer"),
                                       Choice(value="server", label="Server", disabled=True,
                                              hint="cannot run on a server: app")))))


def test_rows_layout_is_one_compact_row_per_choice() -> None:
    html = render_form(_placement(), csrf="t")
    assert html.count('class="prow" role="radiogroup"') == 2
    assert "<fieldset" not in html and html.count('class="seg"') == 2
    assert '<span class="name">fetch</span> <span class="app">Claude Code</span>' in html
    assert "blender &lt;x&gt;" in html  # escaped
    # field names and values unchanged; the suggestion is preselected
    assert re.search(r'name="e0" value="server" checked', html)
    assert re.search(r'name="e1" value="device" checked', html)
    # the impossible option is disabled, its reason in words and as a tooltip
    assert re.search(r'title="cannot run on a server: app"><input type="radio" name="e1" '
                     r'value="server" disabled>', html)
    assert 'aria-describedby="f-e1-why"' in html and "Cannot run on a server: app" in html


def test_vault_fields_show_only_for_advanced() -> None:
    form = password_form()
    html = render_form(form, csrf="t")
    assert 'value="advanced" class="rv0"' in html
    assert html.count('<div class="cond cd0">') == 2
    assert re.search(r'<div class="cond cd0"><label for="f-vault_password">', html)
    assert "form:has(.rv0:checked) .cd0" in CSS and ".cond{display:none}" in CSS
    assert "@supports not selector(:has(*)){.cond{display:block}}" in CSS  # old browsers
    assert "Advanced only" not in html


def test_show_when_must_name_a_choice_of_the_form() -> None:
    kind = FormField(name="kind", kind="choice", label="k",
                     choices=(Choice(value="a", label="A"),))
    with pytest.raises(ValidationError):
        Form(id="f", phase="owner", title="t", fields=(
            kind, FormField(name="x", kind="text", label="x", show_when="kind=b")))
    with pytest.raises(ValidationError):
        Form(id="f", phase="owner", title="t", fields=(
            FormField(name="x", kind="text", label="x", show_when="nope=a"),))
    Form(id="f", phase="owner", title="t", fields=(
        kind, FormField(name="x", kind="text", label="x", show_when="kind=a")))


def test_last_screen_has_title_sections_icons_and_next_steps(tmp_path) -> None:
    state = new_state().model_copy(update={"target": Target(
        mode="cloud", host="203.0.113.10", canonical_url="https://mcp.example.com/mcp")})
    lines = summary_lines(state, tmp_path)
    assert "- Open your panel: https://mcp.example.com/panel" in lines
    assert any(x.startswith("- Connect your phone:") for x in lines)
    html = render_done(lines)
    assert "SelfMCP is ready</h1>" in html
    for head in ("Next steps", "Moved to your server", "Stayed on this computer", "Backups",
                 "How to undo"):
        assert f"<h2>{head}</h2>" in html
    assert html.count('<svg class="i"') == 6  # the title and one per section
    assert html.index("Next steps") < html.index("Moved to your server")
    assert ('<a href="https://mcp.example.com/panel" target="_blank" '
            'rel="noopener noreferrer">https://mcp.example.com/panel</a>') in html
    assert 'href="https://mcp.example.com/mcp"' in html  # trailing period left out
    assert "<code>selfmcp-install rollback-clients</code>" in html


def test_local_install_has_no_phone_step(tmp_path) -> None:
    state = new_state(mode="local").model_copy(update={"target": Target(
        mode="local", local_port=8765, canonical_url="http://127.0.0.1:8765/mcp")})
    lines = summary_lines(state, tmp_path)
    assert "- Open your panel: http://127.0.0.1:8765/panel" in lines
    assert not any("phone" in x for x in lines)
