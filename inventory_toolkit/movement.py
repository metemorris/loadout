"""Confirmed, atomic inventory movement operations.

This module owns state-change rules and persistence. It deliberately contains
no CLI presentation and never infers which items should move.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, Tuple

from .catalog import CatalogReader
from .loader import InventoryValidationError, load_inventory, parse_inventory
from .models import PhysicalItem
from .paths import data_directory
from .query import Inventory
from .yaml_store import atomic_replace, dump_yaml, parse_yaml, read_yaml, write_lock


class MovementError(ValueError):
    pass


class ConfirmationRequiredError(MovementError):
    def __init__(self, plan: "MovementPlan"):
        self.plan = plan
        super().__init__(
            "confirmation required to move {} physical item{} from {!r} to {!r}: {}".format(
                len(plan.item_ids),
                "" if len(plan.item_ids) == 1 else "s",
                plan.source,
                plan.destination,
                ", ".join(plan.item_ids),
            )
        )


class StateConfirmationRequiredError(MovementError):
    pass


@dataclass(frozen=True)
class MovementPlan:
    item_ids: Tuple[str, ...]
    source: str
    destination: str
    timestamp: str
    reason: Optional[str]
    update_preferred: bool


@dataclass(frozen=True)
class MovementResult:
    plan: MovementPlan
    applied: bool


@dataclass(frozen=True)
class ItemStateResult:
    item: PhysicalItem
    applied: bool


def _normalize_timestamp(value: Optional[str]) -> str:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif not isinstance(value, str) or not value.strip():
        raise MovementError("timestamp must be a non-empty ISO 8601 string")
    else:
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise MovementError("timestamp must be valid ISO 8601")
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise MovementError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def plan_movement(
    item_ids: Sequence[str],
    source: str,
    destination: str,
    *,
    data_dir: Optional[Path] = None,
    reason: Optional[str] = None,
    timestamp: Optional[str] = None,
    update_preferred: bool = False,
) -> MovementPlan:
    """Validate and describe a movement without changing inventory state."""

    return plan_inventory_movement(
        load_inventory(data_dir), item_ids, source, destination,
        reason=reason, timestamp=timestamp, update_preferred=update_preferred,
    )


def plan_inventory_movement(
    inventory: Inventory,
    item_ids: Sequence[str],
    source: str,
    destination: str,
    *,
    reason: Optional[str] = None,
    timestamp: Optional[str] = None,
    update_preferred: bool = False,
) -> MovementPlan:
    if not item_ids or any(not isinstance(item_id, str) or not item_id for item_id in item_ids):
        raise MovementError("at least one physical item ID is required")
    normalized_ids = tuple(item_ids)
    if len(set(normalized_ids)) != len(normalized_ids):
        raise MovementError("physical item IDs must not be repeated")
    if reason is not None:
        if not isinstance(reason, str) or not reason.strip():
            raise MovementError("reason must be a non-empty string when supplied")
        reason = reason.strip()

    source_id = inventory.resolve_location(source).id
    destination_id = inventory.resolve_location(destination).id
    if source_id == destination_id:
        raise MovementError("source and destination must differ")

    wrong_source = []
    for item_id in normalized_ids:
        item = inventory.resolve_item(item_id)
        if item.current_location != source_id:
            wrong_source.append("{} is at {}".format(item.id, item.current_location))
    if wrong_source:
        raise MovementError(
            "movement source check failed; " + "; ".join(wrong_source)
        )

    return MovementPlan(
        item_ids=normalized_ids,
        source=source_id,
        destination=destination_id,
        timestamp=_normalize_timestamp(timestamp),
        reason=reason,
        update_preferred=bool(update_preferred),
    )


def _validated_yaml(candidate: dict, reader: CatalogReader) -> Tuple[str, Inventory]:
    """Validate the exact serialized representation before replacing live data."""
    payload = dump_yaml(candidate)
    return payload, parse_inventory(parse_yaml(payload), reader)


def move_items(
    item_ids: Sequence[str],
    source: str,
    destination: str,
    *,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
    reason: Optional[str] = None,
    timestamp: Optional[str] = None,
    update_preferred: bool = False,
) -> MovementResult:
    """Move selected physical items after explicit confirmation.

    The expected source makes stale commands fail rather than moving an item
    from an unobserved location. Multi-item moves are validated and committed as
    one atomic operation.
    """

    directory = data_directory(data_dir)
    initial_plan = plan_movement(
        item_ids,
        source,
        destination,
        data_dir=directory,
        reason=reason,
        timestamp=timestamp,
        update_preferred=update_preferred,
    )
    if not confirmed:
        raise ConfirmationRequiredError(initial_plan)

    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".inventory.lock"
    with write_lock(lock_path):
        reader = CatalogReader(directory)
        path = directory / "clothes.yaml"
        raw = read_yaml(path, InventoryValidationError)
        inventory = parse_inventory(raw, reader)
        # Re-check all facts under the write lock to protect against stale plans.
        plan = plan_inventory_movement(
            inventory, item_ids, source, destination,
            reason=reason,
            timestamp=initial_plan.timestamp,
            update_preferred=update_preferred,
        )
        instances = {instance["id"]: instance for instance in raw["instances"]}
        movement = {
            "timestamp": plan.timestamp,
            "source": plan.source,
            "destination": plan.destination,
            "reason": plan.reason,
        }
        for item_id in plan.item_ids:
            instance = instances[item_id]
            instance["current_location"] = plan.destination
            if plan.update_preferred:
                instance["preferred_location"] = plan.destination
            instance["movements"].append(dict(movement))

        payload, _ = _validated_yaml(raw, reader)
        atomic_replace(path, payload)
        return MovementResult(plan=plan, applied=True)


def update_item_status(
    item_id: str,
    status: Optional[str],
    *,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
) -> ItemStateResult:
    """Explicitly update physical status without changing either location."""

    if status is not None and (not isinstance(status, str) or not status.strip()):
        raise MovementError("status must be a non-empty string or null")
    if not confirmed:
        raise StateConfirmationRequiredError(
            "confirmation required to update status for {!r}".format(item_id)
        )
    directory = data_directory(data_dir)
    lock_path = directory / ".inventory.lock"
    with write_lock(lock_path):
        reader = CatalogReader(directory)
        path = directory / "clothes.yaml"
        raw = read_yaml(path, InventoryValidationError)
        inventory = parse_inventory(raw, reader)
        before = inventory.resolve_item(item_id)
        instance = next(value for value in raw["instances"] if value["id"] == item_id)
        instance["status"] = status.strip() if isinstance(status, str) else None
        payload, validated = _validated_yaml(raw, reader)
        updated = validated.resolve_item(item_id)
        if (updated.current_location, updated.preferred_location) != (
            before.current_location, before.preferred_location,
        ):
            raise MovementError("status update unexpectedly changed an item location")
        atomic_replace(path, payload)
        return ItemStateResult(updated, True)


def _register_new_items(
    item_ids: Sequence[str],
    definition_id: str,
    current_location: str,
    *,
    data_dir: Optional[Path] = None,
    name: Optional[str] = None,
    item_type: Optional[str] = None,
    attributes: Optional[Mapping[str, Any]] = None,
    uses: Sequence[str] = (),
    preferred_location: Optional[str] = None,
    condition: Optional[str] = None,
    status: Optional[str] = None,
    notes: Optional[str] = None,
    source_notes: str,
) -> Tuple[ItemStateResult, ...]:
    if not item_ids or len(set(item_ids)) != len(item_ids):
        raise MovementError("provide one or more unique physical item IDs")
    directory = data_directory(data_dir)
    lock_path = directory / ".inventory.lock"
    with write_lock(lock_path):
        reader = CatalogReader(directory)
        path = directory / "clothes.yaml"
        raw = read_yaml(path, InventoryValidationError)
        inventory = parse_inventory(raw, reader)
        existing_ids = {item.id for item in inventory.items}
        location_id = inventory.resolve_location(current_location).id
        preferred_id = inventory.resolve_location(preferred_location or location_id).id
        definitions = {value["id"]: value for value in raw["definitions"]}
        source_ids = {
            source["id"] for definition in raw["definitions"] for source in definition["sources"]
        }
        for item_id in item_ids:
            if item_id in existing_ids:
                raise MovementError("physical item {!r} already exists".format(item_id))
            if item_id in source_ids:
                raise MovementError("inventory source id {!r} already exists".format(item_id))
        definition = definitions.get(definition_id)
        if definition is None:
            if not isinstance(name, str) or not name.strip():
                raise MovementError("name is required for a new item definition")
            if not isinstance(item_type, str) or not item_type.strip():
                raise MovementError("item_type is required for a new item definition")
            definition = {
                "id": definition_id,
                "name": name.strip(),
                "type": item_type.strip(),
                "attributes": dict(attributes or {}),
                "use": list(uses),
                "notes": None,
                "sources": [],
            }
            raw["definitions"].append(definition)
        elif any(value is not None for value in (name, item_type, attributes)) or uses:
            raise MovementError(
                "shared definition fields must be omitted when definition {!r} already exists".format(
                    definition_id
                )
            )
        for item_id in item_ids:
            definition["sources"].append({
                "id": item_id,
                "original_location": location_id,
                "original_quantity": 1,
                "original_condition": condition,
                "notes": source_notes,
            })
            raw["instances"].append({
                "id": item_id,
                "definition": definition_id,
                "source": item_id,
                "current_location": location_id,
                "preferred_location": preferred_id,
                "condition": condition,
                "status": status,
                "notes": notes,
                "movements": [],
            })
        payload, updated = _validated_yaml(raw, reader)
        atomic_replace(path, payload)
        return tuple(ItemStateResult(updated.resolve_item(item_id), True) for item_id in item_ids)


def register_inventory_items(
    item_ids: Sequence[str],
    definition_id: str,
    current_location: str,
    *,
    confirmed: bool = False,
    **kwargs: Any
) -> Tuple[ItemStateResult, ...]:
    """Register a group of confirmed physical copies in one inventory write."""

    if not confirmed:
        raise StateConfirmationRequiredError("confirmation required to register inventory items")
    return _register_new_items(
        item_ids, definition_id, current_location,
        source_notes="Added through the confirmed inventory workflow.", **kwargs
    )


def register_purchased_items(
    item_ids: Sequence[str],
    definition_id: str,
    current_location: str,
    *,
    confirmed: bool = False,
    **kwargs: Any
) -> Tuple[ItemStateResult, ...]:
    """Register retained purchases sharing an item definition in one write."""

    if not confirmed:
        raise StateConfirmationRequiredError("confirmation required to register purchased items")
    return _register_new_items(
        item_ids, definition_id, current_location,
        source_notes="Purchased during trip execution.", **kwargs
    )


def register_inventory_item(
    item_id: str,
    definition_id: str,
    current_location: str,
    *,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
    name: Optional[str] = None,
    item_type: Optional[str] = None,
    attributes: Optional[Mapping[str, Any]] = None,
    uses: Sequence[str] = (),
    preferred_location: Optional[str] = None,
    condition: Optional[str] = None,
    status: Optional[str] = None,
    notes: Optional[str] = None,
) -> ItemStateResult:
    """Register one physical possession through the general inventory workflow."""

    if not confirmed:
        raise StateConfirmationRequiredError(
            "confirmation required to register inventory item {!r}".format(item_id)
        )
    return register_inventory_items(
        (item_id,),
        definition_id,
        current_location,
        confirmed=confirmed,
        data_dir=data_dir,
        name=name,
        item_type=item_type,
        attributes=attributes,
        uses=uses,
        preferred_location=preferred_location,
        condition=condition,
        status=status,
        notes=notes,
    )[0]


def register_purchased_item(
    item_id: str,
    definition_id: str,
    current_location: str,
    *,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
    name: Optional[str] = None,
    item_type: Optional[str] = None,
    attributes: Optional[Mapping[str, Any]] = None,
    uses: Sequence[str] = (),
    preferred_location: Optional[str] = None,
    condition: Optional[str] = None,
    status: Optional[str] = None,
    notes: Optional[str] = None,
) -> ItemStateResult:
    """Register a retained purchase as one new physical possession."""

    if not confirmed:
        raise StateConfirmationRequiredError(
            "confirmation required to register purchased item {!r}".format(item_id)
        )
    return register_purchased_items(
        (item_id,),
        definition_id,
        current_location,
        confirmed=confirmed,
        data_dir=data_dir,
        name=name,
        item_type=item_type,
        attributes=attributes,
        uses=uses,
        preferred_location=preferred_location,
        condition=condition,
        status=status,
        notes=notes,
    )[0]
