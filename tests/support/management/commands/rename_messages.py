"""Dev-only tool: rename translation msgids across catalogs and source literals.

TSV rows: old<TAB>new[<TAB>pt[<TAB>es[<TAB>glob]]]. Blank lines and lines
starting with '#' are ignored. See docs/architecture/glossary.md for the full
workflow: run this, then makemessages --no-obsolete, review the es fuzzies
introduced below, then compilemessages.
"""
import fnmatch
import re
from pathlib import Path

from babel.messages.pofile import read_po, write_po
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

LANGS = ("pt_BR", "es")
CALLS = r"gettext_lazy|gettext_noop|gettext|pgettext_lazy|pgettext|ngettext_lazy|ngettext|_"
ANY_STR = r'(?:"[^"]*"|\'[^\']*\')'
LABEL_KEYWORDS = ("verbose_name_plural", "verbose_name", "help_text")
PY_SKIP = {".venv", "node_modules", "tests", "migrations"}
TPL_SKIP = {".venv", "node_modules", "tests"}
BLOCKTRANS_RE = re.compile(r"\{%\s*blocktrans(?:late)?\b.*?%\}(.*?)\{%\s*endblocktrans(?:late)?\s*%\}", re.S)


def _esc(text, quote):
    return text.replace("\\", "\\\\").replace(quote, "\\" + quote)


def _rules(old, new, prefix, suffix=""):
    """(pattern, replacement) pairs matching `old` right after `prefix` and before `suffix`, both quote styles."""
    out = []
    for q in ('"', "'"):
        old_q, new_q = f"{q}{_esc(old, q)}{q}", f"{q}{_esc(new, q)}{q}"
        pattern = re.compile(f"({prefix})" + re.escape(old_q) + f"({suffix})")
        out.append((pattern, new_q))
    return out


def code_rules(old, new):
    """Rewrite rules for the message argument of gettext-family calls (.py and .js)."""
    return [
        *_rules(old, new, rf"\b(?:{CALLS})\(\s*", r"\s*\)"),
        *_rules(old, new, rf"\b(?:pgettext_lazy|pgettext)\(\s*{ANY_STR}\s*,\s*", r"\s*\)"),
        *_rules(old, new, r"\b(?:ngettext_lazy|ngettext)\(\s*", r"\s*,"),
        *_rules(old, new, rf"\b(?:ngettext_lazy|ngettext)\(\s*{ANY_STR}\s*,\s*", r"\s*,"),
    ]


def template_rules(old, new):
    return _rules(old, new, r"\{%\s*trans(?:late)?\s+")


def _apply(text, rules):
    changed = False
    for pattern, new_q in rules:
        text, count = pattern.subn(lambda m, new_q=new_q: m.group(1) + new_q + m.group(2), text)
        changed = changed or bool(count)
    return text, changed


def _label_split(text, rules):
    """Like _apply, but skip (and report the line of) hits that look like a model/field label."""
    lines = []

    def guarded(new_q):
        def repl(match):
            window = text[max(0, match.start() - 80) : match.start()]
            if any(keyword in window for keyword in LABEL_KEYWORDS):
                lines.append(text.count("\n", 0, match.start()) + 1)
                return match.group(0)
            return match.group(1) + new_q + match.group(2)

        return repl

    for pattern, new_q in rules:
        text = pattern.sub(guarded(new_q), text)
    return text, lines


def _walk(root, start, suffix, skip):
    if not start.is_dir():
        return
    for path in start.rglob(f"*{suffix}"):
        rel = path.relative_to(root)
        if not any(part in skip for part in rel.parts):
            yield path, rel


