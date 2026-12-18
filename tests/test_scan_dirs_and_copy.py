# SPDX-License-Identifier: Apache-2.0
"""Unscanned (backup) model directories and the model copy task."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException

import omlx.admin.routes as admin_routes
from omlx.admin.routes import ModelCopyRequest, _verify_copy, copy_hf_model
from omlx.settings import GlobalSettings, ModelSettings


def _settings(tmp_path, dirs, scan_dirs=None):
    model = ModelSettings(
        model_dirs=[str(d) for d in dirs],
        scan_dirs=[str(d) for d in (scan_dirs or [])],
    )
    return SimpleNamespace(
        base_path=tmp_path,
        model=model,
        huggingface=SimpleNamespace(hf_cache_enabled=False, hf_cache_path=""),
        get_effective_model_dirs=lambda given=None: [
            Path(d).resolve() for d in (given or model.model_dirs)
        ],
        get_scan_model_dirs=lambda: [
            Path(d).resolve()
            for d in model.model_dirs
            if model.is_scanned(d)
        ],
    )


def _checkpoint(root, org, name):
    folder = root / org / name
    folder.mkdir(parents=True)
    (folder / "config.json").write_text('{"model_type": "llama"}')
    (folder / "model.safetensors").write_bytes(b"w" * 64)
    return folder


def test_scan_dirs_default_means_every_dir(tmp_path):
    model = ModelSettings(model_dirs=[str(tmp_path)])
    assert model.scan_dirs == []
    assert model.is_scanned(tmp_path / "anything") is True


def test_unscanned_dir_is_excluded_but_stays_configured(tmp_path):
    fast = tmp_path / "local"
    slow = tmp_path / "nas"
    fast.mkdir()
    slow.mkdir()
    settings = GlobalSettings(base_path=tmp_path / "omlx")
    settings.model.model_dirs = [str(fast), str(slow)]
    settings.model.scan_dirs = [str(fast)]
    settings.huggingface.hf_cache_enabled = False

    # Still a configured model dir, so downloads and copies may target it.
    assert slow.resolve() in settings.get_effective_model_dirs()
    assert settings.get_scan_model_dirs() == [fast.resolve()]


def test_scan_dirs_keep_the_hf_cache_and_drop_the_backup(tmp_path, monkeypatch):
    """The HF cache is never subject to the scan policy; a backup dir is."""
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    hf = tmp_path / "hf"
    for d in (local, nas, hf):
        d.mkdir()
    monkeypatch.setenv("HF_HUB_CACHE", str(hf))

    settings = GlobalSettings(base_path=tmp_path / "omlx")
    settings.model.model_dirs = [str(local), str(nas)]
    settings.model.scan_dirs = [str(local)]

    scanned = settings.get_scan_model_dirs()
    assert local.resolve() in scanned
    assert hf.resolve() in scanned
    assert nas.resolve() not in scanned
    # The backup dir stays configured for downloads and copies.
    assert nas.resolve() in settings.get_effective_model_dirs()


def test_scan_policy_normalizes_symlinked_paths(tmp_path):
    """/private on macOS must not defeat the comparison."""
    real = tmp_path / "models"
    real.mkdir()
    settings = GlobalSettings(base_path=tmp_path / "omlx")
    settings.model.model_dirs = [str(real)]
    settings.model.scan_dirs = [str(real)]

    assert settings.model.is_scanned(real)
    assert settings.model.is_scanned(Path(str(real) + "/."))

def test_unscanned_dir_round_trips_through_settings(tmp_path):
    model = ModelSettings(
        model_dirs=["/a", "/b"], scan_dirs=["/a"]
    )
    restored = ModelSettings.from_dict(model.to_dict())
    assert restored.scan_dirs == ["/a"]
    assert restored.model_dirs == ["/a", "/b"]


def test_verify_copy_rejects_a_short_copy(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _checkpoint(src, "org", "model")
    dst.mkdir()
    (dst / "config.json").write_text('{"model_type": "llama"}')
    with pytest.raises(RuntimeError, match="verification failed"):
        _verify_copy(src, dst)


def test_verify_copy_accepts_a_matching_tree(tmp_path):
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    _checkpoint(src, "org", "model")
    dst.mkdir()
    for path in src.rglob("*"):
        if path.is_file():
            target = dst / path.relative_to(src)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    _verify_copy(src, dst)


async def _run_copy(request, settings, engine_pool=None):
    def _get_settings():
        return settings

    with patch.object(admin_routes, "_get_global_settings", _get_settings), patch.object(
        admin_routes, "_get_engine_pool", lambda: engine_pool
    ):
        return await copy_hf_model(request)


async def test_copy_keeps_the_source_and_writes_a_verified_copy(tmp_path):
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    local.mkdir()
    nas.mkdir()
    _checkpoint(local, "org", "model")
    settings = _settings(tmp_path, [local, nas], [local])

    result = await _run_copy(
        ModelCopyRequest(name="org/model", dest_dir=str(nas)), settings
    )
    copy_id = result["copy"]["copy_id"]
    for _ in range(200):
        state = admin_routes._MODEL_COPY_TASKS[copy_id]
        if state["status"] in ("done", "error"):
            break
        await asyncio.sleep(0.02)

    assert state["status"] == "done", state
    assert (local / "org" / "model" / "config.json").exists()  # source intact
    assert (nas / "org" / "model" / "config.json").exists()
    assert (nas / "org" / "model" / "model.safetensors").stat().st_size == 64


async def test_copy_rejects_an_existing_destination(tmp_path):
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    local.mkdir()
    nas.mkdir()
    _checkpoint(local, "org", "model")
    _checkpoint(nas, "org", "model")
    settings = _settings(tmp_path, [local, nas], [local])

    with pytest.raises(HTTPException) as exc:
        await _run_copy(
            ModelCopyRequest(name="org/model", dest_dir=str(nas)), settings
        )
    assert exc.value.status_code == 409


async def test_copy_rejects_a_destination_outside_the_model_dirs(tmp_path):
    local = tmp_path / "local"
    elsewhere = tmp_path / "elsewhere"
    local.mkdir()
    elsewhere.mkdir()
    _checkpoint(local, "org", "model")
    settings = _settings(tmp_path, [local])

    with pytest.raises(HTTPException) as exc:
        await _run_copy(
            ModelCopyRequest(name="org/model", dest_dir=str(elsewhere)), settings
        )
    assert exc.value.status_code == 400


async def test_copy_does_not_find_models_in_an_unscanned_dir(tmp_path):
    local = tmp_path / "local"
    nas = tmp_path / "nas"
    local.mkdir()
    nas.mkdir()
    _checkpoint(nas, "org", "model")
    settings = _settings(tmp_path, [local, nas], [local])

    with pytest.raises(HTTPException) as exc:
        await _run_copy(
            ModelCopyRequest(name="org/model", dest_dir=str(local)), settings
        )
    assert exc.value.status_code == 404
