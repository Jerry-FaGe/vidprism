"""Public authentication API and bilibili-cli integration."""

from __future__ import annotations

from .bili_cli import (
    BILI_BRIDGE_COOKIES_NAME,
    ENV_BILI_CLI_DIR_VAR,
    SyncPolicy,
    bili_cli_data_to_cookies,
    get_bili_cli_credential_path,
    get_bili_cli_dir,
    is_bili_cli_present,
    materialize_bili_cli_netscape_file,
    read_bili_cli_credential,
    sync_credentials_to_bili_cli,
)
from .qr import (
    BILI_COOKIE_NAMES,
    PASSPORT_ORIGIN,
    QR_GENERATE_PATH,
    QR_POLL_PATH,
    SPI_PATH,
    poll_bilibili_qr_once,
    start_bilibili_qr_login,
)
from .service import (
    finalize_bilibili_login,
    get_auth_status_report,
    import_cookies_from_file,
    logout_managed_auth,
    sync_managed_to_bili_cli,
)
from .storage import (
    ENV_CONFIG_DIR_VAR,
    MANAGED_COOKIES_NAME,
    MANAGED_META_NAME,
    get_config_root,
    get_managed_cookies_path,
    get_managed_meta_path,
    load_netscape_domain_cookies,
    write_netscape_cookies,
)
from .verification import API_ORIGIN, HEADERS, NAV_PATH, verify_bilibili_cookies

__all__ = [
    "API_ORIGIN",
    "BILI_BRIDGE_COOKIES_NAME",
    "BILI_COOKIE_NAMES",
    "ENV_BILI_CLI_DIR_VAR",
    "ENV_CONFIG_DIR_VAR",
    "HEADERS",
    "MANAGED_COOKIES_NAME",
    "MANAGED_META_NAME",
    "NAV_PATH",
    "PASSPORT_ORIGIN",
    "QR_GENERATE_PATH",
    "QR_POLL_PATH",
    "SPI_PATH",
    "SyncPolicy",
    "bili_cli_data_to_cookies",
    "finalize_bilibili_login",
    "get_auth_status_report",
    "get_bili_cli_credential_path",
    "get_bili_cli_dir",
    "get_config_root",
    "get_managed_cookies_path",
    "get_managed_meta_path",
    "import_cookies_from_file",
    "is_bili_cli_present",
    "load_netscape_domain_cookies",
    "logout_managed_auth",
    "materialize_bili_cli_netscape_file",
    "poll_bilibili_qr_once",
    "read_bili_cli_credential",
    "start_bilibili_qr_login",
    "sync_credentials_to_bili_cli",
    "sync_managed_to_bili_cli",
    "verify_bilibili_cookies",
    "write_netscape_cookies",
]
