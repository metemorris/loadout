"""Load each validated dependency once per read or locked mutation."""

from __future__ import annotations

from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from .paths import data_directory
from .yaml_store import read_yaml

if TYPE_CHECKING:
    from .execution import TripExecutionCatalog
    from .packing import PackingPlanCatalog, RequirementMatcherCatalog
    from .query import Inventory
    from .requirements import RequirementTemplateCatalog
    from .trips import TripCatalog


class CatalogReader:
    """Short-lived view of one directory. Always start fresh under a write lock.

    Parsers live alongside their domain models and public load functions, so
    import them lazily here. A trip query never needs to load plans or actions.
    """

    def __init__(self, data_dir: Optional[Path] = None):
        self.directory = data_directory(data_dir)

    @cached_property
    def schema(self) -> Any:
        from .loader import InventoryValidationError

        return read_yaml(self.directory / "schema.yaml", InventoryValidationError)

    @cached_property
    def locations_raw(self) -> Any:
        from .loader import InventoryValidationError

        return read_yaml(self.directory / "locations.yaml", InventoryValidationError)

    @cached_property
    def inventory(self) -> Inventory:
        from .loader import InventoryValidationError, parse_inventory

        raw = read_yaml(self.directory / "clothes.yaml", InventoryValidationError)
        return parse_inventory(raw, self)

    @cached_property
    def templates(self) -> RequirementTemplateCatalog:
        from .requirements import RequirementValidationError, parse_templates

        raw = read_yaml(self.directory / "activity_templates.yaml", RequirementValidationError)
        return parse_templates(raw, self.schema)

    @cached_property
    def trips(self) -> TripCatalog:
        from .trips import TripValidationError, parse_trips

        raw = read_yaml(self.directory / "trips.yaml", TripValidationError)
        return parse_trips(raw, self)

    @cached_property
    def matchers(self) -> RequirementMatcherCatalog:
        from .packing import PackingValidationError, parse_matchers

        raw = read_yaml(self.directory / "requirement_matchers.yaml", PackingValidationError)
        return parse_matchers(raw, self)

    @cached_property
    def plans(self) -> PackingPlanCatalog:
        from .packing import PackingValidationError, parse_plan_store

        raw = read_yaml(self.directory / "packing_plans.yaml", PackingValidationError)
        return parse_plan_store(raw, self)

    @cached_property
    def executions(self) -> TripExecutionCatalog:
        from .execution import ExecutionValidationError, parse_execution_store

        raw = read_yaml(self.directory / "trip_executions.yaml", ExecutionValidationError)
        return parse_execution_store(raw, self)
