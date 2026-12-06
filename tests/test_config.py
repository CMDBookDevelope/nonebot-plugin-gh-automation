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


def test_corrupt_state_is_not_overwritten(tmp_path):
    file = tmp_path / "state.json"
    file.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValidationError):
        StateStore(file)
    assert file.read_text(encoding="utf-8") == "{broken"
