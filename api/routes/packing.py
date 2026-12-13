"""Confirmed packing execution routes."""

from dataclasses import replace
from pathlib import Path
from typing import Any, Dict
import uuid

from fastapi import APIRouter, Depends, HTTPException

from inventory_toolkit.execution import (
    ExecutionMovementRequest,
    ExecutionValidationError,
    TripExecution,
    confirm_packing_decision,
    confirm_packing_decisions,
    create_trip_execution,
    quantity_packing_counts,
    record_execution_action,
    record_execution_movement_batch,
    record_quantity_packing,
)
from inventory_toolkit.loader import load_inventory
from inventory_toolkit.movement import MovementError, plan_movement
from inventory_toolkit.packing import (
    PackingPlan,
    PackingPlanEntry,
    PackingPlanNotFoundError,
    PackingValidationError,
    confirm_packing_plan,
    save_packing_plan,
)
from inventory_toolkit.query import Inventory
from inventory_toolkit.trips import TripNotFoundError

from ..context import ApiContext, get_context
from ..errors import domain_conflict
from ..packing_service import (
    check_selection,
    editable_plan,
    execution_for_trip,
    replace_draft_entry,
    snapshot_with_plan,
)
from ..requests import PackingActionRequest, PackingBatchRequest, QuantityPackingRequest
from ..serializers import item_payload, plain, trip_detail_payload


router = APIRouter(prefix="/api/trips")


@router.put("/{trip_id}/quantity-packing")
def update_quantity_packing(
    trip_id: str,
    request: QuantityPackingRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Save a user-confirmed packed count for one row on the selected plan."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        plans = [value for value in snapshot.plans.plans if value.trip == trip.id]
        if trip.status in {"completed", "cancelled"} or plan.mode != "quantity" or not plans or plans[-1] != plan:
            raise PackingValidationError(["select the current quantity plan for an open trip"])
        entries = plan.sections[request.section]
        expected_entry = PackingPlanEntry(**request.expected_entry.model_dump())
        if request.entry_index > len(entries) or entries[request.entry_index - 1] != expected_entry:
            raise PackingValidationError(["this row changed since it was loaded"])
        if request.quantity > expected_entry.quantity:
            raise PackingValidationError(["packed count cannot exceed the planned quantity"])
        decision = "{}:{}".format(request.section, request.entry_index)
        execution = next((value for value in snapshot.executions.executions if value.trip == trip.id), None)
        current = quantity_packing_counts(plan, plans, execution.actions if execution else ()).get(decision, 0)
        if request.quantity == current:
            return trip_detail_payload(trip.id, snapshot)
        if request.expected_quantity != current:
            raise ExecutionValidationError(["the packed count changed since it was loaded"])
        data_dir = context.durable_data_dir()
        if plan.status == "draft":
            if not request.confirm_plan:
                raise HTTPException(status_code=428, detail="Confirm the packing plan before recording a count")
            plan = save_packing_plan(
                replace(plan, status="confirmed"), replace_existing=True, expected_plan=plan, data_dir=data_dir,
            )
        execution = execution or _create_execution(trip.id, plan.id, data_dir)
        record_quantity_packing(
            execution.id, "ui-quantity-{}".format(uuid.uuid4().hex), plan, decision, request.quantity,
            expected_quantity=request.expected_quantity, confirmed=True, data_dir=data_dir,
        )
        return trip_detail_payload(trip.id, context.snapshot())
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PackingValidationError, ExecutionValidationError) as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/packing-batch")
def packing_batch(
    trip_id: str,
    request: PackingBatchRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Apply an explicitly confirmed batch of physical packing decisions."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        data_dir = context.durable_data_dir()
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        if plan.trip != trip.id:
            raise PackingValidationError(["packing plan does not belong to this trip"])
        if plan.mode != "precise":
            raise PackingValidationError(["physical packing requires a precise packing plan"])
        existing_execution = next(
            (
                value for value in snapshot.executions.executions if value.trip == trip.id
            ),
            None,
        )
        selections = {}
        for requested in request.decisions:
            decision = "{}:{}".format(requested.section, requested.entry_index)
            if decision in selections:
                raise PackingValidationError(["packing decisions must not be repeated"])
            if requested.section != "pack" or requested.entry_index > len(plan.sections["pack"]):
                raise PackingValidationError(["unknown physical pack decision {!r}".format(decision)])
            entry = plan.sections["pack"][requested.entry_index - 1]
            if entry.item is None or entry.container is None:
                raise PackingValidationError(["a physical item and container are required"])
            item = snapshot.inventory.resolve_item(entry.item)
            check_selection(requested, item, entry.container)
            selections[decision] = entry

        if existing_execution is not None and existing_execution.packing_plan != plan.id:
            return _pack_draft_revision(
                selections, plan, existing_execution, snapshot.inventory, data_dir,
            )

        if plan.status == "draft":
            plan = save_packing_plan(
                replace(plan, status="confirmed"), replace_existing=True, expected_plan=plan, data_dir=data_dir,
            )
        execution = existing_execution or _create_execution(trip.id, plan.id, data_dir)
        result = confirm_packing_decisions(
            execution.id,
            "ui-pack-{}".format(uuid.uuid4().hex),
            list(selections),
            confirmed=True,
            reason="Packed selected items from the LoadOut trip packing surface.",
            data_dir=data_dir,
            execution_snapshot=execution,
            plan_snapshot=plan,
            inventory_snapshot=snapshot.inventory,
        )
        inventory = load_inventory(data_dir)
        moved_item_ids = {selections[decision].item for decision in result.applied_decisions}
        return {
            "execution": plain(result.execution),
            "items": [
                item_payload(item) for item in inventory.items if item.id in moved_item_ids
            ],
            "appliedDecisions": list(result.applied_decisions),
            "failedDecisions": list(result.failed_decisions),
        }
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PackingValidationError, ExecutionValidationError, MovementError) as exc:
        raise domain_conflict(exc) from exc