class Command(BaseCommand):
    help = "Rename a translation msgid across the pt_BR/es catalogs and rewrite matching source literals."

    def add_arguments(self, parser):
        parser.add_argument("tsv_path", type=Path)
        parser.add_argument("--root", type=Path, default=None)

    def handle(self, *args, **options):
        root = Path(options["root"]) if options["root"] is not None else Path(settings.BASE_DIR)
        rows = self._read_rows(options["tsv_path"])
        catalogs = {}
        for lang in LANGS:
            path = root / "locale" / lang / "LC_MESSAGES" / "django.po"
            with path.open("rb") as source:
                catalogs[lang] = (path, read_po(source, abort_invalid=True))

        errors = self._validate(rows, catalogs)
        if errors:
            raise CommandError("Invalid rename rows:\n" + "\n".join(errors))

        py_files = list(_walk(root, root, ".py", PY_SKIP))
        js_files = list(_walk(root, root / "static" / "js", ".js", {"vendor"}))
        tpl_files = [(p, r) for p, r in _walk(root, root, ".html", TPL_SKIP) if "templates" in r.parts]
        test_files = list(_walk(root, root / "tests", ".py", set()))

        for old, new, pt, es, glob in rows:
            self._apply_catalog_row(catalogs, old, new, pt, es)
            keep = (lambda rel, glob=glob: fnmatch.fnmatch(rel.as_posix(), glob)) if glob else (lambda rel: True)
            rewritten, report = set(), {"tests": [], "labels": [], "blocktranslate": []}
            if old != new:
                for path, rel in py_files:
                    if not keep(rel):
                        continue
                    text = path.read_text(encoding="utf-8")
                    if path.name == "models.py":
                        new_text, label_lines = _label_split(text, code_rules(old, new))
                        report["labels"] += [f"{rel}:{n}" for n in label_lines]
                    else:
                        new_text, _ = _apply(text, code_rules(old, new))
                    if new_text != text:
                        path.write_text(new_text, encoding="utf-8")
                        rewritten.add(rel)
                for path, rel in js_files:
                    if not keep(rel):
                        continue
                    text = path.read_text(encoding="utf-8")
                    new_text, changed = _apply(text, code_rules(old, new))
                    if changed:
                        path.write_text(new_text, encoding="utf-8")
                        rewritten.add(rel)
                for path, rel in tpl_files:
                    if not keep(rel):
                        continue
                    text = path.read_text(encoding="utf-8")
                    if any(old in body for body in BLOCKTRANS_RE.findall(text)):
                        report["blocktranslate"].append(str(rel))
                    new_text, changed = _apply(text, template_rules(old, new))
                    if changed:
                        path.write_text(new_text, encoding="utf-8")
                        rewritten.add(rel)
                for path, rel in test_files:
                    if not keep(rel):
                        continue
                    text = path.read_text(encoding="utf-8")
                    for q in ('"', "'"):
                        needle = f"{q}{_esc(old, q)}{q}"
                        for m in re.finditer(re.escape(needle), text):
                            report["tests"].append(f"{rel}:{text.count('\n', 0, m.start()) + 1}")
            self._report(old, new, rewritten, report)

        for path, catalog in catalogs.values():
            with path.open("wb") as target:
                write_po(target, catalog, include_previous=True, no_location=False)

    def _read_rows(self, tsv_path):
        rows = []
        for line in Path(tsv_path).read_text(encoding="utf-8").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            cells = [cell.strip() for cell in line.split("\t")]
            cells += [""] * (5 - len(cells))
            rows.append(tuple(cells[:5]))
        return rows

    def _validate(self, rows, catalogs):
        pt_ids = {m.id for m in catalogs["pt_BR"][1] if m.id}
        es_ids = {m.id for m in catalogs["es"][1] if m.id}
        pending, errors = set(), []
        for old, new, *_rest in rows:
            if not old or not new:
                errors.append(f"{old!r} -> {new!r}: both old and new are required")
            elif old not in pt_ids or old not in es_ids:
                errors.append(f"{old!r}: not found as a msgid in both catalogs")
            elif old != new and (new in pt_ids or new in es_ids or new in pending):
                errors.append(f"{old!r} -> {new!r}: {new!r} already exists as a msgid")
            elif old != new:
                pending.add(new)
        return errors

    def _apply_catalog_row(self, catalogs, old, new, pt, es):
        overrides = {"pt_BR": pt, "es": es}
        for lang, (_path, catalog) in catalogs.items():
            source = catalog.get(old)
            if old == new:
                target = source
            else:
                target = catalog.add(
                    new,
                    string=source.string,
                    locations=source.locations,
                    flags=set(source.flags),
                    auto_comments=source.auto_comments,
                )
            override = overrides[lang]
            if override:
                target.string = override
                target.flags.discard("fuzzy")
            elif old != new and lang == "es":
                target.flags.add("fuzzy")

    def _report(self, old, new, rewritten, report):
        self.stdout.write(f"{old!r} -> {new!r}: {len(rewritten)} file(s) rewritten, catalogs updated")
        for label, key in (("tests", "tests"), ("model labels", "labels"), ("blocktranslate", "blocktranslate")):
            for hit in report[key]:
                self.stdout.write(f"  needs manual review ({label}): {hit}")
