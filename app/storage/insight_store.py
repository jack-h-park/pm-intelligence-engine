"""Immutable SQLite-backed persistence for the E01 insight records."""

import hashlib
import json
import math
import uuid
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar, cast

from pydantic import BaseModel
from sqlalchemy import Engine, and_, create_engine, delete, or_, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.models.insights import (
    BudgetReservation,
    Candidate,
    EvidenceBackfillRequest,
    EvidenceBackfillTarget,
    EvidenceBundle,
    InsightJob,
    InsightReview,
    InsightRevision,
    IntelligenceBudgetReservationRow,
    IntelligenceBundleRow,
    IntelligenceCandidateRow,
    IntelligenceDeliveryReceiptRow,
    IntelligenceEvidenceBackfillRow,
    IntelligenceIdempotencyRow,
    IntelligenceInsightFeedbackRow,
    IntelligenceInsightReviewRow,
    IntelligenceInsightRow,
    IntelligenceJobRow,
    IntelligenceMigrationAliasRow,
    IntelligenceMigrationInventoryRow,
    IntelligenceMigrationManifestRow,
    IntelligenceMigrationOverlayRow,
    IntelligencePreparedContextRow,
    IntelligenceResearchRequestRow,
    IntelligenceResearchResultRow,
    IntelligenceSearchExpansionRow,
    IntelligenceSourceRow,
    IntelligenceTriageReconciliationRow,
    IntelligenceTriageRow,
    PreparedContext,
    ResearchRequest,
    SourceRecord,
)
from app.services.insight_evidence import prepare_evidence
from app.storage.insight_migrations import initialize_insight_schema

Record = TypeVar(
    "Record",
    Candidate,
    SourceRecord,
    EvidenceBundle,
    EvidenceBackfillRequest,
    InsightJob,
    InsightReview,
)


class MissingInsightRecord(ValueError):
    pass


class InvalidInsightReference(ValueError):
    pass


class IdempotencyConflict(ValueError):
    pass


class StaleLease(ValueError):
    pass


class TriageOperationNotRunning(ValueError):
    pass


