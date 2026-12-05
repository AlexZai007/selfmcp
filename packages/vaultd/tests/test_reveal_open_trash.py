"""ADR 0096: ``reveal_open`` (reveals without a per-value approval while unlocked; turning
it on needs the owner's proof) and restoring items from the trash."""

import pytest

from selfmcp_core.contracts.approvals import ApprovalRejected
from selfmcp_core.contracts.secrets import SecretNotFound, VaultLocked
from selfmcp_core.contracts.vault import VaultBadCredentials

from .conftest import app

pytestmark = [pytest.mark.m3, pytest.mark.vault]


@pytest.fixture
def item(unlocked) -> str:
    return app(unlocked, "add_item", type="login", cls="personal", title="Shop",
               fields={"password": "pw-" + "1" * 8})["id"]


def test_open_by_default_but_never_while_locked(unlocked, item):
    assert app(unlocked, "status")["reveal_open"] is True
    assert app(unlocked, "decrypt_for_reveal", item=item, field="password",
               approval=None)["value"] == "pw-" + "1" * 8
    app(unlocked, "lock", reason="manual")
    with pytest.raises(VaultLocked):
        app(unlocked, "decrypt_for_reveal", item=item, field="password", approval=None)


def test_closing_is_free_opening_needs_the_password(unlocked, item, password):
    app(unlocked, "set_policy", reveal_open=False)
    with pytest.raises(ApprovalRejected):
        app(unlocked, "decrypt_for_reveal", item=item, field="password", approval=None)
    with pytest.raises(VaultBadCredentials):
        app(unlocked, "set_policy", reveal_open=True)  # the app's say-so is not enough
    assert app(unlocked, "status")["reveal_open"] is False
    assert app(unlocked, "set_policy", reveal_open=True, password=password)["reveal_open"]


def test_trash_list_and_restore(unlocked, item):
    app(unlocked, "trash_item", item=item)
    assert [i["id"] for i in app(unlocked, "list_meta")["items"]] == []
    trashed = app(unlocked, "list_meta", trashed=True)["items"]
    assert [i["id"] for i in trashed] == [item] and trashed[0]["trashed_at"]
    assert app(unlocked, "restore_item", item=item)["id"] == item
    assert [i["id"] for i in app(unlocked, "list_meta")["items"]] == [item]
    with pytest.raises(SecretNotFound):
        app(unlocked, "restore_item", item=item)  # not in the trash any more
