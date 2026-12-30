"""
FastAPI Server for Trade-Enabling Climate & Compliance Oracle Subsystem (v3.4)
Production-complete with:
- Admin & optional Client API Key auth, sliding-window rate limiting, strict CORS
- SQLite persistence for circuit breaker, audit trail & cryptographic proofs
- External JSON config hot-reload, EUDR GeoJSON polygon support, and HMAC-signed webhooks
- Structured request logging & live feed observability (/health, /metrics)
"""

from collections import deque
import hmac
import logging
import os
import threading
import time
from typing import Any, Deque, Dict, List, Optional

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, model_validator

from bazaar_x402 import mount_bazaar_x402_middleware
from core.security_gate import AutonomousSecurityGate
from core.storage import OracleStateStore
from core.trade_oracle import UNIFIED_TRADE_HAZARD_SCHEMA, TradeClimateOracle
from core.usdc_billing_engine import usdc_billing_engine
from core.webhooks import WebhookDispatcher

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s [trade-climate-oracle] %(message)s",
)
logger = logging.getLogger("trade_climate_oracle")

SERVER_START_TIME = time.time()
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "").strip()
REQUIRE_API_KEY = os.getenv("REQUIRE_API_KEY", "false").lower() == "true"
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "120"))
_raw_origins = os.getenv("ALLOWED_ORIGINS", "*").strip()
ALLOWED_ORIGINS = ["*"] if _raw_origins == "*" else [
    origin.strip() for origin in _raw_origins.split(",") if origin.strip()
]


class SlidingWindowRateLimiter:
    """Thread-safe per-client sliding-window rate limiter."""

    def __init__(self, max_requests: int = 120, window_seconds: int = 60):
        self.max_requests = max(1, max_requests)
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: Dict[str, Deque[float]] = {}

    def allow(self, client_key: str) -> bool:
        now = time.time()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._hits.setdefault(client_key, deque())
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter(max_requests=RATE_LIMIT_PER_MINUTE, window_seconds=60)
state_store = OracleStateStore(db_path=os.getenv("ORACLE_DB_PATH"))
security_gate = AutonomousSecurityGate(store=state_store)
webhook_dispatcher = WebhookDispatcher()
trade_oracle = TradeClimateOracle(
    security_gate=security_gate,
    store=state_store,
    webhook_dispatcher=webhook_dispatcher,
)

app = FastAPI(
    title="Trade-Enabling Climate & Compliance Oracle Subsystem",
    description="Physical climate, EUDR deforestation, and supply-chain disruption oracle with Coinbase x402 v2 Bazaar micropayments across Base, Polygon, Arbitrum, and Solana.",
    version="3.5.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=[
        "WWW-Authenticate",
        "PAYMENT-REQUIRED",
        "PAYMENT-RESPONSE",
        "X-Payment-Required",
        "X-Payment-Amount",
        "X-Payment-Recipient",
    ],
)

BAZAAR_X402_ACTIVE = mount_bazaar_x402_middleware(app)


@app.middleware("http")
async def rate_limit_and_log_middleware(request: Request, call_next):
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        client_ip = parts[-1] if parts else "unknown"
    else:
        client_ip = request.client.host if request.client else "unknown"
    if request.url.path not in ("/health", "/metrics") and not rate_limiter.allow(client_ip):
        return JSONResponse(
            status_code=429,
            content={"detail": "Rate limit exceeded"},
            headers={"Retry-After": "60"},
        )

    start = time.perf_counter()
    response = await call_next(request)
    latency_ms = (time.perf_counter() - start) * 1000.0
    logger.info(
        "method=%s path=%s status=%s latency_ms=%.2f",
        request.method,
        request.url.path,
        response.status_code,
        latency_ms,
    )
    return response


