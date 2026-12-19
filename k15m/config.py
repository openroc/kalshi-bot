"""
Configuration loading.

config.yaml holds every default threshold.  The SettingsStore holds runtime
overrides made from Telegram.  `Config` merges the two so that a single call
gives the effective value for a given asset/setting.
"""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .settings_store import SETTING_ALIASES, SettingsStore

#: The machine-local overlay of config.yaml (not in git).
LOCAL_CONFIG_NAME = "config.local.yaml"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge `override` into a copy of `base`."""
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


class Config:
    """Effective configuration for the bot."""

    def __init__(
        self,
        raw: Dict[str, Any],
        settings: Optional[SettingsStore] = None,
        path: Optional[str] = None,
    ) -> None:
        self.raw = raw
        self.settings = settings
        self.path = path

    # ----------------------------------------------------------- loading
    @classmethod
    def load(
        cls,
        path: str | os.PathLike = "config.yaml",
        settings: Optional[SettingsStore] = None,
        use_local_overlay: bool = True,
    ) -> "Config":
        """
        Read the configuration, with the machine-local overlay on top.

        ``config.yaml`` is shared by every box, so it cannot hold what is
        only true on one of them (the name of the machine, the shared
        directory of the de-duplication).  A file ``config.local.yaml``
        next to it is merged on top when it exists - it is in .gitignore
        and stays on the machine.  Without it nothing changes.

        ``use_local_overlay=False`` reads the shared file **alone**.  The
        tests use it: a box that turned the de-duplication on must not
        change what the shipped configuration says.
        """
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"config file not found: {p}")
        with p.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh) or {}
        overlay_path = p.parent / LOCAL_CONFIG_NAME
        if use_local_overlay and overlay_path.exists():
            try:
                with overlay_path.open("r", encoding="utf-8") as fh:
                    overlay = yaml.safe_load(fh) or {}
            except (OSError, yaml.YAMLError) as exc:
                raise ValueError(f"could not read {overlay_path}: {exc}") from exc
            if isinstance(overlay, dict):
                raw = deep_merge(raw, overlay)
        return cls(raw, settings=settings, path=str(p))

    # ----------------------------------------------------------- getters
    def get(self, dotted: str, default: Any = None) -> Any:
        """Get a nested value with a dotted path, e.g. 'kalshi.base_url'."""
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    def section(self, name: str) -> Dict[str, Any]:
        value = self.get(name, {})
        return value if isinstance(value, dict) else {}

    @property
    def asset_names(self) -> List[str]:
        assets = self.section("assets")
        return [name for name, cfg in assets.items() if isinstance(cfg, dict) and cfg.get("enabled", True)]

    def asset(self, name: str) -> Dict[str, Any]:
        return self.section("assets").get(name, {})

    def setup_cfg(self, asset: str, setup: str) -> Dict[str, Any]:
        setups = self.asset(asset).get("setups", {})
        return dict(setups.get(setup, {}) or {})

    def setup_enabled(self, asset: str, setup: str) -> bool:
        """True only if enabled in BOTH config.yaml and the runtime store."""
        cfg = self.setup_cfg(asset, setup)
        if not cfg.get("enabled", False):
            return False
        runtime = self.settings.setup_state(asset, setup) if self.settings else None
        return True if runtime is None else bool(runtime)

    def filter_cfg(self, name: str) -> Dict[str, Any]:
        return dict(self.section("filters").get(name, {}) or {})

    def filter_enabled(self, name: str) -> bool:
        cfg = self.filter_cfg(name)
        if not cfg.get("enabled", False):
            return False
        runtime = self.settings.filter_state(name) if self.settings else None
        return True if runtime is None else bool(runtime)

    # ------------------------------------------------------------ values
    def setting(self, asset: str, alias: str, default: Any = None) -> Any:
        """
        Effective value of a named setting for an asset.

        Resolution order: runtime override (Telegram) -> config.yaml -> default.
        `alias` is the friendly name used by /set (see SETTING_ALIASES).
        """
        runtime = self.settings.value(asset, alias) if self.settings else None
        if runtime is not None:
            return runtime
        if alias in SETTING_ALIASES:
            setup, param = SETTING_ALIASES[alias]
            cfg = self.setup_cfg(asset, setup)
            if param in cfg:
                return cfg[param]
        # Allow direct access to a raw parameter name as a fallback.
        for setup_cfg in self.asset(asset).get("setups", {}).values():
            if isinstance(setup_cfg, dict) and alias in setup_cfg:
                return setup_cfg[alias]
        return default

    def describe_setting(self, asset: str, alias: str) -> str:
        """Human readable 'alias = value (source)' for /status output."""
        runtime = self.settings.value(asset, alias) if self.settings else None
        if runtime is not None:
            return f"{alias} = {runtime} (runtime override)"
        if alias in SETTING_ALIASES:
            setup, param = SETTING_ALIASES[alias]
            value = self.setup_cfg(asset, setup).get(param)
            return f"{alias} = {value} (config, {setup}.{param})"
        return f"{alias} = (unset)"
