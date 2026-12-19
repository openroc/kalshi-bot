"""
De-duplication of the alerts of two machines.  (P1-6)

The bot runs on two boxes (a Windows box and a mac13 box).  Both read the
same markets and both would fire the same alert: the trader would see every
signal twice and would hold twice the exposure.  The identity of the machine
travels into the notes of a row (``k15m/node.py``), so a row says which box
fired it - but the trader still gets the signal twice.

This module is the other half: before an alert is sent, the machine asks a
**shared place** whether this contract was already alerted by the other
box.  The answer is a claim: the first machine wins, the second one stays
quiet.

**The rules of the game:**

* it is **off by default** (``dedup.enabled: false``) - a bot that is alone
  on its machine behaves exactly as before,
* it **fails open**: when the shared place cannot be reached (the other box
  is off, the network is down, the directory does not exist) the alert goes
  through.  A missing de-duplication must never silence the trader,
* the claim is **per contract**, not per setup: two setups of the same
  contract are one signal,
* the claim **expires** (``dedup.ttl_s``): a claim that is older than that
  does not silence anything any more, so a crashed process cannot block a
  signal forever.

Two backends share the same claim file format:

``file``
    the shared place is a directory on a file system both machines can see
    (a share, a mounted disk).  The claim is written with
    ``O_CREAT|O_EXCL``, so exactly one machine can create it.

``ssh``
    the shared place lives on one machine (the mac13 box) and the other
    machine reaches it over ssh: ``ssh <host> python scripts/claim_alert.py
    --dir <dir> --key <key> --ttl <s>``.  The script does the same atomic
    claim as the file backend, so both machines agree on what "claimed"
    means.

Both machines must point at the *same* directory of the *same* machine - the
directory on the mac13 box, one over ssh and one locally.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional, Sequence, Tuple

log = logging.getLogger(__name__)

#: How long a claim silences the other machine.
DEFAULT_TTL_S = 900

#: How long the ssh backend waits for the other machine.
DEFAULT_TIMEOUT_S = 15

#: The name of the script that does the claim on the other machine.
CLAIM_SCRIPT = "scripts/claim_alert.py"

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class DedupResult:
    """
    The answer of the shared place.

    ``claimed`` is true when *this* machine may send the alert.  A result
    that carries an error also has ``claimed`` true: the de-duplication
    fails open.
    """

    claimed: bool
    reason: str = ""
    detail: str = ""


def claim_key(*parts: Any) -> str:
    """
    A file name for a claim.

    The name is built from a readable part and a hash, so two machines that
    claim the same contract build the same name - and the name is safe in a
    file system and in a shell command.
    """
    raw = "|".join(str(part) for part in parts if part not in (None, ""))
    digest = hashlib.sha1(raw.encode("utf-8", "replace")).hexdigest()[:16]
    label = _UNSAFE.sub("-", raw)[:40].strip("-.")
    return f"{label}-{digest}" if label else digest


class FileClaimStore:
    """The shared place is a directory on a file system both machines see."""

    def __init__(self, directory: str | os.PathLike, ttl_s: int = DEFAULT_TTL_S,
                 node_id: str = "") -> None:
        self.directory = Path(directory)
        self.ttl_s = max(int(ttl_s or 0), 1)
        self.node_id = node_id or ""

    # ----------------------------------------------------------- the claim
    def _lock_path(self, name: str) -> Path:
        return self.directory / f"{name}.lock"

    def _claim_path(self, name: str) -> Path:
        return self.directory / f"{name}.claim"

    def _acquire_lock(self, lock: Path, ttl: int) -> bool:
        """
        Take the lock of a claim.

        The lock keeps two machines from writing the same claim at the same
        time.  A lock that is older than the time-to-live is broken: a
        process that died while it held the lock must not block the signal
        forever.
        """
        for _ in range(2):
            try:
                handle = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    age = time.time() - lock.stat().st_mtime
                except OSError:
                    return False
                if age < ttl:
                    return False
                try:
                    lock.unlink()
                except OSError:
                    return False
                continue
            except OSError:
                return False
            else:
                os.close(handle)
                return True
        return False

    def _write_claim(self, claim: Path, key: str) -> None:
        payload = json.dumps({"node": self.node_id, "ts": time.time(), "key": key})
        tmp = claim.with_name(claim.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(str(tmp), str(claim))

    def claim(self, key: str, ttl_s: Optional[int] = None) -> DedupResult:
        ttl = max(int(ttl_s or self.ttl_s), 1)
        # A lock that is older than this is broken: a process that died
        # while it held the lock must not block the signal for the whole
        # time to live.
        lock_ttl = min(ttl, 60)
        name = claim_key(key)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return DedupResult(True, "the de-duplication directory is not available - "
                                     "the alert goes through", str(exc))
        lock = self._lock_path(name)
        claim = self._claim_path(name)
        # The fast path: a claim that is still fresh silences this machine
        # without touching the lock at all.
        age = self._age(claim)
        if age is not None and age < ttl:
            return DedupResult(
                False,
                "the other machine already alerted for this contract",
                f"claimed {age:.0f}s ago",
            )
        deadline = time.time() + 2.0
        while not self._acquire_lock(lock, lock_ttl):
            # Somebody else is claiming this very contract right now.
            age = self._age(claim)
            if age is not None and age < ttl:
                return DedupResult(
                    False,
                    "the other machine already alerted for this contract",
                    f"claimed {age:.0f}s ago",
                )
            if time.time() >= deadline:
                return DedupResult(
                    False,
                    "the other machine is claiming this contract",
                    "the lock of the claim is held",
                )
            time.sleep(0.05)
        try:
            age = self._age(claim)
            if age is not None and age < ttl:
                return DedupResult(
                    False,
                    "the other machine already alerted for this contract",
                    f"claimed {age:.0f}s ago",
                )
            # The claim is too old (or missing): it does not silence
            # anything any more, so this machine takes it over.
            self._write_claim(claim, key)
            return DedupResult(True, "", "")
        except OSError as exc:
            return DedupResult(True, "the claim could not be written - the alert goes through",
                               str(exc))
        finally:
            try:
                lock.unlink()
            except OSError:
                pass

    @staticmethod
    def _age(path: Path) -> Optional[float]:
        """How old the claim is - ``None`` when there is no claim."""
        try:
            if not path.exists():
                return None
            return time.time() - path.stat().st_mtime
        except OSError:
            return None


class SshClaimStore:
    """The shared place lives on another machine and is reached over ssh."""

    def __init__(
        self,
        host: str,
        directory: str,
        ttl_s: int = DEFAULT_TTL_S,
        node_id: str = "",
        python: str = "python3",
        script: str = CLAIM_SCRIPT,
        timeout_s: int = DEFAULT_TIMEOUT_S,
        remote_cwd: str = "",
        runner: Optional[Callable[[Sequence[str]], Tuple[int, str, str]]] = None,
    ) -> None:
        self.host = host
        self.directory = directory
        self.ttl_s = max(int(ttl_s or 0), 1)
        self.node_id = node_id or ""
        self.python = python
        self.script = script
        self.timeout_s = max(int(timeout_s or 0), 1)
        self.remote_cwd = remote_cwd or ""
        self.runner = runner or (lambda command: _run_ssh(command, self.timeout_s))

    def claim(self, key: str, ttl_s: Optional[int] = None) -> DedupResult:
        ttl = max(int(ttl_s or self.ttl_s), 1)
        # The **raw** key travels to the other machine: the claim name is
        # built there, by the very same ``FileClaimStore`` that the machine
        # holding the directory uses.  Hashing the key here as well would
        # hash it twice and the two machines would write two different
        # claim files - they would never see each other.
        remote = " ".join(
            shlex.quote(part)
            for part in (
                self.python,
                self.script,
                "--dir",
                self.directory,
                "--key",
                str(key),
                "--ttl",
                str(ttl),
                "--node",
                self.node_id,
            )
        )
        if self.remote_cwd:
            remote = "cd " + shlex.quote(self.remote_cwd) + " && " + remote
        command = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={min(10, self.timeout_s)}",
            self.host,
            remote,
        ]
        try:
            code, out, err = self.runner(command)
        except Exception as exc:  # noqa: BLE001 - the de-duplication fails open
            return DedupResult(True, "the other machine could not be reached - "
                                     "the alert goes through", str(exc))
        answer = (out or "").strip().lower()
        if answer == "claimed":
            return DedupResult(True, "", "")
        if answer == "duplicate":
            return DedupResult(False, "the other machine already alerted for this contract",
                               (err or "").strip())
        # Anything else (a timeout, a broken ssh, an unknown answer) means
        # the de-duplication did not work - the alert goes through.
        return DedupResult(True, "the other machine did not answer - the alert goes through",
                           f"code={code} out={answer!r} err={(err or '').strip()!r}")


def _run_ssh(command: Sequence[str], timeout_s: int = 60) -> Tuple[int, str, str]:
    """Run ssh without a password prompt and without a shell in between."""
    completed = subprocess.run(
        list(command),
        capture_output=True,
        text=True,
        timeout=max(int(timeout_s or 0), 1),
        check=False,
    )
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def build_dedup(config: Any, node_id: str = "") -> Optional[Any]:
    """
    The de-duplication of the configuration - or ``None`` when it is off.

    Off is the default: a bot that runs alone must behave exactly as it
    did before.  A configuration that asks for a de-duplication it cannot
    build (no directory, no host) logs a warning and returns ``None`` -
    it never raises and never stops the bot.
    """
    if config is None:
        return None
    try:
        enabled = config.get("dedup.enabled", False)
    except Exception:  # noqa: BLE001
        return None
    if isinstance(enabled, str):
        enabled = enabled.strip().lower() in ("1", "true", "yes", "on")
    if not enabled:
        return None
    try:
        backend = str(config.get("dedup.backend", "file") or "file").strip().lower()
        directory = str(config.get("dedup.directory", "") or "").strip()
        ttl = int(config.get("dedup.ttl_s", DEFAULT_TTL_S) or DEFAULT_TTL_S)
        timeout = int(config.get("dedup.timeout_s", DEFAULT_TIMEOUT_S) or DEFAULT_TIMEOUT_S)
    except Exception:  # noqa: BLE001
        log.warning("the de-duplication is configured badly - it stays off")
        return None
    if not directory:
        log.warning("the de-duplication asks for a shared directory but names none - it stays off")
        return None
    if backend == "ssh":
        host = str(config.get("dedup.host", "") or "").strip()
        if not host:
            log.warning("the de-duplication asks for the ssh backend but names no host - it stays off")
            return None
        script = str(config.get("dedup.script", CLAIM_SCRIPT) or CLAIM_SCRIPT)
        python = str(config.get("dedup.python", "python3") or "python3")
        remote_cwd = str(config.get("dedup.remote_cwd", "") or "").strip()
        if not os.path.isabs(script) and not remote_cwd:
            log.warning("the de-duplication names a relative script (%s) and no remote_cwd - "
                        "the other machine may not find it", script)
        return SshClaimStore(host, directory, ttl_s=ttl, node_id=node_id,
                              python=python, script=script, timeout_s=timeout,
                              remote_cwd=remote_cwd)
    if backend == "file":
        return FileClaimStore(directory, ttl_s=ttl, node_id=node_id)
    log.warning("the de-duplication backend %r is unknown - it stays off", backend)
    return None
