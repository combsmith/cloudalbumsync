from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from cloudalbumsync.config import load_config, render_default_config
from cloudalbumsync.exceptions import ConfigError, UnsafePathError


def _write_cfg(path: Path, body: str, mode: int = 0o600) -> Path:
    path.write_text(body, encoding="utf-8")
    os.chmod(path, mode)
    return path


def test_load_valid_config_and_default_template(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    cfg_file = _write_cfg(root / "config.yaml", render_default_config())
    cfg = load_config(cfg_file)
    assert cfg.spool.filename_template == "{original_name}_{uuid|slice(0:8)}"
    assert cfg.photos.conflict_policy == "fill_empty_only"
    assert cfg.photos.managed_album_prefixes == ("Immich/",)
    assert cfg.immich.mode == "immich_api"
    as_dict = cfg.to_dict()
    assert isinstance(as_dict["state_dir"], str)


def test_disjoint_spool_and_state_dir_enforced(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    nested_spool = state_dir / "spool"
    lib_dir = root / "Photos.photoslibrary"
    nested = f"""
state_dir: "{state_dir}"
spool:
  dir: "{nested_spool}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "disabled"
photos:
  library_path: "{lib_dir}"
"""
    cfg_file = _write_cfg(root / "bad.yaml", nested)
    with pytest.raises(ConfigError, match="strictly disjoint"):
        load_config(cfg_file)

    archive_state = root / "Archive" / "state"
    archive_spool = root / "archive"
    folded = f"""
state_dir: "{archive_state}"
spool:
  dir: "{archive_spool}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "disabled"
photos:
  library_path: "{lib_dir}"
"""
    with pytest.raises(ConfigError, match="strictly disjoint"):
        load_config(_write_cfg(root / "folded.yaml", folded))


def test_rejects_world_writable_config_and_invalid_modes(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    state_dir = root / "state"
    spool_dir = root / "spool"
    lib_dir = root / "Photos.photoslibrary"
    cfg_file = _write_cfg(root / "open.yaml", render_default_config())
    fake_stat = SimpleNamespace(st_mode=stat.S_IFREG | 0o660, st_uid=os.getuid())
    with (
        patch("cloudalbumsync._safe_io.os.lstat", return_value=fake_stat),
        pytest.raises(UnsafePathError),
    ):
        load_config(cfg_file)

    link_cfg = root / "link.yaml"
    link_cfg.symlink_to(cfg_file)
    with pytest.raises(UnsafePathError):
        load_config(link_cfg)

    bad_mode = f"""
state_dir: "{state_dir}"
spool:
  dir: "{spool_dir}"
nas:
  host: "nas.example.invalid"
  user: "photos-sync"
  remote_path: "/volume1/photos"
immich:
  mode: "magic"
photos:
  library_path: "{lib_dir}"
"""
    with pytest.raises(ConfigError, match=r"immich\.mode"):
        load_config(_write_cfg(root / "bad_mode.yaml", bad_mode))

    with pytest.raises(ConfigError, match="not found"):
        load_config(root / "missing.yaml")


def test_nested_album_folders_is_a_strict_boolean_defaulting_to_false(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    starter = render_default_config()
    assert "nested_album_folders: false" in starter
    assert load_config(_write_cfg(root / "a.yaml", starter)).photos.nested_album_folders is False

    line = "  nested_album_folders: false\n"
    omitted = starter.replace(line, "")
    assert load_config(_write_cfg(root / "b.yaml", omitted)).photos.nested_album_folders is False
    enabled = starter.replace(line, "  nested_album_folders: true\n")
    assert load_config(_write_cfg(root / "c.yaml", enabled)).photos.nested_album_folders is True
    for bad in ('"true"', "1", "null"):
        body = starter.replace(line, f"  nested_album_folders: {bad}\n")
        with pytest.raises(ConfigError, match=r"photos\.nested_album_folders must be a YAML bool"):
            load_config(_write_cfg(root / "bad.yaml", body))
