from __future__ import annotations

import csv
import json
import os
import platform
import statistics
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cliff.scenarios import Product, Scenario, build_scenario

DEFAULT_WARMUP = 3
DEFAULT_MIN_RUNS = 10
# drop page cache before every timed run and needs linux with passwordless sudo
COLD_PREPARE = "sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'"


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


def run_hyperfine(
    scenario: Scenario,
    settings: dict[str, Any],
    export_path: Path,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    warmup = 0 if scenario.cold else settings.get("warmup", DEFAULT_WARMUP)
    cmd = [
        "hyperfine",
        f"--shell={scenario.shell}",
        "--style", "basic",
        "--metrics", "time_wall_clock",
        "--warmup", str(warmup),
        "--min-runs", str(settings.get("min_runs", DEFAULT_MIN_RUNS)),
        "--export-json", str(export_path),
    ]
    if scenario.ignore_failure:
        cmd.append("--ignore-failure")
    if scenario.cold:
        cmd.extend(["--prepare", COLD_PREPARE])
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


def build_records(
    scenario: Scenario,
    results: list[dict[str, Any]],
    products: dict[str, Product],
    timestamp: str,
    host_os: str,
) -> list[Record]:
    """merge results of each product into one record"""
    stats_by_product = defaultdict(list)
    # hyperfine keeps results in same order as commands
    for command, result in zip(scenario.commands, results, strict=True):
        stats_by_product[command.product].append(parse_stats(result))

    return [
        Record(
            timestamp=timestamp,
            host_os=host_os,
            scenario=scenario.id,
            product=product,
            cli_version=products[product].version,
            mean_ms=average_ms(stats_list, "mean"),
            stddev_ms=average_ms(stats_list, "stddev"),
            min_ms=average_ms(stats_list, "min"),
            max_ms=average_ms(stats_list, "max"),
        )
        for product, stats_list in stats_by_product.items()
    ]


@contextmanager
def log_group(title: str) -> Iterator[None]:
    """print title and fold output into group on github actions"""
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

            export_path = Path(tmp_dir) / f"hf_{scenario.id}.json"
            icon = "🧪" if scenario.custom else "🚀"
            with log_group(f"{icon} Running [{scenario.id}] ..."):
                results = run_hyperfine(scenario, settings, export_path, env)

            records.extend(build_records(scenario, results, products, timestamp, host_os))
    return records


def append_csv(records: list[Record], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.is_file()
    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=[field.name for field in fields(Record)])
        if write_header:
            writer.writeheader()
        writer.writerows(asdict(record) for record in records)
