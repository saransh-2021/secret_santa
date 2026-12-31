"""Both plugins must define the same tables/collections: names, fields, types, keys, indexes.

Column lengths are not compared: PostgreSQL enforces them, MongoDB cannot.
"""

from __future__ import annotations

import types
from typing import Any, get_args

import pytest
from beanie import Document
from pydantic import BaseModel
from sqlalchemy import JSON, UniqueConstraint

from backend.database.plugins.mongodb import models as mongo
from backend.database.plugins.postgres import models as postgres

PAIRS = [
    (postgres.EnvironmentRecord, mongo.EnvironmentDocument),
    (postgres.DrawRecord, mongo.DrawDocument),
    (postgres.ParticipantRecord, mongo.ParticipantDocument),
    (postgres.ThankYouRecord, mongo.ThankYouDocument),
    (postgres.RelationalRegistrationRecord, mongo.RelationalRegistrationDocument),
    (postgres.EmailRecord, mongo.EmailDocument),
    (postgres.RecoveryRequestRecord, mongo.RecoveryRequestDocument),
    (postgres.RecoveryWorkerRecord, mongo.RecoveryWorkerDocument),
]
MONGO_KEY = "id"
TARGET_COMPOSITE_ID_DOCUMENTS = {
    mongo.ParticipantDocument,
    mongo.ThankYouDocument,
    mongo.EmailDocument,
}
# Beanie's own optimistic-locking field; this app does not use it.
BEANIE_INTERNAL_FIELDS = frozenset({"revision_id"})
Shape = dict[str, tuple[type, bool]]


IndexShape = set[tuple[tuple[str, ...], bool]]


def _postgres_shape(record: type[Any]) -> tuple[Shape, tuple[str, ...], IndexShape]:
    """Read the fields, primary key and indexes of a postgres record."""
    table = record.__table__
    fields = {
        c.name: (
            (
                object
                if table.name == "settings" and c.name == "value"
                else dict[str, object]
                if isinstance(c.type, JSON)
                else c.type.python_type
            ),
            bool(c.nullable),
        )
        for c in table.columns
    }
    key = tuple(c.name for c in table.primary_key.columns)
    indexes: IndexShape = {
        (tuple(c.name for c in index.columns), bool(index.unique)) for index in table.indexes
    }
    indexes.update(
        (tuple(column.name for column in constraint.columns), True)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    )
    return fields, key, indexes


def _mongo_shape(document: type[Document]) -> tuple[Shape, tuple[str, ...], IndexShape]:
    """Read fields, primary-key fields and indexes of a mongodb document."""
    fields: Shape = {}
    for name, info in document.model_fields.items():
        if name in BEANIE_INTERNAL_FIELDS:
            continue
        options = get_args(info.annotation) if isinstance(info.annotation, types.UnionType) else ()
        concrete = [arg for arg in options if arg is not type(None)] or [info.annotation]
        fields[name] = (concrete[0], type(None) in options)
    id_type = document.model_fields[MONGO_KEY].annotation
    primary_key: tuple[str, ...]
    if id_type is str:
        primary_key = ("id",)
    elif isinstance(id_type, type) and issubclass(id_type, BaseModel):
        primary_key = tuple(id_type.model_fields)
    else:
        raise AssertionError(f"Unsupported MongoDB id type for {document.__name__}: {id_type!r}")
    indexes = {
        (
            tuple(index.document["key"].keys()),
            bool(index.document.get("unique", False)),
        )
        for index in getattr(document.Settings, "indexes", [])
    }
    return fields, primary_key, indexes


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
    mongo_fields, mongo_key, _ = _mongo_shape(document)
    assert mongo_fields.pop(MONGO_KEY)[1] is False
    if document in TARGET_COMPOSITE_ID_DOCUMENTS:
        assert mongo_key == sql_key
    else:
        assert mongo_key == (MONGO_KEY,)
    if len(sql_key) == 1:
        # A single-column key is stored as MongoDB's _id rather than as a separate field.
        sql_fields.pop(sql_key[0])
    assert mongo_fields == sql_fields


def test_registration_pin_verifier_is_optional_bytes_in_both_models() -> None:
    """Both registration models expose the verifier as an optional byte value."""
    sql_fields, _, _ = _postgres_shape(postgres.RelationalRegistrationRecord)
    mongo_fields, _, _ = _mongo_shape(mongo.RelationalRegistrationDocument)
    assert sql_fields["pin_verifier"] == (bytes, True)
    assert mongo_fields["pin_verifier"] == (bytes, True)


@pytest.mark.parametrize("pair", PAIRS, ids=_ids)
def test_both_plugins_build_the_same_indexes(pair: tuple[type[Any], type[Document]]) -> None:
    """Both plugins create the same set of indexes."""
    record, document = pair
    _, _, sql_indexes = _postgres_shape(record)
    _, _, mongo_indexes = _mongo_shape(document)
    assert sql_indexes == mongo_indexes


def test_every_model_is_accounted_for() -> None:
    """Every legacy and target model has one exact cross-plugin pairing."""
    assert {pair[0] for pair in PAIRS} == set(postgres.Base.__subclasses__())
    assert {pair[1] for pair in PAIRS} == set(mongo.DOCUMENT_MODELS)