def verify_admin_key(x_admin_key: Optional[str] = Header(default=None, alias="X-Admin-Key")) -> None:
    expected = (os.getenv("ADMIN_API_KEY") or ADMIN_API_KEY or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Admin endpoints disabled: ADMIN_API_KEY is not configured.",
        )
    if not x_admin_key or not hmac.compare_digest(x_admin_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Admin-Key")


def verify_client_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    require_key = os.getenv("REQUIRE_API_KEY", str(REQUIRE_API_KEY)).lower() == "true"
    if not require_key:
        return
    if not usdc_billing_engine.is_valid_api_key(x_api_key):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")


class TradeAssetAssessRequest(BaseModel):
    asset_id: str = Field(..., min_length=1)
    lat: Optional[float] = Field(default=None, ge=-90.0, le=90.0)
    lng: Optional[float] = Field(default=None, ge=-180.0, le=180.0)
    asset_type: str = "PORT"  # MINE | PORT | FARM | SMELTER | WAREHOUSE
    commodity: str = "GENERAL"
    region_id: Optional[str] = None
    polygon_id: Optional[str] = None
    geojson_polygon: Optional[Dict[str, Any]] = None
    canopy_loss_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    use_live_feed: bool = True

    @model_validator(mode="after")
    def validate_location(self):
        if self.geojson_polygon is None and (self.lat is None or self.lng is None):
            raise ValueError("Either both lat and lng, or geojson_polygon, must be provided")
        return self


class TradeRouteAssessRequest(BaseModel):
    waypoints: List[TradeAssetAssessRequest] = Field(..., min_length=1)
    use_live_feed: bool = True


class EudrAuditRequest(BaseModel):
    region_id: str = Field(..., min_length=1)
    polygon_id: str = Field(..., min_length=1)
    canopy_loss_pct: float = Field(..., ge=0.0, le=100.0)


class WebhookRegisterRequest(BaseModel):
    url: str = Field(..., min_length=8)
    events: Optional[List[str]] = None
    secret: Optional[str] = None


class CreateBillingSessionRequest(BaseModel):
    plan_id: str
    chain: str  # "Arbitrum One" or "Solana Mainnet"
    payer_wallet: Optional[str] = None


class VerifyBillingPaymentRequest(BaseModel):
    session_id: str
    payer_wallet: str
    tx_hash: Optional[str] = None


@app.get("/")
def service_root():
    return {
        "system": "Trade-Enabling Climate & Compliance Oracle Subsystem",
        "subsystem": TradeClimateOracle.SUBSYSTEM_ID,
        "schema_version": UNIFIED_TRADE_HAZARD_SCHEMA["schema_version"],
        "version": app.version,
        "status": "OPERATIONAL",
        "docs": "/docs",
    }


@app.get("/health")
def health_check():
    op_metrics = trade_oracle.get_operational_metrics()
    status = "DEGRADED" if op_metrics["degraded_feeds"] else "OK"
    if security_gate.circuit_breaker_active:
        status = "HALTED"
    return {
        "status": status,
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
        "circuit_breaker_active": security_gate.circuit_breaker_active,
        "degraded_feeds": op_metrics["degraded_feeds"],
        "open_meteo_fallback_ratio": op_metrics["open_meteo_fallback_ratio"],
        "active_cooldowns_sec": op_metrics["active_cooldowns_sec"],
    }


@app.get("/metrics")
def operational_metrics():
    """Returns detailed operational telemetry for monitoring & alerting."""
    return {
        "subsystem": TradeClimateOracle.SUBSYSTEM_ID,
        "uptime_seconds": round(time.time() - SERVER_START_TIME, 1),
        "oracle": trade_oracle.get_operational_metrics(),
        "webhooks": {
            "registered": len(webhook_dispatcher.list_webhooks()),
            "dispatched": webhook_dispatcher.dispatched_count,
            "failed": webhook_dispatcher.failed_count,
        },
        "security_gate": security_gate.get_security_status(),
    }


# --- Trade-Enabling Climate & Compliance Oracle Endpoints ---
@app.get("/api/trade-oracle/schema")
def get_trade_oracle_schema():
    """Returns unified Trade Hazard Oracle schema shared with sibling seismic subsystem"""
    return UNIFIED_TRADE_HAZARD_SCHEMA


@app.get("/api/trade-oracle/presets")
def get_trade_oracle_presets():
    """Returns global Minerals Oracle mines, maritime corridors, and EUDR export presets"""
    return {"presets": trade_oracle.presets}


@app.post("/api/trade-oracle/config/reload", dependencies=[Depends(verify_admin_key)])
def reload_trade_oracle_config():
    """Hot-reloads external thresholds & hub presets JSON without restarting server"""
    return trade_oracle.reload_config()


@app.get("/api/trade-oracle/proofs")
def get_recent_oracle_proofs(limit: int = 20):
    """Returns recently persisted cryptographic oracle proof records from SQLite"""
    safe_limit = max(1, min(limit, 100))
    return {"proofs": state_store.get_recent_proofs(limit=safe_limit)}


@app.post("/api/trade-oracle/assess", dependencies=[Depends(verify_client_api_key)])
def assess_trade_asset(req: TradeAssetAssessRequest):
    """Evaluates physical climate disruption, BFT consensus, and EUDR compliance for a trade asset"""
    try:
        return trade_oracle.assess_asset(
            asset_id=req.asset_id,
            lat=req.lat,
            lng=req.lng,
            asset_type=req.asset_type,
            commodity=req.commodity,
            region_id=req.region_id,
            polygon_id=req.polygon_id,
            geojson_polygon=req.geojson_polygon,
            canopy_loss_pct=req.canopy_loss_pct,
            use_live_feed=req.use_live_feed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/trade-oracle/assess-route", dependencies=[Depends(verify_client_api_key)])
def assess_trade_route(req: TradeRouteAssessRequest):
    """Evaluates an end-to-end multi-waypoint supply chain route (e.g., Mine -> Port -> Port)"""
    try:
        return trade_oracle.assess_route(
            waypoints=[wp.model_dump() for wp in req.waypoints],
            use_live_feed=req.use_live_feed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# --- Webhook Alerting Endpoints (Admin Protected) ---
@app.get("/api/webhooks", dependencies=[Depends(verify_admin_key)])
def list_webhooks():
    return {"webhooks": webhook_dispatcher.list_webhooks()}


@app.post("/api/webhooks", dependencies=[Depends(verify_admin_key)])
def register_webhook(req: WebhookRegisterRequest):
    return webhook_dispatcher.register(url=req.url, events=req.events, secret=req.secret)


@app.delete("/api/webhooks/{webhook_id}", dependencies=[Depends(verify_admin_key)])
def delete_webhook(webhook_id: str):
    deleted = webhook_dispatcher.delete(webhook_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Webhook not found")
    return {"deleted": True, "webhook_id": webhook_id}


# --- Security Gate & EUDR Compliance Endpoints ---
@app.get("/api/security-gate/status")
def get_security_gate_status():
    """Returns real-time Security Gate telemetry, audit log, and circuit breaker state"""
    return security_gate.get_security_status()


@app.post("/api/security-gate/trip-circuit-breaker", dependencies=[Depends(verify_admin_key)])
def trip_circuit_breaker(reason: Optional[str] = "Manual Operator Emergency Kill-Switch"):
    """Emergency kill-switch to freeze automated oracle approvals (requires X-Admin-Key)"""
    security_gate.trip_circuit_breaker(reason or "Manual Operator Emergency Kill-Switch")
    return {"status": "CIRCUIT_BREAKER_TRIPPED", "gate": security_gate.get_security_status()}


@app.post("/api/security-gate/reset-circuit-breaker", dependencies=[Depends(verify_admin_key)])
def reset_circuit_breaker():
    """Restores system to operational status after operator review (requires X-Admin-Key)"""
    security_gate.reset_circuit_breaker()
    return {"status": "CIRCUIT_BREAKER_RESET", "gate": security_gate.get_security_status()}


@app.post("/api/security/eudr/audit", dependencies=[Depends(verify_client_api_key)])
def audit_eudr_polygon(req: EudrAuditRequest):
    """Audits farm polygon for EUDR deforestation-free compliance"""
    passed, risk, verdict = security_gate.audit_eudr_compliance(
        region_id=req.region_id,
        farm_polygon_id=req.polygon_id,
        canopy_cover_loss_pct=req.canopy_loss_pct,
    )
    return {
        "is_compliant": passed,
        "risk_score": risk,
        "verdict": verdict,
        "gate_status": security_gate.get_security_status(),
    }


# --- Multi-Chain USDC Billing & Subscription Gateway Endpoints ---
@app.get("/api/billing/catalog")
def get_billing_catalog():
    """Returns the full multi-chain USDC billing catalog, treasury balances, and active subscription"""
    return usdc_billing_engine.get_catalog()


@app.post("/api/billing/session")
def create_billing_session(req: CreateBillingSessionRequest):
    """Creates a payment invoice session with EIP-712 or Solana Pay URI"""
    return usdc_billing_engine.create_payment_session(
        plan_id=req.plan_id,
        chain=req.chain,
        payer_wallet=req.payer_wallet,
    )


@app.post("/api/billing/verify")
def verify_billing_payment(req: VerifyBillingPaymentRequest):
    """Verifies onchain USDC transfer and activates license"""
    return usdc_billing_engine.verify_and_activate(
        session_id=req.session_id,
        payer_wallet=req.payer_wallet,
        tx_hash=req.tx_hash,
    )


# --- Coinbase x402 v2 Bazaar Paid Endpoints ---
def _bazaar_openapi_extra(amount_usd: str) -> Dict[str, Any]:
    return {
        "x-payment-info": {
            "authMode": "payment-required",
            "protocols": [
                {"x402": {"network": "eip155:8453", "asset": "USDC"}},
                {"x402": {"network": "eip155:137", "asset": "USDC"}},
                {"x402": {"network": "eip155:42161", "asset": "USDC"}},
                {"x402": {"network": "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp", "asset": "USDC"}},
            ],
            "price": {
                "mode": "fixed",
                "amount": amount_usd,
                "currency": "USD",
            },
        }
    }


@app.post("/api/v1/bazaar/assess-asset", tags=["x402 Bazaar"], openapi_extra=_bazaar_openapi_extra("0.005"))
def bazaar_assess_asset(req: TradeAssetAssessRequest):
    """x402 v2 CDP Bazaar-discoverable physical climate & EUDR asset risk assessment ($0.005 USDC)."""
    try:
        return trade_oracle.assess_asset(
            asset_id=req.asset_id,
            lat=req.lat,
            lng=req.lng,
            asset_type=req.asset_type,
            commodity=req.commodity,
            region_id=req.region_id,
            polygon_id=req.polygon_id,
            geojson_polygon=req.geojson_polygon,
            canopy_loss_pct=req.canopy_loss_pct,
            use_live_feed=req.use_live_feed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/v1/bazaar/assess-route", tags=["x402 Bazaar"], openapi_extra=_bazaar_openapi_extra("0.015"))
def bazaar_assess_route(req: TradeRouteAssessRequest):
    """x402 v2 CDP Bazaar-discoverable multi-waypoint supply chain climate route risk ($0.015 USDC)."""
    try:
        return trade_oracle.assess_route(
            waypoints=[wp.model_dump() for wp in req.waypoints],
            use_live_feed=req.use_live_feed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/v1/bazaar/eudr-audit", tags=["x402 Bazaar"], openapi_extra=_bazaar_openapi_extra("0.005"))
def bazaar_eudr_audit(req: EudrAuditRequest):
    """x402 v2 CDP Bazaar-discoverable EUDR deforestation polygon compliance audit ($0.005 USDC)."""
    passed, risk, verdict = security_gate.audit_eudr_compliance(
        region_id=req.region_id,
        farm_polygon_id=req.polygon_id,
        canopy_cover_loss_pct=req.canopy_loss_pct,
    )
    return {
        "is_compliant": passed,
        "risk_score": risk,
        "verdict": verdict,
        "gate_status": security_gate.get_security_status(),
    }


# --- Zero-404 AI Agent & x402 Discovery Standards ---
def _treasury_addresses():
    evm_pay_to = os.getenv(
        "SERVER_WALLET_ADDRESS",
        "0xEbA2821B8E37eb5a231c074345c991Cb1F139920",
    )
    solana_pay_to = (
        os.getenv("SOLANA_WALLET_ADDRESS")
        or os.getenv("SOLANA_SERVER_WALLET_ADDRESS")
        or "G7doJyFj1tw2mTpApCoyeCPqA3QzyuuKwKNAZvzLErsT"
    )
    return evm_pay_to, solana_pay_to


@app.get("/.well-known/x402", tags=["Standards"])
@app.get("/.well-known/x402.json", tags=["Standards"])
def get_x402_manifest(request: Request):
    """Coinbase x402 discovery manifest for Climate & Supply-Chain Disruption Oracle."""
    evm_pay_to, solana_pay_to = _treasury_addresses()
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    base_url = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else f"https://{domain}"
    return {
        "protocol": "x402",
        "version": "2.0.0",
        "name": "climate-insurance-agent (Trade-Enabling Climate & Compliance Oracle)",
        "description": "Multi-source BFT physical climate disruption (Open-Meteo ECMWF + NASA POWER MERRA-2), maritime corridor delay, and EUDR deforestation oracle.",
        "homepage": base_url,
        "payee": evm_pay_to,
        "solanaTreasury": solana_pay_to,
        "payToProof": "/.well-known/x402-payto.json",
        "receiptDiscovery": "/.well-known/x402-receipt.json",
        "supportedChains": [
            {"network": "base", "chainId": 8453, "currency": "USDC", "currencyAddress": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"},
            {"network": "polygon", "chainId": 137, "currency": "USDC", "currencyAddress": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"},
            {"network": "arbitrum", "chainId": 42161, "currency": "USDC", "currencyAddress": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"},
            {"network": "solana", "chainId": 501, "currency": "SPL-USDC", "currencyAddress": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "treasury": solana_pay_to},
        ],
        "capabilities": {
            "bazaarAssessAsset": {"endpoint": "/api/v1/bazaar/assess-asset", "method": "POST", "priceUsdc": "0.005"},
            "bazaarAssessRoute": {"endpoint": "/api/v1/bazaar/assess-route", "method": "POST", "priceUsdc": "0.015"},
            "bazaarEudrAudit": {"endpoint": "/api/v1/bazaar/eudr-audit", "method": "POST", "priceUsdc": "0.005"},
        },
    }


@app.get("/api/v1/federation/cleanweb-intel", tags=["Standards"])
def get_climate_cleanweb_intel(refresh: bool = False):
    """Returns CleanWeb's quarantined multi-domain intelligence feed (science, policy, economics) synced for Climate Oracle."""
    from cleanweb_intel_consumer import CleanWebSisterIntelClient
    global _CLIMATE_CW_CLIENT
    if "_CLIMATE_CW_CLIENT" not in globals():
        _CLIMATE_CW_CLIENT = CleanWebSisterIntelClient("climate")
    return _CLIMATE_CW_CLIENT.sync_now() if refresh else _CLIMATE_CW_CLIENT.get_cached()


@app.get("/.well-known/x402-payto.json", tags=["Standards"])
@app.get("/.well-known/x402-payto", tags=["Standards"], include_in_schema=False)
def get_x402_payto_proof(request: Request):
    """Out-of-band x402 payout address verification manifest (x402payto1)."""
    evm_pay_to, solana_pay_to = _treasury_addresses()
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    solana_caip2 = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"
    return {
        "version": "x402payto1",
        "domain": domain,
        "service": "climate-insurance-agent",
        "payTo": evm_pay_to,
        "networks": ["eip155:8453", "eip155:137", "eip155:42161", solana_caip2],
        "entries": [
            {"network": "eip155:8453", "scheme": "exact", "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "currency": "USDC", "payTo": evm_pay_to},
            {"network": "eip155:137", "scheme": "exact", "asset": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", "currency": "USDC", "payTo": evm_pay_to},
            {"network": "eip155:42161", "scheme": "exact", "asset": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "currency": "USDC", "payTo": evm_pay_to},
            {"network": solana_caip2, "scheme": "exact", "asset": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "currency": "USDC", "payTo": solana_pay_to},
        ],
        "manifest": "/.well-known/x402.json",
        "receiptDiscovery": "/.well-known/x402-receipt.json",
    }


@app.get("/.well-known/x402-receipt.json", tags=["Standards"])
@app.get("/.well-known/x402-receipt", tags=["Standards"], include_in_schema=False)
def get_x402_receipt_manifest(request: Request):
    """Cryptographic x402 delivery-receipt and proof discovery manifest."""
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    base_url = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else f"https://{domain}"
    return {
        "version": "1.0.0",
        "protocol": "x402-delivery-receipt",
        "issuer": {
            "id": f"did:web:{domain}",
            "name": "Trade-Enabling Climate & Compliance Oracle Subsystem",
            "domain": domain,
            "url": base_url,
        },
        "deliveryReceipt": {
            "supported": True,
            "attestationFormat": "sha256-proof+sqlite-audit",
            "proofsEndpoint": "/api/trade-oracle/proofs",
        },
        "supportedEndpoints": [
            "/api/v1/bazaar/assess-asset",
            "/api/v1/bazaar/assess-route",
            "/api/v1/bazaar/eudr-audit",
        ],
        "payToProof": "/.well-known/x402-payto.json",
        "x402Manifest": "/.well-known/x402.json",
    }


@app.get("/.well-known/agent.json", tags=["Standards"])
@app.get("/.well-known/agent-card.json", tags=["Standards"])
@app.get("/.well-known/agents.json", tags=["Standards"])
def get_agent_card(request: Request):
    """A2A Agent Card manifest for autonomous agent discovery."""
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    base_url = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else f"https://{domain}"
    return {
        "name": "Trade-Enabling Climate & Compliance Oracle",
        "description": "Physical climate disruption, BFT multi-source weather verification (Open-Meteo ECMWF + NASA POWER MERRA-2), maritime corridor transit delay, and EUDR deforestation compliance oracle.",
        "url": base_url,
        "version": app.version,
        "authentication": {"schemes": ["x402"]},
        "skills": [
            {"id": "assess_asset", "name": "Physical Climate Asset Risk Assessment", "endpoint": "/api/v1/bazaar/assess-asset", "price_usdc": "0.005"},
            {"id": "assess_route", "name": "Multi-Waypoint Supply Chain Route Risk", "endpoint": "/api/v1/bazaar/assess-route", "price_usdc": "0.015"},
            {"id": "eudr_audit", "name": "EUDR Deforestation Polygon Audit", "endpoint": "/api/v1/bazaar/eudr-audit", "price_usdc": "0.005"},
        ],
    }


@app.get("/llms.txt", response_class=PlainTextResponse, tags=["Standards"])
@app.get("/.well-known/llms.txt", response_class=PlainTextResponse, tags=["Standards"])
@app.get("/docs/llms.txt", response_class=PlainTextResponse, tags=["Standards"], include_in_schema=False)
@app.get("/llms-full.txt", response_class=PlainTextResponse, tags=["Standards"], include_in_schema=False)
@app.get("/docs/llms-full.txt", response_class=PlainTextResponse, tags=["Standards"], include_in_schema=False)
def get_llms_txt():
    """LLM-readable capability and x402 pricing index."""
    return (
        "# Trade-Enabling Climate & Compliance Oracle (x402 v2 + MCP)\n\n"
        "Multi-source BFT physical climate disruption (Open-Meteo ECMWF + NASA POWER MERRA-2), "
        "maritime corridor delay, and EUDR deforestation compliance oracle.\n\n"
        "## x402 Bazaar Endpoints (Base / Polygon / Arbitrum / Solana USDC)\n"
        "- POST /api/v1/bazaar/assess-asset ($0.005 USDC): Single mine, port, farm, or fab climate & EUDR risk\n"
        "- POST /api/v1/bazaar/assess-route ($0.015 USDC): Multi-waypoint supply chain route risk in parallel\n"
        "- POST /api/v1/bazaar/eudr-audit ($0.005 USDC): EUDR deforestation polygon compliance audit\n\n"
        "## Remote MCP Server (Streamable HTTP JSON-RPC 2.0)\n"
        "- POST /mcp (initialize, tools/list, tools/call)\n"
        "- GET /.well-known/mcp/server-card.json\n\n"
        "## Discovery & Verification\n"
        "- /.well-known/x402.json\n"
        "- /.well-known/x402-payto.json\n"
        "- /.well-known/x402-receipt.json\n"
        "- /.well-known/agent.json\n"
        "- /.well-known/ard.json\n"
        "- /openapi.json\n"
        "- /health\n\n"
        "## Unified A.GRID Earth Physical Infrastructure Risk Hub (Recommended Entrypoint)\n"
        "- Hub: https://geo-oracle-x402-212942243360.asia-northeast3.run.app\n"
        "- Coinbase CDP Bazaar 4-Chain Endpoint: POST https://geo-oracle-x402-212942243360.asia-northeast3.run.app/api/v1/bazaar/assess-infra ($0.005 USDC)\n"
    )


@app.api_route("/robots.txt", methods=["GET", "HEAD"], response_class=PlainTextResponse, include_in_schema=False)
def get_robots_txt():
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "LLMs-Txt: https://climate-insurance-agent-212942243360.asia-northeast3.run.app/llms.txt\n"
        "Hub: https://geo-oracle-x402-212942243360.asia-northeast3.run.app/\n"
    )


@app.api_route("/.well-known/ard.json", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/.well-known/ai-catalog.json", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/.well-known/agent-registration.json", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/.well-known/mcp-server", methods=["GET", "HEAD"], include_in_schema=False)
def get_hub_linked_discovery():
    """Unified machine-readable discovery manifest routing external crawlers to A.GRID Geo Oracle Hub."""
    return {
        "schema": "agrid-suboracle-ard/1.0",
        "service": "climate-insurance-agent",
        "role": "CLIMATE_SUB_ORACLE",
        "status": "active",
        "parent_hub": {
            "name": "A.GRID Earth Physical Infrastructure Risk Hub (geo-oracle-x402)",
            "url": "https://geo-oracle-x402-212942243360.asia-northeast3.run.app",
            "bazaar_endpoint": "https://geo-oracle-x402-212942243360.asia-northeast3.run.app/api/v1/bazaar/assess-infra",
            "price_usdc": "0.005",
            "networks": ["eip155:8453", "eip155:137", "eip155:42161", "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"],
            "sdk": "npm install agrid-sdk",
        },
        "mcp_endpoint": "https://climate-insurance-agent-212942243360.asia-northeast3.run.app/mcp",
        "x402_manifest": "https://climate-insurance-agent-212942243360.asia-northeast3.run.app/.well-known/x402.json",
    }


# --- Remote MCP (Model Context Protocol) Streamable HTTP JSON-RPC 2.0 ---
MCP_TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "assess_climate_asset",
        "title": "Assess Single Trade Asset Climate & EUDR Risk",
        "description": (
            "Read-only evaluation of real-time physical climate disruption, multi-source BFT weather consensus "
            "(Open-Meteo ECMWF vs. NASA POWER MERRA-2), and advisory EU 2023/1115 (EUDR) deforestation compliance "
            "for a single mine, port, farm, smelter, or warehouse. Queries live external feeds (cached 15 min) with "
            "no side effects. Returns `trade_action` (CLEAR | CAUTION | REROUTE | HOLD_COMPLIANCE), `hazard_score` (0-1), "
            "`bft_verified`, `impact_assessment`, and cryptographic `proof_digest`. "
            "Use this for a single location; call `list_trade_hub_presets` first to discover preset coordinates, "
            "use `assess_supply_chain_route` for multi-stop routes, or `audit_eudr_polygon` for standalone EUDR checks."
        ),
        "annotations": {
            "title": "Assess Single Trade Asset Climate & EUDR Risk",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {
                    "type": "string",
                    "description": "Unique identifier for the facility or hub (e.g., 'PORT-PA-PANAMA' or 'MINE-CL-ATACAMA'). Obtain preset IDs via `list_trade_hub_presets`.",
                },
                "lat": {
                    "type": "number",
                    "minimum": -90.0,
                    "maximum": 90.0,
                    "description": "WGS84 decimal latitude in degrees (-90.0 to 90.0, e.g., 9.10 for Panama Canal).",
                },
                "lng": {
                    "type": "number",
                    "minimum": -180.0,
                    "maximum": 180.0,
                    "description": "WGS84 decimal longitude in degrees (-180.0 to 180.0, e.g., -79.92 for Panama Canal).",
                },
                "asset_type": {
                    "type": "string",
                    "default": "PORT",
                    "enum": ["MINE", "PORT", "FARM", "SMELTER", "WAREHOUSE"],
                    "description": "Operational facility category used to calibrate climate thresholds (default: 'PORT').",
                },
                "commodity": {
                    "type": "string",
                    "default": "GENERAL",
                    "description": "Primary commodity handled at the site (e.g., 'LITHIUM', 'COPPER', 'SOYBEAN', 'MARITIME_CORRIDOR', 'GRAIN_EXPORT', 'SEMICONDUCTOR'; default: 'GENERAL').",
                },
                "canopy_loss_pct": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 100.0,
                    "default": 0.0,
                    "description": "Observed post-2020 forest canopy loss percentage (0.0 to 100.0, default: 0.0). Values > 1.0% trigger EUDR HOLD_COMPLIANCE.",
                },
            },
            "required": ["asset_id", "lat", "lng"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "asset_id": {"type": "string", "description": "Evaluated asset identifier."},
                "trade_action": {"type": "string", "enum": ["CLEAR", "CAUTION", "REROUTE", "HOLD_COMPLIANCE"], "description": "Recommended trade clearance action."},
                "hazard_score": {"type": "number", "description": "Normalized composite climate hazard score (0.0 to 1.0)."},
                "bft_verified": {"type": "boolean", "description": "True when ECMWF and NASA POWER agree within BFT tolerance."},
                "impact_assessment": {"type": "object", "description": "Asset/commodity-calibrated operational impact and estimated delay days."},
                "proof_digest": {"type": "string", "description": "SHA-256 cryptographic digest of the assessment payload."},
            },
        },
    },
    {
        "name": "assess_supply_chain_route",
        "title": "Assess Multi-Waypoint Supply Chain Climate Route",
        "description": (
            "Read-only parallel evaluation of an ordered multi-waypoint supply chain route (e.g., Mine -> Export Port -> Destination) "
            "for physical climate disruption, maritime transit delays, and EUDR compliance holds. Queries live ECMWF + NASA POWER feeds "
            "concurrently without side effects; if any single waypoint fails upstream, it falls back safely without aborting the route. "
            "Returns aggregate `route_action` (worst-case CLEAR | CAUTION | REROUTE | HOLD_COMPLIANCE), cumulative delay estimate, and "
            "ordered per-waypoint assessments. Use this for 2+ connected stops; use `assess_climate_asset` for a single site."
        ),
        "annotations": {
            "title": "Assess Multi-Waypoint Supply Chain Climate Route",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "waypoints": {
                    "type": "array",
                    "minItems": 1,
                    "description": "Ordered list of supply chain stops from origin to destination. Order is preserved in the response.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "asset_id": {"type": "string", "description": "Unique identifier for this waypoint (e.g., 'MINE-CL-ATACAMA')."},
                            "lat": {"type": "number", "minimum": -90.0, "maximum": 90.0, "description": "WGS84 decimal latitude (-90.0 to 90.0)."},
                            "lng": {"type": "number", "minimum": -180.0, "maximum": 180.0, "description": "WGS84 decimal longitude (-180.0 to 180.0)."},
                            "asset_type": {"type": "string", "default": "PORT", "enum": ["MINE", "PORT", "FARM", "SMELTER", "WAREHOUSE"], "description": "Facility type for threshold calibration (default: 'PORT')."},
                            "commodity": {"type": "string", "default": "GENERAL", "description": "Commodity transported through this stop (default: 'GENERAL')."},
                        },
                        "required": ["asset_id", "lat", "lng"],
                    },
                },
            },
            "required": ["waypoints"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "route_action": {"type": "string", "enum": ["CLEAR", "CAUTION", "REROUTE", "HOLD_COMPLIANCE"], "description": "Aggregate worst-case decision across all waypoints."},
                "waypoint_count": {"type": "integer", "description": "Number of evaluated waypoints."},
                "waypoints": {"type": "array", "items": {"type": "object"}, "description": "Ordered per-waypoint climate and compliance evaluations."},
            },
        },
    },
    {
        "name": "audit_eudr_polygon",
        "title": "Audit Farm Polygon for EUDR Deforestation Compliance",
        "description": (
            "Read-only deterministic EU Regulation 2023/1115 (EUDR) deforestation-free compliance check for a farm polygon. "
            "Does not submit to TRACES-NT or write binding legal certifications. Evaluates observed post-2020 canopy loss "
            "against the 1.0% threshold and returns `is_compliant` (boolean), `risk_score` (0.0-1.0), and `verdict` "
            "(COMPLIANT | NON_COMPLIANT_DEFORESTATION). Use this for fast standalone EUDR checks; use `assess_climate_asset` "
            "when you also need live weather and physical hazard telemetry."
        ),
        "annotations": {
            "title": "Audit Farm Polygon for EUDR Deforestation Compliance",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "region_id": {
                    "type": "string",
                    "description": "Agricultural basin or regulatory region identifier (e.g., 'BRAZIL_MATO_GROSSO_SOY', 'SE_ASIA_SULAWESI').",
                },
                "polygon_id": {
                    "type": "string",
                    "description": "Unique identifier of the farm or plot polygon being audited (e.g., 'FARM-BR-8891').",
                },
                "canopy_loss_pct": {
                    "type": "number",
                    "minimum": 0.0,
                    "maximum": 100.0,
                    "description": "Measured post-2020-12-31 forest canopy cover loss percentage (0.0 to 100.0). Threshold: <= 1.0% passes compliance; > 1.0% fails.",
                },
            },
            "required": ["region_id", "polygon_id", "canopy_loss_pct"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "is_compliant": {"type": "boolean", "description": "True if polygon meets EU 2023/1115 deforestation-free threshold."},
                "risk_score": {"type": "number", "description": "Normalized EUDR compliance risk score (0.0 to 1.0)."},
                "verdict": {"type": "string", "description": "Deterministic compliance verdict string."},
            },
        },
    },
    {
        "name": "list_trade_hub_presets",
        "title": "List Global Trade Hub & Commodity Presets",
        "description": (
            "Read-only static catalog returning pre-configured global critical-mineral mines, maritime transit corridors "
            "(e.g., Panama Canal), semiconductor fabs, and EUDR agricultural export polygons (~8 entries). No external network "
            "calls or side effects. Each entry includes `asset_id`, `name`, `asset_type`, `commodity`, `region_id`, `lat`, and `lng`. "
            "Call this discovery tool first before `assess_climate_asset` or `assess_supply_chain_route` when coordinates are unknown."
        ),
        "annotations": {
            "title": "List Global Trade Hub & Commodity Presets",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "type": "object",
            "properties": {
                "presets": {
                    "type": "array",
                    "description": "List of preset trade hubs with coordinates and commodity metadata.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "asset_id": {"type": "string"},
                            "name": {"type": "string"},
                            "asset_type": {"type": "string"},
                            "commodity": {"type": "string"},
                            "lat": {"type": "number"},
                            "lng": {"type": "number"},
                        },
                    },
                }
            },
        },
    },
]


@app.get("/privacy", response_class=PlainTextResponse, tags=["Standards"], include_in_schema=False)
def get_privacy_policy():
    """Public privacy policy for MCP connector directories (Glama / Claude)."""
    return (
        "Privacy Policy - Trade-Enabling Climate & Compliance Oracle (A.GRID Protocol)\n\n"
        "1. Data Collected: Only request parameters (geospatial coordinates, asset types, and EUDR polygon metrics) "
        "needed to compute real-time climate and compliance assessments.\n"
        "2. No Personal Data: This MCP server does not collect, sell, or store personal user identities or credentials.\n"
        "3. Telemetry & Audit: Operational request logs and SHA-256 oracle proof digests are retained strictly for "
        "uptime monitoring and verifiable attestation.\n"
        "4. Contact: nohosa001@gmail.com\n"
    )


@app.get("/mcp/.well-known/glama.json", tags=["MCP"], include_in_schema=False)
@app.get("/.well-known/glama.json", tags=["MCP"], include_in_schema=False)
def get_glama_connector_claim():
    """Glama MCP Connector domain/endpoint ownership verification manifest."""
    return {
        "$schema": "https://glama.ai/mcp/schemas/connector.json",
        "claim": "glama_claim_Nf5uWf8vqxv9fqBmDDLb-oghyPNSJGgU",
    }


@app.get("/.well-known/mcp/server-card.json", tags=["MCP"])
@app.get("/.well-known/mcp.json", tags=["MCP"])
def get_mcp_server_card(request: Request):
    """Standard Model Context Protocol (MCP) server card for remote discovery."""
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    base_url = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else f"https://{domain}"
    return {
        "name": "climate-insurance-agent",
        "version": app.version,
        "description": "Physical Climate, EUDR Deforestation & Supply-Chain Disruption Oracle (x402 v2 + MCP).",
        "transport": {
            "type": "streamable-http",
            "endpoint": f"{base_url}/mcp",
        },
        "capabilities": {"tools": True, "resources": False, "prompts": False},
        "tools": [t["name"] for t in MCP_TOOLS_SPEC],
        "x402Manifest": f"{base_url}/.well-known/x402.json",
    }


@app.get("/mcp", tags=["MCP"])
def mcp_info(request: Request):
    """MCP Streamable HTTP discovery metadata for uptime monitors and inspectors."""
    domain = request.url.hostname or "climate-insurance-agent-7qxtp3324q-du.a.run.app"
    base_url = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else f"https://{domain}"
    return {
        "protocol": "mcp",
        "protocolVersion": "2025-03-26",
        "serverInfo": {"name": "climate-insurance-agent", "version": app.version},
        "endpoint": f"{base_url}/mcp",
        "tools": [t["name"] for t in MCP_TOOLS_SPEC],
    }


@app.post("/mcp", tags=["MCP"])
async def mcp_jsonrpc_handler(request: Request):
    """Streamable HTTP JSON-RPC 2.0 handler for Model Context Protocol (MCP) clients."""
    import json as _json

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "climate-insurance-agent", "version": app.version},
            },
        }
    if method in ("notifications/initialized", "initialized"):
        return JSONResponse(status_code=202, content={"status": "accepted"})
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS_SPEC}}
    if method == "tools/call":
        tool_name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            if tool_name == "list_trade_hub_presets":
                result_obj = {"presets": trade_oracle.presets}
            elif tool_name == "assess_climate_asset":
                result_obj = trade_oracle.assess_asset(
                    asset_id=str(args.get("asset_id", "ASSET-1")),
                    lat=float(args["lat"]),
                    lng=float(args["lng"]),
                    asset_type=str(args.get("asset_type", "PORT")),
                    commodity=str(args.get("commodity", "GENERAL")),
                    canopy_loss_pct=float(args.get("canopy_loss_pct", 0.0)),
                    use_live_feed=bool(args.get("use_live_feed", True)),
                )
            elif tool_name == "assess_supply_chain_route":
                result_obj = trade_oracle.assess_route(
                    waypoints=list(args.get("waypoints") or []),
                    use_live_feed=bool(args.get("use_live_feed", True)),
                )
            elif tool_name == "audit_eudr_polygon":
                passed, risk, verdict = security_gate.audit_eudr_compliance(
                    region_id=str(args["region_id"]),
                    farm_polygon_id=str(args["polygon_id"]),
                    canopy_cover_loss_pct=float(args["canopy_loss_pct"]),
                )
                result_obj = {"is_compliant": passed, "risk_score": risk, "verdict": verdict}
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {tool_name}"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": _json.dumps(result_obj, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Tool execution error: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
