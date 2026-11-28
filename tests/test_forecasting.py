from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import MetaData, Table, delete, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import sessionmaker

from businessflow.forecasting.weekly_work_requests import (
    WeeklyWorkRequestCoverage,
    WeeklyWorkRequestSnapshot,
    WorkRequestReceiptVersion,
    build_weekly_work_request_dataset,
)
from businessflow.main import create_app
from tests.helpers import auth_headers, create_member, create_tenant, register_user
from tests.migration_helpers import invoke_downgrade_function


def _base(tenant_id: str) -> str:
    return f"/api/v1/tenants/{tenant_id}/forecasts"


@pytest.fixture
def _clear_forecast_evidence(admin_engine):
    try:
        yield
    finally:
        # This integration test shares the disposable DB with migration downgrade tests.
        # Clear only M17 records so those tests can reach the older guards they exercise.
        with admin_engine.begin() as connection:
            connection.exec_driver_sql(
                "TRUNCATE TABLE forecast_promotion_decisions, forecast_runs, "
                "forecast_evaluation_model_versions, forecast_evaluations, "
                "forecast_evaluation_protocol_versions, forecast_model_versions, "
                "forecast_dataset_versions"
            )


def _dataset_body(
    *, data_origin: Literal["caller_assertion", "synthetic_fixture"] = "caller_assertion"
) -> dict[str, object]:
    observations = []
    for index in range(8):
        period = date(2026, 1, 1) + timedelta(days=index)
        observations.append(
            {
                "period_start": period.isoformat(),
                "dimension_values": {},
                "value": str(index + 1),
                "source_reference": {
                    "evidence_type": data_origin,
                    "source_id": "test.source",
                    "source_hash": "a" * 64,
                    "record_locator": f"source-row:{index + 1}",
                    "record_hash": hashlib.sha256(f"record-{index + 1}".encode()).hexdigest(),
                },
            }
        )
    return {
        "dataset_key": "m17.daily.revenue",
        "display_name": (
            "Synthetic M17 downgrade-guard test series"
            if data_origin == "synthetic_fixture"
            else "Caller-asserted daily revenue test series"
        ),
        "data_origin": data_origin,
        "target_key": "revenue",
        "target_label": "Revenue",
        "unit": "USD",
        "currency_code": "USD",
        "frequency": "daily",
        "observations": observations,
    }


def _weekly_request_dataset_body(
    company_id: str,
    *,
    complete: bool = True,
    period_count: int = 1,
) -> dict[str, object]:
    week_start = date(2026, 1, 5)
    week_starts = [week_start + timedelta(weeks=index) for index in range(period_count)]
    receipts: list[WorkRequestReceiptVersion] = []
    coverages: list[WeeklyWorkRequestCoverage] = []
    for index, current_week in enumerate(week_starts):
        first_received_at = datetime.combine(current_week + timedelta(days=1), time(9), tzinfo=UTC)
        receipts.append(
            WorkRequestReceiptVersion.model_validate(
                {
                    "event_id": uuid4(),
                    "event_version_id": uuid4(),
                    "source_event_key": f"synthetic-request:{uuid4().hex}",
                    "request_key_hash": hashlib.sha256(
                        f"synthetic-request-key-{index}".encode()
                    ).hexdigest(),
                    "version": 1,
                    "event_hash": hashlib.sha256(
                        f"synthetic-request-event-v1-{index}".encode()
                    ).hexdigest(),
                    "receipt_state": "received",
                    "first_received_at": first_received_at,
                    "workflow_key": "ops.intake",
                    "recorded_at": first_received_at + timedelta(minutes=5),
                }
            )
        )
        if complete:
            next_week = datetime.combine(current_week + timedelta(days=7), time.min, tzinfo=UTC)
            coverages.append(
                WeeklyWorkRequestCoverage.model_validate(
                    {
                        "week_start": current_week,
                        "status": "complete",
                        "covered_through": next_week,
                        "known_at": next_week,
                        "evidence_hash": hashlib.sha256(
                            f"synthetic-week-coverage-{index}".encode()
                        ).hexdigest(),
                    }
                )
            )
        else:
            coverages.append(
                WeeklyWorkRequestCoverage.model_validate(
                    {
                        "week_start": current_week,
                        "status": "unknown",
                        "reason_code": "coverage_unknown",
                    }
                )
            )
    final_period_end = week_starts[-1]
    snapshot_as_of = datetime.combine(final_period_end + timedelta(days=7), time(12), tzinfo=UTC)
    snapshot = WeeklyWorkRequestSnapshot.model_validate(
        {
            "data_origin": "synthetic_fixture",
            "company_id": UUID(company_id),
            "source_id": "synthetic.operations-intake",
            "source_profile_version_id": uuid4(),
            "source_snapshot_id": uuid4(),
            "workflow_key": "ops.intake",
            "workflow_label": "Operations intake",
            "workflow_support_evidence_hash": hashlib.sha256(
                b"synthetic-workflow-support"
            ).hexdigest(),
            "calendar_timezone": "Etc/UTC",
            "period_start": week_start,
            "period_end": final_period_end,
            "snapshot_as_of": snapshot_as_of,
            "first_received_semantics": "explicit_synthetic_fixture_timestamp",
            "receipt_versions": receipts,
            "period_coverage": coverages,
        }
    )
    dataset = build_weekly_work_request_dataset(snapshot).dataset
    assert dataset is not None
    return dataset.model_dump(mode="json", exclude={"expected_version"})


