"""Use only the disposable sample catalog for confirmed packing workflows."""

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from inventory_toolkit import (
    YamlCatalogRepository,
    confirm_packing_decisions,
    load_inventory,
    load_packing_plan,
    move_items,
    save_packing_plan,
)
from inventory_toolkit import execution


pytestmark = pytest.mark.e2e
URL = "/api/trips/sample-trip/packing-batch"


def _selection(index, item):
    return {
        "section": "pack", "entry_index": index, "item_id": item,
        "source": "home", "destination": "carry-on",
    }


@pytest.mark.parametrize("changed", [
    {"item_id": "home-swimwear"}, {"source": "suitcase"}, {"destination": "suitcase"},
    {"entry_index": 99},
])
def test_invalid_later_selection_never_partially_packs_a_revision(example_data, changed):
    client = TestClient(create_app(repository=YamlCatalogRepository(example_data)))
    base = load_packing_plan("sample-trip-plan", example_data)
    draft = replace(base, id="revised-plan", status="draft")
    save_packing_plan(draft, data_dir=example_data)
    before = {path: path.read_bytes() for path in example_data.glob("*.yaml")}
    payload = {
        "plan_id": draft.id,
        "confirmed": True,
        "decisions": [_selection(2, "home-underwear"), {**_selection(3, "home-socks"), **changed}],
    }
    assert client.post(URL, json=payload).status_code == 409
    assert {path: path.read_bytes() for path in before} == before


def test_revision_packs_once_per_route_without_reassigning_base_decisions(example_data, monkeypatch):
    client = TestClient(create_app(repository=YamlCatalogRepository(example_data)))
    base = load_packing_plan("sample-trip-plan", example_data)
    draft = replace(base, id="revised-plan", status="draft")
    save_packing_plan(draft, data_dir=example_data)
    writes = _track_moves(monkeypatch)
    payload = {
        "plan_id": draft.id,
        "confirmed": True,
        "decisions": [_selection(2, "home-underwear"), _selection(3, "home-socks")],
    }
    response = client.post(URL, json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["appliedDecisions"] == ["pack:2", "pack:3"]
    assert writes == [(("home-underwear", "home-socks"), "home", "carry-on")]
    ledger = response.json()["execution"]
    assert ledger["packing_plan"] == base.id
    assert all(action["decision"] is None for action in ledger["actions"][-2:])
    assert load_packing_plan(draft.id, example_data).status == "draft"


def _track_moves(monkeypatch):
    writes = []
    original = execution.move_items

    def track(items, source, destination, **kwargs):
        writes.append((tuple(items), source, destination))
        return original(items, source, destination, **kwargs)

    monkeypatch.setattr(execution, "move_items", track)
    return writes


def test_repack_and_new_item_share_a_single_move_and_keep_history(example_data, monkeypatch):
    move_items(["home-white-t-shirt"], "suitcase", "home", confirmed=True, data_dir=example_data)
    writes = _track_moves(monkeypatch)
    result = confirm_packing_decisions(
        "sample-trip-execution", "mixed", ["pack:1", "pack:5"],
        confirmed=True, data_dir=example_data,
    )
    assert writes == [(("home-white-t-shirt", "home-navy-tie"), "home", "suitcase")]
    assert result.applied_decisions == ("pack:1", "pack:5")
    assert [a.id for a in result.execution.actions if a.decision == "pack:1"] == [
        "example-packed-shirt", "mixed-repack-1",
    ]
    item = load_inventory(example_data).resolve_item("home-white-t-shirt")
    assert item.current_location == "suitcase" and item.preferred_location == "home"


def test_repeated_quantity_rows_do_not_inherit_ambiguous_counts(example_snapshot):
    base = example_snapshot.plans.get("sample-trip-plan")
    row = replace(base.sections["pack"][0], item=None, quantity=4)
    first = replace(base, id="one", mode="quantity", sections={"pack": (row,), "optional": ()})
    duplicate = replace(first, id="two", sections={"pack": (row, row), "optional": ()})
    revised = replace(first, id="three")
    applied = example_snapshot.executions.executions[0].actions[0]
    count = replace(applied, item=None, packing_plan=first.id, packed_quantity=2)
    actions = [count, replace(count, packing_plan=duplicate.id, decision="pack:2", packed_quantity=1)]
    assert execution.quantity_counts_by_plan([first, duplicate, revised], actions) == {
        "one": {"pack:1": 2}, "two": {"pack:2": 1}, "three": {"pack:1": 2},
    }


def test_single_move_interrupted_after_inventory_write_stays_recoverable(example_data, monkeypatch):
    finish = execution._finish_actions
    calls = []

    def interrupt_once(*args):
        calls.append(args)
        if len(calls) == 1:
            raise OSError("interrupted ledger write")
        return finish(*args)

    monkeypatch.setattr(execution, "_finish_actions", interrupt_once)
    with pytest.raises(OSError, match="interrupted ledger write"):
        execution.record_execution_action(
            "sample-trip-execution", "interrupted", "packed", item="home-socks",
            source="home", destination="carry-on", reason="Test interrupted write",
            confirmed=True, data_dir=example_data,
        )
    assert load_inventory(example_data).resolve_item("home-socks").current_location == "carry-on"
    ledger = execution.load_trip_execution("sample-trip-execution", example_data)
    assert ledger.actions[-1].state == "confirmed"
    recovered = execution.recover_pending_execution_actions(
        ledger.id, confirmed=True, data_dir=example_data,
    )
    assert recovered.actions[-1].state == "applied"
    assert len(load_inventory(example_data).resolve_item("home-socks").movements) == 1


def test_changing_the_planned_bag_after_unpacking_never_moves_the_item(example_data):
    client = TestClient(create_app(repository=YamlCatalogRepository(example_data)))
    url = "/api/trips/sample-trip"
    selection = {
        "plan_id": "sample-trip-plan", "section": "pack", "entry_index": 1,
        "item_id": "home-white-t-shirt", "confirmed": True,
    }
    unpack = dict(selection, source="suitcase", destination="home")
    assert client.post(url + "/packing-unpack", json=unpack).status_code == 200
    before = [(example_data / name).read_bytes() for name in ("clothes.yaml", "trip_executions.yaml")]
    change = dict(selection, container="carry-on", source="suitcase", destination="carry-on")
    assert client.post(url + "/packing-plan-containers", json=change).status_code == 409
    change["source"] = "home"
    response = client.post(url + "/packing-plan-containers", json=change)
    assert response.status_code == 200, response.text
    assert response.json()["plans"][-1]["sections"]["pack"][0]["container"] == "carry-on"
    assert before == [(example_data / name).read_bytes() for name in ("clothes.yaml", "trip_executions.yaml")]
