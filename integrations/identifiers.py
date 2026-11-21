"""Database expressions shared by GLPI identity indexes and their lookups."""

from django.db import models


class ExternalNumber(models.Func):
    """Strip exactly the padding accepted by Python's str.strip() from a GLPI number."""

    arity = 1
    output_field = models.CharField()
    # The fixed trim alphabet is part of the SQL expression. SQLite only uses an
    # expression index when the query uses the same expression (including literals).
    whitespace = (
        "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
        + "".join(chr(code) for code in range(0x2000, 0x200B))
        + "\u2028\u2029\u202f\u205f\u3000"
    )

    def __init__(self, field="external_id", *, after_type=False):
        super().__init__(field)
        self.after_type = after_type

    def as_sql(self, compiler, connection, **extra_context):
        postgres = connection.vendor == "postgresql"
        value = "%(expressions)s"
        trim = "BTRIM" if postgres else "TRIM"
        template = f"{trim}({value}, '{self.whitespace}')"
        if self.after_type:
            # Keep the case-sensitive item type and normalize only the suffix after the colon.
            position = "STRPOS" if postgres else "INSTR"
            colon = f"{position}({value}, ':')"
            suffix = f"SUBSTR({value}, {colon} + 1)"
            template = f"(SUBSTR({value}, 1, {colon}) || {trim}({suffix}, '{self.whitespace}'))"
        return super().as_sql(compiler, connection, template=template, **extra_context)