def _assert_forecast_storage_controls(
    *,
    tenant_id: UUID,
    company_id: UUID,
    dataset_id: UUID,
    model_id: UUID,
    protocol_id: UUID,
    validation_id: UUID,
    holdout_id: UUID,
    run_id: UUID,
    promotion_id: UUID,
    runtime_engine,
    migration_engine,
    admin_engine,
) -> None:
    tables = (
        "forecast_dataset_versions",
        "forecast_model_versions",
        "forecast_evaluation_protocol_versions",
        "forecast_evaluations",
        "forecast_evaluation_model_versions",
        "forecast_runs",
        "forecast_promotion_decisions",
    )
    table_params = {"table_names": list(tables)}
    metadata = MetaData()
    table_map = {
        table_name: Table(table_name, metadata, autoload_with=runtime_engine)
        for table_name in tables
    }
    with admin_engine.connect() as connection:
        security = connection.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, r.rolname AS owner "
                "FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relname = ANY(:table_names) "
                "ORDER BY c.relname"
            ),
            table_params,
        ).all()
        policies = connection.execute(
            text(
                "SELECT tablename, cmd FROM pg_policies "
                "WHERE schemaname = 'public' AND tablename = ANY(:table_names)"
            ),
            table_params,
        ).all()
        grants = connection.execute(
            text(
                "SELECT table_name, "
                "has_table_privilege('bf_runtime', table_name, 'SELECT') AS can_select, "
                "has_table_privilege('bf_runtime', table_name, 'INSERT') AS can_insert, "
                "has_table_privilege('bf_runtime', table_name, 'UPDATE') AS can_update, "
                "has_table_privilege('bf_runtime', table_name, 'DELETE') AS can_delete, "
                "has_table_privilege('bf_runtime', table_name, 'TRUNCATE') AS can_truncate "
                "FROM unnest(CAST(:table_names AS text[])) AS t(table_name) "
                "ORDER BY table_name"
            ),
            table_params,
        ).all()
        triggers = connection.execute(
            text(
                "SELECT c.relname, t.tgname FROM pg_trigger t "
                "JOIN pg_class c ON c.oid = t.tgrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND NOT t.tgisinternal "
                "AND c.relname = ANY(:table_names)"
            ),
            table_params,
        ).all()

    assert {row.relname for row in security} == set(tables)
    assert all(row.relrowsecurity and row.relforcerowsecurity for row in security)
    assert all(row.owner == "bf_migrator" for row in security)
    assert {row.tablename for row in policies} == set(tables)
    assert all(row.cmd == "ALL" for row in policies)
    assert {row.table_name for row in grants} == set(tables)
    assert all(row.can_select and row.can_insert for row in grants)
    assert all(not row.can_update and not row.can_delete and not row.can_truncate for row in grants)
    assert {row.relname for row in triggers} == set(tables)
    assert {row.tgname for row in triggers} == {f"trg_{table}_append_only" for table in tables}

    expected_counts = {
        "forecast_dataset_versions": 1,
        "forecast_model_versions": 1,
        "forecast_evaluation_protocol_versions": 1,
        "forecast_evaluations": 2,
        "forecast_evaluation_model_versions": 2,
        "forecast_runs": 1,
        "forecast_promotion_decisions": 1,
    }
    factory = sessionmaker(runtime_engine, expire_on_commit=False)
    with factory.begin() as session:
        for table_name in tables:
            assert session.scalar(select(func.count()).select_from(table_map[table_name])) == 0
    for selected_tenant_id, selected_company_id, expected_visible in (
        (tenant_id, company_id, True),
        (tenant_id, uuid4(), False),
        (uuid4(), company_id, False),
    ):
        with factory.begin() as session:
            session.execute(
                text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
                {"tenant_id": str(selected_tenant_id)},
            )
            session.execute(
                text("SELECT set_config('app.company_id', :company_id, true)"),
                {"company_id": str(selected_company_id)},
            )
            for table_name in tables:
                expected = expected_counts[table_name] if expected_visible else 0
                assert (
                    session.scalar(select(func.count()).select_from(table_map[table_name]))
                    == expected
                )

    update_specs = (
        ("forecast_dataset_versions", "display_name", {"id": dataset_id}),
        ("forecast_model_versions", "display_name", {"id": model_id}),
        ("forecast_evaluation_protocol_versions", "display_name", {"id": protocol_id}),
        ("forecast_evaluations", "evaluation_status", {"id": holdout_id}),
        (
            "forecast_evaluation_model_versions",
            "model_index",
            {
                "tenant_id": tenant_id,
                "company_id": company_id,
                "evaluation_id": validation_id,
                "model_version_id": model_id,
            },
        ),
        ("forecast_runs", "run_status", {"id": run_id}),
        ("forecast_promotion_decisions", "decision", {"id": promotion_id}),
    )
    for table_name, column_name, key_values in update_specs:
        table = table_map[table_name]
        where_clause = [table.c[key] == value for key, value in key_values.items()]
        update_statement = (
            update(table).values({column_name: table.c[column_name]}).where(*where_clause)
        )
        delete_statement = delete(table).where(*where_clause)
        for statement in (update_statement, delete_statement):
            with (
                pytest.raises(DBAPIError, match="forecast evidence is append-only"),
                migration_engine.begin() as connection,
            ):
                connection.execute(
                    text("SELECT set_config('app.tenant_id', :tenant_id, true)"),
                    {"tenant_id": str(tenant_id)},
                )
                connection.execute(
                    text("SELECT set_config('app.company_id', :company_id, true)"),
                    {"company_id": str(company_id)},
                )
                connection.execute(statement)


