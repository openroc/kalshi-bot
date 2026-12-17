"""
Which machine is this?  (P1-6)

The bot runs on two machines (a Windows box and a mac13 box).  Both read
the same markets and both would fire the same alert - the trader would
see every signal twice and would hold twice the exposure.  A journal row
cannot carry a new column (the format of ``logs/alerts.csv`` is fixed at
21 columns), so the identity of the machine is written **into the notes
column** and into the alert text.

Where the identity comes from, in this order:

1. the environment variable ``K15M_NODE_ID`` - the way to give a machine
   its own name without touching the shared ``config.yaml``;
2. ``node.id`` in the configuration - for a machine that runs with its own
   config file;
3. the hostname of the machine, shortened and hashed.

The hostname is the default on purpose: ``config.yaml`` is shared between
the two machines, so an identity that is written down in it would give
both machines the same name - and then the notes would not say which
machine fired the alert at all.
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
from typing import Any, Optional

#: The environment variable that names this machine.
NODE_ID_ENV = "K15M_NODE_ID"

#: Only these characters end up in the id - it travels through a CSV
#: column, a Telegram message and a log line.
_UNSAFE = re.compile(r"[^a-z0-9._-]+")


def sanitize_node_id(raw: str) -> str:
    """Make a machine name safe for a CSV column and a log line."""
    text = _UNSAFE.sub("-", (raw or "").strip().lower()).strip("-.")
    return text[:48]


def hostname_node_id() -> str:
    """
    An identity derived from the hostname of this machine.

    The hostname is stable across restarts and different on the two
    machines, which is exactly what is needed.  A short hash of the full
    hostname is appended, so two machines called ``MacBook-Pro`` do not
    end up with the same name.
    """
    try:
        host = socket.gethostname()
    except OSError:  # pragma: no cover - the hostname is always there
        host = "unknown-host"
    host = (host or "").strip()
    if not host:
        host = "unknown-host"
    digest = hashlib.sha1(host.encode("utf-8", "replace")).hexdigest()[:6]
    label = _UNSAFE.sub("-", host.lower()).strip("-.") or "host"
    return sanitize_node_id(f"{label[:24]}-{digest}")


def resolve_node_id(config: Any = None) -> str:
    """
    The identity of this machine.

    ``K15M_NODE_ID`` wins over the configuration, and the configuration
    wins over the hostname.  An empty result means "no identity" - the
    bot then behaves exactly as before.
    """
    env = os.getenv(NODE_ID_ENV)
    if env and env.strip():
        return sanitize_node_id(env)
    raw = None
    if config is not None:
        try:
            raw = config.get("node.id", None)
        except Exception:  # noqa: BLE001 - a broken config must not stop the bot
            raw = None
    if raw and str(raw).strip():
        return sanitize_node_id(str(raw))
    return hostname_node_id()


def node_tag(node_id: Optional[str]) -> str:
    """
    The note that carries the identity of the machine.

    It is **appended** to the notes of an alert and never put in front of
    them: the notes are read by the settlement and the reporting code
    (``report.settlement_source`` looks for markers in them), and a
    prefix would move the reason of the alert out of the way.
    """
    if not node_id:
        return ""
    return f"node={node_id}"


def alert_enabled(config: Any = None) -> bool:
    """
    May this machine send alerts to Telegram?

    Two machines that both alert double every signal, so one of them can
    be told to stay quiet (``node.alert_enabled: false``).  It still
    records and measures - it only stops sending.
    """
    if config is None:
        return True
    try:
        value = config.get("node.alert_enabled", True)
    except Exception:  # noqa: BLE001
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off")
    return bool(value)
