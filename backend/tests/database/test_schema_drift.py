"""Both plugins must define the same tables/collections: names, fields, types, keys, indexes.

Column lengths are not compared: PostgreSQL enforces them, MongoDB cannot.
"""

from __future__ import annotations

import types
from typing import Any, get_args

import pytest
from beanie import Document

from backend.database.plugins.mongodb import models as mongo
from backend.database.plugins.postgres import models as postgres

TARGET_POSTGRES_MODELS = {
    postgres.EnvironmentRecord,
    postgres.DrawRecord,
    postgres.ParticipantRecord,
    postgres.RelationalRegistrationRecord,
    postgres.EmailRecord,
}
PAIRS = [
    (postgres.ManifestRecord, mongo.ManifestDocument),
    (postgres.RegistrationRecord, mongo.RegistrationDocument),
    (postgres.RecoveryRequestRecord, mongo.RecoveryRequestDocument),
    (postgres.RecoveryWorkerRecord, mongo.RecoveryWorkerDocument),
]
MONGO_KEY = "id"
# Beanie's own optimistic-locking field; this app does not use it.
BEANIE_INTERNAL_FIELDS = frozenset({"revision_id"})
Shape = dict[str, tuple[type, bool]]


def _postgres_shape(record: type[Any]) -> tuple[Shape, tuple[str, ...], set[tuple[str, ...]]]:
    """Read the fields, primary key and indexes of a postgres record."""
    table = record.__table__
    fields = {c.name: (c.type.python_type, bool(c.nullable)) for c in table.columns}
    key = tuple(c.name for c in table.primary_key.columns)
    indexes = {tuple(c.name for c in index.columns) for index in table.indexes}
    return fields, key, indexes


def _mongo_shape(document: type[Document]) -> tuple[Shape, set[tuple[str, ...]]]:
    """Read the fields and indexes of a mongodb document."""
    fields: Shape = {}
    for name, info in document.model_fields.items():
        if name in BEANIE_INTERNAL_FIELDS:
            continue
        options = get_args(info.annotation) if isinstance(info.annotation, types.UnionType) else ()
        concrete = [arg for arg in options if arg is not type(None)] or [info.annotation]
        fields[name] = (concrete[0], type(None) in options)
    indexes = {
        tuple(index.document["key"].keys()) for index in getattr(document.Settings, "indexes", [])
    }
    return fields, indexes


def _ids(pair: tuple[type[Any], type[Document]]) -> str:
    """Name a test case after its table."""
    return str(pair[0].__tablename__)


@pytest.mark.parametrize("pair", PAIRS, ids=_ids)
def test_both_plugins_use_the_same_table_name(pair: tuple[type[Any], type[Document]]) -> None:
    """The postgres table and the mongodb collection share one name."""
    record, document = pair
    assert record.__tablename__ == document.Settings.name


@pytest.mark.parametrize("pair", PAIRS, ids=_ids)
def test_both_plugins_store_the_same_fields_types_and_key(
    pair: tuple[type[Any], type[Document]],
) -> None:
    """Both plugins store the same fields, field types and key."""
    record, document = pair
    sql_fields, sql_key, _ = _postgres_shape(record)
    mongo_fields, _ = _mongo_shape(document)
    assert mongo_fields.pop(MONGO_KEY) == (str, False)
    if len(sql_key) == 1:
        # A single-column key is stored as MongoDB's _id rather than as a field.
        sql_fields.pop(sql_key[0])
    assert mongo_fields == sql_fields


@pytest.mark.parametrize("pair", PAIRS, ids=_ids)
def test_both_plugins_build_the_same_indexes(pair: tuple[type[Any], type[Document]]) -> None:
    """Both plugins create the same set of indexes."""
    record, document = pair
    _, _, sql_indexes = _postgres_shape(record)
    _, mongo_indexes = _mongo_shape(document)
    assert sql_indexes == mongo_indexes


def test_every_model_is_accounted_for() -> None:
    """Legacy pairs match, while Stage 1.2 target tables remain PostgreSQL-only."""
    legacy_postgres = {pair[0] for pair in PAIRS}
    assert legacy_postgres | TARGET_POSTGRES_MODELS == set(postgres.Base.__subclasses__())
    assert legacy_postgres.isdisjoint(TARGET_POSTGRES_MODELS)
    assert {pair[1] for pair in PAIRS} == set(mongo.DOCUMENT_MODELS)
