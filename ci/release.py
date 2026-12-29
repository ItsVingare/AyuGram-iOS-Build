"""Standalone build. The runner never receives Telegram or Apple credentials."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use Tools/unsigned.py for a local build.")
    for name in ("TELEGRAM_API_ID", "TELEGRAM_API_HASH", "APP_TEAM_ID", "APP_BUNDLE_ID"):
        os.environ.pop(name, None)
    temp = Path(os.environ["RUNNER_TEMP"])
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    tree = temp / "AyuGram-iOS"
    template = tree / "build-system/template_minimal_development_configuration.json"
    config = json.loads(template.read_text(encoding="utf-8"))
    config.update(
        api_id="0", api_hash="", bundle_id="org.ayugram.client", team_id="AYULOCAL00",
        is_internal_build="false", is_appstore_build="false", app_specific_url_scheme="ayuclient",
        enable_icloud=False, enable_siri=False,
    )
    with tempfile.NamedTemporaryFile(mode="w", dir=temp, suffix=".json", encoding="utf-8") as file:
        json.dump(config, file)
        file.flush()
        command = [
            sys.executable, "-B", str(workspace / "Tools/unsigned.py"), "build",
            "--repo", str(tree), "--patch", str(workspace / "AyuGram-iOS.patch"),
            "--config", file.name, "--number", str(11 + int(os.environ["GITHUB_RUN_NUMBER"])),
            "--output", str(temp / "AyuGram-unsigned.ipa"),
        ]
        raise SystemExit(subprocess.run(command).returncode)


if __name__ == "__main__":
    main()