def test_weekly_request_lineage_is_company_scoped_and_readiness_blocks_evaluation(
    _clear_forecast_evidence, client, settings
) -> None:
    owner_tokens = register_user(client, f"weekly-request-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner_tokens)
    tenant_one = create_tenant(
        client,
        owner_tokens,
        name="Weekly request tenant one",
        company_name="Weekly request company one",
        key=f"weekly-requests-one-{uuid4().hex}",
    )
    tenant_two = create_tenant(
        client,
        owner_tokens,
        name="Weekly request tenant two",
        company_name="Weekly request company two",
        key=f"weekly-requests-two-{uuid4().hex}",
    )
    enabled_settings = settings.model_copy(update={"forecasting_enabled": True})

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        ready_body = _weekly_request_dataset_body(tenant_one["company"]["id"])
        created_ready = forecast_client.post(
            f"{_base(tenant_one['id'])}/datasets", json=ready_body, headers=owner_headers
        )
        assert created_ready.status_code == 201, created_ready.text
        ready_snapshot = created_ready.json()["snapshot"]
        assert ready_snapshot["source_lineage"]["company_id"] == tenant_one["company"]["id"]
        assert ready_snapshot["source_lineage"]["readiness_status"] == (
            "ready_for_synthetic_evaluation"
        )
        assert ready_snapshot["data_origin"] == "synthetic_fixture"

        cross_company = forecast_client.post(
            f"{_base(tenant_two['id'])}/datasets", json=ready_body, headers=owner_headers
        )
        assert cross_company.status_code == 403
        assert cross_company.json()["error"]["code"] == ("forecast_dataset_company_scope_mismatch")

        blocked_body = _weekly_request_dataset_body(tenant_two["company"]["id"], complete=False)
        created_blocked = forecast_client.post(
            f"{_base(tenant_two['id'])}/datasets", json=blocked_body, headers=owner_headers
        )
        assert created_blocked.status_code == 201, created_blocked.text
        blocked_dataset = created_blocked.json()
        assert blocked_dataset["snapshot"]["observations"][0]["value"] is None
        assert blocked_dataset["snapshot"]["source_lineage"]["readiness_status"] == "blocked"

        blocked_evaluation = forecast_client.post(
            f"{_base(tenant_two['id'])}/evaluations",
            json={
                "dataset_version_id": blocked_dataset["dataset"]["id"],
                "protocol_version_id": str(uuid4()),
                "model_version_ids": [str(uuid4())],
                "stage": "validation",
            },
            headers=owner_headers,
        )
        assert blocked_evaluation.status_code == 409
        assert blocked_evaluation.json()["error"]["code"] == "forecast_dataset_not_ready"

        blocked_run = forecast_client.post(
            f"{_base(tenant_two['id'])}/runs",
            json={
                "dataset_version_id": blocked_dataset["dataset"]["id"],
                "protocol_version_id": str(uuid4()),
                "model_version_id": str(uuid4()),
            },
            headers=owner_headers,
        )
        assert blocked_run.status_code == 409
        assert blocked_run.json()["error"]["code"] == "forecast_dataset_not_ready"


def test_forecasting_api_versions_replays_and_requires_independent_reviewer(
    _clear_forecast_evidence, client, settings, runtime_engine, migration_engine, admin_engine
) -> None:
    owner_tokens = register_user(client, f"m17-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner_tokens)
    tenant = create_tenant(
        client,
        owner_tokens,
        name="M17 Test Tenant",
        company_name="M17 Test Company",
        key=f"m17-tenant-{uuid4().hex}",
    )
    base = _base(tenant["id"])
    assert client.get(f"{base}/catalog", headers=owner_headers).status_code == 503

    reviewer_email = f"m17-reviewer-{uuid4().hex}@example.com"
    reviewer_tokens = register_user(client, reviewer_email)
    create_member(client, owner_tokens, tenant["id"], reviewer_email, role="admin")
    enabled_settings = settings.model_copy(
        update={"forecasting_enabled": True, "forecast_promotion_enabled": True}
    )
    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        catalog = forecast_client.get(f"{base}/catalog", headers=owner_headers)
        assert catalog.status_code == 200, catalog.text
        assert catalog.json()["maximum_observations_per_dataset"] == 20_000
        assert (
            catalog.json()["evaluation_engine_version"] == "businessflow.forecasting-evaluation.v2"
        )
        assert "bias" in catalog.json()["supported_metrics"]
        assert catalog.json()["weekly_work_request_minimum_validation_periods"] == 12
        assert catalog.json()["policy_defaults"]["production_activation"] == (
            "blocked_pending_governance_and_approval"
        )

        member_email = f"m17-member-{uuid4().hex}@example.com"
        member_tokens = register_user(client, member_email)
        create_member(client, owner_tokens, tenant["id"], member_email, role="member")
        denied_member_read = forecast_client.get(
            f"{base}/catalog", headers=auth_headers(member_tokens)
        )
        assert denied_member_read.status_code == 403

        created_dataset = forecast_client.post(
            f"{base}/datasets", json=_dataset_body(), headers=owner_headers
        )
        assert created_dataset.status_code == 201, created_dataset.text
        dataset_response = created_dataset.json()
        dataset_id = dataset_response["dataset"]["id"]
        assert dataset_response["eligibility"]["eligibility_for_backtesting"] == "candidate"
        assert dataset_response["eligibility"]["scope"] == (
            "technical_input_assessment_not_business_approval"
        )
        assert (
            "caller_asserted_source_not_independently_verified"
            in dataset_response["eligibility"]["reason_codes"]
        )

        created_model = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.naive-last",
                "display_name": "Naive last-value baseline",
                "definition": {"kind": "naive_last_value"},
            },
            headers=owner_headers,
        )
        assert created_model.status_code == 201, created_model.text
        model = created_model.json()

        created_protocol = forecast_client.post(
            f"{base}/protocols",
            json={
                "protocol_key": "m17.daily.protocol",
                "display_name": "Daily rolling-origin evaluation",
                "target_key": "revenue",
                "frequency": "daily",
                "horizon_periods": 1,
                "validation_periods": 2,
                "holdout_periods": 2,
                "metrics": ["mae", "rmse", "mape", "smape"],
                "interval": {
                    "method": "validation_absolute_error_nearest_rank",
                    "coverage_level": "0.9",
                    "minimum_calibration_points": 1,
                },
            },
            headers=owner_headers,
        )
        assert created_protocol.status_code == 201, created_protocol.text
        protocol_id = created_protocol.json()["id"]

        created_validation = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model["id"]],
                "stage": "validation",
            },
            headers=owner_headers,
        )
        assert created_validation.status_code == 201, created_validation.text
        validation = created_validation.json()
        assert validation["evaluation"]["evaluation_status"] == "evaluated"
        validation_id = validation["evaluation"]["id"]
        validation_replay = forecast_client.post(
            f"{base}/evaluations/{validation_id}/verify", headers=owner_headers
        )
        assert validation_replay.status_code == 200, validation_replay.text
        assert validation_replay.json()["replay_status"] == "verified"

        created_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model["id"]],
                "stage": "holdout",
                "calibration_evaluation_id": validation_id,
            },
            headers=owner_headers,
        )
        assert created_holdout.status_code == 201, created_holdout.text
        holdout = created_holdout.json()
        assert holdout["evaluation"]["evaluation_status"] == "evaluated"
        assert holdout["result_snapshot"]["split"]["holdout_uses_one_fixed_forecast_origin"]

        second_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model["id"]],
                "stage": "holdout",
                "calibration_evaluation_id": validation_id,
            },
            headers=owner_headers,
        )
        assert second_holdout.status_code == 409
        assert second_holdout.json()["error"]["code"] == "forecast_holdout_already_consumed"

        created_run = forecast_client.post(
            f"{base}/runs",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_id": model["id"],
                "calibration_evaluation_id": validation_id,
            },
            headers=owner_headers,
        )
        assert created_run.status_code == 201, created_run.text
        run = created_run.json()
        assert run["run"]["run_status"] == "forecasted"
        assert len(run["run"]["run_hash"]) == 64
        replayed_run = forecast_client.post(
            f"{base}/runs/{run['run']['id']}/verify", headers=owner_headers
        )
        assert replayed_run.status_code == 200, replayed_run.text
        assert replayed_run.json()["replay_status"] == "verified"

        promotion_body = {
            "evaluation_id": holdout["evaluation"]["id"],
            "model_version_id": model["id"],
            "expected_evaluation_hash": holdout["evaluation"]["evaluation_hash"],
            "expected_model_hash": model["model_hash"],
            "decision": "approve",
            "rationale": "Independent review of the complete holdout evidence.",
        }
        self_approved = forecast_client.post(
            f"{base}/promotions", json=promotion_body, headers=owner_headers
        )
        assert self_approved.status_code == 403
        assert self_approved.json()["error"]["code"] == "forecast_promotion_separation_of_duties"

        reviewed = forecast_client.post(
            f"{base}/promotions",
            json=promotion_body,
            headers=auth_headers(reviewer_tokens),
        )
        assert reviewed.status_code == 201, reviewed.text
        decision = reviewed.json()["promotion"]
        assert decision["promotion_scope"] == "nonproduction_only"
        assert decision["production_activation_status"] == "blocked_pending_governance"
        promotions = forecast_client.get(f"{base}/promotions", headers=owner_headers)
        assert promotions.status_code == 200, promotions.text
        assert promotions.json()["items"][0]["promotion_hash"] == decision["promotion_hash"]

    _assert_forecast_storage_controls(
        tenant_id=UUID(tenant["id"]),
        company_id=UUID(tenant["company"]["id"]),
        dataset_id=UUID(dataset_id),
        model_id=UUID(model["id"]),
        protocol_id=UUID(protocol_id),
        validation_id=UUID(validation_id),
        holdout_id=UUID(holdout["evaluation"]["id"]),
        run_id=UUID(run["run"]["id"]),
        promotion_id=UUID(decision["id"]),
        runtime_engine=runtime_engine,
        migration_engine=migration_engine,
        admin_engine=admin_engine,
    )


