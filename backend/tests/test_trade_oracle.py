import os
import sys
import tempfile

os.environ.setdefault("ADMIN_API_KEY", "test-admin-key-for-pytest")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi.testclient import TestClient
from core.security_gate import AutonomousSecurityGate
from core.storage import OracleStateStore
from core.trade_oracle import BoundedTTLCache, TradeClimateOracle, UNIFIED_TRADE_HAZARD_SCHEMA
from core.webhooks import WebhookDispatcher
from server import ADMIN_API_KEY, SlidingWindowRateLimiter, app, rate_limiter


def test_trade_oracle_asset_clear_and_schema():
    oracle = TradeClimateOracle()
    res = oracle.assess_asset(
        asset_id="MINE-CL-ATACAMA",
        lat=-23.50,
        lng=-68.25,
        asset_type="MINE",
        commodity="LITHIUM",
        use_live_feed=False,
    )
    for field in UNIFIED_TRADE_HAZARD_SCHEMA["required_fields"]:
        assert field in res
    assert res["subsystem"] == "CLIMATE_ORACLE"
    assert res["trade_action"] in UNIFIED_TRADE_HAZARD_SCHEMA["trade_actions"]
    assert res["eudr_compliant"] is True
    assert res["bft_verified"] is True


def test_trade_oracle_eudr_hold_compliance():
    oracle = TradeClimateOracle()
    res = oracle.assess_asset(
        asset_id="FARM-BR-9999",
        lat=-12.54,
        lng=-55.72,
        asset_type="FARM",
        commodity="SOYBEAN",
        region_id="BRAZIL_MATO_GROSSO_SOY",
        polygon_id="FARM-BR-9999",
        canopy_loss_pct=4.5,
        use_live_feed=False,
    )
    assert res["eudr_compliant"] is False
    assert res["hazard_type"] == "DEFORESTATION"
    assert res["trade_action"] == "HOLD_COMPLIANCE"
    assert res["severity_score"] >= 85.0


def test_trade_oracle_route_assessment_preserves_order():
    oracle = TradeClimateOracle()
    waypoints = [
        {"asset_id": "MINE-CL-ATACAMA", "lat": -23.50, "lng": -68.25, "asset_type": "MINE", "commodity": "LITHIUM"},
        {"asset_id": "PORT-PA-PANAMA", "lat": 9.10, "lng": -79.92, "asset_type": "PORT", "commodity": "MARITIME_CORRIDOR"},
        {"asset_id": "PORT-BR-SANTOS", "lat": -23.96, "lng": -46.33, "asset_type": "PORT", "commodity": "GRAIN_EXPORT"},
    ]
    route = oracle.assess_route(waypoints=waypoints, use_live_feed=False)
    assert route["waypoint_count"] == 3
    assert route["route_trade_action"] in UNIFIED_TRADE_HAZARD_SCHEMA["trade_actions"]
    assert [wp["asset_id"] for wp in route["waypoints"]] == [
        "MINE-CL-ATACAMA",
        "PORT-PA-PANAMA",
        "PORT-BR-SANTOS",
    ]


