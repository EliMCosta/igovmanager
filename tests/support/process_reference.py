"""Flag implementation drift for manual BPMN review; never regenerate diagrams implicitly."""

import argparse
import ast
import hashlib
import json
from pathlib import Path

from governance import process_reference as reference

REPOSITORY = Path(__file__).resolve().parents[2]
REVIEWED = reference.ROOT / "reviewed_sources.json"


def source_digest(source):
    filename, _, symbol = source.partition("#")
    tree = ast.parse((REPOSITORY / filename).read_text(encoding="utf-8"))
    if symbol:
        matches = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == symbol
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected one implementation symbol: {source}")
        tree = matches[0]
    return hashlib.sha256(ast.dump(tree, include_attributes=False).encode()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record",
        nargs="+",
        required=True,
        metavar="PROCESS_KEY",
        help="Record sources only after comparing these processes with the implementation.",
    )
    args = parser.parse_args()
    selected = [reference.get(key) for key in args.record]
    if any(entry["level"] != "PROCESS" for entry in selected):
        parser.error("Select process keys, not categories, activities or tasks.")
    reviewed = json.loads(REVIEWED.read_text()) if REVIEWED.exists() else {}
    for entry in selected:
        reviewed[entry["key"]] = {source: source_digest(source) for source in entry["sources"]}
    reviewed = dict(sorted(reviewed.items()))
    REVIEWED.write_text(json.dumps(reviewed, indent=2) + "\n", encoding="utf-8")