def test_holdout_reuse_is_blocked_across_overlapping_dataset_versions(
    _clear_forecast_evidence, client, settings
) -> None:
    owner_tokens = register_user(client, f"m17-overlap-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner_tokens)
    tenant = create_tenant(
        client,
        owner_tokens,
        name="M17 holdout overlap tenant",
        company_name="M17 holdout overlap company",
        key=f"m17-overlap-{uuid4().hex}",
    )
    base = _base(tenant["id"])
    enabled_settings = settings.model_copy(update={"forecasting_enabled": True})
    first_body = _dataset_body(data_origin="synthetic_fixture")
    first_body.update(
        {
            "dataset_key": "m17.daily.overlap.first",
            "display_name": "Synthetic overlapping holdout fixture one",
        }
    )
    second_body = _dataset_body(data_origin="synthetic_fixture")
    second_body.update(
        {
            "dataset_key": "m17.daily.overlap.second",
            "display_name": "Synthetic overlapping holdout fixture two",
        }
    )
    second_observations = second_body["observations"]
    assert isinstance(second_observations, list)
    for index, observation in enumerate(second_observations, start=1):
        assert isinstance(observation, dict)
        source_reference = observation["source_reference"]
        assert isinstance(source_reference, dict)
        source_reference.update(
            {
                "source_id": "test.alternate-source",
                "source_hash": "c" * 64,
                "record_locator": f"alternate-row:{index}",
                "record_hash": hashlib.sha256(f"alternate-record-{index}".encode()).hexdigest(),
            }
        )

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        created_datasets = [
            forecast_client.post(f"{base}/datasets", json=body, headers=owner_headers)
            for body in (first_body, second_body)
        ]
        assert all(response.status_code == 201 for response in created_datasets), [
            response.text for response in created_datasets
        ]
        dataset_ids = [response.json()["dataset"]["id"] for response in created_datasets]
        model_response = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.overlap.naive",
                "display_name": "Naive last-value overlap baseline",
                "definition": {"kind": "naive_last_value"},
            },
            headers=owner_headers,
        )
        assert model_response.status_code == 201, model_response.text
        model_id = model_response.json()["id"]
        protocol_response = forecast_client.post(
            f"{base}/protocols",
            json={
                "protocol_key": "m17.overlap.daily.protocol",
                "display_name": "Overlap guard daily protocol",
                "target_key": "revenue",
                "frequency": "daily",
                "horizon_periods": 1,
                "validation_periods": 2,
                "holdout_periods": 2,
                "metrics": ["mae", "bias"],
            },
            headers=owner_headers,
        )
        assert protocol_response.status_code == 201, protocol_response.text
        protocol_id = protocol_response.json()["id"]

        validations = [
            forecast_client.post(
                f"{base}/evaluations",
                json={
                    "dataset_version_id": dataset_id,
                    "protocol_version_id": protocol_id,
                    "model_version_ids": [model_id],
                    "stage": "validation",
                },
                headers=owner_headers,
            )
            for dataset_id in dataset_ids
        ]
        assert all(response.status_code == 201 for response in validations), [
            response.text for response in validations
        ]
        first_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_ids[0],
                "protocol_version_id": protocol_id,
                "model_version_ids": [model_id],
                "stage": "holdout",
                "calibration_evaluation_id": validations[0].json()["evaluation"]["id"],
            },
            headers=owner_headers,
        )
        assert first_holdout.status_code == 201, first_holdout.text

        overlapping_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_ids[1],
                "protocol_version_id": protocol_id,
                "model_version_ids": [model_id],
                "stage": "holdout",
                "calibration_evaluation_id": validations[1].json()["evaluation"]["id"],
            },
            headers=owner_headers,
        )
        assert overlapping_holdout.status_code == 409, overlapping_holdout.text
        assert overlapping_holdout.json()["error"]["code"] == "forecast_holdout_data_overlap"


