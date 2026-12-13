"""Storage boundaries for catalog reads and inventory movements."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from threading import RLock
from typing import Optional, Protocol, Sequence, Tuple

from .catalog import CatalogReader
from .execution import TripExecutionCatalog
from .models import Movement
from .movement import (
    ConfirmationRequiredError,
    MovementPlan,
    MovementResult,
    move_items,
    plan_inventory_movement,
    plan_movement,
)
from .packing import PackingPlanCatalog
from .query import Inventory
from .trips import TripCatalog


@dataclass(frozen=True)
class CatalogSnapshot:
    inventory: Inventory
    trips: TripCatalog
    plans: PackingPlanCatalog
    executions: TripExecutionCatalog

    def as_tuple(self) -> Tuple[Inventory, TripCatalog, PackingPlanCatalog, TripExecutionCatalog]:
        return self.inventory, self.trips, self.plans, self.executions


class CatalogRepository(Protocol):
    @property
    def data_dir(self) -> Optional[Path]: ...

    def snapshot(self) -> CatalogSnapshot: ...

    def preview_movement(
        self, item_ids: Sequence[str], source: str, destination: str, *,
        reason: Optional[str] = None, update_preferred: bool = False,
    ) -> MovementPlan: ...

    def confirm_movement(
        self, item_ids: Sequence[str], source: str, destination: str, *,
        confirmed: bool = False, reason: Optional[str] = None,
        update_preferred: bool = False,
    ) -> MovementResult: ...


class YamlCatalogRepository:
    """Durable repository backed by the validated YAML documents."""

    def __init__(self, data_dir: Path):
        self._data_dir = Path(data_dir).expanduser().resolve()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    def snapshot(self) -> CatalogSnapshot:
        reader = CatalogReader(self._data_dir)
        return CatalogSnapshot(reader.inventory, reader.trips, reader.plans, reader.executions)

    def preview_movement(self, item_ids, source, destination, **kwargs) -> MovementPlan:
        return plan_movement(item_ids, source, destination, data_dir=self._data_dir, **kwargs)

    def confirm_movement(self, item_ids, source, destination, **kwargs) -> MovementResult:
        return move_items(item_ids, source, destination, data_dir=self._data_dir, **kwargs)


class InMemoryCatalogRepository:
    """Fast isolated catalog used by domain and API tests."""

    def __init__(self, snapshot: CatalogSnapshot):
        self._snapshot = snapshot
        self._lock = RLock()

    @classmethod
    def from_directory(cls, data_dir: Path) -> "InMemoryCatalogRepository":
        return cls(YamlCatalogRepository(data_dir).snapshot())

    @property
    def data_dir(self) -> None:
        return None

    def snapshot(self) -> CatalogSnapshot:
        return self._snapshot

    def preview_movement(
        self, item_ids: Sequence[str], source: str, destination: str, *,
        reason: Optional[str] = None, update_preferred: bool = False,
    ) -> MovementPlan:
        return plan_inventory_movement(
            self._snapshot.inventory, item_ids, source, destination,
            reason=reason, update_preferred=update_preferred,
        )

    def confirm_movement(
        self, item_ids: Sequence[str], source: str, destination: str, *,
        confirmed: bool = False, reason: Optional[str] = None,
        update_preferred: bool = False,
    ) -> MovementResult:
        with self._lock:
            plan = self.preview_movement(
                item_ids, source, destination, reason=reason,
                update_preferred=update_preferred,
            )
            if not confirmed:
                raise ConfirmationRequiredError(plan)
            movement = Movement(
                plan.timestamp, plan.source, plan.destination, plan.reason
            )
            selected = set(plan.item_ids)
            items = tuple(
                replace(
                    item,
                    current_location=plan.destination,
                    preferred_location=plan.destination if plan.update_preferred else item.preferred_location,
                    movements=(*item.movements, movement),
                ) if item.id in selected else item
                for item in self._snapshot.inventory.items
            )
            inventory = Inventory(
                items, self._snapshot.inventory.definitions,
                self._snapshot.inventory.locations,
            )
            self._snapshot = replace(self._snapshot, inventory=inventory)
            return MovementResult(plan, True)
