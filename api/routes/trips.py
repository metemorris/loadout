"""Trip reads and packing-plan edit routes."""

from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict
import uuid

from fastapi import APIRouter, Depends, HTTPException

from inventory_toolkit.execution import (
    ExecutionMovementRequest,
    ExecutionValidationError,
    record_execution_action,
    record_execution_movement_batch,
    record_purchased_items,
)
from inventory_toolkit.loader import InventoryValidationError
from inventory_toolkit.movement import MovementError, plan_movement
from inventory_toolkit.packing import (
    PLAN_SECTIONS,
    UNAVAILABLE_STATUSES,
    PackingPlan,
    PackingPlanEntry,
    PackingPlanNotFoundError,
    PackingValidationError,
    confirm_packing_plan,
    save_packing_plan,
)
from inventory_toolkit.trips import TripNotFoundError, TripValidationError, update_trip

from ..context import ApiContext, get_context
from ..errors import domain_conflict
from ..packing_service import (
    check_selection,
    editable_plan,
    execution_for_trip,
    replace_draft_entry,
    snapshot_with_plan,
)
from ..requests import (
    PackingContainerRequest,
    PackingModeRequest,
    PackingPlanItemRequest,
    PackingQuantitySectionRequest,
    PackingUnpackRequest,
    TripPurchaseRequest,
    TripTransferRequest,
)
from ..serializers import item_payload, trip_detail_payload, trip_payload


router = APIRouter(prefix="/api/trips")
ACTIVE_EXECUTION_STATUSES = {"preparing", "in_progress", "reconciling"}


@router.get("")
def list_trips(context: ApiContext = Depends(get_context)) -> Dict[str, Any]:
    """Return trips with plan counts and their current execution summaries."""

    snapshot = context.snapshot()
    return {
        "trips": [
            {
                **trip_payload(trip),
                "planCount": sum(plan.trip == trip.id for plan in snapshot.plans.plans),
                "execution": next(
                    (
                        {"id": execution.id, "status": execution.status}
                        for execution in snapshot.executions.executions
                        if execution.trip == trip.id
                    ),
                    None,
                ),
            }
            for trip in snapshot.trips.trips
        ]
    }


