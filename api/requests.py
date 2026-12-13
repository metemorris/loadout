"""Validated request bodies accepted by the LoadOut HTTP API."""

from typing import Any, Dict, List, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class MovementRequest(BaseModel):
    """Preview or confirm a physical move between exact locations."""

    item_ids: List[str] = Field(min_length=1)
    source: str
    destination: str
    reason: Optional[str] = None
    update_preferred: bool = False
    confirmed: bool = False


class InventoryItemRequest(BaseModel):
    """Create explicitly confirmed physical copies of one item."""

    name: str = Field(min_length=1)
    item_type: str = Field(alias="type", min_length=1)
    current_location: str = Field(min_length=1)
    preferred_location: str = Field(min_length=1)
    attributes: Dict[str, Any] = Field(default_factory=dict)
    uses: List[str] = Field(default_factory=list)
    condition: Optional[str] = None
    notes: Optional[str] = None
    quantity: int = Field(default=1, strict=True, ge=1, le=100)
    confirmed: bool = False


class TripPurchaseRequest(InventoryItemRequest):
    plan_id: str
    purchase_id: UUID


class PackingActionRequest(BaseModel):
    """Apply one pack, swap, or remove decision to a packing plan."""

    plan_id: str
    section: str
    entry_index: int = Field(ge=1)
    action: str
    replacement_item_id: Optional[str] = None
    notes: Optional[str] = None
    confirmed: bool = False


class PackingDecisionRequest(BaseModel):
    """Identify one entry in one of a plan's nine sections."""

    section: str
    entry_index: int = Field(ge=1)


class PackingSelection(PackingDecisionRequest):
    """New clients send the physical move shown in the confirmation dialog."""

    item_id: Optional[str] = None
    source: Optional[str] = None
    destination: Optional[str] = None


class PackingBatchRequest(BaseModel):
    """Confirm multiple physical packing decisions in one request."""

    plan_id: str
    decisions: List[PackingSelection] = Field(min_length=1)
    confirmed: bool = False


class PackingPlanItemRequest(BaseModel):
    """Add an available physical item to a draft or revised plan."""

    plan_id: str
    item_id: str
    section: str = "pack"
    container: Optional[str] = None
    reason: Optional[str] = None
    confirmed: bool = False


class PackingModeRequest(BaseModel):
    mode: Literal["precise", "quantity"]


class PackingQuantityEntry(BaseModel):
    item: None = None
    requirement: str
    quantity: int = Field(strict=True, ge=1)
    reason: str
    container: Optional[str] = None
    leg: Optional[str] = None
    source: Optional[str] = None
    destination: Optional[str] = None


class PackingQuantitySectionRequest(BaseModel):
    entries: List[PackingQuantityEntry]
    expected_entries: List[PackingQuantityEntry]


class QuantityPackingRequest(PackingDecisionRequest):
    plan_id: str
    section: Literal["pack", "optional"]
    expected_entry: PackingQuantityEntry
    quantity: int = Field(strict=True, ge=0)
    expected_quantity: int = Field(strict=True, ge=0)
    confirmed: bool = False
    confirm_plan: bool = False


class PackingContainerRequest(PackingSelection):
    """Assign a plan entry to a different trip container."""

    plan_id: str
    container: str
    confirmed: bool = False


class PackingUnpackRequest(PackingSelection):
    """Return a packed item to its recorded pre-pack source."""

    plan_id: str
    confirmed: bool = False


class TripTransferItemRequest(BaseModel):
    """Identify one physical luggage item and its expected current source."""

    item_id: str = Field(min_length=1)
    source: str = Field(min_length=1)


class TripTransferRequest(BaseModel):
    """Move selected trip-luggage contents into a temporary home location."""

    items: List[TripTransferItemRequest] = Field(min_length=1)
    destination: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    confirmed: bool = False
