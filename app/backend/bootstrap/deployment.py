"""Checks of the deployment itself, before anything else starts (no FastAPI here).

Production never runs without a usable token keyring: the directory is set, holds an active key, every key file
parses and nothing in it is writable by its group or open to other users (auth/tokens/keys.py). Outside production
one line says the process is not production.
"""
from collections.abc import Callable

from app.backend.auth.tokens.keys import KeyringError, load_keyring
from app.backend.auth.tokens.signing import is_production, keys_directory
from app.backend.config import Settings
from app.backend.utils.logging_config import get_main_logger


def check_deployment(settings: Settings, warn: Callable[[str], None] | None = None) -> None:
    """Raise RuntimeError (one line) when production has no usable token keyring; otherwise (not production) log one
    warning line."""
    if is_production(settings):
        try:
            load_keyring(keys_directory(settings), check_permissions=True)
        except KeyringError as exc:
            raise RuntimeError(f"Token keyring unusable: {exc}") from exc
        return
    warn = warn or get_main_logger().warning
    warn(
        f"Running in the {settings.app.environment} environment: the login takes certificate data from a JSON "
        "body and the health host check is off unless set; never expose this process (production is "
        "MYSETTINGS_APP__ENVIRONMENT=production)"
    )