def _json(record: BaseModel) -> str:
    return json.dumps(record.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _now(value: datetime | None = None) -> datetime:
    return value or datetime.now(UTC)



def _dml_result(result: object) -> CursorResult[Any]:
    """Narrow an ORM UPDATE/DELETE result to the cursor result that has rowcount.

    SQLAlchemy 2.0 types ``Session.execute`` of a DML statement as ``CursorResult``
    while 2.1 types it as ``Result``, so a ``cast`` is redundant on one and required
    on the other. Taking ``object`` keeps strict mypy clean on both.
    """
    if not isinstance(result, CursorResult):
        raise TypeError(f"expected CursorResult from DML, got {type(result).__name__}")
    return result


def _job_lease_duration(seconds: float) -> timedelta:
    """Validate before the inference transition can mutate a job."""
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise ValueError("job lease seconds must be finite and positive")
    try:
        valid = math.isfinite(seconds) and seconds > 0
        if valid:
            duration = timedelta(seconds=seconds)
            if duration > timedelta(0):
                return duration
    except (OverflowError, ValueError):
        pass
    raise ValueError("job lease seconds must be finite, positive, and representable")


class InsightStore:
    """A dedicated store that never reaches into ``SQLiteStore`` internals."""

    def __init__(self, database_url: str) -> None:
        self._engine = create_engine(database_url, connect_args={"check_same_thread": False})
        self._Session = sessionmaker(bind=self._engine)

    @property
    def engine(self) -> Engine:
        """Read-only test/migration access; application consumers use record methods."""
        return self._engine

    def initialize_schema(self) -> None:
        initialize_insight_schema(self._engine)

    def save_migration_manifest(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist a review-only migration overlay keyed by the immutable origin."""
        required = (
            "original_system", "original_id", "snapshot_hash", "classification",
            "migration_state", "notification_handling",
        )
        if any(not isinstance(payload.get(key), str) or not payload[key] for key in required):
            raise ValueError("migration manifest has missing required fields")
        with self._Session.begin() as session:
            row = session.execute(select(IntelligenceMigrationManifestRow).where(
                IntelligenceMigrationManifestRow.original_system == payload["original_system"],
                IntelligenceMigrationManifestRow.original_id == payload["original_id"],
            )).scalar_one_or_none()
            if row is not None:
                saved = json.loads(row.payload_json)
                if not isinstance(saved, dict):
                    raise ValueError("stored migration manifest is invalid")
                if saved["snapshot_hash"] != payload["snapshot_hash"]:
                    raise IdempotencyConflict("migration origin changed since its snapshot")
                return saved
            row = IntelligenceMigrationManifestRow(
                original_system=payload["original_system"], original_id=payload["original_id"],
                snapshot_hash=payload["snapshot_hash"], classification=payload["classification"],
                migration_state=payload["migration_state"],
                payload_json=json.dumps(payload, sort_keys=True),
            )
            session.add(row)
            return payload

    def list_migration_manifests(self) -> list[dict[str, Any]]:
        """Read migration overlays without exposing or changing legacy records."""
        with self._Session() as session:
            rows = session.execute(
                select(IntelligenceMigrationManifestRow).order_by(
                    IntelligenceMigrationManifestRow.original_id
                )
            ).scalars()
            manifests: list[dict[str, Any]] = []
            for row in rows:
                manifest = json.loads(row.payload_json)
                if not isinstance(manifest, dict):
                    raise ValueError("stored migration manifest is invalid")
                manifests.append(cast(dict[str, Any], manifest))
            return manifests

    def save_candidate(self, payload: dict[str, Any]) -> Candidate:
        candidate = Candidate.model_validate(payload)
        with self._Session.begin() as session:
            return self._save_candidate(session, candidate)

    def save_source(self, payload: dict[str, Any]) -> SourceRecord:
        source = SourceRecord.model_validate(payload)
        with self._Session.begin() as session:
            return self._save_source(session, source)[0]

    def save_bundle(self, payload: dict[str, Any]) -> EvidenceBundle:
        bundle = EvidenceBundle.model_validate(payload)
        with self._Session.begin() as session:
            return self._save_bundle(session, bundle)

    def get_bundle(self, bundle_id: str) -> EvidenceBundle | None:
        with self._Session() as session:
            row = session.get(IntelligenceBundleRow, bundle_id)
            return EvidenceBundle.model_validate_json(row.payload_json) if row else None

    def get_source(self, source_id: str) -> SourceRecord | None:
        with self._Session() as session:
            row = session.get(IntelligenceSourceRow, source_id)
            return SourceRecord.model_validate_json(row.payload_json) if row else None

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        with self._Session() as session:
            row = session.get(IntelligenceCandidateRow, candidate_id)
            return Candidate.model_validate_json(row.payload_json) if row else None

    def list_candidates(self) -> list[Candidate]:
        """Read-only inventory for migration planning; never schedules analysis."""
        with self._Session() as session:
            rows = session.scalars(
                select(IntelligenceCandidateRow).order_by(IntelligenceCandidateRow.created_at)
            ).all()
            return [Candidate.model_validate_json(row.payload_json) for row in rows]

    def list_sources_for_candidate(self, candidate_id: str) -> list[SourceRecord]:
        with self._Session() as session:
            rows = session.scalars(
                select(IntelligenceSourceRow)
                .where(IntelligenceSourceRow.candidate_id == candidate_id)
                .order_by(IntelligenceSourceRow.retrieved_at)
            ).all()
            return [SourceRecord.model_validate_json(row.payload_json) for row in rows]

    # --- Migration inventories (E07) ---
    #
    # An inventory is the whole-record-set dry run an import is reconciled
    # against. It is deliberately separate from save_migration_manifest above,
    # which is the per-origin review overlay.

    def save_migration_inventory(
        self, inventory_id: str, inventory_hash: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Persist one dry run; an identical hash replays the stored plan."""
        with self._Session.begin() as session:
            existing = session.scalar(
                select(IntelligenceMigrationInventoryRow).where(
                    IntelligenceMigrationInventoryRow.inventory_hash == inventory_hash
                )
            )
            if existing is not None:
                stored = json.loads(existing.payload_json)
                if not isinstance(stored, dict):
                    raise ValueError("stored migration inventory is invalid")
                return cast(dict[str, Any], stored)
            session.add(
                IntelligenceMigrationInventoryRow(
                    inventory_id=inventory_id,
                    inventory_hash=inventory_hash,
                    payload_json=json.dumps(payload, sort_keys=True, separators=(",", ":")),
                )
            )
            return payload

    def get_migration_inventory(self, inventory_id: str) -> dict[str, Any] | None:
        with self._Session() as session:
            row = session.get(IntelligenceMigrationInventoryRow, inventory_id)
            if row is None:
                return None
            stored = json.loads(row.payload_json)
            if not isinstance(stored, dict):
                raise ValueError("stored migration inventory is invalid")
            return cast(dict[str, Any], stored)

    def _inventory_records(
        self, session: Session, inventory_id: str, inventory_hash: str
    ) -> list[dict[str, Any]]:
        """Load one inventory's records, refusing a plan that has since changed."""
        inventory = session.get(IntelligenceMigrationInventoryRow, inventory_id)
        if inventory is None:
            raise MissingInsightRecord(f"migration inventory {inventory_id} was not found")
        if inventory.inventory_hash != inventory_hash:
            raise ValueError("migration inventory changed; create and reconcile a new dry run")
        stored = json.loads(inventory.payload_json)
        if not isinstance(stored, dict):
            raise ValueError("stored migration inventory is invalid")
        if stored.get("kind") is not None:
            raise ValueError(
                "historical inventory or plan requires the dedicated legacy import path"
            )
        return cast(list[dict[str, Any]], stored.get("records", []))

    def import_migration_inventory(
        self, inventory_id: str, inventory_hash: str, *, batch_size: int
    ) -> dict[str, int | bool]:
        """Add bounded migration aliases without modifying the original insight records."""
        if not 1 <= batch_size <= 100:
            raise ValueError("migration import batch size must be between 1 and 100")
        with self._Session.begin() as session:
            records = self._inventory_records(session, inventory_id, inventory_hash)
            existing_ids = set(
                session.scalars(
                    select(IntelligenceMigrationAliasRow.original_id).where(
                        IntelligenceMigrationAliasRow.inventory_id == inventory_id
                    )
                ).all()
            )
            pending = [record for record in records if record["original_id"] not in existing_ids]
            for record in pending[:batch_size]:
                original_id = record["original_id"]
                alias_payload = {
                    "original_id": original_id,
                    "disposition": record["disposition"],
                    "notification_handling": "none",
                    "llm_handling": "none",
                }
                session.add(
                    IntelligenceMigrationAliasRow(
                        # Derived from (inventory, original) so a retried batch
                        # re-adds the same row instead of a duplicate alias.
                        alias_id=str(
                            uuid.uuid5(uuid.NAMESPACE_URL, f"{inventory_id}:{original_id}")
                        ),
                        inventory_id=inventory_id,
                        original_id=original_id,
                        disposition=record["disposition"],
                        payload_json=json.dumps(
                            alias_payload, sort_keys=True, separators=(",", ":")
                        ),
                    )
                )
            imported_count = min(len(pending), batch_size)
            return {"imported_count": imported_count, "complete": imported_count == len(pending)}

    def import_legacy_disposition_plan(
        self,
        inventory_id: str,
        manifest_hash: str,
        plan_id: str,
        plan_hash: str,
        *,
        batch_size: int,
        preflight_signature: str,
    ) -> dict[str, int | bool]:
        """Add reviewed historical metadata in bounded, retry-safe transactions.

        The original source, Gate 0, run, artifact, notification, and Insight
        rows are never modified. The external overlay remains disabled.
        """
        if not 1 <= batch_size <= 100:
            raise ValueError("legacy import batch size must be between 1 and 100")
        if len(preflight_signature) != 64:
            raise ValueError("legacy preflight signature is invalid")
        with self._Session.begin() as session:
            inventory_row = session.get(IntelligenceMigrationInventoryRow, inventory_id)
            plan_row = session.get(IntelligenceMigrationInventoryRow, plan_id)
            if inventory_row is None or plan_row is None:
                raise MissingInsightRecord("legacy inventory or disposition plan was not found")
            inventory = json.loads(inventory_row.payload_json)
            plan = json.loads(plan_row.payload_json)
            if inventory.get("kind") != "legacy_external" or (
                inventory_row.inventory_hash != manifest_hash
            ) or plan.get("kind") != "legacy_disposition_plan" or (
                plan_row.inventory_hash != plan_hash
            ) or plan.get("source_inventory_id") != inventory_id or (
                plan.get("source_manifest_hash") != manifest_hash
            ):
                raise ValueError("legacy inventory or disposition plan changed")
            if len(inventory["records"]) != len(plan["records"]):
                raise ValueError("legacy disposition plan no longer covers the inventory")

            receipt_hash = hashlib.sha256(
                ("legacy-preflight:" + preflight_signature).encode()
            ).hexdigest()
            if session.scalar(select(IntelligenceMigrationInventoryRow.inventory_id).where(
                IntelligenceMigrationInventoryRow.inventory_hash == receipt_hash
            )) is not None:
                raise ValueError("legacy preflight receipt was already used")

            existing = {
                row.original_id: json.loads(row.payload_json)
                for row in session.scalars(
                    select(IntelligenceMigrationAliasRow).where(
                        IntelligenceMigrationAliasRow.inventory_id == inventory_id
                    )
                ).all()
            }
            if any(row.get("plan_hash") != plan_hash for row in existing.values()):
                raise ValueError("legacy inventory already has aliases from another plan")

            pending = []
            for entry, decision in zip(inventory["records"], plan["records"]):
                identity = [entry[field] for field in (
                    "original_system", "original_type", "original_id"
                )]
                key = json.dumps(identity, ensure_ascii=False, separators=(",", ":"))
                if key in existing:
                    continue
                if identity != [decision[field] for field in (
                    "original_system", "original_type", "original_id"
                )] or any(
                    entry.get(field) != decision.get(field)
                    for field in ("source_hash", "snapshot_revision")
                ):
                    raise ValueError("legacy disposition plan has a changed origin")
                pending.append((key, entry, decision))

            for key, entry, decision in pending[:batch_size]:
                metadata = {field: entry.get(field) for field in (
                    "original_system", "original_type", "original_id", "original_path",
                    "source_hash", "snapshot_revision", "source_url", "source_ref",
                    "classification", "disposition_reason", "evidence_status",
                    "authorship_status", "migration_state", "notification_handling",
                    "linked_signal_ids", "linked_run_ids", "linked_sensing_ids",
                    "linked_capture_ids", "alias_group_links", "proposed_target_id",
                    "lifecycle", "outcome", "stage", "version", "artifact_type",
                    "created_at", "capture_week", "migration_batch",
                ) if field in entry}
                metadata.update({
                    "disposition": decision["disposition"],
                    "plan_id": plan_id,
                    "plan_hash": plan_hash,
                    "llm_handling": "none",
                })
                if decision.get("suppress_legacy_reminder") is True:
                    metadata["suppress_legacy_reminder"] = True
                    metadata["replacement_insight_id"] = decision["replacement_insight_id"]
                alias_identity = json.dumps([
                    inventory_id, key, entry.get("source_hash"),
                    entry.get("snapshot_revision"),
                ], ensure_ascii=False, separators=(",", ":"))
                session.add(IntelligenceMigrationAliasRow(
                    alias_id=str(uuid.uuid5(uuid.NAMESPACE_URL, alias_identity)),
                    inventory_id=inventory_id,
                    original_id=key,
                    disposition=decision["disposition"],
                    payload_json=json.dumps(
                        metadata, sort_keys=True, separators=(",", ":")
                    ),
                ))
            session.add(IntelligenceMigrationInventoryRow(
                inventory_id=str(uuid.uuid5(
                    uuid.NAMESPACE_URL, "legacy-preflight:" + preflight_signature
                )),
                inventory_hash=receipt_hash,
                payload_json=json.dumps({
                    "kind": "legacy_preflight_consumed",
                    "source_inventory_id": inventory_id,
                    "plan_hash": plan_hash,
                }, sort_keys=True, separators=(",", ":")),
            ))
            imported_count = min(len(pending), batch_size)
            return {"imported_count": imported_count, "complete": imported_count == len(pending)}

    def list_migration_aliases(self, inventory_id: str) -> list[dict[str, Any]]:
        """Read migration metadata only; never joins or rewrites original records."""
        with self._Session() as session:
            rows = session.scalars(
                select(IntelligenceMigrationAliasRow)
                .where(IntelligenceMigrationAliasRow.inventory_id == inventory_id)
                .order_by(IntelligenceMigrationAliasRow.original_id)
            ).all()
            aliases: list[dict[str, Any]] = []
            for row in rows:
                alias = json.loads(row.payload_json)
                if not isinstance(alias, dict):
                    raise ValueError("stored migration alias is invalid")
                aliases.append(cast(dict[str, Any], alias))
            return aliases

    def set_migration_overlay(
        self, inventory_id: str, inventory_hash: str, *, enabled: bool
    ) -> dict[str, bool]:
        """Toggle the read overlay only after the saved inventory is fully imported."""
        with self._Session.begin() as session:
            records = self._inventory_records(session, inventory_id, inventory_hash)
            if enabled:
                imported_ids = set(
                    session.scalars(
                        select(IntelligenceMigrationAliasRow.original_id).where(
                            IntelligenceMigrationAliasRow.inventory_id == inventory_id
                        )
                    ).all()
                )
                if any(record["original_id"] not in imported_ids for record in records):
                    raise ValueError("migration batch is not reconciled")
            overlay = session.get(IntelligenceMigrationOverlayRow, inventory_id)
            if overlay is None:
                session.add(
                    IntelligenceMigrationOverlayRow(inventory_id=inventory_id, enabled=enabled)
                )
            else:
                overlay.enabled = enabled
            return {"enabled": enabled}

    def get_migration_overlay(self, inventory_id: str) -> dict[str, bool] | None:
        with self._Session() as session:
            overlay = session.get(IntelligenceMigrationOverlayRow, inventory_id)
            return {"enabled": overlay.enabled} if overlay is not None else None

    @staticmethod
    def _legacy_overlay_event_prefix(inventory_id: str) -> str:
        return "legacy-overlay-event:" + hashlib.sha256(inventory_id.encode()).hexdigest() + ":"

    def _legacy_overlay_status(self, session: Session, inventory_id: str) -> dict[str, Any]:
        prefix = self._legacy_overlay_event_prefix(inventory_id)
        rows = session.scalars(
            select(IntelligenceMigrationInventoryRow).where(
                IntelligenceMigrationInventoryRow.inventory_id.like(prefix + "%")
            )
        ).all()
        events = sorted(
            ((json.loads(row.payload_json), row.inventory_hash, row.inventory_id) for row in rows),
            key=lambda pair: pair[0]["revision"],
        )
        for revision, (event, stored_hash, event_id) in enumerate(events, start=1):
            canonical = json.dumps(event, sort_keys=True, separators=(",", ":")).encode()
            if event_id != prefix + str(revision) or (
                event.get("kind") != "legacy_overlay_event"
            ) or (
                event.get("inventory_id") != inventory_id
            ) or event.get("revision") != revision or (
                event.get("prior_revision") != revision - 1
            ) or hashlib.sha256(canonical).hexdigest() != stored_hash:
                raise ValueError("external overlay audit history is invalid")
        latest = events[-1][0] if events else None
        overlay = session.get(IntelligenceMigrationOverlayRow, inventory_id)
        if latest is None:
            if overlay is not None:
                raise ValueError("external overlay has an unaudited state")
            return {
                "enabled": False, "revision": 0, "plan_id": None,
                "plan_hash": None, "suppressed_count": 0,
            }
        if overlay is None or overlay.enabled != latest["enabled"]:
            raise ValueError("external overlay event and current state disagree")
        return {key: latest[key] for key in (
            "enabled", "revision", "plan_id", "plan_hash", "suppressed_count"
        )}

    def get_legacy_migration_overlay_status(
        self, inventory_id: str, manifest_hash: str
    ) -> dict[str, Any]:
        """Read an external inventory's release state without changing any origin."""
        with self._Session() as session:
            row = session.get(IntelligenceMigrationInventoryRow, inventory_id)
            if row is None:
                raise MissingInsightRecord("legacy inventory was not found")
            inventory = json.loads(row.payload_json)
            if inventory.get("kind") != "legacy_external" or row.inventory_hash != manifest_hash:
                raise ValueError("legacy inventory hash or kind changed")
            return self._legacy_overlay_status(session, inventory_id)

    def list_legacy_overlay_suppressed(
        self, inventory_id: str, manifest_hash: str
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Return only the currently active, explicitly reviewed sensing suppressions."""
        with self._Session() as session:
            inventory_row = session.get(IntelligenceMigrationInventoryRow, inventory_id)
            if inventory_row is None:
                raise MissingInsightRecord("legacy inventory was not found")
            inventory = json.loads(inventory_row.payload_json)
            if inventory.get("kind") != "legacy_external" or (
                inventory_row.inventory_hash != manifest_hash
            ):
                raise ValueError("legacy inventory hash or kind changed")
            state = self._legacy_overlay_status(session, inventory_id)
            if not state["enabled"]:
                return state, []
            aliases = [json.loads(row.payload_json) for row in session.scalars(
                select(IntelligenceMigrationAliasRow).where(
                    IntelligenceMigrationAliasRow.inventory_id == inventory_id
                )
            ).all()]
            selected = sorted(
                (
                    {
                        key: alias[key] for key in (
                            "original_system", "original_type", "original_id", "source_hash",
                            "source_url", "replacement_insight_id",
                        )
                    }
                    for alias in aliases if alias.get("plan_hash") == state["plan_hash"]
                    and alias.get("suppress_legacy_reminder") is True
                ),
                key=lambda item: (
                    item["original_system"], item["original_type"], item["original_id"]
                ),
            )
            if len(selected) != state["suppressed_count"]:
                raise ValueError("external overlay suppression count drifted")
            return state, selected

    @staticmethod
    def _replacement_is_current_and_linked(session: Session, alias: dict[str, Any]) -> bool:
        replacement_id = alias.get("replacement_insight_id")
        source_url = alias.get("source_url")
        if not isinstance(replacement_id, str) or not isinstance(source_url, str):
            return False
        row = session.get(IntelligenceInsightRow, replacement_id)
        if row is None:
            return False
        if any(
            InsightRevision.model_validate_json(item.payload_json).supersedes_insight_id
            == replacement_id
            for item in session.scalars(select(IntelligenceInsightRow)).all()
        ):
            return False
        insight = InsightRevision.model_validate_json(row.payload_json)
        prepared = session.get(IntelligencePreparedContextRow, insight.prepared_context_id)
        if prepared is None:
            return False
        context = PreparedContext.model_validate_json(prepared.payload_json)
        bundle_row = session.get(IntelligenceBundleRow, context.bundle_id)
        if bundle_row is None:
            return False
        bundle = EvidenceBundle.model_validate_json(bundle_row.payload_json)
        return any(
            source is not None and SourceRecord.model_validate_json(source.payload_json).url
            == source_url
            for source in (
                session.get(IntelligenceSourceRow, source_id) for source_id in bundle.source_ids
            )
        )

    def set_legacy_migration_overlay(
        self, inventory_id: str, manifest_hash: str, plan_id: str | None,
        plan_hash: str | None, *, enabled: bool, expected_revision: int,
        actor_fingerprint: str, preflight_signature: str | None = None,
    ) -> dict[str, Any]:
        """Toggle an imported external overlay with append-only revision evidence."""
        if expected_revision < 0 or not actor_fingerprint:
            raise ValueError("overlay revision or actor is invalid")
        with self._Session.begin() as session:
            inventory_row = session.get(IntelligenceMigrationInventoryRow, inventory_id)
            if inventory_row is None:
                raise MissingInsightRecord("legacy inventory was not found")
            inventory = json.loads(inventory_row.payload_json)
            if inventory.get("kind") != "legacy_external" or (
                inventory_row.inventory_hash != manifest_hash
            ):
                raise ValueError("legacy inventory hash or kind changed")
            previous = self._legacy_overlay_status(session, inventory_id)
            if previous["revision"] != expected_revision:
                raise ValueError("legacy overlay revision changed")
            if not enabled and not previous["enabled"]:
                return previous

            selected_plan_id = previous["plan_id"]
            selected_plan_hash = previous["plan_hash"]
            suppressed_count = previous["suppressed_count"]
            if enabled:
                if not plan_id or not plan_hash or not preflight_signature or (
                    len(preflight_signature) != 64
                ):
                    raise ValueError("overlay activation needs a plan and fresh preflight")
                plan_row = session.get(IntelligenceMigrationInventoryRow, plan_id)
                if plan_row is None:
                    raise MissingInsightRecord("legacy disposition plan was not found")
                plan = json.loads(plan_row.payload_json)
                if plan.get("kind") != "legacy_disposition_plan" or (
                    plan.get("source_inventory_id") != inventory_id
                ) or plan_row.inventory_hash != plan_hash or (
                    plan.get("source_manifest_hash") != manifest_hash
                ):
                    raise ValueError("legacy disposition plan changed")
                aliases = [json.loads(row.payload_json) for row in session.scalars(
                    select(IntelligenceMigrationAliasRow).where(
                        IntelligenceMigrationAliasRow.inventory_id == inventory_id
                    )
                ).all()]
                alias_by_origin = {
                    (
                        alias.get("original_system"), alias.get("original_type"),
                        alias.get("original_id"),
                    ): alias for alias in aliases
                }
                if len(aliases) != len(inventory["records"]) or (
                    len(alias_by_origin) != len(aliases)
                ) or any(
                    (
                        decision["original_system"], decision["original_type"],
                        decision["original_id"],
                    ) not in alias_by_origin
                    for decision in plan["records"]
                ) or any(
                    alias.get("plan_hash") != plan_hash or (
                        alias.get("source_hash") != decision.get("source_hash")
                    ) or alias.get("snapshot_revision") != decision.get("snapshot_revision") or (
                        alias.get("disposition") != decision["disposition"]
                    ) or bool(alias.get("suppress_legacy_reminder", False)) != bool(
                        decision.get("suppress_legacy_reminder", False)
                    ) or alias.get("replacement_insight_id") != decision.get(
                        "replacement_insight_id"
                    )
                    for decision in plan["records"]
                    for alias in [alias_by_origin[(
                        decision["original_system"], decision["original_type"],
                        decision["original_id"],
                    )]]
                ):
                    raise ValueError("legacy inventory is not fully imported from this plan")
                suppressed = [
                    alias for alias in aliases if alias.get("suppress_legacy_reminder") is True
                ]
                if len(suppressed) != plan.get("suppressed_count", 0) or any(
                    alias.get("original_system") != "gate0_sensing" or (
                        alias.get("original_type") != "sensing_file"
                    ) or alias.get("disposition") != "preserve_reference" or (
                        alias.get("migration_state") == "unresolved"
                    ) or not self._replacement_is_current_and_linked(session, alias)
                    for alias in suppressed
                ):
                    raise ValueError("replacement Insight or suppression set is not verified")
                receipt_id = str(uuid.uuid5(
                    uuid.NAMESPACE_URL, "legacy-preflight:" + preflight_signature
                ))
                if session.get(IntelligenceMigrationInventoryRow, receipt_id) is not None:
                    raise ValueError("legacy preflight receipt was already used")
                session.add(IntelligenceMigrationInventoryRow(
                    inventory_id=receipt_id,
                    inventory_hash=hashlib.sha256(
                        ("legacy-preflight:" + preflight_signature).encode()
                    ).hexdigest(),
                    payload_json=json.dumps({
                        "kind": "legacy_preflight_consumed", "source_inventory_id": inventory_id,
                        "plan_hash": plan_hash, "purpose": "overlay_activation",
                    }, sort_keys=True, separators=(",", ":")),
                ))
                selected_plan_id = plan_id
                selected_plan_hash = plan_hash
                suppressed_count = len(suppressed)
            else:
                suppressed_count = 0

            revision = expected_revision + 1
            event = {
                "kind": "legacy_overlay_event", "inventory_id": inventory_id,
                "manifest_hash": manifest_hash, "revision": revision,
                "prior_revision": expected_revision, "enabled": enabled,
                "plan_id": selected_plan_id, "plan_hash": selected_plan_hash,
                "suppressed_count": suppressed_count,
                "actor_fingerprint": actor_fingerprint,
                "created_at": datetime.now(UTC).isoformat(),
            }
            prefix = self._legacy_overlay_event_prefix(inventory_id)
            session.add(IntelligenceMigrationInventoryRow(
                inventory_id=prefix + str(revision),
                inventory_hash=hashlib.sha256(json.dumps(
                    event, sort_keys=True, separators=(",", ":")
                ).encode()).hexdigest(),
                payload_json=json.dumps(event, sort_keys=True, separators=(",", ":")),
            ))
            overlay = session.get(IntelligenceMigrationOverlayRow, inventory_id)
            if overlay is None:
                session.add(IntelligenceMigrationOverlayRow(
                    inventory_id=inventory_id, enabled=enabled
                ))
            else:
                overlay.enabled = enabled
            return {key: event[key] for key in (
                "enabled", "revision", "plan_id", "plan_hash", "suppressed_count"
            )}

    def known_source_hashes(
        self, content_hashes: list[str], *, interest_id: str | None = None
    ) -> list[str]:
        """Find prior source bodies, optionally within a candidate's interest."""
        if not content_hashes:
            return []
        with self._Session() as session:
            if interest_id is not None:
                rows = session.execute(
                    select(
                        IntelligenceSourceRow.content_hash,
                        IntelligenceCandidateRow.payload_json,
                    ).join(
                        IntelligenceCandidateRow,
                        IntelligenceSourceRow.candidate_id == IntelligenceCandidateRow.candidate_id,
                    ).where(IntelligenceSourceRow.content_hash.in_(content_hashes))
                ).all()
                return sorted({
                    content_hash for content_hash, candidate_json in rows
                    if interest_id in Candidate.model_validate_json(candidate_json).question_ids
                })
            hash_rows = session.execute(
                select(IntelligenceSourceRow.content_hash).where(
                    IntelligenceSourceRow.content_hash.in_(content_hashes)
                )
            ).all()
            return sorted({row[0] for row in hash_rows})

    def claim_search_expansion(self, query_hash: str) -> tuple[str, list[str] | None]:
        """Serialize a query's first model attempt and replay only completed terms."""
        with self._engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            session = Session(bind=connection)
            try:
                row = session.get(IntelligenceSearchExpansionRow, query_hash)
                if row is not None:
                    terms = json.loads(row.terms_json) if row.state == "complete" else None
                    connection.commit()
                    return row.state, terms
                session.add(IntelligenceSearchExpansionRow(
                    query_hash=query_hash, state="running", terms_json="[]"
                ))
                session.flush()
                connection.commit()
                return "claimed", None
            except Exception:
                connection.rollback()
                raise
            finally:
                session.close()

    def abandon_search_expansion(self, query_hash: str) -> None:
        """Release a claim only when no provider call could have occurred."""
        with self._Session.begin() as session:
            session.execute(delete(IntelligenceSearchExpansionRow).where(
                IntelligenceSearchExpansionRow.query_hash == query_hash,
                IntelligenceSearchExpansionRow.state == "running",
            ))

    def complete_search_expansion(self, query_hash: str, terms: list[str]) -> None:
        with self._Session.begin() as session:
            result = _dml_result(session.execute(
                update(IntelligenceSearchExpansionRow)
                .where(
                    IntelligenceSearchExpansionRow.query_hash == query_hash,
                    IntelligenceSearchExpansionRow.state == "running",
                )
                .values(state="complete", terms_json=json.dumps(terms, ensure_ascii=False))
            ))
            if result.rowcount != 1:
                raise ValueError("search expansion is not running")

    def mark_search_expansion_unknown(self, query_hash: str) -> None:
        """Fence an ambiguous call; retry requires an explicit reconciliation."""
        with self._Session.begin() as session:
            session.execute(
                update(IntelligenceSearchExpansionRow)
                .where(
                    IntelligenceSearchExpansionRow.query_hash == query_hash,
                    IntelligenceSearchExpansionRow.state == "running",
                )
                .values(state="terminal_unknown")
            )

    def claim_triage(self, operation_id: str) -> tuple[str, dict[str, Any] | None]:
        """Claim one triage operation before a model call; completed calls replay safely."""
        with self._Session.begin() as session:
            row = session.get(IntelligenceTriageRow, operation_id)
            if row is not None:
                return row.state, json.loads(row.payload_json) if row.payload_json else None
            session.add(
                IntelligenceTriageRow(operation_id=operation_id, state="running", payload_json="{}")
            )
            return "claimed", None

    def complete_triage(self, operation_id: str, payload: dict[str, Any]) -> None:
        with self._Session.begin() as session:
            result = _dml_result(session.execute(
                update(IntelligenceTriageRow)
                .where(
                    IntelligenceTriageRow.operation_id == operation_id,
                    IntelligenceTriageRow.state == "running",
                )
                .values(state="complete", payload_json=json.dumps(payload, sort_keys=True))
            ))
            if result.rowcount != 1:
                state = session.scalar(
                    select(IntelligenceTriageRow.state).where(
                        IntelligenceTriageRow.operation_id == operation_id
                    )
                )
                if state is None:
                    raise MissingInsightRecord(
                        f"triage operation {operation_id} was not claimed"
                    )
                raise TriageOperationNotRunning(
                    f"triage operation {operation_id} is no longer running"
                )

    def fail_triage(self, operation_id: str, kind: str) -> None:
        """Close a claim whose every route refused before completing; never retried."""
        with self._Session.begin() as session:
            result = _dml_result(session.execute(
                update(IntelligenceTriageRow)
                .where(
                    IntelligenceTriageRow.operation_id == operation_id,
                    IntelligenceTriageRow.state == "running",
                )
                .values(state="failed", payload_json=json.dumps({"rejected_kind": kind}))
            ))
            if result.rowcount != 1:
                raise TriageOperationNotRunning(
                    f"triage operation {operation_id} is no longer running"
                )

    def abandon_triage_claim(self, operation_id: str) -> None:
        """Release a pre-call denial; ambiguous model calls intentionally stay claimed."""
        with self._Session.begin() as session:
            row = session.get(IntelligenceTriageRow, operation_id)
            if row is not None and row.state == "running":
                session.delete(row)

    def get_operation_status(self, operation_id: str) -> dict[str, Any] | None:
        """Return only operation state and an allowlisted reservation projection."""
        with self._Session() as session:
            triage = session.get(IntelligenceTriageRow, operation_id)
            search_expansion = None
            if operation_id.startswith("search-expansion:"):
                query_hash = operation_id.removeprefix("search-expansion:")
                if len(query_hash) == 64 and all(c in "0123456789abcdef" for c in query_hash):
                    search_expansion = session.get(IntelligenceSearchExpansionRow, query_hash)
            reservation_row = session.execute(
                select(IntelligenceBudgetReservationRow).where(
                    IntelligenceBudgetReservationRow.operation_id == operation_id
                )
            ).scalar_one_or_none()
            if triage is None and search_expansion is None and reservation_row is None:
                return None

            reservation = None
            if reservation_row is not None:
                stored = BudgetReservation.model_validate_json(reservation_row.payload_json)
                reservation = {
                    "reservation_id": stored.reservation_id,
                    "state": stored.state,
                    "allowance_class": stored.allowance_class,
                    "maximum_micros": stored.maximum_micros,
                    "actual_micros": stored.actual_micros,
                }

            return {
                "operation_id": operation_id,
                "triage_state": triage.state if triage is not None else None,
                "search_expansion_state": (
                    search_expansion.state if search_expansion is not None else None
                ),
                "has_triage_result": triage is not None and triage.state == "complete",
                "reservation": reservation,
            }

    def reconcile_unknown_triage(
        self, operation_id: str, *, operator_id: str, reason: str
    ) -> dict[str, Any]:
        """Fence an ambiguous provider call and persist its audit atomically."""
        with self._Session.begin() as session:
            # Make the conditional state transition the transaction's first DB
            # statement. This acquires the SQLite write lock before any reads;
            # concurrent reconcilers serialize, and only one can claim running.
            transition = _dml_result(session.execute(
                update(IntelligenceTriageRow)
                .where(
                    IntelligenceTriageRow.operation_id == operation_id,
                    IntelligenceTriageRow.state == "running",
                )
                .values(state="terminal_unknown")
            ))
            if transition.rowcount != 1:
                audit = session.get(IntelligenceTriageReconciliationRow, operation_id)
                if audit is not None:
                    created_at = audit.created_at
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=UTC)
                    return {
                        "operation_id": operation_id,
                        "triage_state": audit.to_state,
                        "operator_id": audit.operator_id,
                        "reason": audit.reason,
                        "created_at": created_at,
                    }
                if session.get(IntelligenceTriageRow, operation_id) is None:
                    raise MissingInsightRecord(
                        f"triage operation {operation_id} was not found"
                    )
                raise ValueError("triage operation is not running")

            reservation = session.execute(
                select(IntelligenceBudgetReservationRow).where(
                    IntelligenceBudgetReservationRow.operation_id == operation_id
                )
            ).scalar_one_or_none()
            if reservation is None:
                raise ValueError("unknown reservation is required")
            stored = BudgetReservation.model_validate_json(reservation.payload_json)
            if (
                stored.operation_id != operation_id
                or stored.reservation_id != reservation.reservation_id
                or stored.state != reservation.state
                or stored.allowance_class != reservation.allowance_class
                or stored.maximum_micros != reservation.maximum_micros
                or stored.state != "unknown"
                or stored.actual_micros is not None
            ):
                raise ValueError("reservation must remain unknown with no actual cost")
            now = datetime.now(UTC)
            audit = IntelligenceTriageReconciliationRow(
                operation_id=operation_id,
                from_state="running",
                to_state="terminal_unknown",
                operator_id=operator_id,
                reason=reason,
                created_at=now,
            )
            session.add(audit)
            return {
                "operation_id": operation_id,
                "triage_state": "terminal_unknown",
                "operator_id": operator_id,
                "reason": reason,
                "created_at": now,
            }

    # --- Prepared analysis records (E03) ---

    def save_prepared_context(self, payload: dict[str, Any]) -> PreparedContext:
        prepared = PreparedContext.model_validate(payload)
        with self._Session.begin() as session:
            if session.get(IntelligenceCandidateRow, prepared.candidate_id) is None:
                raise InvalidInsightReference(f"candidate {prepared.candidate_id} was not found")
            if session.get(IntelligenceBundleRow, prepared.bundle_id) is None:
                raise InvalidInsightReference(f"bundle {prepared.bundle_id} was not found")
            session.add(
                IntelligencePreparedContextRow(
                    prepared_context_id=prepared.prepared_context_id,
                    candidate_id=prepared.candidate_id,
                    bundle_id=prepared.bundle_id,
                    validation_status=prepared.validation_status,
                    context_revision=prepared.context_revision,
                    payload_json=_json(prepared),
                )
            )
            return prepared

    def get_prepared_context(self, prepared_context_id: str) -> PreparedContext | None:
        with self._Session() as session:
            row = session.get(IntelligencePreparedContextRow, prepared_context_id)
            return PreparedContext.model_validate_json(row.payload_json) if row else None

    def save_insight(self, payload: dict[str, Any]) -> InsightRevision:
        insight = InsightRevision.model_validate(payload)
        with self._Session.begin() as session:
            if session.get(IntelligencePreparedContextRow, insight.prepared_context_id) is None:
                raise InvalidInsightReference(
                    f"prepared context {insight.prepared_context_id} was not found"
                )
            if (
                insight.supersedes_insight_id
                and session.get(IntelligenceInsightRow, insight.supersedes_insight_id) is None
            ):
                raise InvalidInsightReference(
                    f"superseded insight {insight.supersedes_insight_id} was not found"
                )
            session.add(
                IntelligenceInsightRow(
                    insight_id=insight.insight_id,
                    prepared_context_id=insight.prepared_context_id,
                    context_revision=insight.context_revision,
                    created_at=insight.created_at,
                    payload_json=_json(insight),
                )
            )
            return insight

    def get_insight(self, insight_id: str) -> InsightRevision | None:
        with self._Session() as session:
            row = session.get(IntelligenceInsightRow, insight_id)
            return InsightRevision.model_validate_json(row.payload_json) if row else None

    def get_insight_for_prepared_context(self, prepared_context_id: str) -> InsightRevision | None:
        with self._Session() as session:
            row = session.execute(
                select(IntelligenceInsightRow).where(
                    IntelligenceInsightRow.prepared_context_id == prepared_context_id
                )
            ).scalar_one_or_none()
            return InsightRevision.model_validate_json(row.payload_json) if row else None

    def create_idempotent_backfill(
        self,
        actor: str,
        key: str,
        request_hash: str,
        *,
        insight_id: str,
        base_revision: int,
        targets: list[EvidenceBackfillTarget],
    ) -> tuple[EvidenceBackfillRequest, int]:
        """Persist a bounded request without allowing caller-selected lineage."""

        def save(session: Session) -> tuple[EvidenceBackfillRequest, bool]:
            base_row = session.get(IntelligenceInsightRow, insight_id)
            if base_row is None:
                raise MissingInsightRecord(f"insight {insight_id} was not found")
            base = InsightRevision.model_validate_json(base_row.payload_json)
            if base.revision != base_revision:
                raise MissingInsightRecord(
                    f"insight {insight_id} revision {base_revision} was not found"
                )
            prepared_row = session.get(IntelligencePreparedContextRow, base.prepared_context_id)
            if prepared_row is None:
                raise InvalidInsightReference(
                    f"prepared context {base.prepared_context_id} was not found"
                )
            prepared = PreparedContext.model_validate_json(prepared_row.payload_json)
            if session.get(IntelligenceCandidateRow, prepared.candidate_id) is None:
                raise InvalidInsightReference(f"candidate {prepared.candidate_id} was not found")
            completed = session.execute(
                select(IntelligenceEvidenceBackfillRow).where(
                    IntelligenceEvidenceBackfillRow.insight_id == insight_id,
                    IntelligenceEvidenceBackfillRow.base_revision == base_revision,
                    IntelligenceEvidenceBackfillRow.state == "complete",
                )
            ).scalar_one_or_none()
            if completed is not None:
                raise InvalidInsightReference("a completed evidence backfill already exists")
            request = EvidenceBackfillRequest(
                insight_id=insight_id,
                base_revision=base_revision,
                candidate_id=prepared.candidate_id,
                targets=targets,
                actor_fingerprint=actor,
                idempotency_key=key,
                request_hash=request_hash,
            )
            job = InsightJob(
                candidate_id=prepared.candidate_id,
                context_revision=base.context_revision,
                purpose="learning",
                backfill_id=request.backfill_id,
                supersedes_insight_id=base.insight_id,
            )
            request.job_id = job.job_id
            session.add(
                IntelligenceEvidenceBackfillRow(
                    backfill_id=request.backfill_id,
                    insight_id=request.insight_id,
                    base_revision=request.base_revision,
                    candidate_id=request.candidate_id,
                    state=request.state,
                    created_at=request.created_at,
                    payload_json=_json(request),
                )
            )
            session.add(
                IntelligenceJobRow(
                    job_id=job.job_id,
                    candidate_id=job.candidate_id,
                    state=job.state,
                    next_attempt_at=job.next_attempt_at,
                    lease_token=job.lease_token,
                    lease_expires_at=job.lease_expires_at,
                    payload_json=_json(job),
                )
            )
            return request, True

        record, status_code = self.create_idempotent(
            "evidence_backfill", actor, key, request_hash, EvidenceBackfillRequest, save
        )
        return record, status_code

    def get_backfill(self, backfill_id: str) -> EvidenceBackfillRequest | None:
        with self._Session() as session:
            row = session.get(IntelligenceEvidenceBackfillRow, backfill_id)
            return EvidenceBackfillRequest.model_validate_json(row.payload_json) if row else None

    def get_insight_evidence(
        self, insight_id: str
    ) -> tuple[InsightRevision, PreparedContext, EvidenceBundle, list[SourceRecord]] | None:
        insight = self.get_insight(insight_id)
        if insight is None:
            return None
        prepared = self.get_prepared_context(insight.prepared_context_id)
        bundle = self.get_bundle(prepared.bundle_id) if prepared else None
        if prepared is None or bundle is None:
            raise InvalidInsightReference("stored Insight evidence chain is incomplete")
        sources = [self.get_source(source_id) for source_id in bundle.source_ids]
        return insight, prepared, bundle, [source for source in sources if source is not None]

    def save_feedback(self, insight_id: str, revision: int, label: str) -> dict[str, Any]:
        with self._Session.begin() as session:
            if session.get(IntelligenceInsightRow, insight_id) is None:
                raise MissingInsightRecord(f"insight {insight_id} was not found")
            payload = {
                "feedback_id": str(uuid.uuid4()),
                "insight_id": insight_id,
                "revision": revision,
                "label": label,
            }
            session.add(
                IntelligenceInsightFeedbackRow(
                    feedback_id=payload["feedback_id"],
                    insight_id=insight_id,
                    revision=revision,
                    label=label,
                    payload_json=json.dumps(payload, sort_keys=True),
                )
            )
            return payload

    def save_idempotent_review(
        self, actor: str, key: str, request_hash: str, payload: dict[str, Any]
    ) -> tuple[InsightReview, int]:
        review = InsightReview.model_validate({**payload, "actor_fingerprint": actor})

        def save(session: Session) -> tuple[InsightReview, bool]:
            row = session.get(IntelligenceInsightRow, review.insight_id)
            if row is None:
                raise MissingInsightRecord(f"insight {review.insight_id} was not found")
            insight = InsightRevision.model_validate_json(row.payload_json)
            if insight.revision != review.revision:
                raise InvalidInsightReference("insight revision changed")
            session.add(
                IntelligenceInsightReviewRow(
                    review_id=review.review_id,
                    insight_id=review.insight_id,
                    revision=review.revision,
                    disposition=review.disposition,
                    created_at=review.created_at,
                    payload_json=_json(review),
                )
            )
            return review, True

        return self.create_idempotent(
            "insight_review", actor, key, request_hash, InsightReview, save
        )

    def list_reviews(self, insight_id: str) -> list[InsightReview]:
        with self._Session() as session:
            rows = session.execute(
                select(IntelligenceInsightReviewRow)
                .where(IntelligenceInsightReviewRow.insight_id == insight_id)
                .order_by(
                    IntelligenceInsightReviewRow.created_at.asc(),
                    IntelligenceInsightReviewRow.review_id.asc(),
                )
            ).scalars()
            return [InsightReview.model_validate_json(row.payload_json) for row in rows]

    def list_insights(self) -> list[InsightRevision]:
        with self._Session() as session:
            rows = session.execute(
                select(IntelligenceInsightRow).order_by(IntelligenceInsightRow.created_at.desc())
            ).scalars()
            return [InsightRevision.model_validate_json(row.payload_json) for row in rows]

    def list_insights_since(
        self,
        since: datetime | None,
        after: tuple[datetime, str] | None,
        limit: int,
    ) -> tuple[list[InsightRevision], bool]:
        """Read immutable Insight records through one stable keyset boundary."""
        with self._Session() as session:
            statement = select(IntelligenceInsightRow).order_by(
                IntelligenceInsightRow.created_at.asc(), IntelligenceInsightRow.insight_id.asc()
            )
            if since is not None:
                statement = statement.where(IntelligenceInsightRow.created_at > since)
            if after is not None:
                created_at, insight_id = after
                statement = statement.where(
                    or_(
                        IntelligenceInsightRow.created_at > created_at,
                        and_(
                            IntelligenceInsightRow.created_at == created_at,
                            IntelligenceInsightRow.insight_id > insight_id,
                        ),
                    )
                )
            rows = session.execute(statement.limit(limit + 1)).scalars().all()
        return (
            [InsightRevision.model_validate_json(row.payload_json) for row in rows[:limit]],
            len(rows) > limit,
        )

    def list_current_insights(self) -> list[InsightRevision]:
        insights = self.list_insights()
        superseded = {insight.supersedes_insight_id for insight in insights}
        return [insight for insight in insights if insight.insight_id not in superseded]

    def insight_lineage(self, insight_id: str) -> tuple[bool, list[str]] | None:
        """Resolve all current descendants of one immutable Insight record."""
        insights = self.list_insights()
        if insight_id not in {insight.insight_id for insight in insights}:
            return None
        children: dict[str, list[str]] = {}
        for insight in insights:
            if insight.supersedes_insight_id is not None:
                children.setdefault(insight.supersedes_insight_id, []).append(insight.insight_id)
        if insight_id not in children:
            return True, [insight_id]
        descendants: set[str] = set()
        pending = list(children[insight_id])
        while pending:
            current = pending.pop()
            if current in descendants:
                continue
            descendants.add(current)
            pending.extend(children.get(current, []))
        return False, sorted(item for item in descendants if item not in children)

    def list_current_insights_page(
        self,
        since: datetime | None,
        after: tuple[datetime, str] | None,
        limit: int,
        *,
        question_id: str | None = None,
        freshness: str | None = None,
        newest_first: bool = False,
    ) -> tuple[list[InsightRevision], bool]:
        """Page current, valid Insights after applying consumer filters."""
        with self._Session() as session:
            rows = session.execute(select(IntelligenceInsightRow)).scalars().all()
            insights = [InsightRevision.model_validate_json(row.payload_json) for row in rows]
            superseded = {item.supersedes_insight_id for item in insights}
            prepared_by_id: dict[str, PreparedContext | None] = {}
            bundle_by_id: dict[str, EvidenceBundle | None] = {}
            matching: list[InsightRevision] = []
            for insight in insights:
                key = (insight.created_at, insight.insight_id)
                if insight.insight_id in superseded or (since is not None and key[0] <= since):
                    continue
                if after is not None and (key >= after if newest_first else key <= after):
                    continue
                if question_id is not None and question_id not in insight.question_ids:
                    continue
                if insight.prepared_context_id not in prepared_by_id:
                    prepared_row = session.get(
                        IntelligencePreparedContextRow, insight.prepared_context_id
                    )
                    prepared_by_id[insight.prepared_context_id] = (
                        PreparedContext.model_validate_json(prepared_row.payload_json)
                        if prepared_row else None
                    )
                prepared = prepared_by_id[insight.prepared_context_id]
                if prepared is None or prepared.validation_status != "valid":
                    continue
                if freshness is not None:
                    if prepared.bundle_id not in bundle_by_id:
                        bundle_row = session.get(IntelligenceBundleRow, prepared.bundle_id)
                        bundle_by_id[prepared.bundle_id] = (
                            EvidenceBundle.model_validate_json(bundle_row.payload_json)
                            if bundle_row else None
                        )
                    bundle = bundle_by_id[prepared.bundle_id]
                    if bundle is None or bundle.freshness_status != freshness:
                        continue
                matching.append(insight)
        matching.sort(key=lambda item: (item.created_at, item.insight_id), reverse=newest_first)
        return matching[:limit], len(matching) > limit

    def operational_summary(self) -> dict[str, Any]:
        """Return read-only counts for shadow operations without admitting work."""
        with self._Session() as session:
            jobs = Counter(
                row.state for row in session.execute(select(IntelligenceJobRow)).scalars()
            )
            receipts = Counter(
                row.state
                for row in session.execute(select(IntelligenceDeliveryReceiptRow)).scalars()
            )
            reservations = [
                BudgetReservation.model_validate_json(row.payload_json)
                for row in session.execute(select(IntelligenceBudgetReservationRow)).scalars()
            ]
            return {
                "candidates": session.query(IntelligenceCandidateRow).count(),
                "jobs": dict(sorted(jobs.items())),
                "delivery_receipts": dict(sorted(receipts.items())),
                "feedback": {
                    "recorded": session.query(IntelligenceInsightFeedbackRow).count(),
                    "unknown": 0,
                },
                "cost_micros": {
                    "reserved": sum(
                        item.maximum_micros
                        for item in reservations
                        if item.state in {"reserved", "unknown"}
                    ),
                    "finalized": sum(item.actual_micros or 0 for item in reservations),
                    "unknown": sum(
                        item.maximum_micros for item in reservations if item.state == "unknown"
                    ),
                },
            }

    def claim_delivery_once(self, insight_id: str, revision: int, channel: str) -> dict[str, Any]:
        """Only insertion of a new durable channel intent grants transport permission."""
        payload = {
            "receipt_id": str(uuid.uuid4()), "insight_id": insight_id,
            "revision": revision, "channel": channel, "state": "queued",
        }
        with self._Session.begin() as session:
            insight = session.get(IntelligenceInsightRow, insight_id)
            if insight is None or json.loads(insight.payload_json).get("revision") != revision:
                raise MissingInsightRecord("Insight revision was not found")
            result = session.execute(sqlite_insert(IntelligenceDeliveryReceiptRow).values(
                **payload, payload_json=json.dumps(payload, sort_keys=True)
            ).on_conflict_do_nothing(index_elements=["insight_id", "revision", "channel"]))
            inserted = _dml_result(result).rowcount == 1
            if not inserted:
                existing = session.scalar(select(IntelligenceDeliveryReceiptRow).where(
                    IntelligenceDeliveryReceiptRow.insight_id == insight_id,
                    IntelligenceDeliveryReceiptRow.revision == revision,
                    IntelligenceDeliveryReceiptRow.channel == channel,
                ))
                if existing is None:
                    raise RuntimeError("Delivery intent conflict could not be read")
                payload = json.loads(existing.payload_json)
        return {**payload, "send_authorized": inserted}

    def save_delivery_receipt(
        self, insight_id: str, revision: int, channel: str, state: str
    ) -> dict[str, Any]:
        """Persist a channel receipt once; callers reconcile uncertainty instead of resending."""
        with self._Session.begin() as session:
            if session.get(IntelligenceInsightRow, insight_id) is None:
                raise MissingInsightRecord(f"insight {insight_id} was not found")
            existing = session.scalar(
                select(IntelligenceDeliveryReceiptRow).where(
                    IntelligenceDeliveryReceiptRow.insight_id == insight_id,
                    IntelligenceDeliveryReceiptRow.revision == revision,
                    IntelligenceDeliveryReceiptRow.channel == channel,
                )
            )
            new_payload: dict[str, Any]
            if existing:
                new_payload = cast(dict[str, Any], json.loads(existing.payload_json))
                # A transport may be confirmed only after the queue record was
                # committed.  Preserve that one-way acknowledgement, while an
                # ambiguous result remains a deliberate operator hold rather
                # than a signal to resend the same revision.
                if existing.state == "queued" and state in {"sent", "unknown"}:
                    new_payload["state"] = state
                    existing.state = state
                    existing.payload_json = json.dumps(new_payload, sort_keys=True)
                return new_payload
            new_payload = {
                "receipt_id": str(uuid.uuid4()),
                "insight_id": insight_id,
                "revision": revision,
                "channel": channel,
                "state": state,
            }
            session.add(
                IntelligenceDeliveryReceiptRow(
                    receipt_id=new_payload["receipt_id"],
                    insight_id=insight_id,
                    revision=revision,
                    channel=channel,
                    state=state,
                    payload_json=json.dumps(new_payload, sort_keys=True),
                )
            )
            return new_payload

    def complete_job_analysis(
        self,
        job_id: str,
        lease_token: str,
        prepared: PreparedContext,
        insight: InsightRevision,
        now: datetime | None = None,
    ) -> InsightRevision:
        """Persist analysis and job completion in one transaction under the active lease."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            job_row = session.get(IntelligenceJobRow, job_id)
            if job_row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(job_row.payload_json)
            if (
                job.state != "running"
                or job.lease_token != lease_token
                or (job.lease_expires_at and job.lease_expires_at <= current)
            ):
                raise StaleLease("job lease is stale")
            if job.bundle_id != prepared.bundle_id or prepared.candidate_id != job.candidate_id:
                raise InvalidInsightReference("prepared context does not match the leased job")
            if insight.prepared_context_id != prepared.prepared_context_id:
                raise InvalidInsightReference("insight does not reference the prepared context")
            if (
                job.supersedes_insight_id
                and insight.supersedes_insight_id != job.supersedes_insight_id
            ):
                raise InvalidInsightReference("insight does not preserve the backfill supersession")
            session.add(
                IntelligencePreparedContextRow(
                    prepared_context_id=prepared.prepared_context_id,
                    candidate_id=prepared.candidate_id,
                    bundle_id=prepared.bundle_id,
                    validation_status=prepared.validation_status,
                    context_revision=prepared.context_revision,
                    payload_json=_json(prepared),
                )
            )
            session.add(
                IntelligenceInsightRow(
                    insight_id=insight.insight_id,
                    prepared_context_id=insight.prepared_context_id,
                    context_revision=insight.context_revision,
                    created_at=insight.created_at,
                    payload_json=_json(insight),
                )
            )
            job.prepared_context_id = prepared.prepared_context_id
            job.state = "complete"
            if job.inference_state == "started":
                job.inference_state = "complete"
            job.completion_disposition = "ready"
            job.lease_token = None
            job.lease_expires_at = None
            job.error = None
            job.updated_at = current
            self._write_job(job_row, job)
            if job.backfill_id:
                backfill_row = session.get(IntelligenceEvidenceBackfillRow, job.backfill_id)
                if backfill_row is None:
                    raise InvalidInsightReference(f"backfill {job.backfill_id} was not found")
                backfill = EvidenceBackfillRequest.model_validate_json(backfill_row.payload_json)
                if backfill.job_id != job.job_id or backfill.bundle_id != prepared.bundle_id:
                    raise InvalidInsightReference(
                        "backfill completion does not match the prepared context"
                    )
                backfill.state = "complete"
                backfill.resulting_insight_id = insight.insight_id
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
            return insight

    def complete_job_needs_evidence(
        self,
        job_id: str,
        lease_token: str,
        reason: str = "No evidence bundle is available for analysis",
        now: datetime | None = None,
    ) -> InsightJob:
        """Close an unanalysable job explicitly instead of stranding its lease."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if (
                job.state != "running"
                or job.lease_token != lease_token
                or (job.lease_expires_at and job.lease_expires_at <= current)
            ):
                raise StaleLease("job lease is stale")
            job.state = "complete"
            job.completion_disposition = "needs_evidence"
            job.lease_token = None
            job.lease_expires_at = None
            job.error = reason[:1000]
            job.updated_at = current
            self._write_job(row, job)
            if job.backfill_id:
                backfill_row = session.get(IntelligenceEvidenceBackfillRow, job.backfill_id)
                if backfill_row is None:
                    raise InvalidInsightReference(f"backfill {job.backfill_id} was not found")
                backfill = EvidenceBackfillRequest.model_validate_json(backfill_row.payload_json)
                if backfill.job_id != job.job_id:
                    raise InvalidInsightReference("backfill does not reference its evidence job")
                backfill.state = "needs_evidence"
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
            return job

    def complete_job_no_new_learning(
        self, job_id: str, lease_token: str, reason: str, now: datetime | None = None
    ) -> InsightJob:
        """Close an explicit duplicate/stale result without creating an Insight."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if job.state != "running" or job.lease_token != lease_token:
                raise StaleLease("job lease is stale")
            job.state = "complete"
            job.completion_disposition = "no_new_learning"
            job.lease_token = None
            job.lease_expires_at = None
            job.error = reason[:1000]
            job.updated_at = current
            self._write_job(row, job)
            return job

    def fail_job_retryable(
        self, job_id: str, lease_token: str, error: str, now: datetime | None = None
    ) -> InsightJob:
        """Retry pre-call failures; fence ambiguity after external inference starts."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if job.state != "running" or job.lease_token != lease_token:
                raise StaleLease("job lease is stale")
            if job.inference_state == "started":
                self._fence_unknown_job(job, error, current)
            else:
                job.state = "retryable_failed"
                job.lease_token = None
                job.lease_expires_at = None
                job.next_attempt_at = current
                job.error = error[:1000]
                job.updated_at = current
            self._write_job(row, job)
            return job

    @staticmethod
    def _lock_job_transition(session: Session) -> None:
        """Acquire SQLite's write lock before reading a job transition's state."""
        session.connection().exec_driver_sql("BEGIN IMMEDIATE")

    def mark_job_inference_started(
        self, job_id: str, lease_token: str, *, lease_seconds: float | None = None
    ) -> None:
        """Persist the ambiguity boundary and bounded inference lease atomically.

        The original claim must still be active. Never revive an expired claim;
        calls without an explicit duration preserve the existing expiry.
        """
        duration = _job_lease_duration(lease_seconds) if lease_seconds is not None else None
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now()
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if (
                job.state != "running" or job.lease_token != lease_token
                or job.lease_expires_at is None or job.lease_expires_at <= current
            ):
                raise StaleLease("job lease is stale")
            if job.inference_state != "not_started":
                raise InvalidInsightReference("job inference cannot be replayed")
            if duration is not None:
                job.lease_expires_at = current + duration
            job.inference_state = "started"
            job.inference_started_at = current
            job.updated_at = current
            self._write_job(row, job)

    @staticmethod
    def _fence_unknown_job(job: InsightJob, reason: str, current: datetime) -> None:
        job.state = "exhausted"
        job.inference_state = "terminal_unknown"
        job.lease_token = None
        job.lease_expires_at = None
        job.next_attempt_at = None
        job.error = reason[:1000]
        job.updated_at = current

    def _recover_expired_job(self, job: InsightJob, current: datetime) -> None:
        # Old scoped jobs have no start marker, so treat their expired lease as
        # ambiguous too. Fixture/pre-call generic leases can still be recovered.
        if job.inference_state == "started" or job.scoped_candidate_runner:
            self._fence_unknown_job(
                job, "Worker lease expired; external inference outcome is unknown", current
            )
        else:
            job.state = "queued"
            job.lease_token = None
            job.lease_expires_at = None
            job.next_attempt_at = current
            job.error = "Worker lease expired before inference started"
            job.updated_at = current

    def reconcile_unknown_job(
        self, job_id: str, *, operator_id: str, reason: str, now: datetime | None = None
    ) -> InsightJob:
        """Fence an expired ambiguous job; preserve data and encumbered budgets."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if job.inference_state == "terminal_unknown" and job.inference_reconciliation:
                return job
            if job.inference_state != "terminal_unknown" and not (
                job.state == "running" and job.lease_expires_at is not None
                and job.lease_expires_at <= current
                and (job.inference_state == "started" or job.scoped_candidate_runner)
            ):
                raise ValueError("job has no expired ambiguous inference to reconcile")
            prior_state = job.state
            self._fence_unknown_job(job, reason, current)
            job.inference_reconciliation = {
                "operator_id": operator_id, "reason": reason,
                "prior_state": prior_state, "recorded_at": current.isoformat(),
            }
            self._write_job(row, job)
            return job

    # --- Jobs and acquisition research (E02) ---

    def create_job(self, payload: dict[str, Any]) -> InsightJob:
        job = InsightJob.model_validate(payload)
        with self._Session.begin() as session:
            if session.get(IntelligenceCandidateRow, job.candidate_id) is None:
                raise MissingInsightRecord(f"candidate {job.candidate_id} was not found")
            if job.bundle_id and session.get(IntelligenceBundleRow, job.bundle_id) is None:
                raise InvalidInsightReference(f"bundle {job.bundle_id} was not found")
            session.add(
                IntelligenceJobRow(
                    job_id=job.job_id,
                    candidate_id=job.candidate_id,
                    state=job.state,
                    next_attempt_at=job.next_attempt_at,
                    lease_token=job.lease_token,
                    lease_expires_at=job.lease_expires_at,
                    payload_json=_json(job),
                )
            )
            return job

    def create_idempotent_job(
        self, actor: str, key: str, request_hash: str, payload: dict[str, Any]
    ) -> tuple[InsightJob, int]:
        job = InsightJob.model_validate(payload)

        def save(session: Session) -> tuple[InsightJob, bool]:
            if session.get(IntelligenceCandidateRow, job.candidate_id) is None:
                raise MissingInsightRecord(f"candidate {job.candidate_id} was not found")
            if job.bundle_id and session.get(IntelligenceBundleRow, job.bundle_id) is None:
                raise InvalidInsightReference(f"bundle {job.bundle_id} was not found")
            session.add(
                IntelligenceJobRow(
                    job_id=job.job_id,
                    candidate_id=job.candidate_id,
                    state=job.state,
                    next_attempt_at=job.next_attempt_at,
                    lease_token=job.lease_token,
                    lease_expires_at=job.lease_expires_at,
                    payload_json=_json(job),
                )
            )
            return job, True

        return self.create_idempotent("job", actor, key, request_hash, InsightJob, save)

    def get_job(self, job_id: str) -> InsightJob | None:
        with self._Session() as session:
            row = session.get(IntelligenceJobRow, job_id)
            return InsightJob.model_validate_json(row.payload_json) if row else None

    def reconcile_native_supplier_duplicate_job(
        self, job_id: str, scoped_job_id: str, *, apply: bool = False
    ) -> tuple[InsightJob, bool]:
        """Close only an untouched native supplier job duplicated by a ready scoped job.

        The default is a read-only preview. Both the preview and mutation check
        the same predicates within one transaction so a changed job fails closed.
        """
        reason = f"Superseded by completed scoped candidate job {scoped_job_id}"
        with self._Session.begin() as session:
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if (
                job.state == "complete"
                and job.completion_disposition == "no_new_learning"
                and job.error == reason
            ):
                return job, False
            scoped_row = session.get(IntelligenceJobRow, scoped_job_id)
            if scoped_row is None:
                raise MissingInsightRecord(f"scoped job {scoped_job_id} was not found")
            scoped = InsightJob.model_validate_json(scoped_row.payload_json)
            bundle_row = (
                session.get(IntelligenceBundleRow, job.bundle_id) if job.bundle_id else None
            )
            bundle = (
                EvidenceBundle.model_validate_json(bundle_row.payload_json)
                if bundle_row else None
            )
            research = session.execute(
                select(IntelligenceResearchRequestRow.research_request_id)
                .where(IntelligenceResearchRequestRow.job_id == job_id)
                .limit(1)
            ).first()
            insight = (
                session.execute(
                    select(IntelligenceInsightRow.insight_id)
                    .where(IntelligenceInsightRow.prepared_context_id == scoped.prepared_context_id)
                    .limit(1)
                ).first()
                if scoped.prepared_context_id else None
            )
            if not (
                row.scoped_candidate_id is None
                and job.state == "queued"
                and job.attempt_count == 0
                and job.lease_token is None
                and job.backfill_id is None
                and job.context_revision == "s2k-native-v1"
                and job.purpose == "learning"
                and bundle is not None
                and bundle.candidate_id == job.candidate_id
                and bundle.provenance_status == "unknown"
                and research is None
                and scoped_row.scoped_candidate_id == job.candidate_id
                and scoped.candidate_id == job.candidate_id
                and scoped.state == "complete"
                and scoped.completion_disposition == "ready"
                and insight is not None
            ):
                raise InvalidInsightReference(
                    "job is not an untouched duplicate of a ready scoped job"
                )
            if apply:
                job.state = "complete"
                job.completion_disposition = "no_new_learning"
                job.error = reason
                job.updated_at = _now()
                self._write_job(row, job)
            return job, apply

    def claim_job(self, now: datetime | None = None) -> InsightJob | None:
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            expired = (
                session.execute(
                    select(IntelligenceJobRow).where(
                        IntelligenceJobRow.state == "running",
                        IntelligenceJobRow.lease_expires_at <= current,
                        IntelligenceJobRow.scoped_candidate_id.is_(None),
                    )
                )
                .scalars()
                .all()
            )
            for row in expired:
                job = InsightJob.model_validate_json(row.payload_json)
                self._recover_expired_job(job, current)
                self._write_job(row, job)
            claimable = (
                session.execute(
                    select(IntelligenceJobRow)
                    .where(
                        IntelligenceJobRow.state.in_(["queued", "retryable_failed"]),
                        IntelligenceJobRow.scoped_candidate_id.is_(None),
                        (IntelligenceJobRow.next_attempt_at.is_(None))
                        | (IntelligenceJobRow.next_attempt_at <= current),
                    )
                    .order_by(IntelligenceJobRow.job_id)
                )
                .scalars()
                .first()
            )
            if claimable is None:
                return None
            job = InsightJob.model_validate_json(claimable.payload_json)
            job.state = "running"
            job.attempt_count += 1
            job.lease_token = str(uuid.uuid4())
            job.lease_expires_at = current + timedelta(seconds=120)
            job.next_attempt_at = None
            job.updated_at = current
            self._write_job(claimable, job)
            return job

    def claim_backfill_job(
        self, backfill_id: str, now: datetime | None = None
    ) -> InsightJob | None:
        """Lease only the named evidence-backfill job, never the generic queue."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            backfill_row = session.get(IntelligenceEvidenceBackfillRow, backfill_id)
            if backfill_row is None:
                raise MissingInsightRecord(f"backfill {backfill_id} was not found")
            backfill = EvidenceBackfillRequest.model_validate_json(backfill_row.payload_json)
            if backfill.job_id is None:
                raise InvalidInsightReference("backfill has no evidence job")
            job_row = session.get(IntelligenceJobRow, backfill.job_id)
            if job_row is None:
                raise InvalidInsightReference("backfill evidence job was not found")
            job = InsightJob.model_validate_json(job_row.payload_json)
            if job.backfill_id != backfill_id:
                raise InvalidInsightReference("backfill does not reference its evidence job")
            if job.state == "running" and job.lease_expires_at and job.lease_expires_at <= current:
                self._recover_expired_job(job, current)
                self._write_job(job_row, job)
            if job.state not in {"queued", "retryable_failed"} or (
                job.next_attempt_at is not None and job.next_attempt_at > current
            ):
                return None
            job.state = "running"
            job.attempt_count += 1
            job.lease_token = str(uuid.uuid4())
            job.lease_expires_at = current + timedelta(seconds=120)
            job.next_attempt_at = None
            job.updated_at = current
            self._write_job(job_row, job)
            return job

    def ensure_scoped_candidate_job(self, candidate_id: str) -> InsightJob:
        """Create one evidence job from only the Candidate's persisted source rows.

        This is deliberately separate from acquisition and the generic learning
        queue: a caller must name its Candidate and the resulting job carries a
        durable marker used by the scoped lease method below.
        """
        with self._Session.begin() as session:
            candidate_row = session.get(IntelligenceCandidateRow, candidate_id)
            if candidate_row is None:
                raise MissingInsightRecord(f"candidate {candidate_id} was not found")
            candidate = Candidate.model_validate_json(candidate_row.payload_json)
            existing_row = session.execute(
                select(IntelligenceJobRow).where(
                    IntelligenceJobRow.scoped_candidate_id == candidate_id
                )
            ).scalar_one_or_none()
            if existing_row is not None:
                return InsightJob.model_validate_json(existing_row.payload_json)
            source_rows = session.execute(
                select(IntelligenceSourceRow).where(
                    IntelligenceSourceRow.candidate_id == candidate_id
                ).order_by(IntelligenceSourceRow.source_id)
            ).scalars().all()
            sources = [SourceRecord.model_validate_json(row.payload_json) for row in source_rows]
            bundle = prepare_evidence(
                candidate, sources, context_revision="controlled-candidate-v1"
            )
            job = InsightJob(
                candidate_id=candidate_id,
                bundle_id=bundle.bundle_id,
                context_revision=bundle.context_revision,
                purpose="learning",
                scoped_candidate_runner=True,
            )
            try:
                with session.begin_nested():
                    self._save_bundle(session, bundle)
                    session.add(
                        IntelligenceJobRow(
                            job_id=job.job_id,
                            candidate_id=job.candidate_id,
                            scoped_candidate_id=candidate_id,
                            state=job.state,
                            next_attempt_at=job.next_attempt_at,
                            lease_token=job.lease_token,
                            lease_expires_at=job.lease_expires_at,
                            payload_json=_json(job),
                        )
                    )
                    session.flush()
            except IntegrityError:
                existing_row = session.execute(
                    select(IntelligenceJobRow).where(
                        IntelligenceJobRow.scoped_candidate_id == candidate_id
                    )
                ).scalar_one()
                return InsightJob.model_validate_json(existing_row.payload_json)
            return job

    def claim_scoped_candidate_job(
        self, candidate_id: str, now: datetime | None = None
    ) -> InsightJob | None:
        """Lease only the named Candidate's marked job, never generic work."""
        with self._Session.begin() as session:
            self._lock_job_transition(session)
            current = _now(now)
            rows = session.execute(
                select(IntelligenceJobRow).where(
                    IntelligenceJobRow.scoped_candidate_id == candidate_id
                )
            ).scalars().all()
            scoped_row = rows[0] if rows else None
            if scoped_row is None:
                raise MissingInsightRecord(f"scoped job for candidate {candidate_id} was not found")
            job = InsightJob.model_validate_json(scoped_row.payload_json)
            if job.state == "running" and job.lease_expires_at and job.lease_expires_at <= current:
                self._recover_expired_job(job, current)
                self._write_job(scoped_row, job)
            if job.state not in {"queued", "retryable_failed"} or (
                job.next_attempt_at is not None and job.next_attempt_at > current
            ):
                return None
            job.state = "running"
            job.attempt_count += 1
            job.lease_token = str(uuid.uuid4())
            job.lease_expires_at = current + timedelta(seconds=120)
            job.next_attempt_at = None
            job.updated_at = current
            self._write_job(scoped_row, job)
            return job

    def create_research_request(
        self,
        job_id: str,
        lease_token: str,
        targets: list[str],
        questions: list[str],
        maximum_fetch_count: int,
        now: datetime | None = None,
    ) -> ResearchRequest:
        current = _now(now)
        with self._Session.begin() as session:
            row = session.get(IntelligenceJobRow, job_id)
            if row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(row.payload_json)
            if (
                job.state != "running"
                or job.lease_token != lease_token
                or (job.lease_expires_at and job.lease_expires_at <= current)
            ):
                raise StaleLease("job lease is stale")
            request = ResearchRequest(
                job_id=job_id,
                parent_lease_token=lease_token,
                targets=targets,
                questions=questions,
                maximum_fetch_count=maximum_fetch_count,
                expires_at=current + timedelta(minutes=10),
            )
            job.state = "waiting_research"
            job.lease_token = None
            job.lease_expires_at = None
            job.updated_at = current
            self._write_job(row, job)
            session.add(
                IntelligenceResearchRequestRow(
                    research_request_id=request.research_request_id,
                    job_id=request.job_id,
                    state=request.state,
                    expires_at=request.expires_at,
                    lease_token=None,
                    payload_json=_json(request),
                )
            )
            if job.backfill_id:
                backfill_row = session.get(IntelligenceEvidenceBackfillRow, job.backfill_id)
                if backfill_row is None:
                    raise InvalidInsightReference(f"backfill {job.backfill_id} was not found")
                backfill = EvidenceBackfillRequest.model_validate_json(backfill_row.payload_json)
                if backfill.job_id != job.job_id:
                    raise InvalidInsightReference("backfill does not reference its research job")
                backfill.state = "waiting_research"
                backfill.research_request_id = request.research_request_id
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
            return request

    def get_research_request(self, request_id: str) -> ResearchRequest | None:
        with self._Session() as session:
            row = session.get(IntelligenceResearchRequestRow, request_id)
            return ResearchRequest.model_validate_json(row.payload_json) if row else None

    def claim_research(
        self, adapter_id: str, now: datetime | None = None
    ) -> ResearchRequest | None:
        current = _now(now)
        with self._Session.begin() as session:
            row = (
                session.execute(
                    select(IntelligenceResearchRequestRow)
                    .where(
                        IntelligenceResearchRequestRow.state == "queued",
                        IntelligenceResearchRequestRow.expires_at > current,
                    )
                    .order_by(IntelligenceResearchRequestRow.research_request_id)
                )
                .scalars()
                .first()
            )
            if row is None:
                return None
            request = ResearchRequest.model_validate_json(row.payload_json)
            request.state = "running"
            request.adapter_id = adapter_id
            request.lease_token = str(uuid.uuid4())
            request.lease_expires_at = current + timedelta(seconds=120)
            self._write_research(row, request)
            return request

    def submit_research_results(
        self,
        request_id: str,
        lease_token: str,
        results: list[dict[str, Any]],
        failures: list[dict[str, Any]],
        now: datetime | None = None,
    ) -> ResearchRequest:
        current = _now(now)
        with self._Session.begin() as session:
            row = session.get(IntelligenceResearchRequestRow, request_id)
            if row is None:
                raise MissingInsightRecord(f"research request {request_id} was not found")
            request = ResearchRequest.model_validate_json(row.payload_json)
            if request.state == "complete":
                return request
            if request.state != "running" or request.lease_token != lease_token:
                raise StaleLease("research lease is stale")
            for result in results:
                content_hash = str(result.get("content_hash", ""))
                if len(content_hash) != 64:
                    raise ValueError("research result requires a content_hash")
                exists = session.execute(
                    select(IntelligenceResearchResultRow).where(
                        IntelligenceResearchResultRow.research_request_id == request_id,
                        IntelligenceResearchResultRow.content_hash == content_hash,
                    )
                ).scalar_one_or_none()
                if exists is None:
                    session.add(
                        IntelligenceResearchResultRow(
                            research_request_id=request_id,
                            content_hash=content_hash,
                            payload_json=json.dumps(result, sort_keys=True),
                        )
                    )
            request.state = "complete"
            request.completed_at = current
            request.failures = failures
            request.lease_token = None
            request.lease_expires_at = None
            self._write_research(row, request)
            job_row = session.get(IntelligenceJobRow, request.job_id)
            if job_row is not None:
                job = InsightJob.model_validate_json(job_row.payload_json)
                if job.state == "waiting_research":
                    job.state = "queued"
                    job.error = None
                    job.next_attempt_at = current
                    job.updated_at = current
                    self._write_job(job_row, job)
                    if job.backfill_id:
                        backfill_row = session.get(IntelligenceEvidenceBackfillRow, job.backfill_id)
                        if backfill_row is None:
                            raise InvalidInsightReference(
                                f"backfill {job.backfill_id} was not found"
                            )
                        backfill = EvidenceBackfillRequest.model_validate_json(
                            backfill_row.payload_json
                        )
                        backfill.state = "analyzing"
                        backfill.updated_at = current
                        self._write_backfill(backfill_row, backfill)
            return request

    def prepare_backfill_evidence(
        self, job_id: str, lease_token: str, now: datetime | None = None
    ) -> EvidenceBundle | None:
        """Create/assemble only an allowlisted backfill bundle under its active job lease."""
        current = _now(now)
        with self._Session.begin() as session:
            job_row = session.get(IntelligenceJobRow, job_id)
            if job_row is None:
                raise MissingInsightRecord(f"job {job_id} was not found")
            job = InsightJob.model_validate_json(job_row.payload_json)
            if (
                job.state != "running"
                or job.lease_token != lease_token
                or (job.lease_expires_at and job.lease_expires_at <= current)
            ):
                raise StaleLease("job lease is stale")
            if not job.backfill_id:
                raise InvalidInsightReference("job is not an evidence backfill")
            backfill_row = session.get(IntelligenceEvidenceBackfillRow, job.backfill_id)
            if backfill_row is None:
                raise InvalidInsightReference(f"backfill {job.backfill_id} was not found")
            backfill = EvidenceBackfillRequest.model_validate_json(backfill_row.payload_json)
            if backfill.job_id != job.job_id or backfill.candidate_id != job.candidate_id:
                raise InvalidInsightReference("backfill lineage does not match the job")
            if backfill.research_request_id is None:
                request = ResearchRequest(
                    job_id=job.job_id,
                    parent_lease_token=lease_token,
                    targets=[target.url for target in backfill.targets],
                    questions=[target.question for target in backfill.targets],
                    target_purposes=[target.purpose for target in backfill.targets],
                    maximum_fetch_count=len(backfill.targets),
                    expires_at=current + timedelta(minutes=10),
                )
                job.state = "waiting_research"
                job.lease_token = None
                job.lease_expires_at = None
                job.updated_at = current
                self._write_job(job_row, job)
                backfill.state = "waiting_research"
                backfill.research_request_id = request.research_request_id
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
                session.add(
                    IntelligenceResearchRequestRow(
                        research_request_id=request.research_request_id,
                        job_id=request.job_id,
                        state=request.state,
                        expires_at=request.expires_at,
                        lease_token=None,
                        payload_json=_json(request),
                    )
                )
                return None
            research_row = session.get(
                IntelligenceResearchRequestRow, backfill.research_request_id
            )
            if research_row is None:
                raise InvalidInsightReference("backfill research request was not found")
            research = ResearchRequest.model_validate_json(research_row.payload_json)
            if research.state == "expired":
                job.state = "complete"
                job.completion_disposition = "needs_evidence"
                job.lease_token = None
                job.lease_expires_at = None
                job.error = "Backfill research request expired; evidence gap retained"
                job.updated_at = current
                self._write_job(job_row, job)
                backfill.state = "expired"
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
                return None
            if research.state != "complete":
                raise InvalidInsightReference("backfill research is not complete")

            base_row = session.get(IntelligenceInsightRow, backfill.insight_id)
            if base_row is None:
                raise InvalidInsightReference(f"base insight {backfill.insight_id} was not found")
            base = InsightRevision.model_validate_json(base_row.payload_json)
            if base.revision != backfill.base_revision:
                raise InvalidInsightReference("base insight revision no longer matches the request")
            prepared_row = session.get(IntelligencePreparedContextRow, base.prepared_context_id)
            if prepared_row is None:
                raise InvalidInsightReference("base Insight prepared context was not found")
            prepared = PreparedContext.model_validate_json(prepared_row.payload_json)
            base_bundle_row = session.get(IntelligenceBundleRow, prepared.bundle_id)
            if base_bundle_row is None:
                raise InvalidInsightReference("base Insight evidence bundle was not found")
            base_bundle = EvidenceBundle.model_validate_json(base_bundle_row.payload_json)
            candidate_row = session.get(IntelligenceCandidateRow, backfill.candidate_id)
            if candidate_row is None:
                raise InvalidInsightReference("backfill candidate was not found")
            candidate = Candidate.model_validate_json(candidate_row.payload_json)

            sources: list[SourceRecord] = []
            gaps = [
                "Backfill acquisition failed for "
                f"{failure.get('target', 'unknown')}: {failure.get('status', 'unknown')}"
                for failure in research.failures
            ]
            for source_id in base_bundle.source_ids:
                seed_row = session.get(IntelligenceSourceRow, source_id)
                if seed_row is not None:
                    sources.append(SourceRecord.model_validate_json(seed_row.payload_json))
                else:
                    gaps.append(f"The base Insight source {source_id} was unavailable.")
            allowed_targets = {target.url for target in backfill.targets}
            result_rows = session.execute(
                select(IntelligenceResearchResultRow)
                .where(
                    IntelligenceResearchResultRow.research_request_id
                    == research.research_request_id
                )
                .order_by(IntelligenceResearchResultRow.result_id)
            ).scalars()
            enrichment_count = 0
            for result_row in result_rows:
                if len(sources) >= 4:
                    gaps.append("A backfill source was omitted at the four-source bundle limit.")
                    break
                result = json.loads(result_row.payload_json)
                target = result.get("target")
                if not isinstance(target, str) or target not in allowed_targets:
                    gaps.append("An adapter result did not match an allowlisted target.")
                    continue
                status = result.get("acquisition_status")
                content = result.get("content")
                content_hash = result.get("content_hash")
                if status not in {"ok", "fallback_summary"} or not isinstance(content, str):
                    gaps.append(f"Backfill source {target} was not usable.")
                    continue
                try:
                    source = SourceRecord(
                        candidate_id=candidate.candidate_id,
                        origin="user_supplied",
                        content_hash=str(content_hash),
                        acquisition_status=status,
                        retrieved_at=current,
                        content=content,
                        url=target,
                    )
                except ValueError:
                    gaps.append(f"Backfill source {target} failed material validation.")
                    continue
                stored_source, created = self._save_source(session, source)
                if not created:
                    gaps.append(f"Backfill source {target} duplicated existing evidence.")
                    continue
                sources.append(stored_source)
                enrichment_count += 1
            if enrichment_count == 0:
                job.state = "complete"
                job.completion_disposition = "needs_evidence"
                job.lease_token = None
                job.lease_expires_at = None
                job.error = "No usable enrichment source was available for the evidence backfill"
                job.updated_at = current
                self._write_job(job_row, job)
                backfill.state = "needs_evidence"
                backfill.updated_at = current
                self._write_backfill(backfill_row, backfill)
                return None
            bundle = prepare_evidence(candidate, sources, context_revision=job.context_revision)
            bundle = bundle.model_copy(update={"coverage_gaps": [*bundle.coverage_gaps, *gaps]})
            self._save_bundle(session, bundle)
            job.bundle_id = bundle.bundle_id
            job.updated_at = current
            self._write_job(job_row, job)
            backfill.state = "analyzing"
            backfill.bundle_id = bundle.bundle_id
            backfill.updated_at = current
            self._write_backfill(backfill_row, backfill)
            return bundle

    def expire_research_requests(self, now: datetime | None = None) -> None:
        current = _now(now)
        with self._Session.begin() as session:
            rows = (
                session.execute(
                    select(IntelligenceResearchRequestRow).where(
                        IntelligenceResearchRequestRow.state.in_(["queued", "running"]),
                        IntelligenceResearchRequestRow.expires_at <= current,
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                request = ResearchRequest.model_validate_json(row.payload_json)
                request.state = "expired"
                request.lease_token = None
                request.lease_expires_at = None
                self._write_research(row, request)
                job_row = session.get(IntelligenceJobRow, request.job_id)
                if job_row is not None:
                    job = InsightJob.model_validate_json(job_row.payload_json)
                    if job.state == "waiting_research":
                        job.state = "queued"
                        job.error = "Research request expired; evidence gap retained"
                        job.next_attempt_at = current
                        job.updated_at = current
                        self._write_job(job_row, job)
                        if job.backfill_id:
                            backfill_row = session.get(
                                IntelligenceEvidenceBackfillRow, job.backfill_id
                            )
                            if backfill_row is not None:
                                backfill = EvidenceBackfillRequest.model_validate_json(
                                    backfill_row.payload_json
                                )
                                backfill.state = "expired"
                                backfill.updated_at = current
                                self._write_backfill(backfill_row, backfill)

    # --- Budget reservations (E02) ---

    def reserve_budget(
        self, payload: dict[str, Any], allowance_micros: int
    ) -> BudgetReservation | None:
        reservation, _ = self.reserve_budget_with_status(payload, allowance_micros)
        return reservation

    def reserve_budget_with_status(
        self, payload: dict[str, Any], allowance_micros: int
    ) -> tuple[BudgetReservation | None, bool]:
        """Return the reservation and whether this transaction created it."""
        reservation = BudgetReservation.model_validate(payload)
        # SQLite's deferred transactions allow two workers to read the same
        # remaining allowance before either writes. Acquire the write lock
        # before computing the reservation total so the check and insert are
        # one serializable operation.
        with self._engine.connect() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            session = Session(bind=connection)
            try:
                existing = session.execute(
                    select(IntelligenceBudgetReservationRow).where(
                        IntelligenceBudgetReservationRow.operation_id == reservation.operation_id
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    connection.commit()
                    return BudgetReservation.model_validate_json(existing.payload_json), False
                prior = [
                    BudgetReservation.model_validate_json(row.payload_json)
                    for row in session.execute(
                        select(IntelligenceBudgetReservationRow).where(
                            IntelligenceBudgetReservationRow.allowance_class
                            == reservation.allowance_class,
                        )
                    ).scalars()
                ]
                reserved = sum(
                    item.maximum_micros
                    if item.state in {"reserved", "unknown"}
                    else item.actual_micros or 0
                    for item in prior
                    if item.budget_window == reservation.budget_window
                )
                if reserved + reservation.maximum_micros > allowance_micros:
                    connection.commit()
                    return None, False
                session.add(
                    IntelligenceBudgetReservationRow(
                        reservation_id=reservation.reservation_id,
                        operation_id=reservation.operation_id,
                        allowance_class=reservation.allowance_class,
                        state=reservation.state,
                        maximum_micros=reservation.maximum_micros,
                        payload_json=_json(reservation),
                    )
                )
                session.flush()
                connection.commit()
                return reservation, True
            except Exception:
                connection.rollback()
                raise
            finally:
                session.close()

    def finalize_budget(
        self, reservation_id: str, actual_micros: int | str
    ) -> BudgetReservation | None:
        with self._Session.begin() as session:
            row = session.get(IntelligenceBudgetReservationRow, reservation_id)
            if row is None:
                return None
            reservation = BudgetReservation.model_validate_json(row.payload_json)
            if reservation.state != "reserved":
                return reservation
            reservation.state = "unknown" if actual_micros == "unknown" else "finalized"
            reservation.actual_micros = None if actual_micros == "unknown" else int(actual_micros)
            reservation.finalized_at = datetime.now(UTC)
            row.state = reservation.state
            row.payload_json = _json(reservation)
            return reservation

    @staticmethod
    def _write_job(row: IntelligenceJobRow, job: InsightJob) -> None:
        row.state = job.state
        row.next_attempt_at = job.next_attempt_at
        row.lease_token = job.lease_token
        row.lease_expires_at = job.lease_expires_at
        row.payload_json = _json(job)

    @staticmethod
    def _write_backfill(
        row: IntelligenceEvidenceBackfillRow, request: EvidenceBackfillRequest
    ) -> None:
        row.state = request.state
        row.payload_json = _json(request)

    @staticmethod
    def _write_research(row: IntelligenceResearchRequestRow, request: ResearchRequest) -> None:
        row.state = request.state
        row.expires_at = request.expires_at
        row.lease_token = request.lease_token
        row.payload_json = _json(request)

    def create_idempotent(
        self,
        operation: str,
        actor: str,
        idempotency_key: str,
        request_hash: str,
        record_type: type[Record],
        save: Callable[[Session], tuple[Record, bool]],
    ) -> tuple[Record, int]:
        """Persist an operation result with its canonical request hash atomically."""
        with self._Session.begin() as session:
            existing = session.execute(
                select(IntelligenceIdempotencyRow).where(
                    IntelligenceIdempotencyRow.operation == operation,
                    IntelligenceIdempotencyRow.actor == actor,
                    IntelligenceIdempotencyRow.idempotency_key == idempotency_key,
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise IdempotencyConflict(
                        "Idempotency-Key was already used with different content"
                    )
                # A replay is successful but distinguishable from the operation
                # that created the record, as required by the HTTP contract.
                return record_type.model_validate_json(existing.response_json), 200

            record, created = save(session)
            status_code = 201 if created else 200
            session.add(
                IntelligenceIdempotencyRow(
                    operation=operation,
                    actor=actor,
                    idempotency_key=idempotency_key,
                    request_hash=request_hash,
                    status_code=status_code,
                    response_json=_json(record),
                )
            )
            return record, status_code

    def save_idempotent_candidate(
        self, actor: str, key: str, request_hash: str, payload: dict[str, Any]
    ) -> tuple[Candidate, int]:
        candidate = Candidate.model_validate(payload)
        return self.create_idempotent(
            "candidate",
            actor,
            key,
            request_hash,
            Candidate,
            lambda session: (self._save_candidate(session, candidate), True),
        )

    def save_idempotent_source(
        self, actor: str, key: str, request_hash: str, payload: dict[str, Any]
    ) -> tuple[SourceRecord, int]:
        source = SourceRecord.model_validate(payload)
        return self.create_idempotent(
            "source",
            actor,
            key,
            request_hash,
            SourceRecord,
            lambda session: self._save_source(session, source),
        )

    def save_idempotent_bundle(
        self, actor: str, key: str, request_hash: str, payload: dict[str, Any]
    ) -> tuple[EvidenceBundle, int]:
        bundle = EvidenceBundle.model_validate(payload)
        return self.create_idempotent(
            "bundle",
            actor,
            key,
            request_hash,
            EvidenceBundle,
            lambda session: (self._save_bundle(session, bundle), True),
        )

    @staticmethod
    def _save_candidate(session: Session, candidate: Candidate) -> Candidate:
        session.add(
            IntelligenceCandidateRow(
                candidate_id=candidate.candidate_id,
                origin=candidate.origin,
                created_at=candidate.created_at,
                policy_revision=candidate.policy_revision,
                payload_json=_json(candidate),
            )
        )
        return candidate

    @staticmethod
    def _save_source(session: Session, source: SourceRecord) -> tuple[SourceRecord, bool]:
        if session.get(IntelligenceCandidateRow, source.candidate_id) is None:
            raise MissingInsightRecord(f"candidate {source.candidate_id} was not found")
        existing = session.execute(
            select(IntelligenceSourceRow).where(
                IntelligenceSourceRow.candidate_id == source.candidate_id,
                IntelligenceSourceRow.content_hash == source.content_hash,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return SourceRecord.model_validate_json(existing.payload_json), False
        session.add(
            IntelligenceSourceRow(
                source_id=source.source_id,
                candidate_id=source.candidate_id,
                content_hash=source.content_hash,
                url=source.url,
                retrieved_at=source.retrieved_at,
                payload_json=_json(source),
            )
        )
        return source, True

    @staticmethod
    def _save_bundle(session: Session, bundle: EvidenceBundle) -> EvidenceBundle:
        if session.get(IntelligenceCandidateRow, bundle.candidate_id) is None:
            raise InvalidInsightReference(f"candidate {bundle.candidate_id} was not found")
        source_count = session.execute(
            select(IntelligenceSourceRow.source_id).where(
                IntelligenceSourceRow.candidate_id == bundle.candidate_id,
                IntelligenceSourceRow.source_id.in_(bundle.source_ids),
            )
        ).all()
        if {row[0] for row in source_count} != set(bundle.source_ids):
            raise InvalidInsightReference("bundle references a missing source")
        session.add(
            IntelligenceBundleRow(
                bundle_id=bundle.bundle_id,
                candidate_id=bundle.candidate_id,
                context_revision=bundle.context_revision,
                created_at=bundle.created_at,
                payload_json=_json(bundle),
            )
        )
        return bundle
