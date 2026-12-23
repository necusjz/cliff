from __future__ import annotations

import sys
from pathlib import Path

from cliff.runner import append_csv, run_scenarios
from cliff.scenarios import (
    add_cold_variants,
    build_env,
    discover_products,
    load_scenarios,
    load_yaml,
)

PACKAGE_DIR = Path(__file__).resolve().parent
# scenarios and data live in repo so package must be installed editable
ROOT_DIR = PACKAGE_DIR.parents[1]
CONFIG_PATH = PACKAGE_DIR / "_config.yml"
DATA_DIR = ROOT_DIR / "data"
CUSTOM_DIR = DATA_DIR / "custom"
CSV_PATH = DATA_DIR / "benchmark_result.csv"


def main() -> None:
    # windows console defaults to legacy codepage which cannot print emoji
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    config = load_yaml(CONFIG_PATH)
    env = build_env(config)

    products = discover_products(config["products"], env)
    if not products:
        raise SystemExit("❌ No installed products found, abort.")
    # single space survives log viewers that hide empty lines
    print(" ")

    settings = config.get("settings") or {}
    scenarios_cfg = load_scenarios(DATA_DIR) + load_scenarios(CUSTOM_DIR, custom=True)
    records = run_scenarios(add_cold_variants(scenarios_cfg), settings, products, env)
    if not records:
        raise SystemExit("❌ No benchmark results collected.")

    append_csv(records, CSV_PATH)
    print(f"\n✅ Benchmark completed! Appended {len(records)} rows to {CSV_PATH}")


if __name__ == "__main__":
    main()
