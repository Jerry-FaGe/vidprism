"""Cookie import, verification, status and logout."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from vidprism.auth import (
    import_cookies_from_file,
    write_netscape_cookies,
)
from vidprism.cli import cli
from vidprism.errors import ErrorCode, VidprismError

from .helpers import _mock_nav_client


def test_import_cookies_file_and_cli_auth_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ext_cookie = tmp_path / "exported.txt"
    write_netscape_cookies(ext_cookie, {"SESSDATA": "IMP_SESS", "bili_jct": "IMP_JCT", "DedeUserID": "555"})

    nav_http = _mock_nav_client(valid=True, uid=555, uname="ImportedUP")
    try:
        res = import_cookies_from_file(ext_cookie, sync_policy="never", http_client=nav_http)
        assert res["authenticated"] is True
        assert res["account"]["uname"] == "ImportedUP"
    finally:
        nav_http.close()

    # Invalid cookie file without SESSDATA raises COOKIE_ERROR
    bad_cookie = tmp_path / "empty.txt"
    write_netscape_cookies(bad_cookie, {"OTHER": "val"}, domain=".example.com")
    with pytest.raises(VidprismError) as exc_info:
        import_cookies_from_file(bad_cookie, verify=False)
    assert exc_info.value.code == ErrorCode.COOKIE_ERROR

    # CLI auth status & logout roundtrip
    monkeypatch.setattr(
        "vidprism.auth.verification.verify_bilibili_cookies",
        lambda *a, **kw: {"valid": True, "uid": "555", "uname": "ImportedUP", "vip": False},
    )
    runner = CliRunner()
    r_status = runner.invoke(cli, ["auth", "status", "--json"])
    assert r_status.exit_code == 0
    st = json.loads(r_status.output)
    assert st["authenticated"] is True
    assert st["source"] == "managed"
    assert st["account"]["uname"] == "ImportedUP"

    r_logout = runner.invoke(cli, ["auth", "logout", "--json"])
    assert r_logout.exit_code == 0
    assert json.loads(r_logout.output)["logged_out"] is True


@pytest.mark.parametrize("skip", [False, True])
def test_import_verification_is_optional_and_runs_only_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skip: bool,
) -> None:
    from vidprism.auth import get_managed_cookies_path, verification

    source = write_netscape_cookies(tmp_path / "import.txt", {"SESSDATA": "test"})
    calls = []

    def check(*args, **kwargs):
        calls.append(True)
        return {"valid": True, "uid": "1234"}

    monkeypatch.setattr(verification, "verify_bilibili_cookies", check)
    args = ["auth", "import", str(source), "--no-sync-bili", "--json"]
    if skip:
        args.append("--no-verify")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    account = json.loads(result.output)["account"]
    assert len(calls) == (0 if skip else 1)
    assert account["verified"] is (None if skip else True)
    assert account["uid"] == (None if skip else "1234")
    assert get_managed_cookies_path().is_file()


def test_rejected_import_preserves_existing_credentials(tmp_path: Path) -> None:
    from vidprism.auth import get_managed_cookies_path

    managed = write_netscape_cookies(get_managed_cookies_path(), {"SESSDATA": "existing"})
    before = managed.read_bytes()
    source = write_netscape_cookies(tmp_path / "import.txt", {"SESSDATA": "expired"})
    with _mock_nav_client(valid=False) as client, pytest.raises(VidprismError) as error:
        import_cookies_from_file(source, http_client=client, sync_policy="never")
    assert error.value.code == ErrorCode.AUTH_REQUIRED
    assert managed.read_bytes() == before
