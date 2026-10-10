"""Typography in the design-system sources uses the token scale, so sizes, weights and spacing stop drifting."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("frontend/components.css", "frontend/layouts.css")
DECLARATION = re.compile(
    r"(?<![-\w])(font-size|font-weight|line-height|letter-spacing)\s*:\s*([^;}]+?)(?=\s*[;}])"
)
KEYWORDS = {"inherit", "normal", "0"}


def _allowed(value: str) -> bool:
    value = value.replace("!important", "").strip()
    if value in KEYWORDS or re.fullmatch(r"var\(--gov-[\w-]+\)", value):
        return True
    # A responsive size may scale with the viewport between two tokens.
    inner = re.sub(r"var\(--gov-[\w-]+\)", "", value)
    return value.startswith("clamp(") and not re.search(r"\d(?:\.\d+)?(?:rem|em|px)", inner)


def test_typography_declarations_use_tokens():
    offenders = []
    for source in SOURCES:
        text = (ROOT / source).read_text(encoding="utf-8")
        for match in DECLARATION.finditer(text):
            if not _allowed(match.group(2)):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{source}:{line} {match.group(1)}: {match.group(2).strip()}")
    assert offenders == []
