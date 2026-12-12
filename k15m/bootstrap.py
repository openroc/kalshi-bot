"""
Process bootstrap: environment variables that must exist *before* aiohttp is
imported.

THE aiohttp SSL TRAP
--------------------
``aiohttp/connector.py`` builds and caches its SSL contexts at **import
time**::

    _SSL_CONTEXT_VERIFIED = _make_ssl_context(True)   # -> ssl.create_default_context()

``ssl.create_default_context()`` picks up its CA bundle from
``SSL_CERT_FILE``/``SSL_CERT_DIR`` *at the moment it is called*.  If
``SSL_CERT_FILE`` is set afterwards (``load_dotenv()`` inside ``main()``,
for example) the cached context is already frozen with the wrong - or no -
CA bundle, and every HTTPS request fails with
``ClientConnectorCertificateError``.

That is exactly what happens on a host whose Python has no default CA
bundle (Homebrew python on macOS): the bot survives only because
launchd exports ``SSL_CERT_FILE`` before Python even starts.

So the CA bundle has to be resolved *before* ``import aiohttp``.  This
module does that, and it is imported by ``k15m/kalshi.py`` above the
``aiohttp`` import for that reason.

Nothing here is secret: only the *name* of the CA file is read from the
``.env`` file, never the values of any key.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Environment variable that points at the CA bundle used for HTTPS.
SSL_CERT_ENV = "SSL_CERT_FILE"


def default_env_file() -> Path:
    """The ``.env`` of the checkout this package lives in."""
    return REPO_ROOT / ".env"


def read_env_file(path: Path) -> Dict[str, str]:
    """
    Read an env file into a dict (without touching ``os.environ``).

    ``python-dotenv`` is optional - when it is missing the file is simply
    ignored, which keeps this module importable in a bare environment.
    """
    try:
        from dotenv import dotenv_values
    except Exception:  # noqa: BLE001 - dotenv is an optional dependency
        return {}
    try:
        values = dotenv_values(path)
    except Exception:  # noqa: BLE001 - a broken .env must not kill the bot
        return {}
    return {str(k): str(v) for k, v in values.items() if v is not None}


def resolve_ca_file(env_file: Optional[Path] = None) -> Optional[str]:
    """
    The CA bundle that should be used, or None when there is nothing to set.

    The already-exported environment wins (that is how launchd and the
    shell pass it in).  Otherwise the ``.env`` file of the checkout is
    consulted.  A path that does not exist is ignored: pointing
    ``SSL_CERT_FILE`` at a missing file would break TLS everywhere, while
    the default CA store of the interpreter still works.
    """
    current = (os.environ.get(SSL_CERT_ENV) or "").strip()
    if current:
        return current
    path = Path(env_file) if env_file else default_env_file()
    if not path.exists():
        return None
    candidate = (read_env_file(path).get(SSL_CERT_ENV) or "").strip()
    if not candidate:
        return None
    if not Path(candidate).exists():
        return None
    return candidate


def refresh_aiohttp_ssl_contexts(ca_file: Optional[str]) -> bool:
    """
    Rebuild aiohttp's cached SSL contexts.

    Only needed when aiohttp was imported *before* the CA bundle became
    known (i.e. when this module is imported late).  Returns True when the
    contexts were rebuilt.
    """
    connector = sys.modules.get("aiohttp.connector")
    if connector is None:
        return False
    maker = getattr(connector, "_make_ssl_context", None)
    if maker is None:
        return False
    try:
        connector._SSL_CONTEXT_VERIFIED = maker(True)
        connector._SSL_CONTEXT_UNVERIFIED = maker(False)
    except Exception:  # noqa: BLE001 - never let this break the caller
        return False
    return True


def ensure_ssl_env(env_file: Optional[Path] = None) -> Optional[str]:
    """
    Make sure ``SSL_CERT_FILE`` is exported before aiohttp is imported.

    Returns the CA file that is in effect afterwards (None when the
    interpreter's own default CA store is used).
    """
    ca_file = resolve_ca_file(env_file)
    if ca_file:
        os.environ[SSL_CERT_ENV] = ca_file
    # If aiohttp is already loaded, its cached contexts are stale.
    refresh_aiohttp_ssl_contexts(ca_file)
    return ca_file
