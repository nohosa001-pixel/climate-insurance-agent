import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
import server


client = TestClient(server.app)


def test_well_known_discovery_endpoints():
    for path in (
        "/.well-known/x402",
        "/.well-known/x402.json",
        "/.well-known/x402-payto.json",
        "/.well-known/x402-receipt.json",
        "/.well-known/agent.json",
        "/.well-known/agent-card.json",
        "/llms.txt",
        "/docs/llms.txt",
    ):
        res = client.get(path)
        assert res.status_code == 200, f"{path} returned {res.status_code}"

    payto = client.get("/.well-known/x402-payto.json").json()
    assert payto["version"] == "x402payto1"
    assert payto["payTo"] == "0xEbA2821B8E37eb5a231c074345c991Cb1F139920"
    assert len(payto["entries"]) == 4

    receipt = client.get("/.well-known/x402-receipt.json").json()
    assert receipt["protocol"] == "x402-delivery-receipt"
    assert "/api/v1/bazaar/assess-asset" in receipt["supportedEndpoints"]


def test_openapi_bazaar_x_payment_info():
    spec = client.get("/openapi.json").json()
    expected = {
        "/api/v1/bazaar/assess-asset": "0.005",
        "/api/v1/bazaar/assess-route": "0.015",
        "/api/v1/bazaar/eudr-audit": "0.005",
    }
    for path, amount in expected.items():
        info = spec["paths"][path]["post"]["x-payment-info"]
        assert info["authMode"] == "payment-required"
        assert info["price"]["amount"] == amount
        assert len(info["protocols"]) == 4


def test_admin_key_fails_closed_when_unset(monkeypatch):
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setattr(server, "ADMIN_API_KEY", "")
    res = client.post(
        "/api/security-gate/trip-circuit-breaker",
        headers={"X-Admin-Key": "dev-admin-key"},
    )
    assert res.status_code == 503


def test_bazaar_eudr_audit_works():
    res = client.post(
        "/api/v1/bazaar/eudr-audit",
        json={
            "region_id": "BRAZIL_MATO_GROSSO_SOY",
            "polygon_id": "FARM-BR-8891",
            "canopy_loss_pct": 0.4,
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert "is_compliant" in body
    assert "verdict" in body


def test_remote_mcp_server_card_and_jsonrpc():
    card = client.get("/.well-known/mcp/server-card.json")
    assert card.status_code == 200
    assert "assess_climate_asset" in card.json()["tools"]
    assert client.get("/.well-known/mcp.json").status_code == 200
    assert client.get("/mcp").status_code == 200

    init = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init.status_code == 200
    assert init.json()["result"]["serverInfo"]["name"] == "climate-insurance-agent"

    listed = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed.status_code == 200
    names = {t["name"] for t in listed.json()["result"]["tools"]}
    assert {"assess_climate_asset", "assess_supply_chain_route", "audit_eudr_polygon", "list_trade_hub_presets"} <= names

    called = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "audit_eudr_polygon",
                "arguments": {
                    "region_id": "BRAZIL_MATO_GROSSO_SOY",
                    "polygon_id": "FARM-BR-8891",
                    "canopy_loss_pct": 0.4,
                },
            },
        },
    )
    assert called.status_code == 200
    assert called.json()["result"]["isError"] is False

