"""Managed credentials and metadata in an isolated configuration directory."""

from __future__ import annotations

from pathlib import Path

from vidprism.auth import storage


def test_managed_credentials_round_trip_and_replace(tmp_path: Path) -> None:
    env = {storage.ENV_CONFIG_DIR_VAR: str(tmp_path / "profile")}
    path = storage.save_managed_auth({"SESSDATA": "one", "bili_jct": "abc"}, ac_time_value="first", env=env)
    assert path.parent == tmp_path / "profile"
    assert storage.load_netscape_domain_cookies(path) == {"SESSDATA": "one", "bili_jct": "abc"}
    assert storage.read_managed_meta(env)["ac_time_value"] == "first"

    storage.save_managed_auth({"SESSDATA": "two"}, env=env)
    assert storage.load_netscape_domain_cookies(path) == {"SESSDATA": "two"}
    assert storage.read_managed_meta(env)["ac_time_value"] == ""
    assert not list(path.parent.glob("*.tmp"))


def test_managed_metadata_is_optional(tmp_path: Path) -> None:
    env = {storage.ENV_CONFIG_DIR_VAR: str(tmp_path)}
    assert storage.read_managed_meta(env) == {}
    storage.get_managed_meta_path(env).write_text("{", encoding="utf-8")
    assert storage.read_managed_meta(env) == {}
