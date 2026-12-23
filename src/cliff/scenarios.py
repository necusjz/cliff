from __future__ import annotations

import os
import platform
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

COLD_SUFFIX = "_cold"
# spawn binaries directly unless scenario needs shell features
DEFAULT_SHELL = "none"
BIN_PLACEHOLDER = "{bin}"
VERSION_TIMEOUT_SECONDS = 60
UNKNOWN_VERSION = "unknown"
VERSION_PATTERN = re.compile(r"\d+\.\d+\.\d+(?:-[a-zA-Z0-9.]+)?")


@dataclass(frozen=True)
class Product:
    name: str
    bin_path: str
    version: str


@dataclass(frozen=True)
class Command:
    product: str
    line: str


@dataclass(frozen=True)
class Scenario:
    id: str
    commands: list[Command]
    ignore_failure: bool
    shell: str
    cold: bool
    custom: bool


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def build_env(config: dict[str, Any]) -> dict[str, str]:
    """merge shared and per-product env from config on top of os env"""
    overrides = dict((config.get("settings") or {}).get("env") or {})
    for product_cfg in config["products"].values():
        overrides.update(product_cfg.get("env") or {})
    return {**os.environ, **{key: str(value) for key, value in overrides.items()}}


def resolve_bin(bin_str: str) -> str | None:
    return shutil.which(os.path.normpath(os.path.expanduser(bin_str)))


def detect_version(bin_path: str, env: dict[str, str]) -> str:
    try:
        result = subprocess.run(
            [bin_path, "--version"],
            env=env,
            capture_output=True,
            text=True,
            timeout=VERSION_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN_VERSION

    match = VERSION_PATTERN.search(result.stdout + result.stderr)
    return match.group(0) if match else UNKNOWN_VERSION


def discover_products(products_cfg: dict[str, Any], env: dict[str, str]) -> dict[str, Product]:
    """return products whose binaries are installed on host"""
    products = {}
    for name, cfg in products_cfg.items():
        bin_path = resolve_bin(cfg["bin"])
        if not bin_path:
            print(f"⚠️  Skip {name}: '{cfg['bin']}' not found")
            continue
        product = Product(name, bin_path, detect_version(bin_path, env))
        products[name] = product
        print(f"📦 Active Product: {name} (v{product.version}) -> {bin_path}")
    return products


def load_scenarios(data_dir: Path, custom: bool = False) -> list[dict[str, Any]]:
    """load one scenario per yaml file in file name order with id taken from file name"""
    return [
        {**load_yaml(path), "id": path.stem, "custom": custom}
        for path in sorted(data_dir.glob("*.yml"))
    ]


def add_cold_variants(scenarios_cfg: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """keep every scenario warm and follow it with cold variant when cold is set"""
    expanded = []
    for cfg in scenarios_cfg:
        expanded.append({**cfg, "cold": False})
        if not cfg.get("cold"):
            continue
        cold_id = f"{cfg['id']}{COLD_SUFFIX}"
        if platform.system() != "Linux":
            print(f"⚠️  Skip [{cold_id}]: dropping page cache requires Linux")
            continue
        expanded.append({**cfg, "id": cold_id})
    return expanded


def as_list(value: str | list[str] | None) -> list[str]:
    if not value:
        return []
    return [value] if isinstance(value, str) else list(value)


def build_line(bin_path: str, arg: str) -> str:
    quoted_bin = shlex.quote(bin_path)
    if BIN_PLACEHOLDER in arg:
        return arg.replace(BIN_PLACEHOLDER, quoted_bin)
    return f"{quoted_bin} {arg}"


def build_scenario(scenario_cfg: dict[str, Any], products: dict[str, Product]) -> Scenario:
    args = scenario_cfg["args"]
    commands = [
        Command(product=name, line=build_line(product.bin_path, arg))
        for name, product in products.items()
        for arg in as_list(args.get(name))
    ]
    return Scenario(
        id=scenario_cfg["id"],
        commands=commands,
        ignore_failure=bool(scenario_cfg.get("ignore_failure")),
        shell=scenario_cfg.get("shell", DEFAULT_SHELL),
        cold=bool(scenario_cfg.get("cold")),
        custom=bool(scenario_cfg.get("custom")),
    )
