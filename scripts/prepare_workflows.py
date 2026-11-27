"""Generate migration/test workflows without touching the supplied source JSON."""

import argparse
import copy
import json
from pathlib import Path
from uuid import uuid4


def node(name, kind, params, position, version=1, **extra):
    return {
        "id": str(uuid4()),
        "name": name,
        "type": "n8n-nodes-base." + kind,
        "typeVersion": version,
        "position": position,
        "parameters": params,
        **extra,
    }


def management_nodes():
    headers = {"parameters": [{"name": "X-API-Key", "value": "={{ $env.IVP_INDEXER_API_KEY }}"}]}
    nodes = [
        node("Python — ручной запуск", "manualTrigger", {}, [0, 1600]),
        node(
            "Python — расписание (резервное)",
            "scheduleTrigger",
            {"rule": {"interval": [{"field": "cronExpression", "expression": "0 0 3 * * *"}]}},
            [0, 1800],
            1.2,
            disabled=True,
        ),
        node(
            "Python — Start Sync",
            "httpRequest",
            {
                "method": "POST",
                "url": "http://ivp-indexer:8000/v1/sync",
                "sendHeaders": True,
                "headerParameters": headers,
                "sendBody": True,
                "specifyBody": "json",
                "jsonBody": '{"force":false,"dry_run":true}',
                "options": {"timeout": 15000},
            },
            [250, 1600],
            4.2,
        ),
        node(
            "Python — Wait 30s",
            "wait",
            {"amount": 30, "unit": "seconds"},
            [500, 1600],
            1.1,
            webhookId=str(uuid4()),
        ),
        node(
            "Python — Check Status",
            "httpRequest",
            {
                "url": "={{ 'http://ivp-indexer:8000/v1/sync/' + $('Python — Start Sync').first().json.job_id }}",
                "sendHeaders": True,
                "headerParameters": headers,
                "options": {"timeout": 15000},
            },
            [750, 1600],
            4.2,
        ),
        node(
            "Python — Check Timeout",
            "code",
            {
                "jsCode": "if ($json.status === 'failed') throw new Error('Indexer job failed: ' + ($json.error || 'unknown'));\n"
                "if (Date.now() - Date.parse($json.created_at) > 90 * 60 * 1000) throw new Error('Sync polling timeout: 90 minutes');\n"
                "return $input.all();"
            },
            [1000, 1600],
            2,
        ),
        node(
            "Python — Completed",
            "if",
            {
                "conditions": {
                    "options": {"caseSensitive": True, "typeValidation": "strict", "version": 2},
                    "conditions": [
                        {
                            "id": str(uuid4()),
                            "leftValue": "={{ ['completed','completed_with_errors'].includes($json.status) }}",
                            "rightValue": True,
                            "operator": {"type": "boolean", "operation": "true", "singleValue": True},
                        }
                    ],
                    "combinator": "and",
                },
                "options": {},
            },
            [1250, 1600],
            2.2,
        ),
        node(
            "Python — Report",
            "httpRequest",
            {
                "url": "={{ 'http://ivp-indexer:8000/v1/sync/' + $('Python — Start Sync').first().json.job_id + '/report' }}",
                "sendHeaders": True,
                "headerParameters": headers,
                "options": {"timeout": 15000},
            },
            [1500, 1500],
            4.2,
        ),
    ]
    connections = {}

    def connect(a, b):
        connections[a] = {"main": [[{"node": b, "type": "main", "index": 0}]]}

    for a, b in [
        ("Python — ручной запуск", "Python — Start Sync"),
        ("Python — расписание (резервное)", "Python — Start Sync"),
        ("Python — Start Sync", "Python — Wait 30s"),
        ("Python — Wait 30s", "Python — Check Status"),
        ("Python — Check Status", "Python — Check Timeout"),
        ("Python — Check Timeout", "Python — Completed"),
    ]:
        connect(a, b)
    connections["Python — Completed"] = {
        "main": [
            [{"node": "Python — Report", "type": "main", "index": 0}],
            [{"node": "Python — Wait 30s", "type": "main", "index": 0}],
        ]
    }
    return nodes, connections


def prepare(source, destination):
    original = json.loads(source.read_text(encoding="utf-8-sig"))
    updated = copy.deepcopy(original)
    updated["active"] = False
    changes = []
    for n in updated["nodes"]:
        if n["name"] == "Qdrant Hybrid Query (RRF)":
            old = n["parameters"]["prefetch"]
            marker = "limit: 10 }"
            if old.count(marker) != 2:
                raise ValueError("Unexpected hybrid prefetch; review source workflow before migration")
            n["parameters"]["prefetch"] = old.replace(
                marker,
                "limit: 10, filter: { must_not: [{ key: 'metadata.is_active', match: { value: false } }] } }",
            )
            changes.append(
                {"node": n["name"], "change": "Filter inactive versions in both prefetch branches"}
            )
        if n["name"] in {"Manual Trigger — синхронизация", "Form Trigger — загрузить один документ OneTeam"}:
            n["disabled"] = True
            changes.append(
                {"node": n["name"], "change": "Disable legacy writer during migration; nodes retained"}
            )
    nodes, connections = management_nodes()
    updated["nodes"].extend(nodes)
    updated["connections"].update(connections)
    test = {
        "name": "ИВП — проверка Python indexer (dry-run)",
        "active": False,
        "nodes": nodes,
        "connections": connections,
        "settings": {"executionOrder": "v1"},
        "pinData": {},
    }
    destination.mkdir(parents=True, exist_ok=True)
    for name, data in [
        ("ivp_original_workflow.json", original),
        ("ivp_updated_workflow.json", updated),
        ("indexer_test_workflow.json", test),
        ("changes.json", changes),
    ]:
        (destination / name).write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("--destination", type=Path, default=Path("n8n"))
    args = parser.parse_args()
    prepare(args.source, args.destination)
