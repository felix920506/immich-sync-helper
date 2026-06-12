from __future__ import annotations

from dataclasses import dataclass
import os


SERVICE_NAME = "immich-sync-helper"
ENV_API_KEY = "IMMICH_SYNC_API_KEY"
ENV_EMAIL = "IMMICH_SYNC_EMAIL"
ENV_ACCOUNT = "IMMICH_SYNC_ACCOUNT"
ENV_PASSWORD = "IMMICH_SYNC_PASSWORD"
ACCOUNT_DEFAULT = "default"
API_KEY_ACCOUNT = "api-key"
PASSWORD_PREFIX = "password:"


class CredentialError(RuntimeError):
    pass


@dataclass(frozen=True)
class ResolvedCredentials:
    api_key: str | None = None
    email: str | None = None
    password: str | None = None

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @property
    def has_password_login(self) -> bool:
        return bool(self.email and self.password)


def resolve_credentials(config_email: str = "") -> ResolvedCredentials:
    api_key = get_api_key()
    email = os.environ.get(ENV_EMAIL) or os.environ.get(ENV_ACCOUNT) or config_email or None
    password = get_account_password(email) if email else None
    return ResolvedCredentials(api_key=api_key, email=email, password=password)


def get_api_key(account: str = API_KEY_ACCOUNT) -> str | None:
    env_value = os.environ.get(ENV_API_KEY)
    if env_value:
        return env_value

    try:
        import keyring
    except ImportError:
        return None

    try:
        value = keyring.get_password(SERVICE_NAME, account)
        if value is None and account != ACCOUNT_DEFAULT:
            return keyring.get_password(SERVICE_NAME, ACCOUNT_DEFAULT)
        return value
    except Exception as exc:  # pragma: no cover - backend-specific
        raise CredentialError(f"could not read API key from keyring: {exc}") from exc


def set_api_key(api_key: str, account: str = API_KEY_ACCOUNT) -> None:
    try:
        import keyring
    except ImportError as exc:
        raise CredentialError("keyring is required to store API keys") from exc

    try:
        keyring.set_password(SERVICE_NAME, account, api_key)
    except Exception as exc:  # pragma: no cover - backend-specific
        raise CredentialError(f"could not store API key in keyring: {exc}") from exc


def delete_api_key(account: str = API_KEY_ACCOUNT) -> None:
    try:
        import keyring
    except ImportError:
        return

    try:
        keyring.delete_password(SERVICE_NAME, account)
    except keyring.errors.PasswordDeleteError:
        pass
    if account != ACCOUNT_DEFAULT:
        try:
            keyring.delete_password(SERVICE_NAME, ACCOUNT_DEFAULT)
        except keyring.errors.PasswordDeleteError:
            return


def get_account_password(email: str) -> str | None:
    env_value = os.environ.get(ENV_PASSWORD)
    if env_value:
        return env_value

    try:
        import keyring
    except ImportError:
        return None

    try:
        return keyring.get_password(SERVICE_NAME, _password_account(email))
    except Exception as exc:  # pragma: no cover - backend-specific
        raise CredentialError(f"could not read account password from keyring: {exc}") from exc


def set_account_password(email: str, password: str) -> None:
    try:
        import keyring
    except ImportError as exc:
        raise CredentialError("keyring is required to store account passwords") from exc

    try:
        keyring.set_password(SERVICE_NAME, _password_account(email), password)
    except Exception as exc:  # pragma: no cover - backend-specific
        raise CredentialError(f"could not store account password in keyring: {exc}") from exc


def delete_account_password(email: str | None) -> None:
    if not email:
        return
    try:
        import keyring
    except ImportError:
        return

    try:
        keyring.delete_password(SERVICE_NAME, _password_account(email))
    except keyring.errors.PasswordDeleteError:
        return


def _password_account(email: str) -> str:
    return f"{PASSWORD_PREFIX}{email.strip().lower()}"
