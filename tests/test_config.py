from pathlib import Path

import pytest
from pydantic import ValidationError

from nonebot_plugin_gh_automation.config import Settings, load_settings
from nonebot_plugin_gh_automation.state import StateStore


def test_load_config_with_paths_relative_to_toml(tmp_path):
    config_path = tmp_path / "settings.toml"
    example = Path(__file__).resolve().parents[1] / "gh_automation.example.toml"
    config_path.write_bytes(example.read_bytes())
    settings = load_settings(config_path)
    assert settings.repositories[0].repo == "owner/app"
    assert settings.mirror is None
    assert settings.state_file == tmp_path / ".gh-automation-state.json"
    assert settings.cache_dir == tmp_path / ".gh-automation-cache"
    local_file = settings.cache_dir / "gh-release-abc" / "payload"
    assert settings.napcat_path(local_file) == str(local_file)
    settings = settings.model_copy(update={"napcat_cache_dir": "/shared/cache"})
    assert settings.napcat_path(local_file) == "/shared/cache/gh-release-abc/payload"
    settings = settings.model_copy(update={"napcat_cache_dir": r"C:\shared\cache"})
    assert settings.napcat_path(local_file) == r"C:\shared\cache\gh-release-abc\payload"


@pytest.mark.parametrize(
    "repo,targets",
    [
        ("https://github.com/foo/bar", [{"group_id": 1, "folder": "Release"}]),
        ("foo/..", [{"group_id": 1, "folder": "Release"}]),
        ("foo/bar", [{"group_id": 1}]),
        ("foo/bar", [{"group_id": 1, "folder": "Release", "folder_id": "foo"}]),
        ("foo/bar", [{"group_id": 1, "folder_id": "/"}]),
        ("foo/bar", [{"group_id": 0, "folder": "Release"}]),
        ("foo/bar", [{"group_id": 1, "folder": "Release"}] * 2),
    ],
)
def test_invalid_repository_or_target_config_is_rejected(repo, targets):
    with pytest.raises(ValidationError):
        Settings.model_validate({"repositories": [{"repo": repo, "targets": targets}]})


@pytest.mark.parametrize(
    "mirror,expected",
    [
        ("https://gh-proxy.org/https://github.com/", "https://gh-proxy.org/https://github.com/"),
        ("https://gh-proxy.org/https://github.com", "https://gh-proxy.org/https://github.com/"),
        ("gh-proxy.org", None),
        ("ftp://gh-proxy.org/", None),
        ("https://user:secret@gh-proxy.org/", None),
        ("https://gh-proxy.org/?target=", None),
        ("https://gh-proxy.org/#fragment", None),
    ],
)
def test_mirror_config(tmp_path, mirror, expected):
    config = tmp_path / "gh_automation.toml"
    config.write_text(
        f'mirror = "{mirror}"\n'
        '[[repositories]]\nrepo = "foo/bar"\n'
        '[[repositories.targets]]\ngroup_id = 1\nfolder = "Releases"\n',
        encoding="utf-8",
    )
    if expected is None:
        with pytest.raises(ValidationError, match="mirror"):
            load_settings(config)
    else:
        assert load_settings(config).mirror == expected


def test_corrupt_state_is_not_overwritten(tmp_path):
    file = tmp_path / "state.json"
    file.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValidationError):
        StateStore(file)
    assert file.read_text(encoding="utf-8") == "{broken"