@router.get("/{trip_id}")
def trip_detail(
    trip_id: str,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Return the complete planning and execution view for one trip."""

    return trip_detail_payload(trip_id, context.snapshot())


@router.put("/{trip_id}/packing-mode")
def change_packing_mode(
    trip_id: str,
    request: PackingModeRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Select the latest plan in this mode or start an empty draft."""

    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        if trip.status in {"completed", "cancelled"}:
            raise PackingValidationError(["this trip is closed"])
        plans = [plan for plan in snapshot.plans.plans if plan.trip == trip.id]
        if plans and plans[-1].mode == request.mode:
            return trip_detail_payload(trip.id, snapshot)
        existing = next((plan for plan in reversed(plans) if plan.mode == request.mode), None)
        draft = editable_plan(existing) if existing is not None else PackingPlan(
            id="{}-{}-{}".format(trip.id, request.mode, uuid.uuid4().hex[:8]),
            trip=trip.id,
            status="draft",
            created_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            sections={section: () for section in PLAN_SECTIONS},
            mode=request.mode,
        )
        save_packing_plan(
            draft,
            replace_existing=existing is not None and draft.id == existing.id,
            expected_plan=existing,
            activate_draft=True,
            expected_active_plan_id=plans[-1].id if plans else None,
            data_dir=context.durable_data_dir(),
        )
        return trip_detail_payload(trip.id, context.snapshot())
    except TripNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PackingValidationError as exc:
        raise domain_conflict(exc) from exc


@router.put("/{trip_id}/quantity-plans/{plan_id}/{section}")
def edit_quantity_section(
    trip_id: str,
    plan_id: str,
    section: str,
    request: PackingQuantitySectionRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Save a recommendation section with no physical inventory side effects."""

    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(plan_id)
        if trip.status in {"completed", "cancelled"}:
            raise PackingValidationError(["this trip is closed"])
        if plan.trip != trip.id or plan.mode != "quantity" or section not in PLAN_SECTIONS:
            raise PackingValidationError(["unknown quantity plan section for this trip"])
        expected = tuple(PackingPlanEntry(**entry.model_dump()) for entry in request.expected_entries)
        if expected != plan.sections[section]:
            raise PackingValidationError(["this section changed since it was loaded"])
        entries = tuple(PackingPlanEntry(**entry.model_dump()) for entry in request.entries)
        draft = editable_plan(plan)
        saved = save_packing_plan(
            replace(draft, sections={**draft.sections, section: entries}),
            replace_existing=draft.id == plan.id,
            expected_plan=plan,
            data_dir=context.durable_data_dir(),
        )
        return trip_detail_payload(trip.id, snapshot_with_plan(snapshot, saved))
    except (PackingPlanNotFoundError, TripNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PackingValidationError as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/purchases")
def add_trip_purchase(
    trip_id: str,
    request: TripPurchaseRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Record a confirmed purchase and its individual inventory copies."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        if trip.status in {"completed", "cancelled"} or plan.trip != trip.id:
            raise ExecutionValidationError(["a packing plan for this open trip is required"])
        location = snapshot.inventory.resolve_location(request.current_location)
        preferred = snapshot.inventory.resolve_location(request.preferred_location)
        if location.kind == "travel_container" and location.id not in trip.luggage:
            raise ExecutionValidationError(["choose a bag assigned to this trip"])
        execution = next((value for value in snapshot.executions.executions if value.trip == trip.id), None)
        purchase = "purchase-{}".format(request.purchase_id.hex)
        definition = "{}-{}".format(trip.id, purchase)
        action_items = {
            "{}-{}".format(purchase, index): "{}-{}".format(definition, index)
            for index in range(1, request.quantity + 1)
        }
        if execution is not None:
            if execution.packing_plan != plan.id:
                raise ExecutionValidationError(["choose the confirmed plan used by the trip execution"])
            existing = [action for action in execution.actions if action.id.startswith(purchase + "-")]
            if existing:
                if ({action.id: action.item for action in existing} == action_items
                        and all(action.state == "applied" for action in existing)):
                    return trip_detail_payload(trip.id, snapshot)
                raise ExecutionValidationError(["this purchase submission already has execution records"])
        data_dir = context.durable_data_dir()
        if execution is None:
            if plan.status == "draft":
                confirm_packing_plan(plan.id, data_dir=data_dir)
            execution = execution_for_trip(trip.id, plan.id, data_dir=data_dir, create=True)
        record_purchased_items(
            execution.id,
            action_items,
            definition,
            location.id,
            name=request.name,
            item_type=request.item_type,
            attributes=request.attributes,
            uses=request.uses,
            preferred_location=preferred.id,
            condition=request.condition,
            notes=request.notes,
            reason="Purchase confirmed from the trip view.",
            confirmed=True,
            data_dir=data_dir,
        )
        return trip_detail_payload(trip.id, context.snapshot())
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ExecutionValidationError, InventoryValidationError, MovementError, PackingValidationError) as exc:
        raise domain_conflict(exc) from exc


@router.get("/{trip_id}/packing-plans/{plan_id}/swap-candidates")
def swap_candidates(
    trip_id: str,
    plan_id: str,
    item_id: str,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Return available like-for-like items not already present in the plan."""

    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(plan_id)
        if plan.trip != trip.id:
            raise PackingValidationError(["packing plan does not belong to this trip"])
        original = snapshot.inventory.resolve_item(item_id)
        planned_ids = {
            entry.item
            for entries in plan.sections.values()
            for entry in entries
            if entry.item is not None
        }
        candidates = sorted(
            (
                item for item in snapshot.inventory.items
                if item.id not in planned_ids
                and item.type == original.type
                and (item.status or "") not in UNAVAILABLE_STATUSES
            ),
            key=lambda item: (
                item.current_location != original.current_location,
                item.name.lower(),
                item.id,
            ),
        )
        return {
            "items": [item_payload(item) for item in candidates],
            "count": len(candidates),
        }
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PackingValidationError as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/packing-plan-items")
def add_packing_plan_item(
    trip_id: str,
    request: PackingPlanItemRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Add one confirmed, available physical item to an editable plan."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        if plan.trip != trip.id:
            raise PackingValidationError(["packing plan does not belong to this trip"])
        if plan.mode != "precise":
            raise PackingValidationError(["physical items require a precise packing plan"])
        if request.section not in {"pack", "wear_in_transit"}:
            raise PackingValidationError([
                "items can only be added to pack or wear_in_transit"
            ])
        if request.section == "pack" and request.container not in trip.luggage:
            raise PackingValidationError(["container is not assigned to this trip"])
        if request.section == "wear_in_transit" and request.container is not None:
            raise PackingValidationError([
                "wear_in_transit items must not specify a container"
            ])
        item = snapshot.inventory.resolve_item(request.item_id)
        if (item.status or "") in UNAVAILABLE_STATUSES:
            raise PackingValidationError(["item is not currently available for packing"])
        if any(
            entry.item == item.id
            for entries in plan.sections.values()
            for entry in entries
        ):
            raise PackingValidationError(["item is already in this packing plan"])

        editable = editable_plan(plan)
        sections = {name: list(entries) for name, entries in editable.sections.items()}
        sections[request.section].append(PackingPlanEntry(
            item=item.id,
            requirement="manual_addition",
            leg=trip.legs[0].id if trip.legs else None,
            container=request.container if request.section == "pack" else None,
            source=item.current_location,
            destination=None,
            quantity=1,
            reason=(request.reason or "Added manually to {} from the trip packing surface.".format(
                request.section.replace("_", " ")
            )).strip(),
        ))
        updated = replace(
            editable,
            sections={name: tuple(entries) for name, entries in sections.items()},
        )
        saved = save_packing_plan(
            updated,
            replace_existing=updated.id == plan.id,
            expected_plan=plan,
            data_dir=context.durable_data_dir(),
        )
        return trip_detail_payload(trip.id, snapshot_with_plan(snapshot, saved))
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PackingValidationError as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/packing-plan-containers")
def change_packing_plan_container(
    trip_id: str,
    request: PackingContainerRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Change a plan assignment and record a transfer if the item was already packed."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        plan = snapshot.plans.get(request.plan_id)
        if plan.trip != trip.id:
            raise PackingValidationError(["packing plan does not belong to this trip"])
        destination = snapshot.inventory.resolve_location(request.container)
        if destination.kind != "travel_container":
            raise PackingValidationError(["destination must be a travel container"])
        container_id = destination.id
        editable = editable_plan(plan)
        entries = editable.sections.get(request.section)
        if entries is None or request.entry_index > len(entries):
            raise PackingValidationError([
                "unknown packing decision '{}:{}'".format(
                    request.section, request.entry_index
                )
            ])
        entry = entries[request.entry_index - 1]
        if entry.item is None:
            raise PackingValidationError(["this packing decision has no physical item"])
        if entry.container == container_id:
            raise PackingValidationError(["choose a different container"])

        updated = replace_draft_entry(
            editable,
            request.section,
            request.entry_index,
            replace(entry, container=container_id),
        )
        item = snapshot.inventory.resolve_item(entry.item)
        execution = next(
            (
                value for value in snapshot.executions.executions
                if value.trip == trip.id and value.status in ACTIVE_EXECUTION_STATUSES
            ),
            None,
        )
        check_selection(request, item, container_id)
        is_packed = item.current_location in trip.luggage and execution is not None and any(
            action.item == item.id
            and action.kind == "packed"
            and action.state == "applied"
            for action in execution.actions
        )
        data_dir = context.durable_data_dir()
        if is_packed and item.current_location != container_id:
            plan_movement(
                [item.id],
                item.current_location,
                container_id,
                data_dir=data_dir,
                reason="Trip packing container change preview.",
            )
        if container_id not in trip.luggage:
            update_trip(
                trip.id,
                luggage=(*trip.luggage, container_id),
                data_dir=data_dir,
            )
        save_packing_plan(
            updated,
            replace_existing=updated.id == plan.id,
            expected_plan=plan,
            data_dir=data_dir,
        )
        if is_packed and item.current_location != container_id:
            record_execution_action(
                execution.id,
                "ui-container-transfer-{}".format(uuid.uuid4().hex),
                "transferred",
                item=item.id,
                description="Changed packing container",
                source=item.current_location,
                destination=container_id,
                reason="Changed the assigned bag from the trip packing surface.",
                confirmed=True,
                data_dir=data_dir,
            )
        return trip_detail_payload(trip.id, context.snapshot())
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PackingValidationError, ExecutionValidationError, MovementError, TripValidationError) as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/packing-unpack")
def unpack_packing_item(
    trip_id: str,
    request: PackingUnpackRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Record a confirmed return from trip luggage to the pre-pack source."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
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
        execution = next(
            (
                value for value in snapshot.executions.executions
                if value.trip == trip.id and value.status in ACTIVE_EXECUTION_STATUSES
            ),
            None,
        )
        if execution is None:
            raise ExecutionValidationError(["trip has no active execution"])
        item = snapshot.inventory.resolve_item(entry.item)
        if item.current_location not in trip.luggage:
            raise ExecutionValidationError(["item is not currently in trip luggage"])
        original_source = next(
            (
                action.source for action in reversed(execution.actions)
                if action.item == item.id
                and action.kind == "packed"
                and action.state == "applied"
                and action.source is not None
                and action.source not in trip.luggage
            ),
            None,
        )
        if original_source is None:
            raise ExecutionValidationError(["packed item has no recorded pre-pack source"])
        check_selection(request, item, original_source)
        record_execution_action(
            execution.id,
            "ui-unpack-{}".format(uuid.uuid4().hex),
            "returned",
            item=item.id,
            description="Unpacked during trip preparation",
            source=item.current_location,
            destination=original_source,
            reason="Unpacked from the trip packing surface.",
            confirmed=True,
            data_dir=context.durable_data_dir(),
        )
        return trip_detail_payload(trip.id, context.snapshot())
    except (PackingPlanNotFoundError, TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (PackingValidationError, ExecutionValidationError, MovementError) as exc:
        raise domain_conflict(exc) from exc


@router.post("/{trip_id}/luggage-transfer")
def transfer_luggage_items(
    trip_id: str,
    request: TripTransferRequest,
    context: ApiContext = Depends(get_context),
) -> Dict[str, Any]:
    """Record confirmed interim transfers from trip luggage into a home location."""

    if not request.confirmed:
        raise HTTPException(status_code=428, detail="Explicit confirmation is required")
    try:
        snapshot = context.snapshot()
        trip = snapshot.trips.get(trip_id)
        execution = next(
            (
                value for value in snapshot.executions.executions
                if value.trip == trip.id and value.status in ACTIVE_EXECUTION_STATUSES
            ),
            None,
        )
        if execution is None:
            raise ExecutionValidationError(["trip has no active execution"])

        destination = snapshot.inventory.resolve_location(request.destination)
        if destination.kind != "home":
            raise ExecutionValidationError([
                "interim luggage transfers require a home destination"
            ])

        item_ids = [selection.item_id for selection in request.items]
        if len(set(item_ids)) != len(item_ids):
            raise ExecutionValidationError(["physical item IDs must not be repeated"])

        validated = []
        for selection in request.items:
            item = snapshot.inventory.resolve_item(selection.item_id)
            source = snapshot.inventory.resolve_location(selection.source)
            if source.id not in trip.luggage:
                raise ExecutionValidationError([
                    "{} source {!r} is not luggage assigned to this trip".format(
                        item.id, source.id
                    )
                ])
            if item.current_location != source.id:
                raise ExecutionValidationError([
                    "{} expected at {!r} but is at {!r}".format(
                        item.id, source.id, item.current_location
                    )
                ])
            validated.append((item, source.id))

        data_dir = context.durable_data_dir()
        reason = request.reason.strip()
        result = record_execution_movement_batch(
            execution.id,
            "ui-luggage-transfer-{}".format(uuid.uuid4().hex),
            [
                ExecutionMovementRequest(
                    item=item.id,
                    source=source_id,
                    destination=destination.id,
                    description="Unpacked at an interim trip location",
                )
                for item, source_id in validated
            ],
            kind="transferred",
            reason=reason,
            confirmed=True,
            data_dir=data_dir,
            execution_snapshot=execution,
            inventory_snapshot=snapshot.inventory,
        )
        if result.failed_action_ids:
            failed = {
                action.id: action
                for action in result.execution.actions
                if action.id in result.failed_action_ids
            }
            details = [
                failed[action_id].states[-1].notes or action_id
                for action_id in result.failed_action_ids
            ]
            raise MovementError("; ".join(details))
        return trip_detail_payload(trip.id, context.snapshot())
    except (TripNotFoundError, LookupError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ExecutionValidationError, MovementError) as exc:
        raise domain_conflict(exc) from exc
