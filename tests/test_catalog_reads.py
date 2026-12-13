"""Regression coverage for shared reads, fresh validation and safe YAML."""

from collections import Counter
from pathlib import Path
import os

from fastapi.testclient import TestClient
import pytest
import yaml

from api.app import create_app
from api.context import load_snapshot
from inventory_toolkit import (
    InventoryValidationError,
    YamlCatalogRepository,
    compile_packing_context,
    load_inventory,
    load_trip_context,
    match_trip_requirements,
    move_items,
)
from inventory_toolkit import yaml_store
from inventory_toolkit.cli import main


pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("operation", ["snapshot", "validate", "interview", "context", "matches"])
def test_each_catalog_input_is_read_once_per_operation(example_data, monkeypatch, operation):
    reads = Counter()
    original = Path.open

    def count_reads(path, *args, **kwargs):
        if path.parent == example_data and path.suffix == ".yaml":
            reads[path.name] += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_reads)
    if operation == "validate":
        assert main(["--data-dir", str(example_data), "validate"]) == 0
    elif operation == "snapshot":
        YamlCatalogRepository(example_data).snapshot()
    else:
        loaders = {
            "interview": load_trip_context,
            "context": compile_packing_context,
            "matches": match_trip_requirements,
        }
        loaders[operation]("sample-trip", example_data)

    expected = {"schema.yaml", "locations.yaml", "clothes.yaml", "activity_templates.yaml", "trips.yaml"}
    if operation != "interview":
        expected.update(("packing_plans.yaml", "trip_executions.yaml"))
    if operation not in ("interview", "snapshot"):
        expected.add("requirement_matchers.yaml")
    assert reads == Counter(expected)


def test_snapshot_sees_same_size_replacement_and_template_errors(example_data, monkeypatch):
    monkeypatch.setenv("LOADOUT_DATA_DIR", str(example_data))
    first = load_snapshot()
    assert load_snapshot() is first
    path = example_data / "locations.yaml"
    old = path.stat()
    replacement = example_data / "replacement.yaml"
    replacement.write_text(path.read_text().replace("name: Home", "name: Base"))
    os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
    replacement.replace(path)
    assert load_snapshot().inventory.resolve_location("home").name == "Base"
    assert first.inventory.resolve_location("home").name == "Home"

    client = TestClient(create_app())
    templates = example_data / "activity_templates.yaml"
    valid = templates.read_bytes()
    templates.write_text("templates: [")
    response = client.get("/api/overview")
    assert response.status_code == 422
    assert "activity_templates.yaml" in response.text
    templates.write_bytes(valid)
    assert client.get("/api/overview").status_code == 200
    templates.unlink()
    assert client.get("/api/health").status_code == 422


@pytest.mark.parametrize("fallback", [False, True])
def test_safe_yaml_backends_preserve_data_and_reject_python_tags(example_data, monkeypatch, fallback):
    if fallback:
        monkeypatch.setattr(yaml_store, "_LOADER", yaml.SafeLoader)
        monkeypatch.setattr(yaml_store, "_DUMPER", yaml.SafeDumper)
    reason = "Κύπρος — travel test"
    move_items(["home-socks"], "home", "carry-on", confirmed=True, data_dir=example_data, reason=reason)
    assert load_inventory(example_data).resolve_item("home-socks").movements[-1].reason == reason
    (example_data / "clothes.yaml").write_text("!!python/tuple [1, 2]")
    with pytest.raises(InventoryValidationError, match="invalid YAML"):
        load_inventory(example_data)


def test_planning_excludes_pending_and_failed_outcomes(example_data):
    path = example_data / "trip_executions.yaml"
    ledger = yaml.safe_load(path.read_text())
    actions = ledger["executions"][0]["actions"]
    pending = actions[-1]
    assert pending["item"] == "home-swimwear"
    assert pending["states"][-1]["status"] == "confirmed"

    def swimwear_candidate():
        matches = match_trip_requirements("sample-trip", example_data)
        return next(c for match in matches for c in match.candidates if c.item_id == "home-swimwear")

    assert swimwear_candidate().prior_plan_history
    assert swimwear_candidate().execution_history == ()
    for status in ("failed", "applied"):
        pending["states"] = [pending["states"][0], dict(pending["states"][0], status=status)]
        path.write_text(yaml.safe_dump(ledger, sort_keys=False))
        history = swimwear_candidate().execution_history
        assert [action.state for action in history] == (["applied"] if status == "applied" else [])
