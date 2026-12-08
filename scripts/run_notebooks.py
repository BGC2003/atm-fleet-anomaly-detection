"""Execute the notebooks top to bottom (after build.py), so they can't go stale.

    python scripts/run_notebooks.py           # execute and save the outputs in place
    python scripts/run_notebooks.py --check   # execute without saving: fails if any cell errors (CI)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import nbformat
from nbclient import NotebookClient

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="don't write the executed notebooks back")
    args = ap.parse_args()
    for path in sorted((ROOT / "notebooks").glob("*.ipynb")):
        nb = nbformat.read(path, as_version=4)
        NotebookClient(nb, timeout=600, kernel_name="python3",
                       resources={"metadata": {"path": str(path.parent)}}).execute()
        if not args.check:
            nbformat.write(nb, path)
        print(f"ok  {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