def test_weekly_work_request_dataset_uses_m17_one_week_run_and_replay(
    _clear_forecast_evidence, client, settings
) -> None:
    owner_tokens = register_user(client, f"m17-weekly-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner_tokens)
    tenant = create_tenant(
        client,
        owner_tokens,
        name="M17 weekly request tenant",
        company_name="M17 weekly request company",
        key=f"m17-weekly-{uuid4().hex}",
    )
    base = _base(tenant["id"])
    enabled_settings = settings.model_copy(update={"forecasting_enabled": True})

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        created_dataset = forecast_client.post(
            f"{base}/datasets",
            json=_weekly_request_dataset_body(tenant["company"]["id"]),
            headers=owner_headers,
        )
        assert created_dataset.status_code == 201, created_dataset.text
        dataset = created_dataset.json()
        dataset_id = dataset["dataset"]["id"]
        lineage = dataset["snapshot"]["source_lineage"]
        assert lineage["company_id"] == tenant["company"]["id"]
        assert lineage["readiness_status"] == "ready_for_synthetic_evaluation"
        assert lineage["point_in_time_status"] == "eligible"

        created_model = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.weekly.naive",
                "display_name": "Synthetic weekly naive baseline",
                "definition": {"kind": "naive_last_value"},
            },
            headers=owner_headers,
        )
        assert created_model.status_code == 201, created_model.text
        model = created_model.json()

        protocol_body = {
            "protocol_key": "m17.weekly.requests.one-week",
            "display_name": "Synthetic weekly work-request protocol",
            "target_key": "operations.weekly_work_requests",
            "frequency": "weekly",
            "horizon_periods": 1,
            "validation_periods": 1,
            "holdout_periods": 1,
            "metrics": ["mae", "rmse"],
        }
        invalid_horizon = forecast_client.post(
            f"{base}/protocols",
            json={
                **protocol_body,
                "protocol_key": "m17.weekly.requests.two-week",
                "horizon_periods": 2,
            },
            headers=owner_headers,
        )
        assert invalid_horizon.status_code == 422, invalid_horizon.text

        created_protocol = forecast_client.post(
            f"{base}/protocols", json=protocol_body, headers=owner_headers
        )
        assert created_protocol.status_code == 201, created_protocol.text
        protocol_id = created_protocol.json()["id"]

        created_run = forecast_client.post(
            f"{base}/runs",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_id": model["id"],
            },
            headers=owner_headers,
        )
        assert created_run.status_code == 201, created_run.text
        run = created_run.json()
        assert run["run"]["run_status"] == "forecasted"
        assert run["run"]["company_id"] == tenant["company"]["id"]
        assert run["run"]["dataset_hash"] == dataset["dataset"]["snapshot_hash"]
        result = run["result_snapshot"]
        assert result["forecast_horizon_periods"] == 1
        assert result["target"]["key"] == "operations.weekly_work_requests"
        assert result["forecast_start_period"] == "2026-01-12"
        point = result["forecast_points"][0]
        assert point["prediction"] == "1"
        assert point["dimension_values"] == {"workflow": "ops.intake"}
        assert result["governance_status"]["production_customer_data_authorization"] == (
            "not_authorized"
        )

        replay = forecast_client.post(
            f"{base}/runs/{run['run']['id']}/verify", headers=owner_headers
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["replay_status"] == "verified"

        seasonal_model = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.weekly.seasonal",
                "display_name": "Synthetic weekly seasonal-naive baseline",
                "definition": {"kind": "seasonal_naive", "season_length": 2},
            },
            headers=owner_headers,
        )
        assert seasonal_model.status_code == 201, seasonal_model.text
        insufficient_run = forecast_client.post(
            f"{base}/runs",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_id": seasonal_model.json()["id"],
            },
            headers=owner_headers,
        )
        assert insufficient_run.status_code == 201, insufficient_run.text
        abstention = insufficient_run.json()
        assert abstention["run"]["run_status"] == "partial"
        insufficient_point = abstention["result_snapshot"]["forecast_points"][0]
        assert insufficient_point["prediction"] is None
        assert insufficient_point["reason_codes"] == ["insufficient_training_history"]


