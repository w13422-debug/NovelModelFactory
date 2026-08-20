from __future__ import annotations

import argparse
import json
from pathlib import Path

from model_factory.mf0.selection import validate_selection_generation


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate a frozen MF-0 selection generation")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--receipt", type=Path)
    arguments = parser.parse_args()
    receipt = validate_selection_generation(arguments.manifest)
    rendered = json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
    if arguments.receipt is not None:
        arguments.receipt.parent.mkdir(parents=True, exist_ok=True)
        temporary = arguments.receipt.with_suffix(arguments.receipt.suffix + ".partial")
        temporary.write_text(rendered, encoding="utf-8")
        temporary.replace(arguments.receipt)
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
