"""Шифрование токенов MCP ЮKassa в базе: Fernet с ключом из BRON_SECRET_KEY."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "v1:"


class VaultError(ValueError):
    pass


def _fernet(key: str) -> Fernet:
    if not key:
        raise VaultError("Не задан BRON_SECRET_KEY, токен магазина нельзя сохранить")
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))


def seal(key: str, plain: str) -> str:
    return PREFIX + _fernet(key).encrypt(plain.encode()).decode()


def unseal(key: str, value: str) -> str:
    if not value.startswith(PREFIX):
        raise VaultError("Токен магазина хранится в неизвестном формате")
    try:
        return _fernet(key).decrypt(value.removeprefix(PREFIX).encode()).decode()
    except InvalidToken as e:
        raise VaultError("Токен магазина не расшифровывается: сменился BRON_SECRET_KEY") from e
