from __future__ import annotations

import re
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Annotated, Literal, Self

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")


class SettingsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class Target(SettingsModel):
    group_id: Annotated[int, Field(gt=0)]
    folder: NonEmpty | None = None
    folder_id: NonEmpty | None = None

    @model_validator(mode="after")
    def validate_folder(self) -> Self:
        if (self.folder is None) == (self.folder_id is None):
            raise ValueError("请且只配置 folder（文件夹名称）或 folder_id（文件夹 ID）")
        if self.folder_id == "/":
            raise ValueError("folder_id 必须指向目标子文件夹，不能是群文件根目录")
        return self

    @property
    def key(self) -> str:
        if self.folder_id is not None:
            return f"{self.group_id}:id:{self.folder_id}"
        return f"{self.group_id}:name:{self.folder}"


class Repository(SettingsModel):
    repo: NonEmpty
    include_prereleases: bool = False
    targets: Annotated[tuple[Target, ...], Field(min_length=1)]

    @field_validator("repo")
    @classmethod
    def normalize_repo(cls, value: str) -> str:
        if not REPOSITORY.fullmatch(value) or value.split("/")[1] in {".", ".."}:
            raise ValueError("repo 必须为 GitHub 的 owner/repo 格式")
        return value.lower()

    @model_validator(mode="after")
    def unique_targets(self) -> Self:
        if len({target.key for target in self.targets}) != len(self.targets):
            raise ValueError("同一仓库不能重复配置同一投递目标")
        return self


class Settings(SettingsModel):
    repositories: Annotated[tuple[Repository, ...], Field(min_length=1)]
    poll_interval_seconds: Annotated[int, Field(ge=30)] = 300
    first_run: Literal["skip_existing", "latest"] = "skip_existing"
    github_token_env: NonEmpty = "GITHUB_TOKEN"
    mirror: NonEmpty | None = None
    bot_id: NonEmpty | None = None
    state_file: Path = Path(".gh-automation-state.json")
    cache_dir: Path = Path(".gh-automation-cache")
    napcat_cache_dir: NonEmpty | None = None
    max_asset_size_mb: Annotated[int, Field(gt=0)] = 2048
    retry_failed_uploads: bool = False
    upload_timeout_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None

    @field_validator("mirror")
    @classmethod
    def normalize_mirror(cls, value: str | None) -> str | None:
        if value is None:
            return None
        error = "mirror 必须是无用户名、密码、查询参数或片段的 HTTP(S) URL 前缀"
        if any(char.isspace() or char in "\\?#" for char in value):
            raise ValueError(error)
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError(error) from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
            raise ValueError(error)
        return str(url).rstrip("/") + "/"

    @model_validator(mode="after")
    def unique_repos(self) -> Self:
        if len({repo.repo for repo in self.repositories}) != len(self.repositories):
            raise ValueError("同一仓库请只配置一次，可在 targets 中列出多个目标")
        if self.napcat_cache_dir and not (
            PurePosixPath(self.napcat_cache_dir).is_absolute()
            or PureWindowsPath(self.napcat_cache_dir).is_absolute()
        ):
            raise ValueError("napcat_cache_dir 必须是 NapCat 侧的绝对路径")
        return self

    def napcat_path(self, local_path: Path) -> str:
        if self.napcat_cache_dir is None:
            return str(local_path)
        root = PurePosixPath(self.napcat_cache_dir)
        if not root.is_absolute():
            root = PureWindowsPath(self.napcat_cache_dir)
        return str(root.joinpath(*local_path.relative_to(self.cache_dir).parts))


def load_settings(path: Path) -> Settings:
    path = path.expanduser().resolve()
    with path.open("rb") as file:
        settings = Settings.model_validate(tomllib.load(file))
    state_file = (path.parent / settings.state_file.expanduser()).resolve()
    cache_dir = (path.parent / settings.cache_dir.expanduser()).resolve()
    if state_file == path or state_file == cache_dir or cache_dir == path:
        raise ValueError("state_file、cache_dir 与配置文件不能是同一路径")
    return settings.model_copy(update={"state_file": state_file, "cache_dir": cache_dir})
