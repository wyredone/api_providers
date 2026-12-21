"""Live check: one real request per saved profile, using the keys already saved in the OS credential store.

Windows, from the repository folder (after launch.bat has created .venv):
    .venv\\Scripts\\python.exe tools\\live_check.py              model list only (free)
    .venv\\Scripts\\python.exe tools\\live_check.py --generate   also one tiny chat request per profile
    .venv\\Scripts\\python.exe tools\\live_check.py --generate --profile "My OpenRouter"

--generate sends one short paid request (up to 32 output tokens) to each checked profile.
Keys are never printed or written. Results are saved to live_check_results.json for the audit.
"""
import argparse
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def ensure_package():
    """Import api_providers; if missing, try installing this checkout with pip, then fall back to src/."""
    try:
        import api_providers  # noqa: F401
        return
    except ImportError:
        pass
    try:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-e", str(ROOT)])
    except (subprocess.CalledProcessError, OSError) as exc:
        print("warning: could not install api_providers (%s); trying src/ directly." % exc)
        sys.path.insert(0, str(ROOT / "src"))
    import api_providers  # noqa: F401


def check_profile(client, name, config, generate, model_override):
    row = {"profile": name, "provider": config["provider"], "base_url": config["base_url"],
           "has_key": config.get("has_key", False), "models": None, "model_count": None,
           "generate": None, "model": None, "reply": None, "usage": None, "error": None}
    from api_providers import AIError
    started = time.monotonic()
    try:
        models = client.list_models(name)
        row["models"], row["model_count"] = "PASS", len(models)
    except AIError as exc:
        row["models"], row["error"] = "FAIL", str(exc)
    row["models_ms"] = round((time.monotonic() - started) * 1000)
    if not generate:
        return row
    model = model_override or config.get("model", "")
    row["model"] = model
    if not model:
        row["generate"] = "SKIPPED"
        row["error"] = row["error"] or "No model saved for this profile; save one or pass --model."
        return row
    started = time.monotonic()
    try:
        result = client.generate("Reply with the single word OK.", profile=name, model=model,
                                 max_tokens=32, context_limit=None)
        row["generate"] = "PASS" if result.text.strip() else "FAIL"
        row["reply"] = result.text.strip()[:80]
        row["usage"] = result.usage
        if not result.text.strip():
            row["error"] = "Empty reply."
    except AIError as exc:
        row["generate"], row["error"] = "FAIL", str(exc)
    row["generate_ms"] = round((time.monotonic() - started) * 1000)
    return row


def main(argv=None):
    parser = argparse.ArgumentParser(description="One real request per saved api_providers profile.")
    parser.add_argument("--generate", action="store_true", help="also send one tiny paid chat request per profile")
    parser.add_argument("--profile", action="append", help="check only this profile (repeatable)")
    parser.add_argument("--model", help="model ID to use instead of each profile's saved model")
    parser.add_argument("--out", default="live_check_results.json", help="where to save results (JSON)")
    args = parser.parse_args(argv)

    ensure_package()
    from api_providers import AIClient, AIError, __version__

    client = AIClient("live-check", timeout=60)
    try:
        profiles = client.store.list_profiles()
    except AIError as exc:
        print("error: " + str(exc))
        return 2
    names = args.profile or sorted(profiles)
    missing = [n for n in names if n not in profiles]
    if missing:
        print("error: no saved profile named: " + ", ".join(missing))
        return 2
    if not names:
        print("No saved profiles. Run launch.bat, save a profile with its key, then run this again.")
        return 2
    if args.generate:
        print("Sending one short request to each of %d profile(s); each may be billed a fraction of a cent." % len(names))

    rows = []
    for name in names:
        row = check_profile(client, name, profiles[name], args.generate, args.model)
        rows.append(row)
        line = "%-24s %-14s models:%-5s" % (name[:24], row["provider"][:14], row["models"])
        if args.generate:
            line += " generate:%-7s" % row["generate"]
        if row["error"]:
            line += "  " + row["error"]
        print(line)

    report = {"checked_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
              "api_providers_version": __version__, "python": sys.version.split()[0],
              "platform": sys.platform, "generate": args.generate, "results": rows}
    Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Saved %s (no keys in it)." % args.out)
    failed = [r for r in rows if r["models"] == "FAIL" or r["generate"] == "FAIL"]
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