def test_weekly_work_request_evaluation_readiness_and_replay_are_time_aware(
    _clear_forecast_evidence, client, settings
) -> None:
    owner_tokens = register_user(client, f"m17-weekly-eval-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner_tokens)
    tenant = create_tenant(
        client,
        owner_tokens,
        name="M17 weekly evaluation tenant",
        company_name="M17 weekly evaluation company",
        key=f"m17-weekly-eval-{uuid4().hex}",
    )
    base = _base(tenant["id"])
    enabled_settings = settings.model_copy(update={"forecasting_enabled": True})

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        created_dataset = forecast_client.post(
            f"{base}/datasets",
            json=_weekly_request_dataset_body(tenant["company"]["id"], period_count=16),
            headers=owner_headers,
        )
        assert created_dataset.status_code == 201, created_dataset.text
        dataset = created_dataset.json()
        dataset_id = dataset["dataset"]["id"]
        assert dataset["dataset"]["observation_count"] == 16
        assert dataset["eligibility"]["eligibility_for_backtesting"] == "candidate"

        created_model = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.weekly.eval.naive",
                "display_name": "Weekly evaluation naive baseline",
                "definition": {"kind": "naive_last_value"},
            },
            headers=owner_headers,
        )
        assert created_model.status_code == 201, created_model.text
        model_id = created_model.json()["id"]
        created_protocol = forecast_client.post(
            f"{base}/protocols",
            json={
                "protocol_key": "m17.weekly.eval.protocol",
                "display_name": "Weekly work-request chronological evaluation",
                "target_key": "operations.weekly_work_requests",
                "frequency": "weekly",
                "horizon_periods": 1,
                "validation_periods": 12,
                "holdout_periods": 2,
                "metrics": ["mae", "bias"],
            },
            headers=owner_headers,
        )
        assert created_protocol.status_code == 201, created_protocol.text
        protocol_id = created_protocol.json()["id"]

        created_validation = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model_id],
                "stage": "validation",
            },
            headers=owner_headers,
        )
        assert created_validation.status_code == 201, created_validation.text
        validation = created_validation.json()
        validation_id = validation["evaluation"]["id"]
        assert validation["evaluation"]["evaluation_status"] == "evaluated"
        assert validation["result_snapshot"]["engine_version"] == (
            "businessflow.forecasting-evaluation.v2"
        )
        readiness = validation["result_snapshot"]["evaluation_readiness"]
        assert readiness["status"] == "ready_for_synthetic_holdout"
        assert readiness["valid_evaluation_periods"] == 12
        assert readiness["scope"] == "synthetic_engineering_only_not_business_acceptance"
        split = validation["result_snapshot"]["split"]
        assert split["method"] == "chronological_expanding_window_rolling_origin"
        assert split["random_split_used"] is False
        assert split["validation_end_period"] < split["holdout_start_period"]
        assert len(validation["result_snapshot"]["evaluation_window"]["combined_fingerprint"]) == 64

        validation_replay = forecast_client.post(
            f"{base}/evaluations/{validation_id}/verify", headers=owner_headers
        )
        assert validation_replay.status_code == 200, validation_replay.text
        assert validation_replay.json()["replay_status"] == "verified"

        created_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model_id],
                "stage": "holdout",
                "calibration_evaluation_id": validation_id,
            },
            headers=owner_headers,
        )
        assert created_holdout.status_code == 201, created_holdout.text
        holdout = created_holdout.json()
        assert holdout["evaluation"]["evaluation_status"] == "evaluated"
        assert holdout["result_snapshot"]["calibration_evaluation_id"] == validation_id
        assert holdout["result_snapshot"]["split"]["holdout_uses_one_fixed_forecast_origin"] is True
        holdout_replay = forecast_client.post(
            f"{base}/evaluations/{holdout['evaluation']['id']}/verify", headers=owner_headers
        )
        assert holdout_replay.status_code == 200, holdout_replay.text
        assert holdout_replay.json()["replay_status"] == "verified"


