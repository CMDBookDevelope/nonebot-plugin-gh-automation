from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class RepositoryState(Record):
    ignored_releases: set[int] = Field(default_factory=set)
    # release ID -> asset ID -> successfully uploaded target keys
    delivered: dict[int, dict[int, set[str]]] = Field(default_factory=dict)
    # Persist before sending a non-idempotent upload; an absent reply does not prove failure.
    attempted: dict[int, dict[int, set[str]]] = Field(default_factory=dict)

    def was_attempted(self, release: int, asset: int, target: str) -> bool:
        return target in self.attempted.get(release, {}).get(asset, ())

    def mark_attempted(self, release: int, asset: int, target: str) -> None:
        self.attempted.setdefault(release, {}).setdefault(asset, set()).add(target)

    def clear_attempt(self, release: int, asset: int, target: str) -> None:
        assets = self.attempted.get(release)
        if assets is None or asset not in assets:
            return
        assets[asset].discard(target)
        if not assets[asset]:
            del assets[asset]
        if not assets:
            del self.attempted[release]

    def was_delivered(self, release: int, asset: int, target: str) -> bool:
        return target in self.delivered.get(release, {}).get(asset, ())

    def mark_delivered(self, release: int, asset: int, target: str) -> None:
        self.delivered.setdefault(release, {}).setdefault(asset, set()).add(target)


class State(Record):
    version: Literal[1] = 1
    repositories: dict[str, RepositoryState] = Field(default_factory=dict)


class StateStore:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.state = State.model_validate_json(path.read_bytes())
        except FileNotFoundError:
            self.state = State()
        self.dirty = False

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                mode="w", encoding="utf-8", prefix=f".{self.path.name}.",
                suffix=".tmp", dir=self.path.parent, delete=False,
            ) as file:
                temp_path = Path(file.name)
                file.write(self.state.model_dump_json(indent=2))
                file.write("\n")
                file.flush()
                os.fsync(file.fileno())
            temp_path.replace(self.path)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        self.dirty = False
