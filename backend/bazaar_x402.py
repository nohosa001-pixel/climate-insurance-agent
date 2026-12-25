"""Coinbase x402 Bazaar (Agentic Market / x402.new) discovery middleware for Climate & Supply-Chain Oracle."""

import logging
import os
from fastapi import FastAPI

logger = logging.getLogger("climate_oracle.bazaar_x402")

SOLANA_MAINNET_CAIP2 = "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"


def mount_bazaar_x402_middleware(app: FastAPI) -> bool:
    """Mount official x402 v2 CDP Facilitator + Bazaar discovery middleware on /api/v1/bazaar/* routes."""
    if not (os.getenv("CDP_API_KEY_ID") and os.getenv("CDP_API_KEY_SECRET")):
        return False

    try:
        from cdp.x402 import create_facilitator_config
        from x402.extensions.bazaar import (
            OutputConfig,
            bazaar_resource_server_extension,
            declare_discovery_extension,
        )
        from x402.http import HTTPFacilitatorClient, PaymentOption
        from x402.http.middleware.fastapi import PaymentMiddlewareASGI
        from x402.http.types import RouteConfig
        from x402.mechanisms.evm.exact import ExactEvmServerScheme
        from x402.mechanisms.svm.exact import ExactSvmServerScheme
        from x402.server import x402ResourceServer

        pay_to = os.getenv(
            "SERVER_WALLET_ADDRESS",
            "0xEbA2821B8E37eb5a231c074345c991Cb1F139920",
        )
        solana_pay_to = (
            os.getenv("SOLANA_WALLET_ADDRESS")
            or os.getenv("SOLANA_SERVER_WALLET_ADDRESS")
            or "G7doJyFj1tw2mTpApCoyeCPqA3QzyuuKwKNAZvzLErsT"
        )
        server = x402ResourceServer(HTTPFacilitatorClient(create_facilitator_config()))
        for evm_net in ("eip155:8453", "eip155:137", "eip155:42161"):
            server.register(evm_net, ExactEvmServerScheme())
        server.register(SOLANA_MAINNET_CAIP2, ExactSvmServerScheme())
        server.register_extension(bazaar_resource_server_extension)

        def _accepts(price: str):
            return [
                PaymentOption(scheme="exact", price=price, network="eip155:8453", pay_to=pay_to),
                PaymentOption(scheme="exact", price=price, network="eip155:137", pay_to=pay_to),
                PaymentOption(scheme="exact", price=price, network="eip155:42161", pay_to=pay_to),
                PaymentOption(scheme="exact", price=price, network=SOLANA_MAINNET_CAIP2, pay_to=solana_pay_to),
            ]

        routes = {
            "POST /api/v1/bazaar/assess-asset": RouteConfig(
                accepts=_accepts("$0.005"),
                description=(
                    "Evaluates real-time physical climate disruption, multi-source BFT verification "
                    "(Open-Meteo ECMWF + NASA POWER MERRA-2), and EUDR compliance for a mine, port, farm, or fab."
                ),
                mime_type="application/json",
                extensions=declare_discovery_extension(
                    input={
                        "asset_id": "PORT-PA-PANAMA",
                        "lat": 9.10,
                        "lng": -79.92,
                        "asset_type": "PORT",
                        "commodity": "MARITIME_CORRIDOR",
                    },
                    body_type="json",
                    output=OutputConfig(
                        example={
                            "asset_id": "PORT-PA-PANAMA",
                            "trade_action": "CLEAR",
                            "bft_verified": True,
                            "hazard_score": 0.12,
                        }
                    ),
                ),
            ),
            "POST /api/v1/bazaar/assess-route": RouteConfig(
                accepts=_accepts("$0.015"),
                description=(
                    "Evaluates an end-to-end multi-waypoint supply chain route (Mine -> Port -> Destination) "
                    "in parallel with BFT weather consensus and cumulative transit delay estimation."
                ),
                mime_type="application/json",
                extensions=declare_discovery_extension(
                    input={
                        "waypoints": [
                            {"asset_id": "MINE-CL-ATACAMA", "lat": -23.50, "lng": -68.25, "asset_type": "MINE", "commodity": "LITHIUM"},
                            {"asset_id": "PORT-PA-PANAMA", "lat": 9.10, "lng": -79.92, "asset_type": "PORT", "commodity": "MARITIME_CORRIDOR"},
                        ]
                    },
                    body_type="json",
                    output=OutputConfig(
                        example={
                            "route_action": "CLEAR",
                            "waypoint_count": 2,
                            "max_hazard_score": 0.15,
                        }
                    ),
                ),
            ),
            "POST /api/v1/bazaar/eudr-audit": RouteConfig(
                accepts=_accepts("$0.005"),
                description=(
                    "Audits a farm polygon for EU Regulation 2023/1115 (EUDR) deforestation-free compliance "
                    "with deterministic risk scoring and audit trail attestation."
                ),
                mime_type="application/json",
                extensions=declare_discovery_extension(
                    input={
                        "region_id": "BRAZIL_MATO_GROSSO_SOY",
                        "polygon_id": "FARM-BR-8891",
                        "canopy_loss_pct": 0.4,
                    },
                    body_type="json",
                    output=OutputConfig(
                        example={
                            "is_compliant": True,
                            "risk_score": 0.04,
                            "verdict": "COMPLIANT",
                        }
                    ),
                ),
            ),
        }
        app.add_middleware(PaymentMiddlewareASGI, routes=routes, server=server)
        return True
    except Exception as exc:
        logger.warning("Skipping Bazaar x402 middleware setup: %s", exc)
        return False
