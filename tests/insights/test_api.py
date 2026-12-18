import hashlib
import json

import pytest

import app.api.insights as insights_api
from app.api.deps import get_engine
from app.api.main import app
from app.insight_worker import process_backfill_one


def _seed_insight_with_evidence(engine, candidate_payload, source_payload, bundle_payload):
    from app.models.insights import InsightRevision, PreparedContext

    candidate = engine.insight_store.save_candidate(candidate_payload)
    source = engine.insight_store.save_source(
        {**source_payload, "candidate_id": candidate.candidate_id}
    )
    bundle = engine.insight_store.save_bundle(
        bundle_payload(candidate.candidate_id, source.source_id)
    )
    prepared = engine.insight_store.save_prepared_context(
        PreparedContext(
            candidate_id=candidate.candidate_id,
            bundle_id=bundle.bundle_id,
            question="What should I test?",
            constraints=["Keep claims attributed."],
            validation_status="valid",
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    insight = engine.insight_store.save_insight(
        InsightRevision(
            prepared_context_id=prepared.prepared_context_id,
            headline="Android control",
            explanation="A bounded change.",
            actual_change="Android added a control.",
            why_now="A release documented it.",
            personal_relevance="It informs device management.",
            takeaway="Verify it.",
            claims=[{"text": "A control was added.", "passage_ids": ["passage-fixture-1"]}],
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    return insight, source


def _backfill_payload(revision=1):
    return {
        "base_revision": revision,
        "targets": [
            {
                "url": "https://www.group-ib.com/blog/vwork-app-cloning-gigabud-goldfactory/",
                "purpose": "primary_incident",
                "question": "What campaign facts and malware behaviour are directly observed?",
            },
            {
                "url": "https://source.android.com/docs/devices/admin/managed-profiles",
                "purpose": "platform_behavior",
                "question": "What work-profile behaviour is documented by Android?",
            },
        ],
    }


def test_evidence_backfill_api_creates_an_idempotent_product_agnostic_request(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    """Catches an API path that accepts caller lineage or starts product-decision state."""
    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    headers = {**auth_headers, "Idempotency-Key": "gigabud-backfill-api-1"}

    first = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json=_backfill_payload(insight.revision),
        headers=headers,
    )
    repeated = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json=_backfill_payload(insight.revision),
        headers=headers,
    )

    assert first.status_code == 201
    assert repeated.status_code == 200
    assert repeated.json() == first.json()
    assert first.json()["candidate_id"] == engine.insight_store.get_candidate(
        engine.insight_store.get_prepared_context(insight.prepared_context_id).candidate_id
    ).candidate_id
    assert first.json()["state"] == "queued"
    assert [target["url"] for target in first.json()["targets"]] == [
        "https://www.group-ib.com/blog/vwork-app-cloning-gigabud-goldfactory",
        "https://source.android.com/docs/devices/admin/managed-profiles",
    ]
    assert [target["purpose"] for target in first.json()["targets"]] == [
        "primary_incident", "platform_behavior"
    ]
    assert not {"product_id", "review_id", "decision_case_id", "delivery_receipt_id"} & set(
        first.json()
    )


def test_insight_operation_detail_exposes_only_sanitized_status(client, auth_headers):
    engine = app.dependency_overrides[get_engine]()
    operation_id = "operation-status-fixture"
    reservation = engine.insight_store.reserve_budget(
        {
            "operation_id": operation_id,
            "operation_type": "triage",
            "policy_revision": "fixture-policy",
            "provider": "private-provider-name",
            "rate_revision": "fixture-rate",
            "maximum_micros": 100_000,
            "allowance_class": "sensing",
            "budget_window": "fixture-window",
            "state": "reserved",
        },
        allowance_micros=100_000,
    )
    assert reservation is not None
    engine.insight_store.claim_triage(operation_id)
    engine.insight_store.complete_triage(
        operation_id,
        {"decision": "keep", "source_text": "private source", "prompt": "private prompt"},
    )

    response = client.get(f"/insight-operations/{operation_id}", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "operation_id": operation_id,
        "triage_state": "complete",
        "search_expansion_state": None,
        "has_triage_result": True,
        "reservation": {
            "reservation_id": reservation.reservation_id,
            "state": "reserved",
            "allowance_class": "sensing",
            "maximum_micros": 100_000,
            "actual_micros": None,
        },
    }
    assert "private source" not in response.text
    assert "private prompt" not in response.text
    assert "private-provider-name" not in response.text


def test_insight_operation_detail_returns_not_found_for_unknown_operation(client, auth_headers):
    response = client.get("/insight-operations/not-recorded", headers=auth_headers)

    assert response.status_code == 404


def test_insight_operation_detail_requires_bearer_authentication(client):
    response = client.get("/insight-operations/not-recorded")

    assert response.status_code == 401


def test_insight_operation_detail_reports_reservation_without_triage(client, auth_headers):
    engine = app.dependency_overrides[get_engine]()
    operation_id = "reservation-only-fixture"
    reservation = engine.insight_store.reserve_budget(
        {
            "operation_id": operation_id,
            "operation_type": "triage",
            "policy_revision": "fixture-policy",
            "provider": "private-provider-name",
            "rate_revision": "fixture-rate",
            "maximum_micros": 50_000,
            "allowance_class": "sensing",
            "budget_window": "fixture-window",
            "state": "reserved",
        },
        allowance_micros=50_000,
    )
    assert reservation is not None

    response = client.get(f"/insight-operations/{operation_id}", headers=auth_headers)

    assert response.status_code == 200
    assert response.json() == {
        "operation_id": operation_id,
        "triage_state": None,
        "search_expansion_state": None,
        "has_triage_result": False,
        "reservation": {
            "reservation_id": reservation.reservation_id,
            "state": "reserved",
            "allowance_class": "sensing",
            "maximum_micros": 50_000,
            "actual_micros": None,
        },
    }


def test_evidence_backfill_api_rejects_changed_replays_and_invalid_bases(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    """Catches a retry widening targets or a request attached to a missing/stale Insight."""
    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    headers = {**auth_headers, "Idempotency-Key": "gigabud-backfill-api-conflict"}
    assert client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json=_backfill_payload(insight.revision),
        headers=headers,
    ).status_code == 201

    changed = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json={
            "base_revision": insight.revision,
            "targets": [{
                "url": "https://example.test/unapproved-expansion",
                "purpose": "independent_corroboration",
                "question": "What independently corroborates the campaign?",
            }],
        },
        headers=headers,
    )
    widened = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json={
            **_backfill_payload(insight.revision),
            "targets": [
                *_backfill_payload(insight.revision)["targets"],
                {
                    "url": "https://example.test/unapproved-third-source",
                    "purpose": "independent_corroboration",
                    "question": "What new source should be added?",
                },
            ],
        },
        headers=headers,
    )
    missing = client.post(
        "/insights/missing-insight/evidence-backfills",
        json=_backfill_payload(),
        headers={**auth_headers, "Idempotency-Key": "backfill-missing"},
    )
    stale = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json=_backfill_payload(insight.revision + 1),
        headers={**auth_headers, "Idempotency-Key": "backfill-stale"},
    )
    caller_candidate = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json={**_backfill_payload(insight.revision), "candidate_id": "caller-selected"},
        headers={**auth_headers, "Idempotency-Key": "backfill-caller-candidate"},
    )
    unsafe_target = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json={
            "base_revision": insight.revision,
            "targets": [{
                "url": "file:///private/source",
                "purpose": "primary_incident",
                "question": "What is directly observed?",
            }],
        },
        headers={**auth_headers, "Idempotency-Key": "backfill-unsafe-target"},
    )

    assert changed.status_code == 409
    assert widened.status_code == 409
    assert missing.status_code == 404
    assert stale.status_code == 404
    assert caller_candidate.status_code == 422
    assert unsafe_target.status_code == 422