def test_api_trade_oracle_endpoints_and_validation():
    client = TestClient(app)

    assert client.get("/").json()["subsystem"] == "CLIMATE_ORACLE"
    health = client.get("/health").json()
    assert health["status"] in ("OK", "DEGRADED")
    assert "uptime_seconds" in health

    metrics = client.get("/metrics").json()
    assert metrics["subsystem"] == "CLIMATE_ORACLE"
    assert "caches" in metrics["oracle"]

    assert client.get("/api/trade-oracle/schema").json()["schema_version"] == "trade-hazard-oracle/1.0"
    presets = client.get("/api/trade-oracle/presets").json()["presets"]
    assert len(presets) == 8
    preset_ids = {p["asset_id"] for p in presets}
    assert {"FAB-TW-TSMC", "PORT-ID-BELAWAN", "MINE-CL-ATACAMA", "PORT-PA-PANAMA"}.issubset(preset_ids)

    # Invalid coordinates / empty route should fail Pydantic validation (422)
    bad_coord = client.post(
        "/api/trade-oracle/assess",
        json={"asset_id": "BAD", "lat": 95.0, "lng": 200.0, "use_live_feed": False},
    )
    assert bad_coord.status_code == 422

    empty_route = client.post(
        "/api/trade-oracle/assess-route",
        json={"waypoints": [], "use_live_feed": False},
    )
    assert empty_route.status_code == 422

    # Valid asset & route assessments + proof persistence check
    assess_resp = client.post(
        "/api/trade-oracle/assess",
        json={
            "asset_id": "MINE-ID-MOROWALI",
            "lat": -2.82,
            "lng": 122.15,
            "asset_type": "MINE",
            "commodity": "NICKEL",
            "use_live_feed": False,
        },
    )
    assert assess_resp.status_code == 200
    proof_hash = assess_resp.json()["oracle_proof"]

    proofs_resp = client.get("/api/trade-oracle/proofs?limit=5")
    assert proofs_resp.status_code == 200
    assert any(p["oracle_proof"] == proof_hash for p in proofs_resp.json()["proofs"])

    route_resp = client.post(
        "/api/trade-oracle/assess-route",
        json={
            "waypoints": [
                {"asset_id": "FARM-BR-8891", "lat": -12.54, "lng": -55.72, "asset_type": "FARM", "commodity": "SOYBEAN", "canopy_loss_pct": 0.4},
                {"asset_id": "PORT-BR-SANTOS", "lat": -23.96, "lng": -46.33, "asset_type": "PORT", "commodity": "GRAIN_EXPORT"},
            ],
            "use_live_feed": False,
        },
    )
    assert route_resp.status_code == 200
    assert route_resp.json()["all_eudr_compliant"] is True


def test_admin_auth_circuit_breaker_and_billing_flow():
    client = TestClient(app)
    admin_headers = {"X-Admin-Key": ADMIN_API_KEY}

    # Unauthenticated trip/reset must fail with 401
    assert client.post("/api/security-gate/trip-circuit-breaker?reason=Unauthorized").status_code == 401
    assert client.post("/api/security-gate/reset-circuit-breaker").status_code == 401

    # Authenticated trip -> trade oracle must hold clearances and /health reports HALTED
    trip = client.post("/api/security-gate/trip-circuit-breaker?reason=Test+Halt", headers=admin_headers)
    assert trip.status_code == 200
    assert trip.json()["gate"]["circuit_breaker_active"] is True
    assert client.get("/health").json()["status"] == "HALTED"

    halted = client.post(
        "/api/trade-oracle/assess",
        json={"asset_id": "PORT-BR-SANTOS", "lat": -23.96, "lng": -46.33, "use_live_feed": False},
    )
    assert halted.status_code == 200
    assert halted.json()["trade_action"] == "HOLD_COMPLIANCE"
    assert halted.json()["bft_verified"] is False

    # Authenticated reset restores operation
    reset = client.post("/api/security-gate/reset-circuit-breaker", headers=admin_headers)
    assert reset.status_code == 200
    assert reset.json()["gate"]["circuit_breaker_active"] is False

    # MANUAL_TEST billing backdoor must be rejected
    backdoor = client.post(
        "/api/billing/verify",
        json={"session_id": "MANUAL_TEST", "payer_wallet": "0x1234567890abcdef"},
    )
    assert backdoor.status_code == 200
    assert "error" in backdoor.json()

    # Valid billing session + verification flow
    session = client.post(
        "/api/billing/session",
        json={"plan_id": "EUDR_AUDIT_PACK", "chain": "Arbitrum One", "payer_wallet": "0x1234567890abcdef"},
    )
    assert session.status_code == 200
    session_id = session.json()["session_id"]

    verify = client.post(
        "/api/billing/verify",
        json={"session_id": session_id, "payer_wallet": "0x1234567890abcdef"},
    )
    assert verify.status_code == 200
    assert verify.json()["success"] is True


