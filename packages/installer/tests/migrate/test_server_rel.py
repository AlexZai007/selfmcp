"""Local names the server's portable-path rule refuses are mapped, not fatal (2026-12-06:
an essay titled with "?" stopped the whole upload)."""

from selfmcp_installer.upload.content import server_rel


def test_reserved_characters_become_full_width() -> None:
    rel = "vaults/Обучение/Сочинения/01 - Какова роль учителя? (35В-50).md"
    assert server_rel(rel) == "vaults/Обучение/Сочинения/01 - Какова роль учителя？ (35В-50).md"
    assert server_rel('a/b<c>d:e"f|g*h\\i.md') == "a/b＜c＞d：e＂f｜g＊h＼i.md"


def test_trailing_dot_or_space_is_replaced_and_plain_paths_are_kept() -> None:
    assert server_rel("a/name./x.md") == "a/name．/x.md"
    assert server_rel("a/name /x.md") == "a/name　/x.md"
    assert server_rel("vaults/Main/note.md") == "vaults/Main/note.md"
