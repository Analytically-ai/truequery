"""More of a database's catalog than `TableMeta` carries, for measuring:
which relations are views, the declared foreign keys, and which columns the
database computes from others. An optional method beside the frozen interface (`base.py`):
an adapter that has `catalog_details(schema=None)` returns this; only
SQLite and MySQL do so far."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ForeignKey:
    relation: str                 # schema.table
    columns: tuple[str, ...]
    to_relation: str
    to_columns: tuple[str, ...]   # empty: the other table's primary key


@dataclass(frozen=True)
class CatalogDetails:
    views: frozenset[str]         # relations that are views
    foreign_keys: tuple[ForeignKey, ...]
    generated: frozenset[tuple[str, str]] = frozenset()     # (relation, column)
