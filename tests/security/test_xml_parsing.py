from io import BytesIO
from zipfile import ZipFile

import pytest
from django.core.exceptions import ValidationError

from compliance.services.evidence import _validate_passive_office


def test_office_rejects_utf16_entities_before_expansion():
    content = BytesIO()
    xml = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE doc [<!ENTITY secret "expanded">]><doc>&secret;</doc>'
    with ZipFile(content, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", xml.encode("utf-16"))
    with pytest.raises(ValidationError):
        _validate_passive_office(content.getvalue(), ".docx")
