"""Where the logs go: an Azure Blob container described by ``secrets/logs.env``.

Deliberately *not* ``src.blob``'s config loader. That one calls ``load_dotenv``,
which writes into ``os.environ`` — once ``secrets/corpus.env`` has been loaded
(and it is, by anything touching the corpus) a generic ``AZURE_STORAGE_*``
variable already holds the corpus account, and logs would quietly land in the
corpus container. Here the file is parsed into a dict instead and nothing
leaks either way.

For the same reason only ``LOGS_``-prefixed names are honoured from the real
environment. The generic spellings are accepted *inside* ``secrets/logs.env``,
where they unambiguously describe the log store, but never from the ambient
environment where they belong to someone else.

See ``secrets/logs.env.example``. Check the result with::

    python -m src.logs
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

from dotenv import dotenv_values

from src.blob.blob_client import describe_connection

__all__ = ["LogsConfig", "ENV_PATH", "DEFAULT_CONTAINER", "DEFAULT_PREFIX"]


ROOT = Path(__file__).parents[2]
ENV_PATH = ROOT / "secrets" / "logs.env"

DEFAULT_CONTAINER = "logs"
DEFAULT_PREFIX = "logs"

# Each setting accepts a LOGS_-prefixed name and the generic one the portal
# hands out, so a logs.env copied from corpus.env works unchanged.
_CONNECTION_KEYS = (
    "LOGS_STORAGE_CONNECTION_STRING",
    "LOGS_CONNECTION_STRING",
    "AZURE_STORAGE_CONNECTION_STRING",
)
_ACCOUNT_KEYS = ("LOGS_STORAGE_ACCOUNT", "AZURE_STORAGE_ACCOUNT")
_KEY_KEYS = ("LOGS_STORAGE_KEY", "AZURE_STORAGE_KEY")
_CONTAINER_KEYS = (
    "LOGS_STORAGE_CONTAINER",
    "LOGS_CONTAINER",
    "AZURE_STORAGE_CONTAINER",
)
_PREFIX_KEYS = ("LOGS_PREFIX",)

_MISSING_CONFIG = f"""No connection string for the log store.

Create {ENV_PATH} containing:

    LOGS_STORAGE_CONNECTION_STRING=<portal > storage account > Access keys > Connection string>
    LOGS_STORAGE_CONTAINER=logs

See secrets/logs.env.example."""


def _lookup(values: Mapping[str, str | None], keys: Sequence[str]) -> str | None:
    """First non-empty value: LOGS_-prefixed environment variables, then file."""
    for key in keys:
        if key.startswith("LOGS_"):
            value = os.environ.get(key)
            if value and value.strip():
                return value.strip()
    for key in keys:
        value = values.get(key)
        if value and value.strip():
            return value.strip()
    return None


@dataclass(frozen=True)
class LogsConfig:
    """Resolved credentials and blob layout for the log store."""

    connection_string: str
    container: str = DEFAULT_CONTAINER
    prefix: str = DEFAULT_PREFIX

    @classmethod
    def load(cls, env_path: Path | str = ENV_PATH) -> "LogsConfig":
        values = dotenv_values(env_path)

        connection = _lookup(values, _CONNECTION_KEYS)
        if not connection:
            account = _lookup(values, _ACCOUNT_KEYS)
            key = _lookup(values, _KEY_KEYS)
            if not (account and key):
                raise RuntimeError(_MISSING_CONFIG)
            connection = (
                "DefaultEndpointsProtocol=https;"
                f"AccountName={account};AccountKey={key};"
                "EndpointSuffix=core.windows.net"
            )

        return cls(
            connection_string=connection,
            container=_lookup(values, _CONTAINER_KEYS) or DEFAULT_CONTAINER,
            prefix=(_lookup(values, _PREFIX_KEYS) or DEFAULT_PREFIX).strip("/"),
        )

    @property
    def account(self) -> str:
        """Account and endpoint, with the key removed — safe to print."""
        return describe_connection(self.connection_string)

    def describe(self) -> str:
        root = f"{self.container}/{self.prefix}" if self.prefix else self.container
        return f"{self.account} / {root}"
