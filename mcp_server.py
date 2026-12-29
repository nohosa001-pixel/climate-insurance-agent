#!/usr/bin/env python3
"""
climate-insurance-agent — Thin MCP Stdio Client (Glama.ai / Claude / Cursor Compatible).
Zero-dependency JSON-RPC 2.0 stdio bridge proxying directly to the hosted A.GRID
Trade-Enabling Climate & Compliance Oracle on Google Cloud Run.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

DEFAULT_ORACLE_URL = "https://climate-insurance-agent-212942243360.asia-northeast3.run.app"


def get_base_url() -> str:
    return os.getenv("CLIMATE_ORACLE_URL", DEFAULT_ORACLE_URL).rstrip("/")


def _headers() -> Dict[str, str]:
    headers: Dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "climate-insurance-agent-mcp-stdio/1.0.0",
    }
    x402_sig = os.getenv("X402_SIGNATURE") or os.getenv("X402_AUTHORIZATION")
    if x402_sig:
        headers["PAYMENT-SIGNATURE"] = x402_sig
        headers["X-402-Signature"] = x402_sig
    return headers


def handle_jsonrpc(req: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    method = req.get("method", "")
    req_id = req.get("id")
    if method.startswith("notifications/"):
        return None
    try:
        data = json.dumps(req, ensure_ascii=False).encode("utf-8")
        http_req = urllib.request.Request(
            f"{get_base_url()}/mcp",
            data=data,
            headers=_headers(),
            method="POST",
        )
        with urllib.request.urlopen(http_req, timeout=30.0) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and "jsonrpc" in parsed:
                return parsed
        except Exception:
            pass
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"HTTP {exc.code}: {body[:300]}"},
        }
    except Exception as exc:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        resp = handle_jsonrpc(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
