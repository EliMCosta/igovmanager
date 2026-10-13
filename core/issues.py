from django.utils.functional import Promise


class Issue(str):
    """A validation message that knows where the user can fix it.

    Behaves exactly like a plain ``str`` (equality, ``in``, concatenation,
    ``ValidationError(list_of_issues)``) so it drops into code that already
    handles message strings, while carrying optional routing hints.
    """

    # Set when the reader decides this item: it is linked even where the rest of the block is not.
    linked = False
    # Set on the "ask a planning manager" entry: the coverage request is offered only beside it.
    asks = False
    # The words of the message that carry its link, when not all of them do (R10-PLAN-03).
    link_text = ""

    def __new__(cls, message, *, section=None, anchor=None, url=None):
        self = super().__new__(cls, str(message))
        # The lazy text it was made from, so a stored copy can be read in another language later.
        self.lazy = message if isinstance(message, Promise) else None
        self.section = section
        self.anchor = anchor
        self.url = url
        return self

    @property
    def link_parts(self):
        """``(before, linked, after)``: only ``link_text`` is the link when the message holds it."""
        before, linked, after = self.partition(self.link_text) if self.link_text else ("", "", "")
        return (before, linked, after) if linked else ("", str(self), "")
