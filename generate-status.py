#!/usr/bin/env python3

import json
from datetime import datetime, timezone
from pathlib import Path


def main():
    api_dir = Path(__file__).resolve().parent / "web" / "api"
    api_dir.mkdir(parents=True, exist_ok=True)

    output = api_dir / "status.json"
    payload = {"updated": datetime.now(timezone.utc).isoformat()}

    with output.open("w", encoding="utf-8") as file:
        json.dump(payload, file, indent=2)
        file.write("\n")


if __name__ == "__main__":
    main()