def test_synthetic_fixture_approval_block_is_reached_with_complete_holdout_evidence(
    _clear_forecast_evidence, client, settings, admin_engine
) -> None:
    owner = register_user(client, f"m17-synthetic-block-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner)
    tenant = create_tenant(
        client,
        owner,
        name="Synthetic approval-block tenant",
        company_name="Synthetic approval-block company",
        key=f"m17-synthetic-block-{uuid4().hex}",
    )
    reviewer_email = f"m17-synthetic-block-reviewer-{uuid4().hex}@example.com"
    reviewer = register_user(client, reviewer_email)
    create_member(client, owner, tenant["id"], reviewer_email, role="admin")
    base = _base(tenant["id"])
    enabled_settings = settings.model_copy(
        update={"forecasting_enabled": True, "forecast_promotion_enabled": True}
    )

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        created_dataset = forecast_client.post(
            f"{base}/datasets",
            json=_dataset_body(data_origin="synthetic_fixture"),
            headers=owner_headers,
        )
        assert created_dataset.status_code == 201, created_dataset.text
        dataset = created_dataset.json()["dataset"]
        assert dataset["data_origin"] == "synthetic_fixture"
        dataset_id = dataset["id"]

        created_model = forecast_client.post(
            f"{base}/models",
            json={
                "model_key": "m17.synthetic-naive",
                "display_name": "Synthetic fixture naive baseline",
                "definition": {"kind": "naive_last_value"},
            },
            headers=owner_headers,
        )
        assert created_model.status_code == 201, created_model.text
        model = created_model.json()

        created_protocol = forecast_client.post(
            f"{base}/protocols",
            json={
                "protocol_key": "m17.synthetic-daily-protocol",
                "display_name": "Synthetic fixture daily protocol",
                "target_key": "revenue",
                "frequency": "daily",
                "horizon_periods": 1,
                "validation_periods": 2,
                "holdout_periods": 2,
                "metrics": ["mae", "rmse", "mape", "smape"],
                "interval": {
                    "method": "validation_absolute_error_nearest_rank",
                    "coverage_level": "0.9",
                    "minimum_calibration_points": 1,
                },
            },
            headers=owner_headers,
        )
        assert created_protocol.status_code == 201, created_protocol.text
        protocol_id = created_protocol.json()["id"]

        created_validation = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model["id"]],
                "stage": "validation",
            },
            headers=owner_headers,
        )
        assert created_validation.status_code == 201, created_validation.text
        validation = created_validation.json()
        assert validation["evaluation"]["evaluation_status"] == "evaluated"
        validation_id = validation["evaluation"]["id"]
        verified_validation = forecast_client.post(
            f"{base}/evaluations/{validation_id}/verify", headers=owner_headers
        )
        assert verified_validation.status_code == 200, verified_validation.text
        assert verified_validation.json()["replay_status"] == "verified"

        created_holdout = forecast_client.post(
            f"{base}/evaluations",
            json={
                "dataset_version_id": dataset_id,
                "protocol_version_id": protocol_id,
                "model_version_ids": [model["id"]],
                "stage": "holdout",
                "calibration_evaluation_id": validation_id,
            },
            headers=owner_headers,
        )
        assert created_holdout.status_code == 201, created_holdout.text
        holdout = created_holdout.json()["evaluation"]
        assert holdout["evaluation_status"] == "evaluated"

        approval_attempt = forecast_client.post(
            f"{base}/promotions",
            json={
                "evaluation_id": holdout["id"],
                "model_version_id": model["id"],
                "expected_evaluation_hash": holdout["evaluation_hash"],
                "expected_model_hash": model["model_hash"],
                "decision": "approve",
                "rationale": "Independent review of complete synthetic-only evidence.",
            },
            headers=auth_headers(reviewer),
        )

    assert approval_attempt.status_code == 409, approval_attempt.text
    assert approval_attempt.json()["error"]["code"] == "forecast_synthetic_promotion_blocked"
    with admin_engine.connect() as connection:
        assert (
            connection.scalar(
                text(
                    "SELECT count(*) FROM forecast_promotion_decisions WHERE tenant_id = :tenant_id"
                ),
                {"tenant_id": UUID(tenant["id"])},
            )
            == 0
        )


