"""Savepoint-aware, connection-local batches for derived work (Django 5.2).

An intent belongs to the savepoint where it was registered. Django removes its
marker on rollback. The dispatcher belongs to their common transaction scope and
follows all markers, so it runs once with only the committed contributions. It contains
no business data itself and does nothing when all contributions rolled back.

The small adapter to ``run_on_commit`` is intentional: Django exposes no rollback
hook. Keep its (savepoints, callable, robust) contract covered by transaction tests.
Callbacks remain synchronous; this is neither a queue nor durable delivery.
"""

from django.db import transaction


class _Contribution:
    def __init__(self, batch, values):
        self.batch = batch
        self.values = set(values)

    def __call__(self):
        if not self.batch.ran:
            self.batch.committed.update(self.values)


class TransactionBatch:
    def __init__(self, callback, *, using=None):
        self.connection = transaction.get_connection(using)
        self.callback = callback
        self.committed = set()
        self.ran = False
        self.scope = None
        # A stable identity for Django's callback registry (bound methods aren't stable).
        self.run = self.finish

    @property
    def pending(self):
        return not self.ran and any(entry[1] is self.run for entry in self.connection.run_on_commit)

    def add(self, values, *, after_commit=True):
        if not self.connection.in_atomic_block:
            # Preserve Django's refusal of manual transaction management too.
            self.connection.on_commit(lambda: self.callback(set(values)))
            return
        scope = set(self.connection.savepoint_ids)
        self.scope = scope.copy() if self.scope is None else self.scope & scope
        for sids, callback, _robust in self.connection.run_on_commit:
            if isinstance(callback, _Contribution) and callback.batch is self and sids == scope:
                callback.values.update(values)
                break
        else:
            self.connection.on_commit(_Contribution(self, values))
        if after_commit:
            # Keep one dispatcher at the tail. A rollback can remove markers,
            # never turn an invalid contribution into a valid one.
            self.connection.run_on_commit[:] = [
                entry for entry in self.connection.run_on_commit if entry[1] is not self.run
            ]
            self.connection.run_on_commit.append((self.scope.copy(), self.run, False))

    def discard(self):
        self.connection.run_on_commit[:] = [
            entry
            for entry in self.connection.run_on_commit
            if entry[1] is not self.run
            and not (isinstance(entry[1], _Contribution) and entry[1].batch is self)
        ]
        self.ran = True

    def finish(self):
        if self.ran:
            return
        values = self.committed.copy()
        # Also supports an explicit flush before commit, and Django's callback
        # capture utility. Only markers still in the live registry are valid.
        for _sids, callback, _robust in self.connection.run_on_commit:
            if isinstance(callback, _Contribution) and callback.batch is self:
                values.update(callback.values)
        self.discard()
        if values:
            self.callback(values)
