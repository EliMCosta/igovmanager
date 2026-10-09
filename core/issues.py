class Issue(str):
    """A validation message that knows where the user can fix it.

    Behaves exactly like a plain ``str`` (equality, ``in``, concatenation,
    ``ValidationError(list_of_issues)``) so it drops into code that already
    handles message strings, while carrying optional routing hints.
    """

    # Set when the reader decides this item: it is linked even where the rest of the block is not.
    linked = False

    def __new__(cls, message, *, section=None, anchor=None, url=None):
        self = super().__new__(cls, str(message))
        self.section = section
        self.anchor = anchor
        self.url = url
        return self