def test_0026_downgrade_directly_refuses_retained_m17_evidence(
    _clear_forecast_evidence, client, settings, migration_engine, admin_engine
) -> None:
    owner = register_user(client, f"m17-downgrade-owner-{uuid4().hex}@example.com")
    owner_headers = auth_headers(owner)
    tenant = create_tenant(
        client,
        owner,
        name="M17 downgrade guard tenant",
        company_name="M17 downgrade guard company",
        key=f"m17-downgrade-guard-{uuid4().hex}",
    )
    base = _base(tenant["id"])
    enabled_settings = settings.model_copy(update={"forecasting_enabled": True})

    with TestClient(create_app(enabled_settings), raise_server_exceptions=False) as forecast_client:
        created_dataset = forecast_client.post(
            f"{base}/datasets",
            json=_dataset_body(data_origin="synthetic_fixture"),
            headers=owner_headers,
        )
        assert created_dataset.status_code == 201, created_dataset.text
        assert created_dataset.json()["dataset"]["data_origin"] == "synthetic_fixture"

    with admin_engine.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT count(*) FROM forecast_dataset_versions WHERE tenant_id = :tenant_id"),
                {"tenant_id": UUID(tenant["id"])},
            )
            == 1
        )
    with pytest.raises(
        DBAPIError,
        match="cannot downgrade while immutable M17 forecasting evidence is retained",
    ):
        invoke_downgrade_function(migration_engine, "0026_forecasting_engine.py")

    with migration_engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
            "0029_operations_intelligence"
        )
        assert connection.scalar(text("SELECT current_user")) == "bf_migrator"
    with admin_engine.connect() as connection:
        assert (
            connection.scalar(
                text("SELECT count(*) FROM forecast_dataset_versions WHERE tenant_id = :tenant_id"),
                {"tenant_id": UUID(tenant["id"])},
            )
            == 1
        )
