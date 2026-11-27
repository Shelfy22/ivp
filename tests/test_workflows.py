import json
from pathlib import Path

import pytest


def test_preserved_chat_and_allowlist_nodes():
    folder = Path(__file__).parents[1] / "n8n"
    if not (folder / "ivp_original_workflow.json").exists():
        pytest.skip("Workflow exports are not included in this repository")
    original = json.loads((folder / "ivp_original_workflow.json").read_text(encoding="utf-8"))
    updated = json.loads((folder / "ivp_updated_workflow.json").read_text(encoding="utf-8"))
    before = {n["name"]: n for n in original["nodes"]}
    after = {n["name"]: n for n in updated["nodes"]}
    permitted = {
        "Qdrant Hybrid Query (RRF)",
        "Manual Trigger — синхронизация",
        "Form Trigger — загрузить один документ OneTeam",
    }
    for name, node in before.items():
        if name not in permitted:
            assert after[name] == node, name
    assert after["Qdrant Hybrid Query (RRF)"]["parameters"]["prefetch"].count("metadata.is_active") == 2
    assert after["Python — расписание (резервное)"]["disabled"]
    for name, connection in original["connections"].items():
        assert updated["connections"][name] == connection