def _create_execution(trip_id: str, plan_id: str, data_dir: Path) -> TripExecution:
    """Create the confirmed execution used by the packing UI workflow."""

    return create_trip_execution(
        "{}-execution".format(trip_id),
        trip_id,
        plan_id,
        confirmed=True,
        notes="Created from the LoadOut trip packing surface.",
        data_dir=data_dir,
    )


def _pack_draft_revision(
    selections: Dict[str, PackingPlanEntry],
    plan: PackingPlan,
    execution: TripExecution,
    inventory: Inventory,
    data_dir: Path,
) -> Dict[str, Any]:
    """Log explicit physical moves against the existing confirmed execution.

    A draft's row numbers do not identify decisions in the immutable base plan.
    """
    if plan.status != "draft":
        raise ExecutionValidationError(["active trip execution belongs to a different packing plan"])

    movements = []
    for entry in selections.values():
        item = inventory.resolve_item(entry.item)
        if item.current_location != entry.container:
            movements.append(ExecutionMovementRequest(
                item.id, item.current_location, entry.container, entry.requirement, entry.leg
            ))

    packed = set()
    if movements:
        result = record_execution_movement_batch(
            execution.id,
            "ui-revision-pack-{}".format(uuid.uuid4().hex),
            movements,
            kind="packed",
            reason="Packed selected items from draft plan {}.".format(plan.id),
            confirmed=True,
            data_dir=data_dir,
            execution_snapshot=execution,
            inventory_snapshot=inventory,
        )
        execution = result.execution
        applied = set(result.applied_action_ids)
        packed = {action.item for action in execution.actions if action.id in applied}
        inventory = load_inventory(data_dir)

    affected = {entry.item for entry in selections.values()}
    return {
        "execution": plain(execution),
        "items": [item_payload(item) for item in inventory.items if item.id in affected],
        "appliedDecisions": [key for key, entry in selections.items() if entry.item in packed],
        "failedDecisions": [key for key, entry in selections.items() if entry.item not in packed],
    }


