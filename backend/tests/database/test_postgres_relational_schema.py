"""Contract tests for the five readable PostgreSQL tables."""

from __future__ import annotations

import os
from functools import partial
from typing import Any

import pytest
from sqlalchemy import CheckConstraint, ForeignKeyConstraint, UniqueConstraint, inspect
from sqlalchemy.engine import Connection

from backend.constants import (
    DRAWS_TABLE,
    EMAILS_TABLE,
    ENVIRONMENTS_TABLE,
    PARTICIPANTS_TABLE,
    RELATIONAL_REGISTRATIONS_TABLE,
)
from backend.database.plugins.postgres.models import (
    Base,
    DrawRecord,
    EmailRecord,
    EnvironmentRecord,
    ParticipantRecord,
    RelationalRegistrationRecord,
)
from backend.tests.database.conftest import TEST_POSTGRES_URL_ENV, _live_postgres_driver

TARGET_MODELS = {
    ENVIRONMENTS_TABLE: EnvironmentRecord,
    DRAWS_TABLE: DrawRecord,
    PARTICIPANTS_TABLE: ParticipantRecord,
    RELATIONAL_REGISTRATIONS_TABLE: RelationalRegistrationRecord,
    EMAILS_TABLE: EmailRecord,
}


def _columns(model: type[Any]) -> tuple[str, ...]:
    """Return the model's physical column order."""
    return tuple(column.name for column in model.__table__.columns)


def _primary_key(model: type[Any]) -> tuple[str, ...]:
    """Return the model's primary-key columns."""
    return tuple(column.name for column in model.__table__.primary_key.columns)


