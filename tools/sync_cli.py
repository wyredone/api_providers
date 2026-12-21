"""Keep the standalone CLI's copies in step with the package (single source: src/api_providers).

The CLI in cli/ runs on its own with only the Python standard library, so it carries these copies:
  cli/pricing.py      byte-for-byte copy of src/api_providers/pricing.py
  cli/categories.py   byte-for-byte copy of src/api_providers/categories.py
  cli/providers.json  provider list built from src/api_providers/providers.py (same rules as `aip.py refresh`)

    python tools/sync_cli.py           check only; exit 1 and list what is out of date
    python tools/sync_cli.py --write   copy pricing.py and categories.py and rebuild the provider lists

Edit the package, never the copies. The test suite runs the check, so CI fails when they drift.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "api_providers"
CLI = ROOT / "cli"
COPIES = ("pricing.py", "categories.py")  # standard-library modules the CLI carries unchanged


def _load_aip():
    sys.path.insert(0, str(CLI))  # aip.py imports its pricing.py from its own folder
    try:
        spec = importlib.util.spec_from_file_location("aip_sync", CLI / "aip.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(CLI))


def expected_providers():
    return _load_aip().defs_from_source((SRC / "providers.py").read_text(encoding="utf-8"))


def problems():
    found = []
    for name in COPIES:
        copy = CLI / name
        if not copy.is_file() or copy.read_bytes() != (SRC / name).read_bytes():
            found.append("cli/%s differs from src/api_providers/%s" % (name, name))
    want = expected_providers()
    for name in ("providers.json", "providers.lastgood.json"):
        try:
            have = json.loads((CLI / name).read_text(encoding="utf-8"))["providers"]
        except (OSError, ValueError, KeyError) as exc:
            found.append("cli/%s unreadable: %s" % (name, exc))
            continue
        if have != want:
            found.append("cli/%s provider list differs from src/api_providers/providers.py" % name)
    return found


def write():
    for name in COPIES:
        (CLI / name).write_bytes((SRC / name).read_bytes())
    want = expected_providers()
    for name in ("providers.json", "providers.lastgood.json"):
        path = CLI / name
        data = json.loads(path.read_text(encoding="utf-8"))
        data["providers"] = want
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="update the CLI copies from the package")
    args = parser.parse_args(argv)
    if args.write:
        write()
    issues = problems()
    for issue in issues:
        print("out of date: " + issue)
    if not issues:
        print("cli/ copies match the package.")
    return 1 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
