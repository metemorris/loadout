"""Trip execution ledger, confirmed side effects, and completion reconciliation."""

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .catalog import CatalogReader
from .loader import load_inventory
from .movement import move_items, plan_inventory_movement, register_purchased_items, update_item_status
from .packing import PLAN_SECTIONS, PackingPlan, load_packing_plans
from .paths import data_directory
from .query import Inventory
from .trips import (
    TripNotFoundError,
    complete_trip_after_reconciliation,
    set_trip_status,
)
from .yaml_store import atomic_replace, dump_yaml, parse_yaml, read_yaml, write_lock

ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DECISION_PATTERN = re.compile(r"^([a-z_]+):([1-9][0-9]*)$")
EXECUTION_FIELDS = {
    "id", "trip", "packing_plan", "status", "created_at", "actions", "reconciliation", "notes",
}
ACTION_FIELDS = {
    "id", "timestamp", "kind", "item", "description", "decision", "leg", "source",
    "destination", "reason", "states", "packing_plan", "packed_quantity",
}
STATE_FIELDS = {"timestamp", "status", "notes"}
RECONCILIATION_FIELDS = {
    "what_came_back", "stayed_at_destination", "never_used", "purchased", "incidents",
    "rejected_or_changed", "notes", "completed_at",
}
RECONCILIATION_TOPICS = (
    "what_came_back",
    "stayed_at_destination",
    "never_used",
    "purchased",
    "incidents",
    "rejected_or_changed",
)
MOVEMENT_KINDS = frozenset({"packed", "transferred", "returned", "stayed"})
QUANTITY_PACKING_SECTIONS = ("pack", "optional")
STATUS_BY_KIND = {"damaged": "damaged", "discarded": "discarded", "lost": "lost"}


class ExecutionValidationError(ValueError):
    def __init__(self, errors: Iterable[str]):
        self.errors = tuple(errors)
        super().__init__("Execution validation failed:\n- " + "\n- ".join(self.errors))


class ExecutionConfirmationRequiredError(ExecutionValidationError):
    pass


class TripExecutionNotFoundError(LookupError):
    pass


@dataclass(frozen=True)
class ActionState:
    timestamp: str
    status: str
    notes: Optional[str] = None


@dataclass(frozen=True)
class ExecutionAction:
    id: str
    timestamp: str
    kind: str
    item: Optional[str]
    description: Optional[str]
    decision: Optional[str]
    leg: Optional[str]
    source: Optional[str]
    destination: Optional[str]
    reason: str
    states: Tuple[ActionState, ...]
    packing_plan: Optional[str] = None
    packed_quantity: Optional[int] = None

    @property
    def state(self) -> str:
        return self.states[-1].status


@dataclass(frozen=True)
class BatchPackingResult:
    execution: "TripExecution"
    applied_decisions: Tuple[str, ...]
    failed_decisions: Tuple[str, ...]


@dataclass(frozen=True)
class ExecutionMovementRequest:
    item: str
    source: str
    destination: str
    description: Optional[str] = None
    leg: Optional[str] = None


@dataclass(frozen=True)
class BatchExecutionResult:
    execution: "TripExecution"
    applied_action_ids: Tuple[str, ...]
    failed_action_ids: Tuple[str, ...]


@dataclass(frozen=True)
class TripReconciliation:
    what_came_back: bool = False
    stayed_at_destination: bool = False
    never_used: bool = False
    purchased: bool = False
    incidents: bool = False
    rejected_or_changed: bool = False
    notes: Optional[str] = None
    completed_at: Optional[str] = None

    @property
    def ready(self) -> bool:
        return all(getattr(self, topic) for topic in RECONCILIATION_TOPICS)


@dataclass(frozen=True)
class TripExecution:
    id: str
    trip: str
    packing_plan: str
    status: str
    created_at: str
    actions: Tuple[ExecutionAction, ...]
    reconciliation: TripReconciliation
    notes: Optional[str] = None


class TripExecutionCatalog:
    def __init__(self, executions: Sequence[TripExecution]):
        self._executions = tuple(executions)
        self._by_id = MappingProxyType({execution.id: execution for execution in executions})

    @property
    def executions(self) -> Tuple[TripExecution, ...]:
        return self._executions

    def get(self, execution_id: str) -> TripExecution:
        try:
            return self._by_id[execution_id]
        except KeyError:
            raise TripExecutionNotFoundError("unknown trip execution {!r}".format(execution_id))


def _timestamp(value: Optional[str] = None) -> str:
    if value is None:
        parsed = datetime.now(timezone.utc)
    elif not isinstance(value, str) or not value.strip():
        raise ExecutionValidationError(["timestamp must be a non-empty ISO 8601 string"])
    else:
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            raise ExecutionValidationError(["timestamp must be valid ISO 8601"])
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ExecutionValidationError(["timestamp must include a timezone"])
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _optional_string(value: Any, label: str, errors: List[str]) -> bool:
    valid = value is None or (isinstance(value, str) and bool(value.strip()))
    if not valid:
        errors.append("{} must be a non-empty string or null".format(label))
    return valid


def _required(schema: Mapping[str, Any], section: str, errors: List[str]) -> Sequence[str]:
    fields = schema.get(section, {}).get("required_fields") if isinstance(schema.get(section), dict) else None
    if not isinstance(fields, list) or not all(isinstance(field, str) for field in fields):
        errors.append("schema.yaml: {}.required_fields must be a list of strings".format(section))
        return ()
    return fields


def _check_fields(
    value: Mapping[str, Any], required: Sequence[str], allowed: set, label: str, errors: List[str]
) -> bool:
    missing = set(required) - set(value)
    extra = set(value) - allowed
    if missing:
        errors.append("{} missing fields: {}".format(label, ", ".join(sorted(missing))))
    if extra:
        errors.append("{} has unknown fields: {}".format(label, ", ".join(sorted(extra))))
    return not missing and not extra