def test_evidence_backfill_worker_tick_advances_only_the_named_backfill(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    """Catches a control-plane tick falling through to the generic worker queue."""
    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    created = client.post(
        f"/insights/{insight.insight_id}/evidence-backfills",
        json=_backfill_payload(insight.revision),
        headers={**auth_headers, "Idempotency-Key": "scoped-backfill-endpoint"},
    )
    backfill_id = created.json()["backfill_id"]
    unrelated, _ = engine.insight_store.create_idempotent_job(
        "fixture-reviewer",
        "unrelated-learning-job",
        "unrelated-learning-job-hash",
        {
            "candidate_id": created.json()["candidate_id"],
            "context_revision": "fixture-v1",
            "purpose": "learning",
        },
    )

    async def tick(store, requested_backfill_id):
        return await process_backfill_one(store, requested_backfill_id, object())

    monkeypatch.setattr(insights_api, "run_oauth_backfill_worker_tick", tick)
    response = client.post(f"/evidence-backfills/{backfill_id}/worker-tick", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["state"] == "waiting_research"
    assert engine.insight_store.get_job(unrelated.job_id).state == "queued"


def test_scoped_candidate_worker_tick_never_falls_through_to_generic_work(
    client, auth_headers, candidate_payload, source_payload, monkeypatch
):
    """The Candidate endpoint may initialize only its named, marked job."""
    engine = app.dependency_overrides[get_engine]()
    candidate = engine.insight_store.save_candidate(candidate_payload)
    engine.insight_store.save_source({**source_payload, "candidate_id": candidate.candidate_id})
    unrelated = engine.insight_store.create_job(
        {
            "candidate_id": candidate.candidate_id,
            "context_revision": "generic-fixture-v1",
            "purpose": "learning",
        }
    )

    async def tick(store, requested_candidate_id):
        store.ensure_scoped_candidate_job(requested_candidate_id)
        return None

    monkeypatch.setattr(insights_api, "run_oauth_scoped_candidate_worker_tick", tick)
    response = client.post(
        f"/insight-candidates/{candidate.candidate_id}/worker-tick", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json()["candidate_id"] == candidate.candidate_id
    assert response.json()["state"] == "queued"
    assert response.json()["completion_disposition"] is None
    assert engine.insight_store.get_job(unrelated.job_id).state == "queued"


def test_scoped_candidate_worker_tick_replays_its_completed_insight_id(
    client, auth_headers, candidate_payload, source_payload, monkeypatch
):
    """A transport retry must retain the reviewable Insight identifier."""
    from app.models.insights import InsightRevision, PreparedContext

    engine = app.dependency_overrides[get_engine]()
    store = engine.insight_store
    candidate = store.save_candidate(candidate_payload)
    source = store.save_source({**source_payload, "candidate_id": candidate.candidate_id})
    scoped = store.ensure_scoped_candidate_job(candidate.candidate_id)
    claimed = store.claim_scoped_candidate_job(candidate.candidate_id)
    prepared = PreparedContext(
        candidate_id=candidate.candidate_id,
        bundle_id=scoped.bundle_id,
        question="What changed?",
        validation_status="valid",
        context_revision=scoped.context_revision,
    )
    insight = InsightRevision(
        prepared_context_id=prepared.prepared_context_id,
        headline="Scoped learning",
        explanation="Only the stored source was used.",
        actual_change="A bounded source was reviewed.",
        why_now="The explicit Candidate was requested.",
        personal_relevance="It answers the requested question.",
        takeaway="Review the evidence.",
        claims=[
            {"text": "A bounded source was reviewed.", "passage_ids": [f"{source.source_id}:0"]}
        ],
        context_revision=scoped.context_revision,
    )
    store.complete_job_analysis(claimed.job_id, claimed.lease_token, prepared, insight)

    async def tick(store, requested_candidate_id):
        return None

    monkeypatch.setattr(insights_api, "run_oauth_scoped_candidate_worker_tick", tick)
    response = client.post(
        f"/insight-candidates/{candidate.candidate_id}/worker-tick", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json()["state"] == "complete"
    assert response.json()["insight_id"] == insight.insight_id


def test_reconcile_native_supplier_duplicate_previews_then_closes_only_named_job(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    from app.models.insights import InsightRevision, PreparedContext

    store = app.dependency_overrides[get_engine]().insight_store
    candidate = store.save_candidate(candidate_payload)
    source = store.save_source({**source_payload, "candidate_id": candidate.candidate_id})
    manual_bundle = store.save_bundle({
        **bundle_payload(candidate.candidate_id, source.source_id),
        "provenance_status": "unknown",
        "context_revision": "s2k-native-v1",
    })
    generic = store.create_job({
        "candidate_id": candidate.candidate_id,
        "bundle_id": manual_bundle.bundle_id,
        "context_revision": "s2k-native-v1",
        "purpose": "learning",
    })
    scoped = store.ensure_scoped_candidate_job(candidate.candidate_id)
    claimed = store.claim_scoped_candidate_job(candidate.candidate_id)
    prepared = PreparedContext(
        candidate_id=candidate.candidate_id,
        bundle_id=scoped.bundle_id,
        question="What changed?",
        validation_status="valid",
        context_revision=scoped.context_revision,
    )
    insight = InsightRevision(
        prepared_context_id=prepared.prepared_context_id,
        headline="Scoped learning",
        explanation="Only the stored source was used.",
        actual_change="A bounded source was reviewed.",
        why_now="The explicit Candidate was requested.",
        personal_relevance="It answers the requested question.",
        takeaway="Review the evidence.",
        claims=[{
            "text": "A bounded source was reviewed.",
            "passage_ids": [f"{source.source_id}:0"],
        }],
        context_revision=scoped.context_revision,
    )
    store.complete_job_analysis(claimed.job_id, claimed.lease_token, prepared, insight)
    route = f"/insight-jobs/{generic.job_id}/reconcile-native-supplier-duplicate"
    body = {"scoped_job_id": scoped.job_id}

    mismatch = client.post(
        route,
        json={"scoped_job_id": generic.job_id, "apply": True},
        headers=auth_headers,
    )
    preview = client.post(route, json=body, headers=auth_headers)
    assert mismatch.status_code == 409
    assert preview.status_code == 200
    assert preview.json()["state"] == "queued"
    assert preview.json()["changed"] is False
    assert store.get_job(generic.job_id).state == "queued"

    applied = client.post(route, json={**body, "apply": True}, headers=auth_headers)
    repeated = client.post(route, json={**body, "apply": True}, headers=auth_headers)
    assert applied.status_code == 200
    assert applied.json()["state"] == "complete"
    assert applied.json()["completion_disposition"] == "no_new_learning"
    assert applied.json()["changed"] is True
    assert repeated.json()["changed"] is False
    assert store.get_job(scoped.job_id).completion_disposition == "ready"
    assert store.get_insight(insight.insight_id) == insight


def test_reconcile_native_supplier_duplicate_rejects_non_native_job(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    store = app.dependency_overrides[get_engine]().insight_store
    candidate = store.save_candidate(candidate_payload)
    source = store.save_source({**source_payload, "candidate_id": candidate.candidate_id})
    bundle = store.save_bundle(bundle_payload(candidate.candidate_id, source.source_id))
    generic = store.create_job({
        "candidate_id": candidate.candidate_id,
        "bundle_id": bundle.bundle_id,
        "context_revision": "s2k-native-v1",
        "purpose": "learning",
    })
    scoped = store.ensure_scoped_candidate_job(candidate.candidate_id)
    response = client.post(
        f"/insight-jobs/{generic.job_id}/reconcile-native-supplier-duplicate",
        json={"scoped_job_id": scoped.job_id, "apply": True},
        headers=auth_headers,
    )
    assert response.status_code == 409
    assert store.get_job(generic.job_id).state == "queued"


def test_reused_key_with_changed_body_conflicts(client, auth_headers, candidate_payload):
    headers = {**auth_headers, "Idempotency-Key": "candidate-fixture-1"}
    first = client.post("/insight-candidates", json=candidate_payload, headers=headers)
    repeated = client.post("/insight-candidates", json=candidate_payload, headers=headers)
    changed = client.post(
        "/insight-candidates",
        json={**candidate_payload, "subject": "Different"},
        headers=headers,
    )

    assert first.status_code == 201
    assert repeated.status_code == 200
    assert repeated.json()["candidate_id"] == first.json()["candidate_id"]
    assert changed.status_code == 409


def test_migration_import_requires_the_saved_inventory_hash(
    client, auth_headers, candidate_payload
):
    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-key"},
    )
    assert candidate.status_code == 201

    inventory = client.post("/insight-migration-inventories", headers=auth_headers)
    assert inventory.status_code == 201
    body = inventory.json()

    rejected = client.post(
        f"/insight-migration-inventories/{body['inventory_id']}/import",
        json={"inventory_hash": "0" * 64, "batch_size": 100},
        headers=auth_headers,
    )
    accepted = client.post(
        f"/insight-migration-inventories/{body['inventory_id']}/import",
        json={"inventory_hash": body["inventory_hash"], "batch_size": 100},
        headers=auth_headers,
    )

    assert rejected.status_code == 409
    assert accepted.status_code == 202
    assert accepted.json() == {
        "inventory_id": body["inventory_id"],
        "imported_count": 1,
        "complete": True,
    }


def test_missing_inventory_is_a_404_not_a_conflict(client, auth_headers):
    response = client.post(
        "/insight-migration-inventories/inventory-absent/import",
        json={"inventory_hash": "0" * 64},
        headers=auth_headers,
    )

    assert response.status_code == 404


def test_saved_inventory_is_readable_back(client, auth_headers, candidate_payload):
    client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-key"},
    )
    created = client.post("/insight-migration-inventories", headers=auth_headers).json()

    fetched = client.get(
        f"/insight-migration-inventories/{created['inventory_id']}", headers=auth_headers
    )

    assert fetched.status_code == 200
    assert fetched.json() == created


def test_migration_overlay_requires_release_flag(
    client, auth_headers, candidate_payload, monkeypatch
):
    from config import settings

    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-key"},
    )
    assert candidate.status_code == 201
    inventory = client.post("/insight-migration-inventories", headers=auth_headers).json()
    imported = client.post(
        f"/insight-migration-inventories/{inventory['inventory_id']}/import",
        json={"inventory_hash": inventory["inventory_hash"]},
        headers=auth_headers,
    )
    assert imported.status_code == 202

    blocked = client.post(
        f"/insight-migration-inventories/{inventory['inventory_id']}/overlay",
        json={"inventory_hash": inventory["inventory_hash"], "enabled": True},
        headers=auth_headers,
    )
    monkeypatch.setattr(settings, "INSIGHT_MIGRATION_ACTIVATION_ENABLED", True)
    enabled = client.post(
        f"/insight-migration-inventories/{inventory['inventory_id']}/overlay",
        json={"inventory_hash": inventory["inventory_hash"], "enabled": True},
        headers=auth_headers,
    )
    disabled = client.post(
        f"/insight-migration-inventories/{inventory['inventory_id']}/overlay",
        json={"inventory_hash": inventory["inventory_hash"], "enabled": False},
        headers=auth_headers,
    )

    assert blocked.status_code == 409
    assert enabled.json() == {"inventory_id": inventory["inventory_id"], "enabled": True}
    assert disabled.json() == {"inventory_id": inventory["inventory_id"], "enabled": False}


def test_migration_overlay_status_is_authenticated_and_distinguishes_absent_from_disabled(
    client, auth_headers, candidate_payload, monkeypatch
):
    from config import settings

    missing = client.get(
        "/insight-migration-inventories/missing/overlay", headers=auth_headers
    )
    assert missing.status_code == 404
    client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "overlay-status-candidate"},
    )
    inventory = client.post("/insight-migration-inventories", headers=auth_headers).json()
    path = f"/insight-migration-inventories/{inventory['inventory_id']}/overlay"
    assert client.get(path).status_code == 401
    expected = {
        "inventory_id": inventory["inventory_id"],
        "inventory_hash": inventory["inventory_hash"],
        "inventory_kind": "insight",
        "overlay_present": False,
        "enabled": False,
    }
    assert client.get(path, headers=auth_headers).json() == expected

    client.post(
        f"/insight-migration-inventories/{inventory['inventory_id']}/import",
        json={"inventory_hash": inventory["inventory_hash"]},
        headers=auth_headers,
    )
    monkeypatch.setattr(settings, "INSIGHT_MIGRATION_ACTIVATION_ENABLED", True)
    assert client.post(
        path,
        json={"inventory_hash": inventory["inventory_hash"], "enabled": True},
        headers=auth_headers,
    ).status_code == 200
    assert client.get(path, headers=auth_headers).json() == {
        **expected, "overlay_present": True, "enabled": True,
    }
    monkeypatch.setattr(settings, "INSIGHT_MIGRATION_ACTIVATION_ENABLED", False)
    assert client.post(
        path,
        json={"inventory_hash": inventory["inventory_hash"], "enabled": False},
        headers=auth_headers,
    ).status_code == 200
    assert client.get(path, headers=auth_headers).json() == {
        **expected, "overlay_present": True,
    }


def test_intake_routes_require_bearer_authentication(client, candidate_payload):
    response = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={"Idempotency-Key": "unauthenticated"},
    )

    assert response.status_code == 401


