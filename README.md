# Trade-Enabling Climate & Compliance Oracle Subsystem (v3.5)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Schema: trade-hazard-oracle/1.0](https://img.shields.io/badge/Schema-trade--hazard--oracle%2F1.0-emerald.svg)](AGENTS.md)
[![x402 v2 Bazaar](https://img.shields.io/badge/x402-v2%20Bazaar%20Enabled-indigo.svg)](https://climate-insurance-agent-7qxtp3324q-du.a.run.app/.well-known/x402.json)

> **Physical Climate, EUDR Deforestation & Supply-Chain Disruption Oracle Subsystem**  
> Multi-source BFT weather consensus (**Open-Meteo ECMWF + NASA POWER MERRA-2**), maritime corridor delay estimation, and EU 2023/1115 (EUDR) deforestation compliance with **Coinbase x402 v2 Bazaar USDC micropayments** and **Remote MCP (Streamable HTTP)**.

---

## Live Production Endpoint

- **Base URL**: `https://climate-insurance-agent-7qxtp3324q-du.a.run.app`
- **Remote MCP Endpoint**: `https://climate-insurance-agent-7qxtp3324q-du.a.run.app/mcp`
- **Swagger / OpenAPI (`x-payment-info`)**: `https://climate-insurance-agent-7qxtp3324q-du.a.run.app/docs`

---

## Coinbase x402 v2 Bazaar Endpoints (Base · Polygon · Arbitrum · Solana USDC)

| Method | Endpoint | Price (USDC) | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/bazaar/assess-asset` | `$0.005` | Single mine, port, farm, or fab climate & EUDR risk assessment |
| `POST` | `/api/v1/bazaar/assess-route` | `$0.015` | Parallel end-to-end multi-waypoint supply chain route risk |
| `POST` | `/api/v1/bazaar/eudr-audit` | `$0.005` | Direct EU 2023/1115 (EUDR) deforestation polygon audit |

## Remote MCP Tools (`POST /mcp`)

- `assess_climate_asset` — Single asset climate disruption, BFT verification & EUDR risk
- `assess_supply_chain_route` — Multi-waypoint supply chain route assessment
- `audit_eudr_polygon` — EUDR deforestation-free polygon compliance audit
- `list_trade_hub_presets` — Global mines, maritime corridors, semiconductor fabs & EUDR hubs

## Zero-404 AI Agent Discovery

- `/.well-known/x402.json` — x402 v2 capability & supported chain manifest
- `/.well-known/x402-payto.json` — Out-of-band payout address verification (`x402payto1`)
- `/.well-known/x402-receipt.json` — Delivery-receipt & cryptographic proof discovery
- `/.well-known/mcp/server-card.json` — Remote MCP server card
- `/.well-known/agent.json` — A2A Agent Card
- `/llms.txt` — LLM-readable capability & pricing index

---

## Quick Start

```bash
pip install -r backend/requirements.txt
python run.py
```

## Environment Variables

- `CDP_API_KEY_ID` / `CDP_API_KEY_SECRET`: Coinbase CDP x402 v2 Facilitator credentials
- `SERVER_WALLET_ADDRESS`: EVM USDC treasury address (Base / Polygon / Arbitrum)
- `SOLANA_WALLET_ADDRESS`: Solana SPL-USDC treasury address
- `ADMIN_API_KEY`: Required in `X-Admin-Key` header for circuit breaker & webhook admin routes (fails closed with `503` if unset)
- `REQUIRE_API_KEY`: Set `true` to enforce `X-API-Key` on legacy `/api/trade-oracle/assess*` routes (default: `false`)
- `ALLOWED_ORIGINS`: Comma-separated CORS origins (default: `*`)
- `ORACLE_DB_PATH`: Custom SQLite path for persistent state (default: `backend/data/trade_oracle.db`)

---

## Testing

```bash
python -m pytest backend/tests -v
```

---

## License

MIT License — see [LICENSE](LICENSE).
