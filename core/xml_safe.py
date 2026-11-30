"""Hardened libxml2 (lxml) XML parsing helpers rejecting DTDs, XXE, and entity expansion."""

from __future__ import annotations

import re

from lxml import etree

_FORBIDDEN_XML_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


class UnsafeXMLError(ValueError):
    """Raised when XML contains forbidden DTD or entity declarations."""


XMLParseError = (etree.XMLSyntaxError, UnsafeXMLError, ValueError)


def safe_xml_fromstring(
    xml: str | bytes,
    *,
    remove_comments: bool = False,
    remove_pis: bool = False,
):
    """Parse XML with hardened lxml parser: no DTD, no external entities, no network, no huge trees."""
    is_str = isinstance(xml, str)
    raw = xml.encode("utf-8") if is_str else bytes(xml)
    # Strip NUL bytes for the fast pre-scan so UTF-16/UTF-32 DOCTYPE/ENTITY declarations are caught.
    probe = raw if b"\x00" not in raw else raw.replace(b"\x00", b"")
    if _FORBIDDEN_XML_RE.search(probe):
        raise UnsafeXMLError("XML DTD and entity declarations are forbidden.")
    parser = etree.XMLParser(
        encoding="utf-8" if is_str else None,
        resolve_entities=False,
        no_network=True,
        load_dtd=False,
        dtd_validation=False,
        huge_tree=False,
        collect_ids=False,
        remove_comments=remove_comments,
        remove_pis=remove_pis,
    )
    root = etree.fromstring(raw, parser=parser)
    docinfo = root.getroottree().docinfo
    if docinfo.doctype or docinfo.internalDTD is not None or docinfo.externalDTD is not None:
        raise UnsafeXMLError("XML DTD and entity declarations are forbidden.")
    for _ in root.iter(etree.Entity):
        raise UnsafeXMLError("XML entity references are forbidden.")
    return root