def _decision_entry(plan: PackingPlan, reference: str) -> Any:
    match = DECISION_PATTERN.fullmatch(reference) if isinstance(reference, str) else None
    if match is None or match.group(1) not in PLAN_SECTIONS:
        raise ExecutionValidationError(["invalid packing decision reference {!r}".format(reference)])
    entries = plan.sections[match.group(1)]
    index = int(match.group(2)) - 1
    if index >= len(entries):
        raise ExecutionValidationError(["unknown packing decision {!r}".format(reference)])
    return match.group(1), entries[index]


def quantity_packing_counts(
    plan: PackingPlan,
    plans: Sequence[PackingPlan],
    actions: Sequence[ExecutionAction],
) -> Dict[str, int]:
    """Read the latest applied count for each row in the selected plan."""
    return quantity_counts_by_plan(plans, actions)[plan.id]


def quantity_counts_by_plan(
    plans: Sequence[PackingPlan], actions: Sequence[ExecutionAction]
) -> Dict[str, Dict[str, int]]:
    """Match retained rows across revisions without combining ambiguous copies."""
    keys_by_plan = {}
    for plan in plans:
        if plan.mode != "quantity":
            continue
        rows = {
            "{}:{}".format(section, index): (
                plan.trip, section, entry.requirement, entry.container, entry.leg
            )
            for section in QUANTITY_PACKING_SECTIONS
            for index, entry in enumerate(plan.sections[section], 1)
        }
        frequencies = Counter(rows.values())
        # Repeated rows only inherit counts from their exact plan and position.
        keys_by_plan[plan.id] = {
            ref: key if frequencies[key] == 1 else (plan.id, ref)
            for ref, key in rows.items()
        }

    latest = {}
    for action in actions:
        if action.packed_quantity is None or action.state != "applied":
            continue
        key = keys_by_plan.get(action.packing_plan, {}).get(action.decision)
        if key is not None:
            latest[key] = action.packed_quantity
    return {
        plan_id: {ref: latest[key] for ref, key in rows.items() if key in latest}
        for plan_id, rows in keys_by_plan.items()
    }


