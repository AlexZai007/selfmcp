"""Per-copy run settings and config-file helpers (ADR 0100)."""

from __future__ import annotations

import pytest

from selfmcp_core.connectors import runconf as RC

PW = "-".join(["pw", "Tq7Rm2Kx9Lb4Wz1N"])
TOML = f"""credential_storage = "plaintext"

[[emails]]
account_name = "work"
[emails.incoming]
user_name = "work@example.org"
password = "{PW}"
host = "imap.example.org"
"""


def test_secret_values_in_a_toml_file_skip_settings_that_only_sound_secret() -> None:
    assert RC.secret_values_in(TOML) == [PW]


def test_local_config_paths_move_to_the_files_folder() -> None:
    args, env, needs = RC.rewrite_files(
        ["stdio", "--config=~/a.json", "./b.yaml", "--dir", "~/data"],
        {"X_CONFIG_PATH": "/Users/me/.config/x/config.toml", "LEVEL": "debug"})
    assert args == ["stdio", "--config=/config/a.json", "/config/b.yaml", "--dir", "~/data"]
    assert env == {"X_CONFIG_PATH": "/config/config.toml", "LEVEL": "debug"}
    assert [n.where for n in needs] == ["arg", "arg", "env:X_CONFIG_PATH"]
    assert RC.match_file([n.public() for n in needs], "config.toml") == "/config/config.toml"


@pytest.mark.parametrize("path", ["../x", "/etc/passwd", "/config/a b", "/config/../x"])
def test_bad_paths_are_explained(path: str) -> None:
    with pytest.raises(RC.RunConfError, match="goes under /config/"):
        RC.check_path(path)


def test_stored_settings_round_trip_without_values() -> None:
    conf = RC.RunConf(args=("--config", "/config/a.json"), env={"A": "1"},
                      secret_env={"TOKEN": "env_token"},
                      files=(RC.RunFile("/config/a.json", secret=True),
                             RC.RunFile("/config/p.txt", content="x")))
    back = RC.from_config({RC.RUN_KEY: conf.to_config()})
    assert back.slots() == {"env_token", "file_a_json"}
    assert back.files[1].content == "x" and back.files[0].content is None
    with pytest.raises(RC.RunConfError, match="set by SelfMCP"):
        RC.check_env_name("HOME")