def test_impact_accuracy_by_asset_and_commodity():
    oracle = TradeClimateOracle()

    atacama_dry = oracle.assess_asset(
        asset_id="MINE-CL-ATACAMA",
        lat=-23.50,
        lng=-68.25,
        asset_type="MINE",
        commodity="LITHIUM",
        telemetry_override={
            "temp_c": 31.0,
            "precip_mm": 0.0,
            "wind_kmh": 15.0,
            "max_temp_3d_c": 34.0,
            "temp_30d_avg_c": 30.0,
            "precip_sum_3d_mm": 0.0,
            "precip_30d_mm": 2.0,
            "wind_max_3d_kmh": 20.0,
        },
    )
    assert atacama_dry["trade_action"] == "CLEAR"
    assert atacama_dry["impact_assessment"]["profile_used"] == "MINE:LITHIUM_BRINE"

    atacama_rain = oracle.assess_asset(
        asset_id="MINE-CL-ATACAMA",
        lat=-23.50,
        lng=-68.25,
        asset_type="MINE",
        commodity="LITHIUM",
        telemetry_override={
            "temp_c": 18.0,
            "precip_mm": 15.0,
            "wind_kmh": 25.0,
            "max_temp_3d_c": 20.0,
            "temp_30d_avg_c": 22.0,
            "precip_sum_3d_mm": 55.0,
            "precip_30d_mm": 60.0,
            "wind_max_3d_kmh": 30.0,
        },
    )
    assert atacama_rain["trade_action"] == "REROUTE"
    assert atacama_rain["impact_assessment"]["operational_impact"] == "BRINE_DILUTION_RISK"

    panama_low_water = oracle.assess_asset(
        asset_id="PORT-PA-PANAMA",
        lat=9.10,
        lng=-79.92,
        asset_type="PORT",
        commodity="MARITIME_CORRIDOR",
        telemetry_override={
            "temp_c": 30.0,
            "precip_mm": 0.0,
            "wind_kmh": 12.0,
            "max_temp_3d_c": 32.0,
            "temp_30d_avg_c": 31.0,
            "precip_sum_3d_mm": 1.0,
            "precip_30d_mm": 15.0,
            "wind_max_3d_kmh": 18.0,
        },
        climatology_override={"expected_30d_precip_mm": 180.0, "norm_temp_max_c": 31.0},
    )
    assert panama_low_water["trade_action"] == "REROUTE"
    assert panama_low_water["impact_assessment"]["operational_impact"] == "DRAFT_RESTRICTION_RISK"
    assert panama_low_water["impact_assessment"]["estimated_delay_days"] > 0.0

    santos_rain = oracle.assess_asset(
        asset_id="PORT-BR-SANTOS",
        lat=-23.96,
        lng=-46.33,
        asset_type="PORT",
        commodity="GRAIN_EXPORT",
        telemetry_override={
            "temp_c": 24.0,
            "precip_mm": 10.0,
            "wind_kmh": 22.0,
            "max_temp_3d_c": 26.0,
            "temp_30d_avg_c": 25.0,
            "precip_sum_3d_mm": 65.0,
            "precip_30d_mm": 110.0,
            "wind_max_3d_kmh": 30.0,
        },
    )
    assert santos_rain["trade_action"] == "CAUTION"
    assert santos_rain["impact_assessment"]["operational_impact"] == "SHIPLOADING_HALT_RISK"