def test_intake_routes_require_an_idempotency_key(client, auth_headers, candidate_payload):
    response = client.post("/insight-candidates", json=candidate_payload, headers=auth_headers)

    assert response.status_code == 422


def test_source_and_bundle_intake_validate_references(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-for-source"},
    )
    assert candidate.status_code == 201

    bad_source = client.post(
        "/insight-sources",
        json={**source_payload, "candidate_id": "missing-candidate"},
        headers={**auth_headers, "Idempotency-Key": "bad-source"},
    )
    assert bad_source.status_code == 404

    source = client.post(
        "/insight-sources",
        json={**source_payload, "candidate_id": candidate.json()["candidate_id"]},
        headers={**auth_headers, "Idempotency-Key": "valid-source"},
    )
    assert source.status_code == 201

    bad_bundle = client.post(
        "/insight-evidence",
        json=bundle_payload(candidate.json()["candidate_id"], "not-a-source"),
        headers={**auth_headers, "Idempotency-Key": "bad-bundle"},
    )
    assert bad_bundle.status_code == 422


def test_identical_source_submission_returns_the_existing_source(
    client, auth_headers, candidate_payload, source_payload
):
    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-for-dedupe"},
    ).json()
    content = source_payload["content"]
    payload = {
        **source_payload,
        "candidate_id": candidate["candidate_id"],
        "content_hash": hashlib.sha256(content.encode()).hexdigest(),
    }

    first = client.post(
        "/insight-sources", json=payload, headers={**auth_headers, "Idempotency-Key": "source-1"}
    )
    second = client.post(
        "/insight-sources", json=payload, headers={**auth_headers, "Idempotency-Key": "source-2"}
    )

    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["source_id"] == first.json()["source_id"]


