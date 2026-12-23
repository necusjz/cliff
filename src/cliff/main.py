from __future__ import annotations

import csv
import json
import os
import platform
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

PACKAGE_DIR = Path(__file__).resolve().parent
# scenarios and data live in repo so package must be installed editable
ROOT_DIR = PACKAGE_DIR.parents[1]
CONFIG_PATH = PACKAGE_DIR / "_config.yml"
DATA_DIR = ROOT_DIR / "data"
CUSTOM_DIR = DATA_DIR / "custom"
CSV_PATH = DATA_DIR / "benchmark_result.csv"

# prefix keeps custom ids distinct from built-in ones in logs and csv
CUSTOM_PREFIX = "custom/"

DEFAULT_WARMUP = 3
DEFAULT_MIN_RUNS = 10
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


@dataclass(frozen=True)
class Record:
    timestamp: str
    host_os: str
    scenario: str
    product: str
    cli_version: str
    mean_ms: float
    stddev_ms: float
    min_ms: float
    max_ms: float


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_scenarios(data_dir: Path, id_prefix: str = "") -> list[dict[str, Any]]:
    """load one scenario per yaml file in file name order with id taken from file name"""
    return [
        {**load_yaml(path), "id": f"{id_prefix}{path.stem}"}
        for path in sorted(data_dir.glob("*.yml"))
    ]


def scenario_title(scenario_id: str) -> str:
    icon = "🧪" if scenario_id.startswith(CUSTOM_PREFIX) else "🚀"
    return f"{icon} Running [{scenario_id}] ..."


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
    )


def run_hyperfine(
    scenario: Scenario,
    settings: dict[str, Any],
    export_path: Path,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    cmd = [
        "hyperfine",
        f"--shell={scenario.shell}",
        "--style", "basic",
        "--metrics", "time_wall_clock",
        "--warmup", str(settings.get("warmup", DEFAULT_WARMUP)),
        "--min-runs", str(settings.get("min_runs", DEFAULT_MIN_RUNS)),
        "--export-json", str(export_path),
    ]
    if scenario.ignore_failure:
        cmd.append("--ignore-failure")
    for command in scenario.commands:
        cmd.extend(["-n", command.product, command.line])

    subprocess.run(cmd, env=env, check=True)
    with export_path.open(encoding="utf-8") as f:
        return json.load(f)["results"]


def parse_stats(result: dict[str, Any]) -> dict[str, float]:
    """return wall-clock stats in seconds for hyperfine 1.x and 2.x schemas"""
    return result.get("summary", {}).get("time_wall_clock", result)


def average_ms(stats_list: list[dict[str, float]], key: str) -> float:
    """average one stat across commands and convert seconds to ms"""
    return round(statistics.fmean(stats.get(key) or 0 for stats in stats_list) * 1000, 2)


@contextmanager
def log_group(title: str) -> Iterator[None]:
    """print title after blank line and fold output into group on github actions"""
    # single space survives log viewers that hide empty lines
    print(" ")
    if os.environ.get("GITHUB_ACTIONS") != "true":
        print(title)
        yield
        return
    print(f"::group::{title}")
    try:
        yield
    finally:
        print("::endgroup::")


def run_scenarios(
    scenarios_cfg: list[dict[str, Any]],
    settings: dict[str, Any],
    products: dict[str, Product],
    env: dict[str, str],
) -> list[Record]:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    host_os = f"{platform.system()}-{platform.machine()}"
    records = []

    with tempfile.TemporaryDirectory() as tmp_dir:
        for scenario_cfg in scenarios_cfg:
            scenario = build_scenario(scenario_cfg, products)
            if not scenario.commands:
                continue

            export_path = Path(tmp_dir) / f"hf_{scenario.id.replace('/', '_')}.json"
            with log_group(scenario_title(scenario.id)):
                results = run_hyperfine(scenario, settings, export_path, env)

            stats_by_product = defaultdict(list)
            # hyperfine keeps results in same order as commands
            for command, result in zip(scenario.commands, results, strict=True):
                stats_by_product[command.product].append(parse_stats(result))

            for product, stats_list in stats_by_product.items():
                records.append(Record(
                    timestamp=timestamp,
                    host_os=host_os,
                    scenario=scenario.id,
                    product=product,
                    cli_version=products[product].version,
                    mean_ms=average_ms(stats_list, "mean"),
                    stddev_ms=average_ms(stats_list, "stddev"),
                    min_ms=average_ms(stats_list, "min"),
                    max_ms=average_ms(stats_list, "max"),
                ))
    return records


def append_csv(records: list[Record], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.is_file()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[field.name for field in fields(Record)])
        if write_header:
            writer.writeheader()
        writer.writerows(asdict(record) for record in records)


def main() -> None:
    # windows console defaults to legacy codepage which cannot print emoji
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    config = load_yaml(CONFIG_PATH)
    env = build_env(config)

    products = discover_products(config["products"], env)
    if not products:
        raise SystemExit("❌ No installed products found, abort.")

    settings = config.get("settings") or {}
    scenarios_cfg = load_scenarios(DATA_DIR) + load_scenarios(CUSTOM_DIR, CUSTOM_PREFIX)
    records = run_scenarios(scenarios_cfg, settings, products, env)
    if not records:
        raise SystemExit("❌ No benchmark results collected.")

    append_csv(records, CSV_PATH)
    print(f"\n✅ Benchmark completed! Appended {len(records)} rows to {CSV_PATH}")


if __name__ == "__main__":
    main()