def test_climatology_override_and_multisource_bft_divergence():
    oracle = TradeClimateOracle()
    base_weather = {
        "temp_c": 26.0,
        "precip_mm": 0.0,
        "wind_kmh": 14.0,
        "max_temp_3d_c": 28.0,
        "temp_30d_avg_c": 25.0,
        "precip_sum_3d_mm": 5.0,
        "precip_30d_mm": 20.0,
        "wind_max_3d_kmh": 18.0,
    }

    wet_norm = oracle.assess_asset(
        asset_id="MINE-COPPER-WETNORM",
        lat=-10.0,
        lng=-75.0,
        asset_type="MINE",
        commodity="COPPER",
        telemetry_override=base_weather,
        climatology_override={"expected_30d_precip_mm": 100.0, "norm_temp_max_c": 26.0},
        secondary_feed_override={"temp_c": 25.5, "precip_3d_mm": 6.0},
    )
    assert wet_norm["bft_mode"] == "MULTI_SOURCE_LIVE_BFT"
    assert wet_norm["bft_verified"] is True
    assert wet_norm["impact_assessment"]["operational_impact"] == "WATER_SUPPLY_SHORTAGE"

    divergent = oracle.assess_asset(
        asset_id="PORT-DIVERGE-TEST",
        lat=9.10,
        lng=-79.92,
        asset_type="PORT",
        commodity="GENERAL",
        telemetry_override=base_weather,
        climatology_override={"expected_30d_precip_mm": 150.0, "norm_temp_max_c": 30.0},
        secondary_feed_override={"temp_c": 22.0, "precip_3d_mm": 120.0},
    )
    assert divergent["bft_mode"] == "MULTI_SOURCE_LIVE_BFT"
    assert divergent["bft_verified"] is False
    assert "Abnormal oracle divergence" in divergent["bft_verdict"]


def test_bounded_cache_and_sqlite_persistence():
    # 1. BoundedTTLCache LRU eviction
    cache = BoundedTTLCache(maxsize=2, ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1
    cache.set("c", 3)  # should evict "b"
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.stats()["evictions"] == 1

    # 2. SQLite persistence survives restart
    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = os.path.join(tmpdir, "test_oracle.db")
        store1 = OracleStateStore(db_path=db_file)
        gate1 = AutonomousSecurityGate(store=store1)
        oracle1 = TradeClimateOracle(security_gate=gate1, store=store1)

        gate1.trip_circuit_breaker("Persistence Check")
        res = oracle1.assess_asset(
            asset_id="PORT-PERSIST",
            lat=9.10,
            lng=-79.92,
            use_live_feed=False,
        )
        store1.close()

        # Re-open fresh instances against same SQLite DB
        store2 = OracleStateStore(db_path=db_file)
        gate2 = AutonomousSecurityGate(store=store2)
        assert gate2.circuit_breaker_active is True
        assert gate2.circuit_breaker_reason == "Persistence Check"
        proofs = store2.get_recent_proofs(limit=5)
        assert len(proofs) == 1
        assert proofs[0]["oracle_proof"] == res["oracle_proof"]
        store2.close()


def test_geojson_polygon_config_reload_webhooks_and_rate_limit():
    client = TestClient(app)
    admin_headers = {"X-Admin-Key": ADMIN_API_KEY}

    # 1. GeoJSON Polygon assessment without explicit lat/lng
    polygon = {
        "type": "Polygon",
        "coordinates": [[
            [-55.75, -12.50],
            [-55.70, -12.50],
            [-55.70, -12.55],
            [-55.75, -12.55],
            [-55.75, -12.50],
        ]],
    }
    poly_resp = client.post(
        "/api/trade-oracle/assess",
        json={
            "asset_id": "FARM-GEOJSON-01",
            "asset_type": "FARM",
            "commodity": "SOYBEAN",
            "geojson_polygon": polygon,
            "canopy_loss_pct": 0.3,
            "use_live_feed": False,
        },
    )
    assert poly_resp.status_code == 200
    body = poly_resp.json()
    assert body["polygon_metrics"] is not None
    assert body["polygon_metrics"]["area_hectares"] > 1000.0
    assert body["polygon_metrics"]["polygon_hash"].startswith("0x")
    assert abs(body["location"]["lat"] - (-12.525)) < 0.01

    # 2. External config hot-reload (admin protected)
    assert client.post("/api/trade-oracle/config/reload").status_code == 401
    reload_resp = client.post("/api/trade-oracle/config/reload", headers=admin_headers)
    assert reload_resp.status_code == 200
    assert reload_resp.json()["loaded"] is True
    assert reload_resp.json()["preset_count"] == 8

    # 3. Webhook dispatcher HMAC signing + API CRUD
    captured = []

    def fake_sender(url, data, headers, timeout):
        captured.append({"url": url, "data": data, "headers": headers})

    dispatcher = WebhookDispatcher(sender=fake_sender)
    wh = dispatcher.register(url="https://example.org/hook", events=["HOLD_COMPLIANCE"], secret="top-secret")
    assert wh["has_secret"] is True
    count = dispatcher.notify_if_needed(
        {"asset_id": "FARM-X", "trade_action": "HOLD_COMPLIANCE", "oracle_proof": "0xabc"},
        sync=True,
    )
    assert count == 1
    assert len(captured) == 1
    assert captured[0]["headers"]["X-Oracle-Signature"].startswith("sha256=")

    # Webhook API CRUD
    created_wh = client.post(
        "/api/webhooks",
        json={"url": "https://example.org/eudr-alert", "events": ["REROUTE", "HOLD_COMPLIANCE"], "secret": "s1"},
        headers=admin_headers,
    )
    assert created_wh.status_code == 200
    wh_id = created_wh.json()["webhook_id"]
    assert any(w["webhook_id"] == wh_id for w in client.get("/api/webhooks", headers=admin_headers).json()["webhooks"])
    assert client.delete(f"/api/webhooks/{wh_id}", headers=admin_headers).status_code == 200

    # 4. Sliding window rate limiter unit check
    limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60)
    assert limiter.allow("10.0.0.1") is True
    assert limiter.allow("10.0.0.1") is True
    assert limiter.allow("10.0.0.1") is False
    assert limiter.allow("10.0.0.2") is True
    rate_limiter.reset()