def test_novelty_lookup_returns_only_known_source_hashes(
    client, auth_headers, candidate_payload, source_payload
):
    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-for-novelty"},
    ).json()
    client.post(
        "/insight-sources",
        json={**source_payload, "candidate_id": candidate["candidate_id"]},
        headers={**auth_headers, "Idempotency-Key": "source-for-novelty"},
    )

    response = client.post(
        "/insight-triage/novelty",
        json={"content_hashes": [source_payload["content_hash"], "b" * 64]},
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json() == {"known_content_hashes": [source_payload["content_hash"]]}

    same_interest = client.post(
        "/insight-triage/novelty",
        json={
            "content_hashes": [source_payload["content_hash"]],
            "interest_id": "android-enterprise-isolation",
        },
        headers=auth_headers,
    )
    other_interest = client.post(
        "/insight-triage/novelty",
        json={
            "content_hashes": [source_payload["content_hash"]],
            "interest_id": "personal-ai-agent-market",
        },
        headers=auth_headers,
    )
    assert same_interest.status_code == other_interest.status_code == 200
    assert same_interest.json() == {"known_content_hashes": [source_payload["content_hash"]]}
    assert other_interest.json() == {"known_content_hashes": []}

    second_candidate = client.post(
        "/insight-candidates",
        json={**candidate_payload, "question_ids": ["personal-ai-agent-market"]},
        headers={**auth_headers, "Idempotency-Key": "other-interest-candidate"},
    ).json()
    second_source = client.post(
        "/insight-sources",
        json={**source_payload, "candidate_id": second_candidate["candidate_id"]},
        headers={**auth_headers, "Idempotency-Key": "other-interest-source"},
    )
    assert second_source.status_code == 201
    both = client.post(
        "/insight-triage/novelty",
        json={
            "content_hashes": [source_payload["content_hash"]],
            "interest_id": "personal-ai-agent-market",
        },
        headers=auth_headers,
    )
    assert both.json() == {"known_content_hashes": [source_payload["content_hash"]]}


def test_semantic_triage_reserves_before_calling_the_model(client, auth_headers, monkeypatch):
    from config import settings

    class FixtureLLM:
        calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            return json.dumps({
                "disposition": "admit", "relevance": "relevant",
                "novelty": "meaningful_delta", "reason": "New evidence.",
            })

    engine = app.dependency_overrides[get_engine]()
    engine.llm = FixtureLLM()
    monkeypatch.setattr(settings, "INTELLIGENCE_SENSING_ALLOWANCE_MICROS", 10)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates")
    response = client.post(
        "/insight-triage",
        json={
            "question": "What changed?", "title": "Change", "content": "Evidence.",
            "operation_id": "triage-api", "policy_revision": "fixture-v1", "provider": "fixture",
            "rate_revision": "fixture-rates", "maximum_micros": 10, "actual_micros": 4,
        },
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["disposition"] == "admit"
    assert engine.insight_store.operational_summary()["cost_micros"]["finalized"] == 4
    assert engine.llm.calls == 1

    repeated = client.post(
        "/insight-triage",
        json={
            "question": "What changed?", "title": "Change", "content": "Evidence.",
            "operation_id": "triage-api", "policy_revision": "fixture-v1", "provider": "fixture",
            "rate_revision": "fixture-rates", "maximum_micros": 10, "actual_micros": 4,
        },
        headers=auth_headers,
    )
    assert repeated.json() == response.json()
    assert engine.llm.calls == 1


def _write_interest_triage_context(tmp_path):
    context = tmp_path / "decision-context" / "core"
    context.mkdir(exist_ok=True)
    (context / "signal-interest-context.yaml").write_text(
        "revision: fixture-v1\n"
        "interests:\n"
        "  - id: learning-loop\n"
        "    question: What should I test?\n"
        "    constraints:\n"
        "      - Keep claims attributed.\n",
        encoding="utf-8",
    )


def _interest_triage_payload(interest_id: str, operation_id: str = "interest-triage"):
    return {
        "interest_id": interest_id,
        "title": "Change",
        "content": "Evidence.",
        "operation_id": operation_id,
        "policy_revision": "fixture-v1",
        "provider": "oauth",
        "rate_revision": "fixture-rates",
        "maximum_micros": 10,
        "actual_micros": 1,
    }


def test_interest_triage_resolves_question_inside_engine(
    client, auth_headers, monkeypatch, tmp_path
):
    _write_interest_triage_context(tmp_path)
    captured = {}
    engine = app.dependency_overrides[get_engine]()
    product_decision_llm = object()
    s2k_llm = object()
    s2k_factory_calls = []
    engine.llm = product_decision_llm
    monkeypatch.setattr(
        insights_api,
        "build_s2k_llm_provider",
        lambda operation_id: (s2k_factory_calls.append(operation_id), s2k_llm)[1],
    )
    triage_calls = 0

    async def capture_triage(**kwargs):
        nonlocal triage_calls
        triage_calls += 1
        captured.update(kwargs)
        return insights_api.TriageDecision(
            disposition="admit",
            relevance="relevant",
            novelty="meaningful_delta",
            reason="New evidence.",
        )

    monkeypatch.setattr(insights_api, "triage_with_reservation", capture_triage)
    monkeypatch.setattr(insights_api, "utc_day_window", lambda: "2026-09-21")

    payload = _interest_triage_payload("learning-loop")
    response = client.post(
        "/insight-triage/interest",
        json=payload,
        headers=auth_headers,
    )
    monkeypatch.setattr(
        insights_api,
        "build_s2k_llm_provider",
        lambda _operation_id: (_ for _ in ()).throw(
            ValueError("bridge unavailable after first call")
        ),
    )
    repeated = client.post("/insight-triage/interest", json=payload, headers=auth_headers)

    assert response.status_code == 200
    assert repeated.json() == response.json()
    assert captured["question"] == "What should I test?"
    assert captured["constraints"] == ["Keep claims attributed."]
    assert captured["reservation_payload"]["budget_window"] == "2026-09-21"
    assert captured["llm"] is s2k_llm
    assert s2k_factory_calls == [payload["operation_id"]]
    assert engine.llm is product_decision_llm
    assert triage_calls == 1


def test_interest_triage_transport_failure_keeps_unknown_reservation_and_prevents_duplicate_call(
    client, auth_headers, monkeypatch, tmp_path
):
    from config import settings

    _write_interest_triage_context(tmp_path)
    monkeypatch.setattr(settings, "INTELLIGENCE_SENSING_ALLOWANCE_MICROS", 10)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates")
    engine = app.dependency_overrides[get_engine]()

    class BrokenLLM:
        calls = 0

        async def complete(self, messages, **_kwargs):
            self.calls += 1
            raise RuntimeError("fixture transport failure")

    provider = BrokenLLM()
    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", lambda _operation_id: provider)
    payload = _interest_triage_payload("learning-loop", "transport-failed-once")

    with pytest.raises(RuntimeError, match="fixture transport failure"):
        client.post("/insight-triage/interest", json=payload, headers=auth_headers)
    first_summary = engine.insight_store.operational_summary()
    assert first_summary["cost_micros"] == {"reserved": 10, "finalized": 0, "unknown": 10}
    assert first_summary["candidates"] == 0
    assert engine.insight_store.list_insights() == []

    repeated = client.post("/insight-triage/interest", json=payload, headers=auth_headers)

    assert repeated.status_code == 409
    assert repeated.json()["detail"] == "triage_in_progress"
    assert provider.calls == 1
    assert engine.insight_store.operational_summary()["cost_micros"] == first_summary["cost_micros"]


def test_interest_triage_definite_rejection_is_terminal_typed_and_costs_nothing(
    client, auth_headers, monkeypatch, tmp_path
):
    """A provider refusal before any completion must not look like an uncertain call.

    The caller can then record a definite failure instead of holding every later
    intake behind it, and the refused operation is never sent to a model again.
    """
    from app.llm.s2k_bridge import S2KBridgeError
    from config import settings

    _write_interest_triage_context(tmp_path)
    monkeypatch.setattr(settings, "INTELLIGENCE_SENSING_ALLOWANCE_MICROS", 10)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates")
    engine = app.dependency_overrides[get_engine]()

    class RefusingLLM:
        calls = 0

        async def complete(self, messages, **_kwargs):
            self.calls += 1
            raise S2KBridgeError(
                "authentication_failed",
                attempts=[{
                    "provider": "openai-codex", "outcome": "failed",
                    "error_type": "authentication_failed", "retryable": False,
                    "cause": {"exception": "AuthenticationError", "status": 401},
                }],
            )

    provider = RefusingLLM()
    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", lambda _operation_id: provider)
    payload = _interest_triage_payload("learning-loop", "refused-before-completion")

    response = client.post("/insight-triage/interest", json=payload, headers=auth_headers)
    repeated = client.post("/insight-triage/interest", json=payload, headers=auth_headers)
    status_response = client.get(
        f"/insight-operations/{payload['operation_id']}", headers=auth_headers
    )

    expected = {"code": "inference_rejected", "kind": "authentication_failed"}
    assert response.status_code == 503
    assert response.json()["detail"] == expected
    assert repeated.status_code == 503
    assert repeated.json()["detail"] == expected
    assert provider.calls == 1
    assert status_response.json()["triage_state"] == "failed"
    assert status_response.json()["has_triage_result"] is False
    assert status_response.json()["reservation"]["state"] == "finalized"
    assert status_response.json()["reservation"]["actual_micros"] == 0
    assert engine.insight_store.operational_summary()["cost_micros"] == {
        "reserved": 0, "finalized": 0, "unknown": 0,
    }


def test_interest_triage_rejects_unknown_id_before_model(
    client, auth_headers, monkeypatch, tmp_path
):
    _write_interest_triage_context(tmp_path)

    def provider_must_not_be_built(_operation_id):
        raise AssertionError("S2K provider must not build for an unknown interest")

    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", provider_must_not_be_built)

    async def must_not_run(**kwargs):
        raise AssertionError("semantic triage must not run for an unknown interest")

    monkeypatch.setattr(insights_api, "triage_with_reservation", must_not_run)

    response = client.post(
        "/insight-triage/interest",
        json=_interest_triage_payload("unknown"),
        headers=auth_headers,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "unknown_interest_id"


def test_job_intake_is_idempotent_and_requires_an_existing_candidate(
    client, auth_headers, candidate_payload
):
    candidate = client.post(
        "/insight-candidates",
        json=candidate_payload,
        headers={**auth_headers, "Idempotency-Key": "candidate-for-job"},
    ).json()
    payload = {
        "candidate_id": candidate["candidate_id"],
        "context_revision": "fixture-context-v1",
        "purpose": "learning",
        "bundle_id": None,
    }
    headers = {**auth_headers, "Idempotency-Key": "job-fixture-1"}

    first = client.post("/insight-jobs", json=payload, headers=headers)
    repeated = client.post("/insight-jobs", json=payload, headers=headers)
    detail = client.get(f"/insight-jobs/{first.json()['job_id']}", headers=auth_headers)

    assert first.status_code == 202
    assert repeated.status_code == 200
    assert repeated.json()["job_id"] == first.json()["job_id"]
    assert detail.json()["state"] == "queued"


def test_budget_denial_never_creates_a_paid_reservation(client, auth_headers):
    response = client.post(
        "/insight-budget/reservations",
        json={
            "operation_id": "fixture-paid-operation",
            "operation_type": "analysis",
            "policy_revision": "fixture-policy-v1",
            "provider": "fixture-provider",
            "rate_revision": "fixture-rates-v1",
            "maximum_micros": 1,
            "allowance_class": "sensing",
        },
        headers={**auth_headers, "Idempotency-Key": "budget-denied"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "budget_denied"


def test_primary_search_reservation_is_default_off_and_one_call_only(
    client, auth_headers, monkeypatch,
):
    import app.api.insight_budget as budget_api
    from config import settings

    query_hash = hashlib.sha256(b"official change log").hexdigest()
    interest = "learning-loop"
    cycle = "scheduled-2026-09-27T16:20Z"
    operation_id = "s2k-search:" + hashlib.sha256(
        f"{cycle}\n{interest}\n{query_hash}".encode()
    ).hexdigest()
    payload = {
        "operation_id": operation_id,
        "cycle_id": cycle,
        "interest_id": interest,
        "query_sha256": query_hash,
        "policy_revision": "fixture-search-v1",
        "rate_revision": "fixture-search-rates-v1",
        "maximum_micros": 100,
    }
    headers = {**auth_headers, "Idempotency-Key": operation_id}
    path = "/insight-budget/search-reservations"

    # Pin the first window too: with only the later one pinned, a run on the
    # real UTC day 2026-09-28 put both reservations in the same daily window.
    monkeypatch.setattr(budget_api, "utc_day_window", lambda: "2026-09-27")
    denied = client.post(path, json=payload, headers=headers)
    assert denied.status_code == 409
    assert denied.json()["detail"] == "budget_denied"

    monkeypatch.setattr(settings, "INTELLIGENCE_SEARCH_ALLOWANCE_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_SEARCH_MAXIMUM_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_SEARCH_RATE_REVISION", "fixture-search-rates-v1")
    created = client.post(path, json=payload, headers=headers)
    repeated = client.post(path, json=payload, headers=headers)
    assert created.status_code == 201
    assert repeated.status_code == 200
    assert repeated.json()["reservation_id"] == created.json()["reservation_id"]
    assert created.json()["allowance_class"] == "search_acquisition"
    assert created.json()["budget_window"] is not None

    changed = client.post(path, json={**payload, "maximum_micros": 99}, headers=headers)
    assert changed.status_code == 409
    assert changed.json()["detail"] == "operation_id_conflict"

    another_query = hashlib.sha256(b"another official change log").hexdigest()
    another_id = "s2k-search:" + hashlib.sha256(
        f"{cycle}\n{interest}\n{another_query}".encode()
    ).hexdigest()
    over_daily = client.post(path, json={
        **payload, "query_sha256": another_query, "operation_id": another_id,
    }, headers={**auth_headers, "Idempotency-Key": another_id})
    assert over_daily.status_code == 409
    assert over_daily.json()["detail"] == "budget_denied"

    monkeypatch.setattr(budget_api, "utc_day_window", lambda: "2026-09-28")
    later_cycle = "scheduled-2026-09-28T16:20Z"
    later_id = "s2k-search:" + hashlib.sha256(
        f"{later_cycle}\n{interest}\n{query_hash}".encode()
    ).hexdigest()
    later = client.post(path, json={
        **payload, "cycle_id": later_cycle, "operation_id": later_id,
    }, headers={**auth_headers, "Idempotency-Key": later_id})
    assert later.status_code == 201
    assert later.json()["reservation_id"] != created.json()["reservation_id"]
    assert later.json()["budget_window"] == "2026-09-28"

    mismatched_key = client.post(path, json=payload, headers={
        **auth_headers, "Idempotency-Key": "different",
    })
    assert mismatched_key.status_code == 422


def test_insight_evidence_response_shape_includes_stored_context_and_excludes_uncited_passages(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    def bundle_with_uncited_passage(candidate_id, source_id):
        payload = bundle_payload(candidate_id, source_id)
        payload["passages"].append(
            {
                "passage_id": "passage-fixture-uncited",
                "source_id": source_id,
                "locator": "uncited statement",
                "text": "This uncited passage must remain private.",
                "role": "enrichment",
            }
        )
        return payload

    engine = app.dependency_overrides[get_engine]()
    insight, source = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_with_uncited_passage
    )

    response = client.get(
        f"/insights/{insight.insight_id}/evidence?revision=1", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == {
        "insight_id": insight.insight_id,
        "revision": 1,
        "candidate_id": source.candidate_id,
        "question": "What should I test?",
        "constraints": ["Keep claims attributed."],
        "sources": [
            {
                "source_id": source.source_id,
                "origin": "user_supplied",
                "acquisition_status": "ok",
                "retrieved_at": "2026-09-08T00:00:00Z",
                "url": None,
                "legacy_reference": None,
            }
        ],
        "passages": [
            {
                "passage_id": "passage-fixture-1",
                "source_id": source.source_id,
                "locator": "user statement",
                "text": "The user observed selected intent sharing in a managed work profile.",
                "role": "seed",
            }
        ],
        "claim_passage_links": [{"claim_index": 0, "passage_ids": ["passage-fixture-1"]}],
        "coarse_evidence": True,
    }


def test_insight_evidence_rejects_a_stale_revision(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )

    response = client.get(
        f"/insights/{insight.insight_id}/evidence?revision=2", headers=auth_headers
    )

    assert response.status_code == 409


def test_list_insights_since_excludes_an_older_insight(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )

    response = client.get(
        "/insights?since=2999-01-01T00:00:00Z", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}
    assert insight.insight_id not in {item["insight_id"] for item in response.json()["items"]}


def test_list_insights_cursor_pages_without_a_second_consumer_ledger(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    first, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    changed_source = "A distinct second source fixture."
    second, _ = _seed_insight_with_evidence(
        engine,
        {**candidate_payload, "subject": "Second incremental fixture"},
        {
            **source_payload,
            "content": changed_source,
            "content_hash": hashlib.sha256(changed_source.encode()).hexdigest(),
        },
        bundle_payload,
    )

    first_page = client.get("/insights?limit=1", headers=auth_headers)
    assert first_page.status_code == 200
    cursor = first_page.json()["next_cursor"]
    assert cursor is not None

    second_page = client.get(f"/insights?after={cursor}&limit=1", headers=auth_headers)
    assert second_page.status_code == 200
    terminal_cursor = second_page.json()["next_cursor"]
    assert terminal_cursor is not None
    empty_page = client.get(f"/insights?after={terminal_cursor}&limit=1", headers=auth_headers)
    assert empty_page.status_code == 200
    assert empty_page.json() == {"items": [], "next_cursor": None}
    returned_ids = {
        item["insight_id"]
        for item in first_page.json()["items"] + second_page.json()["items"]
    }
    assert returned_ids == {
        first.insight_id,
        second.insight_id,
    }
    for item in first_page.json()["items"] + second_page.json()["items"]:
        assert "knowledge_verdict" in item
        assert item["knowledge_verdict"] is None


def test_list_insights_cursor_keeps_its_since_boundary_when_omitted_on_next_page(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    first, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    changed_source = "A distinct since cursor fixture."
    second, _ = _seed_insight_with_evidence(
        engine,
        {**candidate_payload, "subject": "Second since cursor fixture"},
        {
            **source_payload,
            "content": changed_source,
            "content_hash": hashlib.sha256(changed_source.encode()).hexdigest(),
        },
        bundle_payload,
    )

    first_page = client.get(
        "/insights?since=2020-01-01T00:00:00Z&limit=1", headers=auth_headers
    )
    cursor = first_page.json()["next_cursor"]
    second_page = client.get(f"/insights?after={cursor}&limit=1", headers=auth_headers)

    assert second_page.status_code == 200
    returned_ids = {
        item["insight_id"]
        for item in first_page.json()["items"] + second_page.json()["items"]
    }
    assert returned_ids == {
        first.insight_id,
        second.insight_id,
    }
    for item in first_page.json()["items"] + second_page.json()["items"]:
        assert "knowledge_verdict" in item
        assert item["knowledge_verdict"] is None


def test_list_insights_cursor_rejects_a_different_since_boundary(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    _seed_insight_with_evidence(engine, candidate_payload, source_payload, bundle_payload)
    changed_source = "A distinct cursor-boundary fixture."
    _seed_insight_with_evidence(
        engine,
        {**candidate_payload, "subject": "Second cursor boundary fixture"},
        {
            **source_payload,
            "content": changed_source,
            "content_hash": hashlib.sha256(changed_source.encode()).hexdigest(),
        },
        bundle_payload,
    )

    first_page = client.get("/insights?limit=1", headers=auth_headers)
    cursor = first_page.json()["next_cursor"]
    response = client.get(
        f"/insights?since=2026-09-16T00:00:00Z&after={cursor}", headers=auth_headers
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "cursor since boundary does not match request"


def test_insight_list_defaults_to_current_and_filters_before_pagination(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    engine = app.dependency_overrides[get_engine]()
    store = engine.insight_store
    old, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )
    corrected = store.save_insight({
        **old.model_dump(mode="json"),
        "insight_id": "corrected-current-insight",
        "supersedes_insight_id": old.insight_id,
        "question_ids": ["android-enterprise-isolation"],
    })
    other_content = "A distinct current Insight source."
    other, _ = _seed_insight_with_evidence(
        engine,
        {**candidate_payload, "subject": "Other current Insight"},
        {**source_payload, "content": other_content,
         "content_hash": hashlib.sha256(other_content.encode()).hexdigest()},
        bundle_payload,
    )

    page = client.get("/insights?limit=1", headers=auth_headers)
    assert page.status_code == 200
    next_page = client.get(
        "/insights", params={"limit": 1, "after": page.json()["next_cursor"]},
        headers=auth_headers,
    )
    assert next_page.status_code == 200
    assert {item["insight_id"] for item in page.json()["items"] + next_page.json()["items"]} == {
        corrected.insight_id, other.insight_id
    }
    assert client.get(f"/insights/{old.insight_id}", headers=auth_headers).status_code == 200
    old_lineage = client.get(f"/insights/{old.insight_id}/lineage", headers=auth_headers)
    assert old_lineage.status_code == 200
    assert old_lineage.json() == {
        "insight_id": old.insight_id,
        "is_current": False,
        "current_descendant_ids": [corrected.insight_id],
    }
    assert client.get(
        f"/insights/{corrected.insight_id}/lineage", headers=auth_headers
    ).json() == {
        "insight_id": corrected.insight_id,
        "is_current": True,
        "current_descendant_ids": [corrected.insight_id],
    }

    filtered = client.get(
        "/insights", params={"question_id": "android-enterprise-isolation",
                             "freshness": "unknown"}, headers=auth_headers,
    )
    assert filtered.status_code == 200
    assert [item["insight_id"] for item in filtered.json()["items"]] == [corrected.insight_id]
    assert client.get(
        "/insights", params={"freshness": "current"}, headers=auth_headers,
    ).json()["items"] == []
    assert client.get(
        "/insights", params={"question_id": "different"}, headers=auth_headers,
    ).json()["items"] == []

    changed_filter = client.get(
        "/insights", params={"after": filtered.json()["next_cursor"],
                             "freshness": "current"}, headers=auth_headers,
    )
    assert changed_filter.status_code == 422


def test_authenticated_insight_search_returns_stored_revision(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    from app.models.insights import InsightRevision, PreparedContext
    from config import settings

    engine = app.dependency_overrides[get_engine]()
    candidate = engine.insight_store.save_candidate(candidate_payload)
    source = engine.insight_store.save_source(
        {**source_payload, "candidate_id": candidate.candidate_id}
    )
    bundle = engine.insight_store.save_bundle(
        bundle_payload(candidate.candidate_id, source.source_id)
    )
    prepared = engine.insight_store.save_prepared_context(
        PreparedContext(
            candidate_id=candidate.candidate_id,
            bundle_id=bundle.bundle_id,
            question="What changed?",
            validation_status="valid",
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    insight = engine.insight_store.save_insight(
        InsightRevision(
            prepared_context_id=prepared.prepared_context_id,
            headline="Android control",
            explanation="A bounded change.",
            actual_change="Android added a control.",
            why_now="A release documented it.",
            personal_relevance="It informs device management.",
            takeaway="Verify it.",
            claims=[{"text": "A control was added.", "passage_ids": ["passage-fixture-1"]}],
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )

    response = client.get("/insights/search?q=Android", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["items"][0]["insight_id"] == insight.insight_id

    detail = client.get(f"/insights/{insight.insight_id}", headers=auth_headers)
    assert detail.status_code == 200
    assert detail.json()["takeaway"] == "Verify it."

    operations = client.get("/insight-operations", headers=auth_headers)
    assert operations.status_code == 200
    assert operations.json()["candidates"] == 1
    assert operations.json()["cost_micros"] == {
        "reserved": 0, "finalized": 0, "unknown": 0,
    }
    assert operations.json()["feedback"] == {"recorded": 0, "unknown": 0}

    suppressed = client.post(
        f"/insights/{insight.insight_id}/delivery-receipts",
        json={"revision": insight.revision, "channel": "telegram", "state": "queued"},
        headers=auth_headers,
    )
    assert suppressed.status_code == 409
    monkeypatch.setattr(settings, "INTELLIGENCE_MODE", "insights")
    receipt = client.post(
        f"/insights/{insight.insight_id}/delivery-receipts",
        json={"revision": insight.revision, "channel": "telegram", "state": "queued"},
        headers=auth_headers,
    )
    repeated = client.post(
        f"/insights/{insight.insight_id}/delivery-receipts",
        json={"revision": insight.revision, "channel": "telegram", "state": "queued"},
        headers=auth_headers,
    )
    assert receipt.status_code == 201
    assert repeated.json() == receipt.json()

    feedback = client.post(
        f"/insights/{insight.insight_id}/feedback",
        json={"revision": insight.revision, "label": "useful"},
        headers=auth_headers,
    )
    assert feedback.status_code == 200
    assert feedback.json()["label"] == "useful"
    # Silence is not invented as a negative or positive feedback record.
    assert client.get("/insight-operations", headers=auth_headers).json()["feedback"] == {
        "recorded": 1, "unknown": 0,
    }


def test_english_multiword_search_uses_stored_text_without_expansion(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    from config import settings

    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )

    def fail_if_called(_):
        raise AssertionError("supported lexical search must not call a model")

    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", fail_if_called)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_ALLOWANCE_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_MAXIMUM_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates-v1")

    response = client.get("/insights/search?q=Android added control", headers=auth_headers)

    assert response.status_code == 200
    assert [item["insight_id"] for item in response.json()["items"]] == [insight.insight_id]
    assert client.get("/insight-operations", headers=auth_headers).json()["cost_micros"] == {
        "reserved": 0, "finalized": 0, "unknown": 0,
    }


def test_korean_search_expands_once_under_a_separate_budget(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    from app.services.insight_search import search_expansion_hash
    from config import settings

    engine = app.dependency_overrides[get_engine]()
    insight, _ = _seed_insight_with_evidence(
        engine, candidate_payload, source_payload, bundle_payload
    )

    class FixtureLLM:
        calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            return '{"terms":["Android"]}'

    llm = FixtureLLM()
    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", lambda _: llm)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_ALLOWANCE_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_MAXIMUM_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates-v1")

    first = client.get("/insights/search?q=안드로이드", headers=auth_headers)
    repeated = client.get("/insights/search?q=안드로이드", headers=auth_headers)
    lexical = client.get("/insights/search?q=Android", headers=auth_headers)

    assert first.status_code == repeated.status_code == lexical.status_code == 200
    assert [item["insight_id"] for item in first.json()["items"]] == [insight.insight_id]
    assert repeated.json()["items"] == first.json()["items"]
    assert llm.calls == 1
    status = client.get(
        "/insight-operations/search-expansion:" + search_expansion_hash("안드로이드"),
        headers=auth_headers,
    )
    assert status.status_code == 200
    assert status.json()["search_expansion_state"] == "complete"
    assert status.json()["reservation"]["state"] == "unknown"

    # Unknown spend keeps the full allowance encumbered; a second unique query
    # cannot create a second paid call in the same UTC budget window.
    denied = client.get("/insights/search?q=휴대폰", headers=auth_headers)
    assert denied.status_code == 200 and denied.json()["items"] == []
    assert llm.calls == 1


def test_search_expansion_is_off_without_an_allowance_and_fences_ambiguous_calls(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    from app.services.insight_search import search_expansion_hash
    from config import settings

    engine = app.dependency_overrides[get_engine]()
    _seed_insight_with_evidence(engine, candidate_payload, source_payload, bundle_payload)

    class FailingLLM:
        calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            raise RuntimeError("ambiguous transport failure")

    llm = FailingLLM()
    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", lambda _: llm)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_ALLOWANCE_MICROS", None)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_MAXIMUM_MICROS", None)
    disabled = client.get("/insights/search?q=안드로이드", headers=auth_headers)
    assert disabled.status_code == 200 and disabled.json()["items"] == []
    assert llm.calls == 0
    blank = client.get("/insights/search?q=%20", headers=auth_headers)
    assert blank.status_code == 422 and llm.calls == 0

    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_ALLOWANCE_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_MAXIMUM_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates-v1")
    first = client.get("/insights/search?q=안드로이드", headers=auth_headers)
    repeated = client.get("/insights/search?q=안드로이드", headers=auth_headers)
    assert first.status_code == repeated.status_code == 200
    assert first.json()["items"] == repeated.json()["items"] == []
    assert llm.calls == 1
    assert engine.insight_store.claim_search_expansion(
        search_expansion_hash("안드로이드")
    )[0] == "terminal_unknown"
    status = client.get(
        "/insight-operations/search-expansion:" + search_expansion_hash("안드로이드"),
        headers=auth_headers,
    )
    assert status.status_code == 200
    assert status.json()["search_expansion_state"] == "terminal_unknown"
    assert status.json()["reservation"]["state"] == "unknown"


def test_search_expansion_does_not_answer_without_a_stored_match(
    client, auth_headers, candidate_payload, source_payload, bundle_payload, monkeypatch
):
    from config import settings

    engine = app.dependency_overrides[get_engine]()
    _seed_insight_with_evidence(engine, candidate_payload, source_payload, bundle_payload)

    class FixtureLLM:
        calls = 0

        async def complete(self, messages, **kwargs):
            self.calls += 1
            return '{"terms":["quantum"]}'

    llm = FixtureLLM()
    monkeypatch.setattr(insights_api, "build_s2k_llm_provider", lambda _: llm)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_ALLOWANCE_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RETRIEVAL_MAXIMUM_MICROS", 100)
    monkeypatch.setattr(settings, "INTELLIGENCE_RATE_REVISION", "fixture-rates-v1")

    first = client.get("/insights/search?q=양자", headers=auth_headers)
    repeated = client.get("/insights/search?q=양자", headers=auth_headers)
    assert first.status_code == repeated.status_code == 200
    assert first.json()["items"] == repeated.json()["items"] == []
    assert llm.calls == 1


def test_authenticated_insight_listing_returns_product_agnostic_revision(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    from app.models.insights import InsightRevision, PreparedContext

    engine = app.dependency_overrides[get_engine]()
    candidate = engine.insight_store.save_candidate(candidate_payload)
    source = engine.insight_store.save_source(
        {**source_payload, "candidate_id": candidate.candidate_id}
    )
    bundle = engine.insight_store.save_bundle(
        bundle_payload(candidate.candidate_id, source.source_id)
    )
    prepared = engine.insight_store.save_prepared_context(
        PreparedContext(
            candidate_id=candidate.candidate_id,
            bundle_id=bundle.bundle_id,
            question="What changed?",
            validation_status="valid",
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    insight = engine.insight_store.save_insight(
        InsightRevision(
            prepared_context_id=prepared.prepared_context_id,
            headline="Android work-profile learning",
            explanation="A bounded learning observation.",
            actual_change="A work profile changed the observed boundary.",
            why_now="New evidence is available.",
            personal_relevance="It informs enterprise mobile security.",
            takeaway="Review profile-boundary controls.",
            claims=[{"text": "The boundary changed.", "passage_ids": ["passage-fixture-1"]}],
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )

    response = client.get("/insights?limit=10", headers=auth_headers)

    assert response.status_code == 200
    assert response.json()["items"][0]["insight_id"] == insight.insight_id
    assert "product_id" not in response.json()["items"][0]


def test_insight_review_is_authenticated_idempotent_and_does_not_start_a_decision(
    client, auth_headers, candidate_payload, source_payload, bundle_payload
):
    from app.models.insights import InsightRevision, PreparedContext

    engine = app.dependency_overrides[get_engine]()
    candidate = engine.insight_store.save_candidate(candidate_payload)
    source = engine.insight_store.save_source(
        {**source_payload, "candidate_id": candidate.candidate_id}
    )
    bundle = engine.insight_store.save_bundle(
        bundle_payload(candidate.candidate_id, source.source_id)
    )
    prepared = engine.insight_store.save_prepared_context(
        PreparedContext(
            candidate_id=candidate.candidate_id,
            bundle_id=bundle.bundle_id,
            question="What changed?",
            validation_status="valid",
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    insight = engine.insight_store.save_insight(
        InsightRevision(
            prepared_context_id=prepared.prepared_context_id,
            headline="Android work-profile learning",
            explanation="A bounded learning observation.",
            actual_change="A work profile changed the observed boundary.",
            why_now="New evidence is available.",
            personal_relevance="It informs enterprise mobile security.",
            takeaway="Review profile-boundary controls.",
            claims=[{"text": "The boundary changed.", "passage_ids": ["passage-fixture-1"]}],
            context_revision="fixture-v1",
        ).model_dump(mode="json")
    )
    review_payload = {
        "revision": insight.revision,
        "disposition": "retain",
        "note": "Useful boundary to remember.",
    }
    headers = {**auth_headers, "Idempotency-Key": "insight-review-1"}

    first = client.post(
        f"/insights/{insight.insight_id}/reviews", json=review_payload, headers=headers
    )
    repeated = client.post(
        f"/insights/{insight.insight_id}/reviews", json=review_payload, headers=headers
    )
    listed = client.get(f"/insights/{insight.insight_id}/reviews", headers=auth_headers)

    assert engine.store is None
    assert first.status_code == 201
    assert repeated.status_code == 200
    assert repeated.json() == first.json()
    assert listed.status_code == 200
    assert listed.json()["items"] == [first.json()]
    assert "product_id" not in first.json()
    assert "insight-test-token" not in first.text

    unauthenticated = client.post(
        f"/insights/{insight.insight_id}/reviews",
        json=review_payload,
        headers={"Idempotency-Key": "review-no-auth"},
    )
    stale = client.post(
        f"/insights/{insight.insight_id}/reviews",
        json={**review_payload, "revision": insight.revision + 1},
        headers={**auth_headers, "Idempotency-Key": "review-stale"},
    )
    product_attempt = client.post(
        f"/insights/{insight.insight_id}/reviews",
        json={**review_payload, "product_id": "example-mobile-product"},
        headers={**auth_headers, "Idempotency-Key": "review-product-attempt"},
    )

    assert unauthenticated.status_code == 401
    assert stale.status_code == 409
    assert product_attempt.status_code == 422