def parse_execution_store(raw: Any, reader: CatalogReader) -> TripExecutionCatalog:
    schema = reader.schema
    errors: List[str] = []
    if not isinstance(schema, dict) or schema.get("version") != 8:
        errors.append("schema.yaml: version must be 8")
        schema = schema if isinstance(schema, dict) else {}
    if not isinstance(schema.get("trip_execution_store"), dict) or schema["trip_execution_store"].get("root") != "mapping":
        errors.append("schema.yaml: trip_execution_store.root must be 'mapping'")
    for section in (
        "trip_executions", "trip_execution_actions", "trip_execution_action_states"
    ):
        if not isinstance(schema.get(section), dict) or schema[section].get("root") != "list":
            errors.append("schema.yaml: {}.root must be 'list'".format(section))
    if not isinstance(schema.get("trip_reconciliation"), dict) or schema["trip_reconciliation"].get("root") != "mapping":
        errors.append("schema.yaml: trip_reconciliation.root must be 'mapping'")
    if not isinstance(raw, dict) or set(raw) != {"executions"} or not isinstance(raw.get("executions"), list):
        errors.append("trip_executions.yaml: root must contain only an executions list")
        raw = {"executions": []}
    inventory = reader.inventory
    inventory_ids = {item.id for item in inventory.items}
    location_ids = {location.id for location in inventory.locations}
    trips = reader.trips
    plans = reader.plans
    allowed_statuses = schema.get("trip_executions", {}).get("allowed_statuses", [])
    allowed_kinds = schema.get("trip_execution_actions", {}).get("allowed_kinds", [])
    allowed_action_states = schema.get("trip_execution_action_states", {}).get("allowed_statuses", [])
    executions = []
    seen_execution_ids = set()
    seen_trip_ids = set()
    for execution_index, value in enumerate(raw["executions"], 1):
        label = "trip_executions.yaml execution {}".format(execution_index)
        if not isinstance(value, dict):
            errors.append("{} must be a mapping".format(label))
            continue
        valid = _check_fields(
            value, _required(schema, "trip_executions", errors), EXECUTION_FIELDS, label, errors
        )
        execution_id = value.get("id")
        if not isinstance(execution_id, str) or not ID_PATTERN.fullmatch(execution_id):
            errors.append("{} has invalid id {!r}".format(label, execution_id))
            valid = False
        if execution_id in seen_execution_ids:
            errors.append("{} has duplicate id {!r}".format(label, execution_id))
            valid = False
        seen_execution_ids.add(execution_id)
        trip_id = value.get("trip")
        try:
            trip = trips.get(trip_id)
        except TripNotFoundError:
            errors.append("{} has unknown trip {!r}".format(label, trip_id))
            valid = False
            trip = None
        if trip_id in seen_trip_ids:
            errors.append("trip {!r} has more than one execution ledger".format(trip_id))
            valid = False
        seen_trip_ids.add(trip_id)
        plan_id = value.get("packing_plan")
        try:
            plan = plans.get(plan_id)
        except LookupError:
            errors.append("{} has unknown packing plan {!r}".format(label, plan_id))
            valid = False
            plan = None
        if plan and (plan.trip != trip_id or plan.status != "confirmed"):
            errors.append("{} packing plan must be confirmed and belong to its trip".format(label))
            valid = False
        status = value.get("status")
        if status not in allowed_statuses:
            errors.append("{} has unknown status {!r}".format(label, status))
            valid = False
        try:
            created_at = _timestamp(value.get("created_at"))
            if created_at != value.get("created_at"):
                errors.append("{}.created_at must be normalized UTC".format(label))
                valid = False
        except ExecutionValidationError as exc:
            errors.extend("{}.created_at: {}".format(label, error) for error in exc.errors)
            created_at = ""
            valid = False
        valid &= _optional_string(value.get("notes"), "{}.notes".format(label), errors)
        raw_actions = value.get("actions")
        if not isinstance(raw_actions, list):
            errors.append("{}.actions must be a list".format(label))
            raw_actions = []
            valid = False
        action_ids = set()
        actions = []
        previous_action_time = None
        known_legs = {leg.id for leg in trip.legs} if trip else set()
        for action_index, raw_action in enumerate(raw_actions, 1):
            action_label = "{}.actions entry {}".format(label, action_index)
            if not isinstance(raw_action, dict):
                errors.append("{} must be a mapping".format(action_label))
                valid = False
                continue
            action_valid = _check_fields(
                raw_action,
                _required(schema, "trip_execution_actions", errors),
                ACTION_FIELDS,
                action_label,
                errors,
            )
            action_id = raw_action.get("id")
            if not isinstance(action_id, str) or not ID_PATTERN.fullmatch(action_id):
                errors.append("{} has invalid id {!r}".format(action_label, action_id))
                action_valid = False
            if action_id in action_ids:
                errors.append("{} has duplicate id {!r}".format(label, action_id))
                action_valid = False
            action_ids.add(action_id)
            try:
                action_time = _timestamp(raw_action.get("timestamp"))
                if action_time != raw_action.get("timestamp"):
                    errors.append("{}.timestamp must be normalized UTC".format(action_label))
                    action_valid = False
            except ExecutionValidationError as exc:
                errors.extend("{}.timestamp: {}".format(action_label, error) for error in exc.errors)
                action_time = ""
                action_valid = False
            if previous_action_time and action_time and action_time < previous_action_time:
                errors.append("{} is earlier than the preceding action".format(action_label))
                action_valid = False
            previous_action_time = action_time or previous_action_time
            kind = raw_action.get("kind")
            if kind not in allowed_kinds:
                errors.append("{} has unknown kind {!r}".format(action_label, kind))
                action_valid = False
            item = raw_action.get("item")
            if item is not None and item not in inventory_ids and kind != "purchased":
                errors.append("{} has unknown item {!r}".format(action_label, item))
                action_valid = False
            description = raw_action.get("description")
            action_valid &= _optional_string(description, "{}.description".format(action_label), errors)
            if item is None and description is None:
                errors.append("{} must identify an item or description".format(action_label))
                action_valid = False
            decision = raw_action.get("decision")
            action_plan_id = raw_action.get("packing_plan")
            packed_quantity = raw_action.get("packed_quantity")
            decision_plan = plan
            if action_plan_id is not None or packed_quantity is not None:
                decision_plan = None
                if isinstance(action_plan_id, str):
                    try:
                        decision_plan = plans.get(action_plan_id)
                    except LookupError:
                        pass
                if (
                    decision_plan is None or decision_plan.trip != trip_id
                    or decision_plan.status != "confirmed" or decision_plan.mode != "quantity"
                    or kind != "packed" or item is not None or not isinstance(decision, str)
                    or type(packed_quantity) is not int or packed_quantity < 0
                    or raw_action.get("source") is not None or raw_action.get("destination") is not None
                ):
                    errors.append("{} has an invalid quantity packing outcome".format(action_label))
                    action_valid = False
            if decision is not None:
                try:
                    section, planned_entry = _decision_entry(decision_plan, decision) if decision_plan else (None, None)
                    if planned_entry and item != planned_entry.item:
                        errors.append("{} item does not match packing decision".format(action_label))
                        action_valid = False
                    if planned_entry and type(packed_quantity) is int and (
                        section not in QUANTITY_PACKING_SECTIONS or packed_quantity > planned_entry.quantity
                        or description != planned_entry.requirement
                    ):
                        errors.append("{} count does not match its quantity packing decision".format(action_label))
                        action_valid = False
                except ExecutionValidationError as exc:
                    errors.extend("{}: {}".format(action_label, error) for error in exc.errors)
                    action_valid = False
            leg = raw_action.get("leg")
            if leg is not None and leg not in known_legs:
                errors.append("{} has unknown leg {!r}".format(action_label, leg))
                action_valid = False
            source = raw_action.get("source")
            destination = raw_action.get("destination")
            if (source is None) != (destination is None):
                errors.append("{} source and destination must both be set or both be null".format(action_label))
                action_valid = False
            for field, location in (("source", source), ("destination", destination)):
                if location is not None and location not in location_ids:
                    errors.append("{} has unknown {} {!r}".format(action_label, field, location))
                    action_valid = False
            if source is not None and kind not in MOVEMENT_KINDS:
                errors.append("{} kind {!r} cannot record a location movement".format(action_label, kind))
                action_valid = False
            if kind in ("transferred", "returned") and source is None:
                errors.append("{} kind {!r} requires a location movement".format(action_label, kind))
                action_valid = False
            reason = raw_action.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                errors.append("{}.reason must be a non-empty string".format(action_label))
                action_valid = False
            raw_states = raw_action.get("states")
            if not isinstance(raw_states, list) or not raw_states:
                errors.append("{}.states must be a non-empty list".format(action_label))
                raw_states = []
                action_valid = False
            states = []
            previous_state_time = None
            for state_index, raw_state in enumerate(raw_states, 1):
                state_label = "{}.states entry {}".format(action_label, state_index)
                if not isinstance(raw_state, dict):
                    errors.append("{} must be a mapping".format(state_label))
                    action_valid = False
                    continue
                state_valid = _check_fields(
                    raw_state,
                    _required(schema, "trip_execution_action_states", errors),
                    STATE_FIELDS,
                    state_label,
                    errors,
                )
                state_status = raw_state.get("status")
                if state_status not in allowed_action_states:
                    errors.append("{} has unknown status {!r}".format(state_label, state_status))
                    state_valid = False
                try:
                    state_time = _timestamp(raw_state.get("timestamp"))
                    if state_time != raw_state.get("timestamp"):
                        errors.append("{}.timestamp must be normalized UTC".format(state_label))
                        state_valid = False
                except ExecutionValidationError as exc:
                    errors.extend("{}.timestamp: {}".format(state_label, error) for error in exc.errors)
                    state_time = ""
                    state_valid = False
                if previous_state_time and state_time and state_time < previous_state_time:
                    errors.append("{} is earlier than the preceding state".format(state_label))
                    state_valid = False
                previous_state_time = state_time or previous_state_time
                state_valid &= _optional_string(raw_state.get("notes"), "{}.notes".format(state_label), errors)
                if state_valid:
                    states.append(ActionState(state_time, state_status, raw_state.get("notes")))
                else:
                    action_valid = False
            if states and states[0].status != "confirmed":
                errors.append("{}.states must begin with confirmed".format(action_label))
                action_valid = False
            if len(states) > 2 or (len(states) == 2 and states[1].status not in ("applied", "failed")):
                errors.append("{}.states must be confirmed then applied or failed".format(action_label))
                action_valid = False
            if action_valid:
                actions.append(
                    ExecutionAction(
                        action_id, action_time, kind, item, description, decision, leg,
                        source, destination, reason, tuple(states), action_plan_id, packed_quantity,
                    )
                )
            else:
                valid = False
        raw_reconciliation = value.get("reconciliation")
        reconciliation = TripReconciliation()
        if not isinstance(raw_reconciliation, dict):
            errors.append("{}.reconciliation must be a mapping".format(label))
            valid = False
        else:
            valid &= _check_fields(
                raw_reconciliation,
                _required(schema, "trip_reconciliation", errors),
                RECONCILIATION_FIELDS,
                "{}.reconciliation".format(label),
                errors,
            )
            for topic in RECONCILIATION_TOPICS:
                if not isinstance(raw_reconciliation.get(topic), bool):
                    errors.append("{}.reconciliation.{} must be boolean".format(label, topic))
                    valid = False
            valid &= _optional_string(
                raw_reconciliation.get("notes"), "{}.reconciliation.notes".format(label), errors
            )
            completed_at = raw_reconciliation.get("completed_at")
            if completed_at is not None:
                try:
                    completed_at = _timestamp(completed_at)
                    if completed_at != raw_reconciliation.get("completed_at"):
                        errors.append("{}.reconciliation.completed_at must be normalized UTC".format(label))
                        valid = False
                except ExecutionValidationError as exc:
                    errors.extend("{}.reconciliation.completed_at: {}".format(label, error) for error in exc.errors)
                    valid = False
            reconciliation = TripReconciliation(
                *(raw_reconciliation.get(topic, False) for topic in RECONCILIATION_TOPICS),
                notes=raw_reconciliation.get("notes"),
                completed_at=completed_at,
            )
        if status == "completed" and (not reconciliation.ready or reconciliation.completed_at is None):
            errors.append("{} completed execution requires finished reconciliation".format(label))
            valid = False
        if status == "completed" and trip and trip.status != "completed":
            errors.append("{} completed execution requires completed trip status".format(label))
            valid = False
        if status == "cancelled" and trip and trip.status != "cancelled":
            errors.append("{} cancelled execution requires cancelled trip status".format(label))
            valid = False
        if valid:
            executions.append(
                TripExecution(
                    execution_id, trip_id, plan_id, status, created_at, tuple(actions),
                    reconciliation, value.get("notes"),
                )
            )
    if errors:
        raise ExecutionValidationError(errors)
    return TripExecutionCatalog(executions)