def _unique_sets(model: type[Any]) -> set[tuple[str, ...]]:
    """Return unique constraints and unique-index column sets."""
    table = model.__table__
    constraints = {
        tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    indexes = {
        tuple(column.name for column in index.columns) for index in table.indexes if index.unique
    }
    return constraints | indexes


def _foreign_keys(model: type[Any]) -> set[tuple[tuple[str, ...], str]]:
    """Return local-column tuples and their remote table names."""
    table = model.__table__
    return {
        (
            tuple(element.parent.name for element in constraint.elements),
            constraint.referred_table.name,
        )
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }


def _checks(model: type[Any]) -> set[str]:
    """Return normalized SQL text for every CHECK constraint."""
    return {
        str(constraint.sqltext).replace("'", "").replace(" ", "")
        for constraint in model.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }


def _indexes(model: type[Any]) -> set[tuple[str, ...]]:
    """Return index column sets, excluding unique constraints represented separately."""
    return {
        tuple(column.name for column in index.columns)
        for index in model.__table__.indexes
        if not index.unique
    }


def _check_names(model: type[Any]) -> set[str]:
    """Return the declared names of every CHECK constraint."""
    return {
        str(constraint.name)
        for constraint in model.__table__.constraints
        if isinstance(constraint, CheckConstraint)
    }


def test_target_schema_contains_exactly_the_five_readable_tables() -> None:
    """The relational metadata exposes all and only the planned target tables."""
    target_tables = set(TARGET_MODELS)
    declared_targets = {
        model.__tablename__
        for model in Base.__subclasses__()
        if model.__tablename__ in target_tables
    }
    assert declared_targets == target_tables
    assert target_tables == set(TARGET_MODELS)


def test_target_schema_primary_keys_and_unique_rules_match_the_plan() -> None:
    """Each row has the planned identity and email uniqueness rules."""
    expected_keys = {
        ENVIRONMENTS_TABLE: ("environment",),
        DRAWS_TABLE: ("draw_id",),
        PARTICIPANTS_TABLE: ("draw_id", "giver_id"),
        RELATIONAL_REGISTRATIONS_TABLE: ("environment", "giver_id"),
        EMAILS_TABLE: ("draw_id", "giver_id", "kind"),
    }
    assert {name: _primary_key(model) for name, model in TARGET_MODELS.items()} == expected_keys
    assert _unique_sets(ParticipantRecord) == {("draw_id", "email")}
    assert _unique_sets(RelationalRegistrationRecord) == {("environment", "email")}
    for model in (EnvironmentRecord, DrawRecord, EmailRecord):
        assert _unique_sets(model) == set()


def test_target_schema_has_planned_foreign_keys_and_indexes() -> None:
    """Rows point to their owning environment, draw and participant."""
    assert _foreign_keys(EnvironmentRecord) == {(("active_draw_id",), DRAWS_TABLE)}
    assert _foreign_keys(DrawRecord) == {(("environment",), ENVIRONMENTS_TABLE)}
    assert _foreign_keys(ParticipantRecord) == {(("draw_id",), DRAWS_TABLE)}
    assert _foreign_keys(RelationalRegistrationRecord) == {(("environment",), ENVIRONMENTS_TABLE)}
    assert _foreign_keys(EmailRecord) == {
        (("draw_id", "giver_id"), PARTICIPANTS_TABLE),
        (("draw_id",), DRAWS_TABLE),
    }
    assert _indexes(EmailRecord) == {
        ("draw_id", "state", "ready_at"),
        ("claim",),
        ("draw_id", "kind", "token_digest"),
    }


def test_target_schema_has_exact_fields_and_storage_types() -> None:
    """All readable fields and sealed byte values exist under their planned names."""
    expected_columns: dict[str, tuple[str, ...]] = {
        ENVIRONMENTS_TABLE: (
            "environment",
            "active_draw_id",
            "registration_open",
            "reveal_day_pairings_enabled",
            "pairing_swaps_enabled",
            "email_worker_poll_seconds",
            "email_worker_plugin",
            "event_name",
            "event_budget",
            "event_currency",
            "dispatch_date",
            "reveal_date",
            "dispatch_email_max_age_seconds",
            "pin_recovery_minutes",
            "recovery_email_cooldown_seconds",
            "recovery_ip_max_requests",
            "email_worker_checked_at",
            "updated_at",
        ),
        DRAWS_TABLE: (
            "draw_id",
            "environment",
            "created_at",
            "schema_version",
            "event_title",
            "budget_label",
            "dispatch_date_label",
            "reveal_date_label",
            "manifest_hash",
            "initial_manifest_hash",
            "proof_participant_count",
            "proof_cycle_length",
            "proof_bijection",
            "proof_no_self_match",
            "proof_no_mutual_swap",
            "proof_single_cycle",
            "proof_pin_locks_open",
            "proof_master_locks_open",
            "proof_commitments_match",
            "proof_verified_at",
        ),
        PARTICIPANTS_TABLE: (
            "draw_id",
            "giver_id",
            "name",
            "email",
            "pairing_for_giver",
            "pairing_for_organizer",
            "sealed_pin",
            "commitment_salt",
            "commitment_hash",
            "status",
            "reveal_count",
            "first_revealed_at",
            "last_revealed_at",
            "previously_disclosed",
            "dispatch_requested_at",
            "dispatch_arrival_label",
            "dispatched",
            "dispatched_at",
        ),
        RELATIONAL_REGISTRATIONS_TABLE: (
            "environment",
            "giver_id",
            "name",
            "email",
            "sealed_contact",
            "registered_at",
        ),
        EMAILS_TABLE: (
            "draw_id",
            "giver_id",
            "kind",
            "state",
            "queued_at",
            "ready_at",
            "expires_at",
            "claim",
            "token_digest",
            "token_until",
            "arrival_date_label",
            "include_revealed",
            "sent_at",
            "updated_at",
        ),
    }
    assert {name: _columns(model) for name, model in TARGET_MODELS.items()} == expected_columns
    for table_name in (PARTICIPANTS_TABLE, RELATIONAL_REGISTRATIONS_TABLE):
        columns = {
            column.name: column.type.python_type
            for column in TARGET_MODELS[table_name].__table__.columns
        }
        assert columns.get("pairing_for_giver", bytes) is bytes
        assert columns.get("pairing_for_organizer", bytes) is bytes
        assert columns.get("sealed_pin", bytes) is bytes
        assert columns.get("commitment_salt", bytes) is bytes
        assert columns.get("sealed_contact", bytes) is bytes


def test_target_schema_checks_domain_enums_and_numeric_bounds() -> None:
    """Postgres rejects invalid enum values and out-of-range runtime settings."""
    assert "reveal_count>=0" in _checks(ParticipantRecord)
    assert any("PENDING" in check and "REVEALED" in check for check in _checks(ParticipantRecord))
    assert any("pin" in check and "dispatch" in check for check in _checks(EmailRecord))
    assert any(
        "pending" in check and "sending" in check and "skipped" in check
        for check in _checks(EmailRecord)
    )
    environment_checks = _checks(EnvironmentRecord)
    assert "event_budget>0" in environment_checks
    assert "dispatch_email_max_age_seconds>0" in environment_checks
    assert any(
        "email_worker_poll_seconds>=5" in check and "email_worker_poll_seconds<=3600" in check
        for check in environment_checks
    )
    assert any(
        "email_worker_pluginISNULLOR" in check and "email_worker_pluginIN(smtp,outlook)" in check
        for check in environment_checks
    )
    assert any(
        "pin_recovery_minutes>0" in check and "pin_recovery_minutes<=240" in check
        for check in environment_checks
    )
    assert any(
        "recovery_email_cooldown_seconds>0" in check
        and "recovery_email_cooldown_seconds<=3600" in check
        for check in environment_checks
    )
    assert any(
        "recovery_ip_max_requests>0" in check and "recovery_ip_max_requests<=100" in check
        for check in environment_checks
    )


def test_target_schema_preserves_nullable_legacy_fields_only_where_planned() -> None:
    """Optional values are constrained to the explicitly nullable plan fields."""
    nullable: dict[str, set[str]] = {
        ENVIRONMENTS_TABLE: {
            "active_draw_id",
            "dispatch_date",
            "reveal_date",
            "email_worker_plugin",
            "email_worker_checked_at",
        },
        DRAWS_TABLE: {"initial_manifest_hash"},
        PARTICIPANTS_TABLE: {
            "sealed_pin",
            "first_revealed_at",
            "last_revealed_at",
            "dispatch_requested_at",
            "dispatch_arrival_label",
            "dispatched",
            "dispatched_at",
        },
        RELATIONAL_REGISTRATIONS_TABLE: set(),
        EMAILS_TABLE: {
            "ready_at",
            "expires_at",
            "claim",
            "token_digest",
            "token_until",
            "arrival_date_label",
            "sent_at",
        },
    }
    actual = {
        name: {column.name for column in model.__table__.columns if column.nullable}
        for name, model in TARGET_MODELS.items()
    }
    assert actual == nullable


def _reflect_target_schema(connection: Connection, *, schema: str) -> dict[str, dict[str, object]]:
    """Reflect the schema facts that define target table integrity."""
    inspector = inspect(connection)
    reflected: dict[str, dict[str, object]] = {}
    for table_name in TARGET_MODELS:
        assert table_name in inspector.get_table_names(schema=schema)
        reflected[table_name] = {
            "columns": {
                column["name"]: bool(column["nullable"])
                for column in inspector.get_columns(table_name, schema=schema)
            },
            "primary_key": tuple(
                inspector.get_pk_constraint(table_name, schema=schema)["constrained_columns"]
            ),
            "unique": {
                tuple(constraint["column_names"])
                for constraint in inspector.get_unique_constraints(table_name, schema=schema)
            },
            "foreign_keys": {
                (
                    tuple(foreign_key["constrained_columns"]),
                    foreign_key["referred_table"],
                )
                for foreign_key in inspector.get_foreign_keys(table_name, schema=schema)
            },
            "checks": {
                constraint["name"]
                for constraint in inspector.get_check_constraints(table_name, schema=schema)
            },
            "indexes": {
                tuple(index["column_names"])
                for index in inspector.get_indexes(table_name, schema=schema)
                if not index["unique"]
            },
        }
    return reflected


@pytest.mark.skipif(
    not os.environ.get(TEST_POSTGRES_URL_ENV),
    reason="TEST_POSTGRES_URL is required for throwaway-schema validation",
)
async def test_target_schema_builds_and_reflects_every_constraint_in_postgres() -> None:
    """A throwaway Postgres schema accepts and reflects every planned integrity rule."""
    async with _live_postgres_driver() as driver:
        await driver.open()
        try:
            translate_map = driver._engine.get_execution_options()["schema_translate_map"]
            sandbox_schema = str(translate_map[None])
            async with driver._engine.connect() as connection:
                reflected = await connection.run_sync(
                    partial(_reflect_target_schema, schema=sandbox_schema)
                )
        finally:
            await driver.close()

    for table_name, model in TARGET_MODELS.items():
        reflected_schema = reflected[table_name]
        assert reflected_schema["columns"] == {
            column.name: bool(column.nullable) for column in model.__table__.columns
        }
        assert reflected_schema["primary_key"] == _primary_key(model)
        assert reflected_schema["unique"] == _unique_sets(model)
        assert reflected_schema["foreign_keys"] == _foreign_keys(model)
        assert reflected_schema["indexes"] == _indexes(model)
        assert reflected_schema["checks"] == _check_names(model)
