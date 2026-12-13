"""Development tool: convert the official KATOTTG codifier (XLSX) into the snapshot the server loads.

    python -m tools.places.convert_codifier <kodifikator.xlsx> <out.csv.gz>

Prints the sha256 of both files and the number of rows per category, to be written into data/places/SOURCES.md. Needs
openpyxl (requirements-dev.txt); never runs on a server. The XLSX is untrusted input: it is read as data only.
"""
import argparse
import sys
from collections import Counter
from pathlib import Path
from typing import List, Optional

from tools.places.codifier_xlsx import file_sha256, read_codifier_xlsx, write_codifier_csv


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Convert the official codifier XLSX to the normalised snapshot")
    parser.add_argument("xlsx", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    rows = read_codifier_xlsx(args.xlsx)
    write_codifier_csv(rows, args.output)
    print(f"source {args.xlsx.name} sha256 {file_sha256(args.xlsx)}")
    print(f"snapshot {args.output.name} sha256 {file_sha256(args.output)}")
    counts = Counter(row.category.value for row in rows)
    print(f"rows {len(rows)}: " + ", ".join(f"{category} {number}" for category, number in sorted(counts.items())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