def load_trip_executions(data_dir: Optional[Path] = None) -> TripExecutionCatalog:
    return CatalogReader(data_dir).executions


def load_trip_execution(execution_id: str, data_dir: Optional[Path] = None) -> TripExecution:
    return load_trip_executions(data_dir).get(execution_id)


def _action_to_raw(action: ExecutionAction) -> Dict[str, Any]:
    raw = {
        "id": action.id,
        "timestamp": action.timestamp,
        "kind": action.kind,
        "item": action.item,
        "description": action.description,
        "decision": action.decision,
        "leg": action.leg,
        "source": action.source,
        "destination": action.destination,
        "reason": action.reason,
        "states": [
            {"timestamp": state.timestamp, "status": state.status, "notes": state.notes}
            for state in action.states
        ],
    }
    if action.packed_quantity is not None:
        raw.update(packing_plan=action.packing_plan, packed_quantity=action.packed_quantity)
    return raw


def _execution_to_raw(execution: TripExecution) -> Dict[str, Any]:
    return {
        "id": execution.id,
        "trip": execution.trip,
        "packing_plan": execution.packing_plan,
        "status": execution.status,
        "created_at": execution.created_at,
        "actions": [_action_to_raw(action) for action in execution.actions],
        "reconciliation": {
            topic: getattr(execution.reconciliation, topic) for topic in RECONCILIATION_TOPICS
        } | {
            "notes": execution.reconciliation.notes,
            "completed_at": execution.reconciliation.completed_at,
        },
        "notes": execution.notes,
    }


def _mutate_executions(
    data_dir: Optional[Path], mutation: Callable[[List[Dict[str, Any]], TripExecutionCatalog], None]
) -> TripExecutionCatalog:
    directory = data_directory(data_dir)
    path = directory / "trip_executions.yaml"
    lock_path = directory / ".trip-executions.lock"
    with write_lock(lock_path):
        reader = CatalogReader(directory)
        raw = read_yaml(path, ExecutionValidationError)
        current = parse_execution_store(raw, reader)
        mutation(raw["executions"], current)
        validated = parse_execution_store(raw, reader)
        payload = dump_yaml(raw)
        parse_execution_store(parse_yaml(payload), reader)
        atomic_replace(path, payload)
        return validated


