"""
Persistent runtime settings.

Everything you change from Telegram (/toggle, /set, /pause) is written to
data/settings.json so it survives a restart.  The file is the single source
of truth for runtime overrides; config.yaml holds the defaults.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, Optional

# Friendly alias -> (setup key, parameter name inside that setup).
# This is what makes "/set gold max_entry 12" work.
SETTING_ALIASES: Dict[str, tuple] = {
    # Setup A -- dip reversal
    "max_entry": ("dip", "max_entry_cents"),
    "min_entry": ("dip", "min_entry_cents"),
    "bounce_pct": ("dip", "bounce_pct"),
    "bounce_window": ("dip", "bounce_window_s"),
    "dip_min_minutes": ("dip", "min_minutes_left"),
    "dip_max_minutes": ("dip", "max_minutes_left"),
    "dip_max_gap": ("dip", "max_gap_pct"),
    "dip_bounce_ratio": ("dip", "min_bounce_vs_gap_ratio"),
    "dip_tp": ("dip", "take_profit_cents"),
    # Setup B -- momentum scalp
    "move_pct": ("momentum", "move_pct"),
    "momentum_window": ("momentum", "window_s"),
    "max_odds_move": ("momentum", "max_odds_move_cents"),
    "momentum_min_minutes": ("momentum", "min_minutes_left"),
    "momentum_max_minutes": ("momentum", "max_minutes_left"),
    "momentum_max_entry": ("momentum", "max_entry_cents"),
    "tp_cents": ("momentum", "take_profit_cents"),
    # Setup C -- overreaction fade
    "fade_min_minutes": ("fade", "min_minutes_left"),
    "fade_extreme": ("fade", "extreme_cents"),
    "fade_cheap": ("fade", "cheap_cents"),
    "fade_spike": ("fade", "spike_pct"),
    "fade_tp_cents": ("fade", "take_profit_cents"),
}

SETUP_ALIASES = {
    "a": "dip",
    "dip": "dip",
    "dip_reversal": "dip",
    "b": "momentum",
    "momentum": "momentum",
    "momentum_scalp": "momentum",
    "c": "fade",
    "fade": "fade",
    "overreaction": "fade",
    "overreaction_fade": "fade",
}

FILTER_ALIASES = {
    "trend": "trend",
    "htf": "trend",
    "correlation": "correlation",
    "corr": "correlation",
    "dxy": "dxy",
    "dollar": "dxy",
}


class SettingsStore:
    """
    Small JSON-backed key/value store for runtime overrides.

    Layout:
        {
          "paused": false,
          "setups":   {"gold": {"dip": true, "momentum": false, "fade": true}},
          "filters":  {"trend": false, "correlation": false, "dxy": false},
          "values":   {"gold": {"max_entry": 12}}
        }
    """

    def __init__(self, path: str | os.PathLike = "data/settings.json") -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._data: Dict[str, Any] = {
            "paused": False,
            "setups": {},
            "filters": {},
            "values": {},
        }
        self.load()

    # ----------------------------------------------------------- storage
    def load(self) -> None:
        with self._lock:
            if not self.path.exists():
                return
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return
            if isinstance(raw, dict):
                self._data.update(raw)

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Atomic write so a crash mid-save cannot corrupt the file.
            fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, indent=2, sort_keys=True)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)

    # ------------------------------------------------------------ state
    @property
    def paused(self) -> bool:
        with self._lock:
            return bool(self._data.get("paused", False))

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            self._data["paused"] = bool(paused)
        self.save()

    def setup_state(self, asset: str, setup: str) -> Optional[bool]:
        with self._lock:
            return self._data.get("setups", {}).get(asset, {}).get(setup)

    def set_setup_state(self, asset: str, setup: str, enabled: bool) -> None:
        with self._lock:
            self._data.setdefault("setups", {}).setdefault(asset, {})[setup] = bool(enabled)
        self.save()

    def filter_state(self, name: str) -> Optional[bool]:
        with self._lock:
            return self._data.get("filters", {}).get(name)

    def set_filter_state(self, name: str, enabled: bool) -> None:
        with self._lock:
            self._data.setdefault("filters", {})[name] = bool(enabled)
        self.save()

    def value(self, asset: str, alias: str) -> Optional[Any]:
        with self._lock:
            return self._data.get("values", {}).get(asset, {}).get(alias)

    def set_value(self, asset: str, alias: str, value: Any) -> None:
        with self._lock:
            self._data.setdefault("values", {}).setdefault(asset, {})[alias] = value
        self.save()

    def clear_value(self, asset: str, alias: str) -> None:
        with self._lock:
            self._data.get("values", {}).get(asset, {}).pop(alias, None)
        self.save()

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return json.loads(json.dumps(self._data))
