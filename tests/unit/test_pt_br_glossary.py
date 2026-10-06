import re
from pathlib import Path

from babel.messages.pofile import read_po

# European Portuguese spellings that read as foreign to Brazilian users, and machine-translation
# false friends ("hash" as the drug).
EUROPEAN_PORTUGUESE = re.compile(
    r"utilizador|registad|\b(des|in)?activ|\bactua(l|is|liz)|governaç|ligaç|\bpartilh|\bcontrolos?\b"
    r"|ficheiro|ecrã|\bequipas?\b|projecto|\bacç|\bfacto\b|planeament|haxixe",
    re.IGNORECASE,
)
PLACEHOLDER = re.compile(r"%\([^)]*\)[a-z]|\{[^}]*\}")


def test_pt_br_catalog_uses_brazilian_portuguese():
    with Path("locale/pt_BR/LC_MESSAGES/django.po").open("rb") as source:
        catalog = read_po(source, abort_invalid=True)
    offenders = []
    for message in catalog:
        forms = message.string if isinstance(message.string, tuple | list) else [message.string]
        for text in forms:
            if text and EUROPEAN_PORTUGUESE.search(PLACEHOLDER.sub("", text)):
                offenders.append((message.id, text))
    assert not offenders