def test_port_marine_swell_and_data_confidence_gating():
    oracle = TradeClimateOracle()
    calm_weather = {
        "temp_c": 22.0,
        "precip_mm": 0.0,
        "wind_kmh": 15.0,
        "max_temp_3d_c": 24.0,
        "temp_30d_avg_c": 22.0,
        "precip_sum_3d_mm": 2.0,
        "precip_30d_mm": 70.0,
        "wind_max_3d_kmh": 20.0,
    }

    # Calm wind at Rotterdam port, but 5.6m offshore swell -> HIGH_SWELL_BERTH_HALT & REROUTE
    high_swell = oracle.assess_asset(
        asset_id="PORT-NL-ROTTERDAM",
        lat=51.92,
        lng=4.48,
        asset_type="PORT",
        commodity="GENERAL",
        telemetry_override=calm_weather,
        climatology_override={"expected_30d_precip_mm": 75.0, "norm_temp_max_c": 20.0},
        secondary_feed_override={"temp_c": 21.5, "precip_3d_mm": 3.0},
        marine_override={"wave_height_max_3d_m": 5.6, "swell_wave_height_max_3d_m": 4.9},
    )
    assert high_swell["hazard_type"] == "HIGH_SWELL"
    assert high_swell["trade_action"] == "REROUTE"
    assert high_swell["impact_assessment"]["operational_impact"] == "HIGH_SWELL_BERTH_HALT"
    assert high_swell["data_confidence"]["grade"] == "HIGH"
    assert high_swell["data_confidence"]["recommended_execution"] == "AUTO"
    assert high_swell["data_confidence"]["score"] >= 0.90

    # Divergent BFT feed -> confidence downgraded to LOW & MANUAL_REVIEW
    low_conf = oracle.assess_asset(
        asset_id="PORT-NL-ROTTERDAM",
        lat=51.92,
        lng=4.48,
        asset_type="PORT",
        commodity="GENERAL",
        telemetry_override=calm_weather,
        climatology_override={"expected_30d_precip_mm": 75.0, "norm_temp_max_c": 20.0},
        secondary_feed_override={"temp_c": 20.0, "precip_3d_mm": 120.0},
        marine_override={"wave_height_max_3d_m": 5.6, "swell_wave_height_max_3d_m": 4.9},
    )
    assert low_conf["bft_verified"] is False
    assert low_conf["data_confidence"]["grade"] == "LOW"
    assert low_conf["data_confidence"]["recommended_execution"] == "MANUAL_REVIEW"
