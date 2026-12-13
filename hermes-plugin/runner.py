"""Runs the native ``hermes`` CLI for the init wizard: an argument list (never a shell), a timeout,
and a result that is a value instead of an exception. Standard library only."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

DEFAULT_TIMEOUT = 120


class HermesNotFound(RuntimeError):
    """The ``hermes`` command is not on PATH."""


@dataclass(frozen=True)
class Result:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def text(self) -> str:
        return "\n".join(part for part in (self.stdout.strip(), self.stderr.strip()) if part)


class Hermes:
    """``Hermes().run("profile", "list")`` is ``hermes profile list``."""

    def __init__(self, which: Callable[[str], Optional[str]] = shutil.which, run: Callable = subprocess.run):
        self._which, self._run = which, run

    def run(self, *args: str, input_text: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT) -> Result:
        binary = self._which("hermes")
        if not binary:
            raise HermesNotFound("`hermes` was not found in PATH: install Hermes first, then run this again")
        argv: Sequence[str] = [binary, *args]
        try:
            done = self._run(argv, capture_output=True, text=True, input=input_text, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return Result(124, "", f"timed out after {timeout}s")
        except OSError as err:
            return Result(127, "", f"could not run hermes: {err.strerror or type(err).__name__}")
        return Result(done.returncode, done.stdout or "", done.stderr or "")