def create_trip_execution(
    execution_id: str,
    trip_id: str,
    packing_plan_id: str,
    *,
    confirmed: bool = False,
    timestamp: Optional[str] = None,
    notes: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to create trip execution"])
    reader = CatalogReader(data_dir)
    trip = reader.trips.get(trip_id)
    plan = reader.plans.get(packing_plan_id)
    if trip.status != "planned":
        raise ExecutionValidationError(["trip must be planned when execution is created"])
    if plan.trip != trip.id or plan.status != "confirmed":
        raise ExecutionValidationError(["execution requires a confirmed plan for the same trip"])
    execution = TripExecution(
        execution_id, trip.id, plan.id, "preparing", _timestamp(timestamp), (),
        TripReconciliation(), notes,
    )

    def add(raw_executions: List[Dict[str, Any]], catalog: TripExecutionCatalog) -> None:
        if any(value.id == execution.id for value in catalog.executions):
            raise ExecutionValidationError(["execution {!r} already exists".format(execution.id)])
        if any(value.trip == trip.id for value in catalog.executions):
            raise ExecutionValidationError(["trip {!r} already has an execution".format(trip.id)])
        raw_executions.append(_execution_to_raw(execution))

    return _mutate_executions(data_dir, add).get(execution.id)


def begin_trip_execution(
    execution_id: str, *, confirmed: bool = False, data_dir: Optional[Path] = None
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to begin trip execution"])
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    trip = reader.trips.get(execution.trip)
    if execution.status not in ("preparing", "in_progress"):
        raise ExecutionValidationError(["execution must be preparing before trip start"])
    if trip.status not in ("planned", "in_progress"):
        raise ExecutionValidationError(
            ["trip must be planned or in progress when execution begins"]
        )
    if trip.status == "planned":
        set_trip_status(execution.trip, "in_progress", data_dir=data_dir)
    if execution.status == "in_progress":
        return load_trip_execution(execution_id, data_dir)

    def update(raw_executions: List[Dict[str, Any]], _catalog: TripExecutionCatalog) -> None:
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["status"] = "in_progress"

    return _mutate_executions(data_dir, update).get(execution_id)


def _append_actions(
    execution_id: str, actions: Sequence[ExecutionAction], data_dir: Optional[Path], *, batch: bool = False
) -> TripExecution:
    def add(raw_executions: List[Dict[str, Any]], catalog: TripExecutionCatalog) -> None:
        execution = catalog.get(execution_id)
        if execution.status not in ("preparing", "in_progress", "reconciling"):
            raise ExecutionValidationError(["execution status does not accept actions"])
        existing_ids = {action.id for action in execution.actions}
        for action in actions:
            if action.id in existing_ids:
                if batch:
                    raise ExecutionValidationError(["batch action ID already exists"])
                raise ExecutionValidationError(["action {!r} already exists".format(action.id)])
            existing_ids.add(action.id)
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["actions"].extend(_action_to_raw(action) for action in actions)

    return _mutate_executions(data_dir, add).get(execution_id)


def _finish_actions(
    execution_id: str,
    outcomes: Mapping[str, Tuple[str, Optional[str]]],
    timestamp: str,
    data_dir: Optional[Path],
) -> TripExecution:
    def finish(raw_executions: List[Dict[str, Any]], catalog: TripExecutionCatalog) -> None:
        pending = {action.id for action in catalog.get(execution_id).actions if action.state == "confirmed"}
        if not outcomes.keys() <= pending:
            raise ExecutionValidationError(["action must be pending confirmation before finishing"])
        raw_execution = next(value for value in raw_executions if value["id"] == execution_id)
        for raw_action in raw_execution["actions"]:
            if raw_action["id"] in outcomes:
                status, notes = outcomes[raw_action["id"]]
                raw_action["states"].append({"timestamp": timestamp, "status": status, "notes": notes})

    return _mutate_executions(data_dir, finish).get(execution_id)


def record_quantity_packing(
    execution_id: str,
    action_id: str,
    plan: PackingPlan,
    decision: str,
    quantity: int,
    *,
    expected_quantity: int,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    """Log a confirmed category count without changing physical inventory."""

    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to record a packed count"])
    section, entry = _decision_entry(plan, decision)
    if plan.status != "confirmed" or plan.mode != "quantity" or section not in QUANTITY_PACKING_SECTIONS:
        raise ExecutionValidationError(["a confirmed quantity packing row is required"])
    if type(quantity) is not int or not 0 <= quantity <= entry.quantity:
        raise ExecutionValidationError(["packed count must be between zero and the planned quantity"])

    def apply(raw_executions: List[Dict[str, Any]], catalog: TripExecutionCatalog) -> None:
        execution = catalog.get(execution_id)
        if execution.trip != plan.trip or execution.status not in ("preparing", "in_progress", "reconciling"):
            raise ExecutionValidationError(["trip execution does not accept this packed count"])
        plans = load_packing_plans(data_dir).plans
        current = quantity_packing_counts(plan, plans, execution.actions).get(decision, 0)
        if current == quantity:
            return
        if current != expected_quantity:
            raise ExecutionValidationError(["the packed count changed since it was loaded"])
        action_time = _timestamp()
        action = ExecutionAction(
            action_id, action_time, "packed", None, entry.requirement, decision, entry.leg,
            None, None, "Confirmed packed count changed from {} to {}.".format(current, quantity),
            (ActionState(action_time, "confirmed"), ActionState(action_time, "applied")),
            packing_plan=plan.id, packed_quantity=quantity,
        )
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["actions"].append(_action_to_raw(action))

    return _mutate_executions(data_dir, apply).get(execution_id)


def record_execution_action(
    execution_id: str,
    action_id: str,
    kind: str,
    *,
    item: Optional[str] = None,
    description: Optional[str] = None,
    decision: Optional[str] = None,
    leg: Optional[str] = None,
    source: Optional[str] = None,
    destination: Optional[str] = None,
    reason: str,
    confirmed: bool = False,
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    """Record a confirmed factual action and apply its inventory side effect."""

    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to record execution action"])
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    action_time = _timestamp(timestamp)
    inventory = reader.inventory
    if item is not None and kind != "purchased":
        inventory.resolve_item(item)
    if kind == "purchased" and item is not None:
        try:
            inventory.resolve_item(item)
        except LookupError:
            raise ExecutionValidationError(
                ["unknown retained purchase; use the purchase registration command"]
            )
    if source is not None or destination is not None:
        if item is None or source is None or destination is None:
            raise ExecutionValidationError(["movement actions require item, source, and destination"])
        plan_inventory_movement(inventory, [item], source, destination, reason=reason, timestamp=action_time)
    action = ExecutionAction(
        action_id, action_time, kind, item, description, decision, leg, source, destination,
        reason, (ActionState(action_time, "confirmed", None),),
    )
    _append_actions(execution.id, (action,), data_dir)
    try:
        if source is not None:
            move_items(
                [item], source, destination, confirmed=True, data_dir=data_dir,
                reason="Trip {} action {}: {}".format(execution.trip, action.id, reason),
                timestamp=action_time,
            )
        elif kind in STATUS_BY_KIND:
            if item is None:
                raise ExecutionValidationError(["{} action requires an item".format(kind)])
            update_item_status(item, STATUS_BY_KIND[kind], confirmed=True, data_dir=data_dir)
    except Exception as exc:
        _finish_actions(execution.id, {action.id: ("failed", str(exc))}, action_time, data_dir)
        raise
    # A failed final ledger write must leave the action pending for recovery.
    return _finish_actions(execution.id, {action.id: ("applied", None)}, action_time, data_dir)


def record_execution_movement_batch(
    execution_id: str,
    action_id_prefix: str,
    movements: Sequence[ExecutionMovementRequest],
    *,
    kind: str,
    reason: str,
    confirmed: bool = False,
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
    execution_snapshot: Optional[TripExecution] = None,
    inventory_snapshot: Optional[Inventory] = None,
) -> BatchExecutionResult:
    """Record movement actions and apply grouped physical writes as one batch."""

    if not confirmed:
        raise ExecutionConfirmationRequiredError([
            "confirmation required to record execution movement batch"
        ])
    if not movements:
        raise ExecutionValidationError(["at least one execution movement is required"])
    if kind not in MOVEMENT_KINDS:
        raise ExecutionValidationError([
            "execution movement batch requires a movement action kind"
        ])
    if not isinstance(reason, str) or not reason.strip():
        raise ExecutionValidationError(["batch movement reason must be a non-empty string"])

    reader = CatalogReader(data_dir)
    execution = execution_snapshot or reader.executions.get(execution_id)
    if execution.id != execution_id:
        raise ExecutionValidationError(["execution snapshot does not match the requested execution"])
    if execution.status not in ("preparing", "in_progress", "reconciling"):
        raise ExecutionValidationError(["execution status does not accept actions"])
    inventory = inventory_snapshot or reader.inventory
    seen_items = set()
    resolved = []
    for movement in movements:
        if movement.item in seen_items:
            raise ExecutionValidationError(["physical item IDs must not be repeated"])
        seen_items.add(movement.item)
        item = inventory.resolve_item(movement.item)
        source = inventory.resolve_location(movement.source).id
        destination = inventory.resolve_location(movement.destination).id
        if source == destination:
            raise ExecutionValidationError(["source and destination must differ"])
        if item.current_location != source:
            raise ExecutionValidationError([
                "{} expected at {!r} but is at {!r}".format(
                    item.id, source, item.current_location
                )
            ])
        resolved.append((movement, item, source, destination))

    action_time = _timestamp(timestamp)
    normalized_reason = reason.strip()
    actions = [
        ExecutionAction(
            "{}-{}".format(action_id_prefix, index),
            action_time,
            kind,
            item.id,
            movement.description,
            None,
            movement.leg,
            source,
            destination,
            normalized_reason,
            (ActionState(action_time, "confirmed", None),),
        )
        for index, (movement, item, source, destination) in enumerate(resolved, 1)
    ]

    return _apply_movement_batch(execution, action_id_prefix, actions, data_dir)


def _apply_movement_batch(
    execution: TripExecution,
    action_id_prefix: str,
    actions: Sequence[ExecutionAction],
    data_dir: Optional[Path],
) -> BatchExecutionResult:
    """Record intent, move once per route, then finalize each action for recovery."""
    groups: Dict[Tuple[str, str], List[ExecutionAction]] = {}
    for action in actions:
        if not action.source or not action.destination or not action.item:
            raise ExecutionValidationError(["movement actions require item, source, and destination"])
        groups.setdefault((action.source, action.destination), []).append(action)

    # An interruption after this commit leaves visible, recoverable pending actions.
    _append_actions(execution.id, actions, data_dir, batch=True)
    outcomes: Dict[str, Tuple[str, Optional[str]]] = {}
    for (source, destination), group in groups.items():
        try:
            move_items(
                [action.item for action in group],
                source,
                destination,
                confirmed=True,
                data_dir=data_dir,
                reason="Trip {} batch {}: {}".format(
                    execution.trip, action_id_prefix, group[0].reason
                ),
                timestamp=group[0].timestamp,
            )
            outcome = ("applied", None)
        except Exception as exc:
            outcome = ("failed", str(exc))
        outcomes.update((action.id, outcome) for action in group)

    updated = _finish_actions(execution.id, outcomes, actions[0].timestamp, data_dir)
    return BatchExecutionResult(
        updated,
        tuple(action.id for action in actions if outcomes[action.id][0] == "applied"),
        tuple(action.id for action in actions if outcomes[action.id][0] == "failed"),
    )


def confirm_packing_decision(
    execution_id: str,
    action_id: str,
    decision: str,
    *,
    accepted: bool,
    confirmed: bool = False,
    destination: Optional[str] = None,
    reason: Optional[str] = None,
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    plan = reader.plans.get(execution.packing_plan)
    section, entry = _decision_entry(plan, decision)
    if not accepted:
        return record_execution_action(
            execution_id, action_id, "rejected", item=entry.item,
            description=entry.requirement, decision=decision, leg=entry.leg,
            reason=reason or "Rejected planned {} decision.".format(section),
            confirmed=confirmed, timestamp=timestamp, data_dir=data_dir,
        )
    move_destination = None
    move_source = None
    kind = "accepted"
    if section == "pack":
        kind = "packed"
        move_destination = entry.container
    elif section == "wear_in_transit":
        kind = "packed"
        move_destination = destination
    if move_destination is not None and entry.item is not None:
        move_source = reader.inventory.resolve_item(entry.item).current_location
    return record_execution_action(
        execution_id, action_id, kind, item=entry.item,
        description=entry.requirement, decision=decision, leg=entry.leg,
        source=move_source, destination=move_destination,
        reason=reason or "Accepted planned {} decision.".format(section),
        confirmed=confirmed, timestamp=timestamp, data_dir=data_dir,
    )


def confirm_packing_decisions(
    execution_id: str,
    action_id_prefix: str,
    decisions: Sequence[str],
    *,
    confirmed: bool = False,
    reason: str = "Packed selected items.",
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
    execution_snapshot: Optional[TripExecution] = None,
    plan_snapshot: Optional[PackingPlan] = None,
    inventory_snapshot: Optional[Inventory] = None,
) -> BatchPackingResult:
    """Apply new and repeated packing decisions with grouped, recoverable moves."""

    if not confirmed:
        raise ExecutionConfirmationRequiredError(
            ["confirmation required to pack selected decisions"]
        )
    if not decisions:
        raise ExecutionValidationError(["at least one packing decision is required"])
    if len(set(decisions)) != len(decisions):
        raise ExecutionValidationError(["packing decisions must not be repeated"])
    reader = CatalogReader(data_dir)
    execution = execution_snapshot or reader.executions.get(execution_id)
    if execution.id != execution_id:
        raise ExecutionValidationError(["execution snapshot does not match the requested execution"])
    if execution.status not in ("preparing", "in_progress", "reconciling"):
        raise ExecutionValidationError(["execution status does not accept actions"])
    plan = plan_snapshot or reader.plans.get(execution.packing_plan)
    if (
        plan.id != execution.packing_plan or plan.trip != execution.trip
        or plan.status != "confirmed" or plan.mode != "precise"
    ):
        raise ExecutionValidationError(["physical packing requires the execution's confirmed precise plan"])
    inventory = inventory_snapshot or reader.inventory
    containers = {location.id for location in inventory.locations if location.kind == "travel_container"}
    previous = {
        action.decision: action for action in execution.actions
        if action.decision and action.packing_plan is None and action.state != "failed"
    }

    actions = []
    seen_items = set()
    action_time = _timestamp(timestamp)
    fresh_count = repack_count = 0
    for decision in decisions:
        section, entry = _decision_entry(plan, decision)
        if section != "pack" or entry.item is None or entry.container is None:
            raise ExecutionValidationError(
                ["decision {!r} is not a physical pack decision".format(decision)]
            )
        if entry.item in seen_items:
            raise ExecutionValidationError(["selected decisions repeat a physical item"])
        seen_items.add(entry.item)
        item = inventory.resolve_item(entry.item)
        inventory.resolve_location(entry.container)
        prior = previous.get(decision)
        if prior is not None:
            # A previous action stays in history. Only an unpacked item can be packed again.
            if prior.kind != "packed" or prior.state != "applied" or item.current_location in containers:
                raise ExecutionValidationError(["packing decisions already have outcomes: {}".format(decision)])
            repack_count += 1
            action_id = "{}-repack-{}".format(action_id_prefix, repack_count)
        else:
            fresh_count += 1
            action_id = "{}-{}".format(action_id_prefix, fresh_count)
        if item.current_location == entry.container:
            raise ExecutionValidationError(["{} is already in {}".format(item.id, entry.container)])
        actions.append(ExecutionAction(
            action_id, action_time, "packed", item.id, entry.requirement, decision,
            entry.leg, item.current_location, entry.container, reason,
            (ActionState(action_time, "confirmed"),),
        ))

    result = _apply_movement_batch(execution, action_id_prefix, actions, data_dir)
    applied = set(result.applied_action_ids)
    return BatchPackingResult(
        result.execution,
        tuple(action.decision for action in actions if action.id in applied),
        tuple(action.decision for action in actions if action.id not in applied),
    )


def recover_pending_execution_actions(
    execution_id: str,
    *,
    confirmed: bool = False,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    """Explicitly reconcile actions left pending by an interrupted write."""

    if not confirmed:
        raise ExecutionConfirmationRequiredError(
            ["confirmation required to recover pending execution actions"]
        )
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    pending = [action for action in execution.actions if action.state == "confirmed"]
    if not pending:
        return execution

    inventory = reader.inventory
    outcomes: Dict[str, Tuple[str, Optional[str]]] = {}
    for action in pending:
        try:
            if action.source is not None and action.destination is not None:
                if action.item is None:
                    raise ExecutionValidationError(
                        ["movement action {!r} has no item".format(action.id)]
                    )
                item = load_inventory(data_dir).resolve_item(action.item)
                if item.current_location == action.destination:
                    outcomes[action.id] = (
                        "applied",
                        "Recovered: item was already at the recorded destination.",
                    )
                    continue
                if item.current_location != action.source:
                    raise ExecutionValidationError(
                        [
                            "item {!r} is at {!r}, expected {!r} or {!r}".format(
                                item.id,
                                item.current_location,
                                action.source,
                                action.destination,
                            )
                        ]
                    )
                move_items(
                    [item.id],
                    action.source,
                    action.destination,
                    confirmed=True,
                    data_dir=data_dir,
                    reason="Recovered interrupted execution action {}: {}".format(
                        action.id, action.reason
                    ),
                    timestamp=action.timestamp,
                )
            elif action.kind in STATUS_BY_KIND:
                if action.item is None:
                    raise ExecutionValidationError(
                        ["{} action requires an item".format(action.kind)]
                    )
                current = inventory.resolve_item(action.item)
                expected_status = STATUS_BY_KIND[action.kind]
                if current.status != expected_status:
                    update_item_status(
                        action.item,
                        expected_status,
                        confirmed=True,
                        data_dir=data_dir,
                    )
            elif action.kind == "purchased":
                if action.item is None:
                    raise ExecutionValidationError(["purchase action requires an item"])
                load_inventory(data_dir).resolve_item(action.item)
            outcomes[action.id] = ("applied", "Recovered interrupted action.")
        except Exception as exc:
            outcomes[action.id] = ("failed", "Recovery failed: {}".format(exc))

    return _finish_actions(execution_id, outcomes, _timestamp(), data_dir)


def record_purchased_items(
    execution_id: str,
    action_items: Mapping[str, str],
    definition_id: str,
    current_location: str,
    *,
    name: Optional[str] = None,
    item_type: Optional[str] = None,
    attributes: Optional[Mapping[str, Any]] = None,
    uses: Sequence[str] = (),
    preferred_location: Optional[str] = None,
    condition: Optional[str] = None,
    notes: Optional[str] = None,
    leg: Optional[str] = None,
    reason: str,
    confirmed: bool = False,
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to register purchase"])
    if not action_items or len(set(action_items.values())) != len(action_items):
        raise ExecutionValidationError(["purchase requires unique physical item IDs"])
    action_time = _timestamp(timestamp)
    actions = tuple(
        ExecutionAction(
            action_id, action_time, "purchased", item_id, name, None, leg, None, None, reason,
            (ActionState(action_time, "confirmed", None),),
        )
        for action_id, item_id in action_items.items()
    )
    _append_actions(execution_id, actions, data_dir)
    try:
        register_purchased_items(
            tuple(action_items.values()), definition_id, current_location, confirmed=True, data_dir=data_dir,
            name=name, item_type=item_type, attributes=attributes, uses=uses,
            preferred_location=preferred_location, condition=condition, notes=notes,
        )
    except Exception as exc:
        _finish_actions(execution_id, dict.fromkeys(action_items, ("failed", str(exc))), action_time, data_dir)
        raise
    return _finish_actions(execution_id, dict.fromkeys(action_items, ("applied", None)), action_time, data_dir)


def record_purchased_item(
    execution_id: str,
    action_id: str,
    item_id: str,
    definition_id: str,
    current_location: str,
    **kwargs: Any
) -> TripExecution:
    """Register one retained purchase in the trip ledger and inventory."""

    return record_purchased_items(
        execution_id, {action_id: item_id}, definition_id, current_location, **kwargs
    )


def review_reconciliation(
    execution_id: str,
    topics: Sequence[str],
    *,
    confirmed: bool = False,
    notes: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to save reconciliation"])
    unknown = set(topics) - set(RECONCILIATION_TOPICS)
    if unknown:
        raise ExecutionValidationError(["unknown reconciliation topics: {}".format(", ".join(sorted(unknown)))])

    def update(raw_executions: List[Dict[str, Any]], catalog: TripExecutionCatalog) -> None:
        execution = catalog.get(execution_id)
        if execution.status not in ("in_progress", "reconciling"):
            raise ExecutionValidationError(["execution must be in progress for reconciliation"])
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["status"] = "reconciling"
        for topic in topics:
            raw["reconciliation"][topic] = True
        if notes is not None:
            raw["reconciliation"]["notes"] = notes

    return _mutate_executions(data_dir, update).get(execution_id)


def complete_trip_execution(
    execution_id: str,
    *,
    confirmed: bool = False,
    timestamp: Optional[str] = None,
    data_dir: Optional[Path] = None,
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to complete trip"])
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    trip = reader.trips.get(execution.trip)
    if execution.status == "completed":
        if trip.status != "completed":
            complete_trip_after_reconciliation(execution.trip, data_dir=data_dir)
        return load_trip_execution(execution_id, data_dir)
    if execution.status != "reconciling" or not execution.reconciliation.ready:
        missing = [
            topic for topic in RECONCILIATION_TOPICS
            if not getattr(execution.reconciliation, topic)
        ]
        raise ExecutionValidationError(
            ["reconciliation is incomplete: {}".format(", ".join(missing) or "not started")]
        )
    pending = [action.id for action in execution.actions if action.state == "confirmed"]
    if pending:
        raise ExecutionValidationError(["pending actions must be resolved: {}".format(", ".join(pending))])
    completed_at = _timestamp(timestamp)
    if trip.status == "in_progress":
        complete_trip_after_reconciliation(execution.trip, data_dir=data_dir)
    elif trip.status != "completed":
        raise ExecutionValidationError(
            ["trip must be in progress before execution completion"]
        )

    def finish(raw_executions: List[Dict[str, Any]], _catalog: TripExecutionCatalog) -> None:
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["status"] = "completed"
        raw["reconciliation"]["completed_at"] = completed_at

    return _mutate_executions(data_dir, finish).get(execution_id)


def cancel_trip_execution(
    execution_id: str, *, confirmed: bool = False, data_dir: Optional[Path] = None
) -> TripExecution:
    if not confirmed:
        raise ExecutionConfirmationRequiredError(["confirmation required to cancel trip execution"])
    reader = CatalogReader(data_dir)
    execution = reader.executions.get(execution_id)
    trip = reader.trips.get(execution.trip)
    if execution.status == "cancelled":
        if trip.status != "cancelled":
            set_trip_status(execution.trip, "cancelled", data_dir=data_dir)
        return load_trip_execution(execution_id, data_dir)
    if execution.status == "completed":
        raise ExecutionValidationError(["execution is already terminal"])
    if trip.status != "cancelled":
        set_trip_status(execution.trip, "cancelled", data_dir=data_dir)

    def cancel(raw_executions: List[Dict[str, Any]], _catalog: TripExecutionCatalog) -> None:
        raw = next(value for value in raw_executions if value["id"] == execution_id)
        raw["status"] = "cancelled"

    return _mutate_executions(data_dir, cancel).get(execution_id)


def item_execution_history(
    item_id: str, data_dir: Optional[Path] = None
) -> Tuple[Tuple[str, str, str, str, str], ...]:
    """Return the full audit trail, including failed and pending actions."""

    history = []
    for execution in load_trip_executions(data_dir).executions:
        for action in execution.actions:
            if action.item == item_id:
                history.append(
                    (execution.trip, execution.id, action.kind, action.state, action.timestamp)
                )
    return tuple(history)
