"""Reference ``OutputRecorder`` (docs/INFERENCE.md section 5, unit INF.1).

Labelling is privacy authority, so it lives here and not in ``inference/``: callers inject an instance
into adapters, and adapters never compute or write a label themselves. Rules:

- every label parent must have a ``labels`` row with a class, else ``unlabelled_input`` (nothing stored);
- the output's class is the strictest parent class (``privacy.labels.derive``'s rule);
- an existing label is only ever raised (``index.record`` keeps a stricter class and ignores a weaker one);
- findings are the union of the existing row's and the parents'; ``derived_from`` keeps the existing
  ids and adds the parent ids; ``scanned_at`` stays NULL.
"""
from __future__ import annotations

import sqlite3
from typing import Sequence

from ..inference import InferenceRefused
from ..privacy.labels import LabelStore
from ..types import Label, RepoClass
from . import index

KIND = "worker-output"


class ArtifactOutputRecorder:
    """Checks label parents, stores output bytes and indexes them as ``worker-output``."""

    def __init__(self, conn: sqlite3.Connection, store) -> None:
        self.conn = conn
        self.store = store

    def _parents(self, label_inputs: Sequence[str]) -> list[Label]:
        if isinstance(label_inputs, str):
            raise TypeError("label_inputs is a sequence of label ids, not one string")
        ids = list(label_inputs)
        if not ids:
            raise InferenceRefused("unlabelled_input", "no label parents")
        labels = LabelStore(self.conn)
        parents = []
        for i in ids:
            parent = labels.get(i) if isinstance(i, str) else None
            if parent is None or parent.repo_class is None:
                raise InferenceRefused("unlabelled_input", "a label parent has no class")
            parents.append(parent)
        return parents

    @staticmethod
    def _strictest(parents: Sequence[Label]) -> RepoClass:
        return max((p.repo_class for p in parents), key=index.STRICTNESS.__getitem__)

    def check_parents(self, label_inputs: Sequence[str]) -> str:
        """The derived class of an output of these parents; call before any run, send or cache lookup."""
        return self._strictest(self._parents(label_inputs)).value

    def record_output(self, data: bytes, *, label_inputs: Sequence[str], origin: str) -> tuple[str, str]:
        """Store ``data``, index it ``worker-output`` and write its labels row; return ``(hash, class)``."""
        parents = self._parents(label_inputs)      # refused before a single byte is stored
        cls = self._strictest(parents)
        h = self.store.put(bytes(data))
        conn = self.conn
        nested = conn.in_transaction
        conn.execute("SAVEPOINT output_record" if nested else "BEGIN IMMEDIATE")
        try:
            row = index.record(conn, self.store, h, kind=KIND, label=cls, origin=origin)
            final = RepoClass(row["label"])
            labels = LabelStore(conn)
            lid = index.label_id(h)
            old = labels.get(lid)
            findings = set(old.restricted_findings if old else ())
            for p in parents:
                findings.update(p.restricted_findings)
            derived = list(old.derived_from if old else ())
            derived += [p.artefact_id for p in parents if p.artefact_id not in derived]
            labels.put(Label(lid, final, h, tuple(sorted(findings)), tuple(dict.fromkeys(derived))))
        except BaseException:
            if conn.in_transaction:
                if nested:
                    conn.execute("ROLLBACK TO output_record")
                    conn.execute("RELEASE output_record")
                else:
                    conn.execute("ROLLBACK")
            raise
        conn.execute("RELEASE output_record" if nested else "COMMIT")
        return h, final.value


__all__ = ["ArtifactOutputRecorder", "KIND"]
