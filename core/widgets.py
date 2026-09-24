from dataclasses import dataclass

from django import forms


@dataclass(frozen=True)
class _PrivateFileLink:
    name: str
    url: str

    def __str__(self):
        return self.name


class PrivateFileInput(forms.ClearableFileInput):
    """Render existing files through an authorized view, never Storage.url()."""

    download_url = ""

    def get_context(self, name, value, attrs):
        value = _PrivateFileLink(str(value), self.download_url) if value and self.download_url else None
        return super().get_context(name, value, attrs)
