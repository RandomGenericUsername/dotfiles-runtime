"""Unit tests for the desired-state reader (Phase 4, Story 4.2; Phase 5 relocation)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from runtime.adapters.desired_state_reader import read_desired_state, resolve_desired_path, update_desired_wallpaper
from runtime.domain.models import DesiredState

VALID_HASH = "a" * 64
VALID_DOC = {"version": 1, "wallpaper": "/pics/wall.jpg", "keep": 5, "pinned": [VALID_HASH]}


def _intent_path(tmp_path: Path) -> Path:
    return resolve_desired_path(tmp_path / "config")


def _write(tmp_path: Path, payload: object) -> Path:
    desired = _intent_path(tmp_path)
    desired.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        desired.write_text(payload, encoding="utf-8")
    else:
        desired.write_text(json.dumps(payload), encoding="utf-8")
    return desired


def test_resolve_desired_path_is_under_config_home_dotfiles() -> None:
    assert resolve_desired_path(Path("/cfg")) == Path("/cfg/dotfiles/desired.json")


def test_valid_file_round_trips(tmp_path: Path) -> None:
    _write(tmp_path, VALID_DOC)
    assert read_desired_state(_intent_path(tmp_path)) == DesiredState(
        wallpaper="/pics/wall.jpg", keep=5, pinned=(VALID_HASH,), mode="smart"
    )


def test_valid_file_empty_pinned(tmp_path: Path) -> None:
    _write(tmp_path, {**VALID_DOC, "pinned": []})
    assert read_desired_state(_intent_path(tmp_path)) == DesiredState(
        wallpaper="/pics/wall.jpg", keep=5, pinned=(), mode="smart"
    )


@pytest.mark.parametrize("mode", ["dark", "light", "smart"])
def test_valid_mode_round_trips(tmp_path: Path, mode: str) -> None:
    _write(tmp_path, {**VALID_DOC, "mode": mode})
    desired = read_desired_state(_intent_path(tmp_path))
    assert desired is not None
    assert desired.mode == mode


def test_absent_mode_defaults_to_smart(tmp_path: Path) -> None:
    _write(tmp_path, VALID_DOC)
    desired = read_desired_state(_intent_path(tmp_path))
    assert desired is not None
    assert desired.mode == "smart"


def test_absent_file_returns_none_and_creates_nothing(tmp_path: Path) -> None:
    assert read_desired_state(_intent_path(tmp_path)) is None
    assert not _intent_path(tmp_path).exists()


@pytest.mark.parametrize(
    "payload",
    [
        "{not json",
        {k: v for k, v in VALID_DOC.items() if k != "wallpaper"},
        {k: v for k, v in VALID_DOC.items() if k != "keep"},
        {k: v for k, v in VALID_DOC.items() if k != "pinned"},
        "null",
        "123",
        '""',
        "{}",
        "   ",
        ["not", "an", "object"],
        {**VALID_DOC, "version": 2},
        {**VALID_DOC, "version": True},
        {**VALID_DOC, "version": 1.0},
        {**VALID_DOC, "version": "1"},
        {**VALID_DOC, "version": None},
        {k: v for k, v in VALID_DOC.items() if k != "version"},
        {**VALID_DOC, "wallpaper": ""},
        {**VALID_DOC, "wallpaper": 123},
        {**VALID_DOC, "keep": -1},
        {**VALID_DOC, "keep": True},
        {**VALID_DOC, "keep": "5"},
        {**VALID_DOC, "pinned": "not-a-list"},
        {**VALID_DOC, "pinned": ["short"]},
        {**VALID_DOC, "pinned": ["A" * 64]},
        {**VALID_DOC, "pinned": [123]},
        {**VALID_DOC, "mode": "auto"},
        {**VALID_DOC, "mode": ""},
        {**VALID_DOC, "mode": None},
        {**VALID_DOC, "mode": 1},
        {**VALID_DOC, "typoo": 1},
        {**VALID_DOC, "modes": "dark"},
    ],
)
def test_malformations_raise_value_error(tmp_path: Path, payload: object) -> None:
    _write(tmp_path, payload)
    with pytest.raises(ValueError, match=r"desired\.json|desired state"):
        read_desired_state(_intent_path(tmp_path))


def test_symlinked_file_refused(tmp_path: Path) -> None:
    intent = _intent_path(tmp_path)
    intent.parent.mkdir(parents=True, exist_ok=True)
    real = intent.parent / "real.json"
    real.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    intent.symlink_to(real)
    with pytest.raises(ValueError, match="symlink"):
        read_desired_state(intent)


def test_dangling_symlink_refused_not_absent(tmp_path: Path) -> None:
    intent = _intent_path(tmp_path)
    intent.parent.mkdir(parents=True, exist_ok=True)
    intent.symlink_to(intent.parent / "nonexistent.json")
    with pytest.raises(ValueError, match="symlink"):
        read_desired_state(intent)


def test_model_is_frozen() -> None:
    state = DesiredState(wallpaper="/pics/w.jpg", keep=0, pinned=())
    with pytest.raises(dataclasses.FrozenInstanceError):
        state.keep = 9  # type: ignore[misc]


def test_update_desired_wallpaper_persists_selection_and_preserves_intent(tmp_path: Path) -> None:
    desired_file = _write(tmp_path, {**VALID_DOC, "skin": "terminal-host", "mode": "dark"})
    assert update_desired_wallpaper(desired_file, "/pics/new.jpg") is True
    desired = read_desired_state(desired_file)
    assert desired is not None
    assert desired.wallpaper == "/pics/new.jpg"
    assert desired.skin == "terminal-host"
    assert desired.mode == "dark"
    assert desired.pinned == (VALID_HASH,)
    # An identical selection is a no-op.
    assert update_desired_wallpaper(desired_file, "/pics/new.jpg") is False


def test_update_desired_wallpaper_absent_is_noop_and_symlink_refused(tmp_path: Path) -> None:
    desired_file = _intent_path(tmp_path)
    assert update_desired_wallpaper(desired_file, "/pics/new.jpg") is False
    assert not desired_file.exists()
    target = tmp_path / "real.json"
    target.write_text(json.dumps(VALID_DOC), encoding="utf-8")
    desired_file.parent.mkdir(parents=True, exist_ok=True)
    desired_file.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        update_desired_wallpaper(desired_file, "/pics/new.jpg")
