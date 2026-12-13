"""How the init wizard handles credentials, in one place.

A value goes through exactly one door, :meth:`HermesCredentialStore.put` (Hermes' own credential writer,
the mode-600 ``.env`` of the active profile), or is never held at all: :meth:`link` maps a variable to a
``hermes secrets`` reference (``op://...``) so the value stays in the manager. Values never travel in
argv, in ``hermesq.yaml`` or in output: every line the wizard prints goes through a :class:`Console`
that masks whatever was registered as secret.

Standard library only; the Hermes writer is imported when the wizard runs inside Hermes.
"""

from __future__ import annotations

import base64
import os
import re
import sys
from typing import Callable, Mapping, Optional

from .runner import Hermes

_NAME = re.compile(r"[A-Z][A-Z0-9_]*")
MIN_MASKED = 6  # shorter values are not registered: masking "ab" would mangle ordinary words


class CredentialError(RuntimeError):
    """A credential could not be stored or linked; the message never carries the value."""


def b64(value: str) -> str:
    """One line of base64: how a multi-line PEM is kept in a single-line variable."""
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


class Console:
    """Everything the wizard says goes through here, with registered secrets masked."""

    def __init__(self, out=None, err=None):
        self._out = out if out is not None else sys.stdout
        self._err = err if err is not None else self._out
        self._secrets: set = set()

    def register(self, value: Optional[str]) -> None:
        """Mask ``value`` (every line of it, and its base64 form) from now on."""
        if not value:
            return
        for candidate in (value, b64(value), *value.splitlines()):
            candidate = candidate.strip()
            if len(candidate) >= MIN_MASKED:
                self._secrets.add(candidate)

    def mask(self, text: str) -> str:
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, "***")
        return text

    def say(self, text: str = "") -> None:
        self._out.write(self.mask(text) + "\n")
        self._out.flush()

    def error(self, text: str) -> None:
        self._err.write(self.mask(text) + "\n")
        self._err.flush()


def _hermes_saver() -> Optional[Callable[[str, str], None]]:
    try:
        from hermes_cli.config import save_env_value  # type: ignore[import-not-found]
    except Exception:  # not running inside Hermes
        return None
    return save_env_value


class HermesCredentialStore:
    """The credential port the wizard uses: ``has`` / ``put`` / ``link``."""

    def __init__(self, hermes: Hermes, env: Optional[Mapping[str, str]] = None,
                 saver: Optional[Callable[[str, str], None]] = None):
        self._hermes = hermes
        self._env = os.environ if env is None else env
        self._saver = saver if saver is not None else _hermes_saver()

    def has(self, name: str) -> bool:
        return bool((self._env.get(name) or "").strip())

    @staticmethod
    def _check_name(name: str) -> None:
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise CredentialError("a credential name is UPPER_CASE letters, digits and _, starting with a letter")

    def put(self, name: str, value: str) -> None:
        self._check_name(name)
        if not isinstance(value, str) or not value.strip() or "\n" in value or "\r" in value:
            raise CredentialError(f"{name}: the value must be one non-blank line")
        if self._saver is None:
            raise CredentialError(f"{name}: the Hermes credential store is only available inside Hermes; run `hermes hermesq init`")
        try:
            self._saver(name, value)
        except Exception as err:  # the saver's message may quote the value: report only the kind of failure
            raise CredentialError(f"{name}: Hermes could not store the credential ({type(err).__name__})") from None

    def link(self, name: str, reference: str) -> None:
        """Map ``name`` to a ``hermes secrets`` reference; the value stays in the manager."""
        self._check_name(name)
        if (not isinstance(reference, str) or not reference.startswith("op://") or len(reference) > 300
                or "\n" in reference or "\r" in reference):
            raise CredentialError(f"{name}: the value is not a 1Password reference (op://vault/item/field)")
        result = self._hermes.run("secrets", "onepassword", "set", name, reference)
        if not result.ok:
            raise CredentialError(f"{name}: hermes secrets onepassword set failed: {result.text[:200]}")