@router.post("/{trip_id}/packing-actions")
def packing_action(
    trip_id: str,
    request: PackingActionRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Apply one explicitly confirmed pack, swap, or remove action."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    if request.action not in {"pack", "swap", "remove"}:
        raise HTTPException(status_code=422, detail="Action must be pack, swap, or remove")
    if request.action == "swap" and not (request.notes or "").strip():
        raise HTTPException(
            status_code=422,
            detail="Swap notes are required so the decision can inform future recommendations",
        )
    try:
        data_dir = context.durable_data_dir()
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        if plan.trip != trip.id:
            raise PackingValidationError(["packing plan does not belong to this trip"])
        entries = plan.sections.get(request.section)
        if entries is None or request.entry_index > len(entries):
            raise PackingValidationError([
                "unknown packing decision '{}:{}'".format(
                    request.section, request.entry_index
                )
            ])
        entry = entries[request.entry_index - 1]
        if entry.item is None:
            raise PackingValidationError(["this packing decision has no physical item"])
        decision = "{}:{}".format(request.section, request.entry_index)

        if request.action == "remove" and (
            plan.status == "draft" or request.section == "wear_in_transit"
        ):
            editable = editable_plan(plan)
            updated = replace_draft_entry(
                editable, request.section, request.entry_index, None
            )
            saved = save_packing_plan(
                updated,
                replace_existing=updated.id == plan.id,
                expected_plan=plan,
                data_dir=data_dir,
            )
            return trip_detail_payload(trip_id, snapshot_with_plan(snapshot, saved))

        replacement_item = None
        swap_notes = None
        if request.action == "swap":
            swap_notes = request.notes.strip()
            replacement_item = _resolve_replacement(
                request, entry, plan, snapshot.inventory
            )
            if plan.status == "draft" or request.section == "wear_in_transit":
                editable = editable_plan(plan)
                updated_entry = replace(
                    entry,
                    item=replacement_item.id,
                    source=replacement_item.current_location,
                    reason="Swap note: {} Original recommendation: {}".format(
                        swap_notes, entry.reason
                    ),
                )
                updated = replace_draft_entry(
                    editable, request.section, request.entry_index, updated_entry
                )
                saved = save_packing_plan(
                    updated,
                    replace_existing=updated.id == plan.id,
                    expected_plan=plan,
                    data_dir=data_dir,
                )
                return trip_detail_payload(
                    trip_id, snapshot_with_plan(snapshot, saved)
                )

        execution = execution_for_trip(
            trip.id, plan.id, data_dir=data_dir, create=False
        )
        if plan.status == "draft":
            plan = confirm_packing_plan(plan.id, data_dir=data_dir)
        execution = execution or execution_for_trip(
            trip.id, plan.id, data_dir=data_dir, create=True
        )
        if any(action.decision == decision and action.packing_plan is None for action in execution.actions):
            raise ExecutionValidationError(["this packing decision already has an outcome"])

        _record_packing_action(
            request.action,
            decision,
            entry,
            execution,
            replacement_item,
            swap_notes,
            data_dir,
        )
        return trip_detail_payload(trip_id, context.snapshot())
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PackingValidationError, ExecutionValidationError, MovementError) as exc:
        raise domain_conflict(exc) from exc


def _resolve_replacement(
    request: PackingActionRequest,
    entry: Any,
    plan: Any,
    inventory: Any,
) -> Any:
    """Validate and return the physical replacement for a swap request."""

    if not request.replacement_item_id:
        raise PackingValidationError(["a replacement item is required for swap"])
    original = inventory.resolve_item(entry.item)
    replacement = inventory.resolve_item(request.replacement_item_id)
    if replacement.id == entry.item:
        raise PackingValidationError(["choose a different replacement item"])
    if replacement.type != original.type:
        raise PackingValidationError([
            "replacement item must have the same type as the original item"
        ])
    if any(
        candidate.item == replacement.id
        for section_entries in plan.sections.values()
        for candidate in section_entries
    ):
        raise PackingValidationError([
            "replacement item is already in this packing plan"
        ])
    return replacement


def _record_packing_action(
    action: str,
    decision: str,
    entry: Any,
    execution: Any,
    replacement_item: Any,
    swap_notes: Any,
    data_dir: Any,
) -> None:
    """Record the selected action through the execution domain service."""

    if action in {"pack", "remove"}:
        accepted = action == "pack"
        confirm_packing_decision(
            execution.id,
            "ui-{}-{}".format(action, uuid.uuid4().hex),
            decision,
            accepted=accepted,
            confirmed=True,
            reason=(
                "Packed from the LoadOut trip packing surface."
                if accepted else "Removed while reviewing the packing list."
            ),
            data_dir=data_dir,
        )
        return

    if replacement_item is None or swap_notes is None:
        raise PackingValidationError(["swap requires a replacement item and notes"])
    if entry.container is None:
        raise PackingValidationError(["this decision has no destination container"])
    plan_movement(
        [replacement_item.id],
        replacement_item.current_location,
        entry.container,
        data_dir=data_dir,
        reason="Packing-list swap preview.",
    )
    confirm_packing_decision(
        execution.id,
        "ui-swap-remove-{}".format(uuid.uuid4().hex),
        decision,
        accepted=False,
        confirmed=True,
        reason="Replaced by {} while packing. Swap note: {}".format(
            replacement_item.name, swap_notes
        ),
        data_dir=data_dir,
    )
    record_execution_action(
        execution.id,
        "ui-swap-pack-{}".format(uuid.uuid4().hex),
        "packed",
        item=replacement_item.id,
        description="Replacement for {}".format(decision),
        leg=entry.leg,
        source=replacement_item.current_location,
        destination=entry.container,
        reason="Swapped for {} from the confirmed packing plan. Swap note: {}".format(
            entry.item, swap_notes
        ),
        confirmed=True,
        data_dir=data_dir,
    )
