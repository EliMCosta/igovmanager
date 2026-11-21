"""Typography in the design-system sources uses the token scale, so sizes, weights and spacing stop drifting."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("frontend/components.css", "frontend/layouts.css")
DECLARATION = re.compile(
    r"(?<![-\w])(font-size|font-weight|line-height|letter-spacing)\s*:\s*([^;}]+?)(?=\s*[;}])"
)
KEYWORDS = {"inherit", "normal", "0"}
CSS_DIRS = ("frontend", "static/css")
RUNTIME_JS_TOKENS = {"--gov-topbar-height", "--gov-topbar-occlusion"}
THEME_INVARIANT_PREFIXES = ("--dashboard-", "--topology-")
COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
TOKEN_DEF_RE = re.compile(r"(--[\w-]+)\s*:\s*([^;]+);")
GOV_VAR_RE = re.compile(r"var\(\s*(--gov-[\w-]+)")


def _strip_comments(text: str) -> str:
    return COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), text)


def _allowed(value: str) -> bool:
    value = value.replace("!important", "").strip()
    if value in KEYWORDS or re.fullmatch(r"var\(--gov-[\w-]+\)", value):
        return True
    # A responsive size may scale with the viewport between two tokens.
    inner = re.sub(r"var\(--gov-[\w-]+\)", "", value)
    return value.startswith("clamp(") and not re.search(r"\d(?:\.\d+)?(?:rem|em|px)", inner)


def _parse_tokens() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    tokens_text = _strip_comments((ROOT / "frontend/tokens.css").read_text(encoding="utf-8"))
    root_match = re.search(r":root\s*\{(.*?)\n\}", tokens_text, re.DOTALL)
    dark_match = re.search(r":root\[data-theme=dark\]\s*\{(.*?)\}", tokens_text, re.DOTALL)
    assert root_match and dark_match
    root_defs = dict(TOKEN_DEF_RE.findall(root_match.group(1)))
    dark_defs = dict(TOKEN_DEF_RE.findall(dark_match.group(1)))
    semantic_part = root_match.group(1).split("color-scheme: light;", 1)[1]
    semantic_defs = dict(TOKEN_DEF_RE.findall(semantic_part))
    return root_defs, dark_defs, semantic_defs


def test_typography_declarations_use_tokens():
    offenders = []
    for source in SOURCES:
        text = (ROOT / source).read_text(encoding="utf-8")
        for match in DECLARATION.finditer(text):
            if not _allowed(match.group(2)):
                line = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{source}:{line} {match.group(1)}: {match.group(2).strip()}")
    assert offenders == []


def test_all_gov_tokens_exist_in_tokens_css():
    root_defs, dark_defs, _ = _parse_tokens()
    defined = set(root_defs) | set(dark_defs)
    app_js = (ROOT / "static/js/app.js").read_text(encoding="utf-8")
    for token in RUNTIME_JS_TOKENS:
        assert f'"{token}"' in app_js, f"Runtime token {token} no longer set in static/js/app.js"
    allowed = defined | RUNTIME_JS_TOKENS

    missing = []
    css_paths = sorted(p for rel in CSS_DIRS for p in (ROOT / rel).glob("*.css"))
    for path in css_paths:
        text = _strip_comments(path.read_text(encoding="utf-8"))
        rel_path = path.relative_to(ROOT).as_posix()
        for match in GOV_VAR_RE.finditer(text):
            token = match.group(1)
            if token not in allowed:
                line = text.count("\n", 0, match.start()) + 1
                missing.append(f"{rel_path}:{line} {token}")
    assert missing == []


def test_dark_theme_tokens_match_light_root():
    root_defs, dark_defs, semantic_defs = _parse_tokens()
    extra_dark = sorted(set(dark_defs) - set(root_defs))
    assert extra_dark == []

    missing_dark = []
    for token, value in semantic_defs.items():
        if token in dark_defs or token.startswith(THEME_INVARIANT_PREFIXES):
            continue
        ref = re.fullmatch(r"var\(\s*(--[\w-]+)\s*\)", value)
        if ref and ref.group(1) in dark_defs:
            continue
        missing_dark.append(f"{token}: {value}")
    assert missing_dark == []
