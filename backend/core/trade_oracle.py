"""
Trade-Enabling Climate & Compliance Oracle Subsystem (v3.3 - Production Hardened)
Features:
- Coordinate-specific multi-year climatology (NASA POWER) & asset/commodity impact calibration
- Multi-source BFT verification (Open-Meteo ECMWF + NASA POWER MERRA-2)
- Thread-safe Bounded TTL-LRU caches & upstream failure cooldown (negative cache)
- Connection pooling (requests.Session) & parallel route evaluation (ThreadPoolExecutor)
- SQLite proof persistence & operational telemetry metrics
"""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import datetime
import hashlib
import json
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import requests

from core.geo_utils import parse_geojson_polygon
from core.security_gate import AutonomousSecurityGate
from core.storage import OracleStateStore
from core.webhooks import WebhookDispatcher


DEFAULT_THRESHOLDS: Dict[str, float] = {
    "lithium_rain_mm_3d": 15.0,
    "mine_tropical_rain_mm_3d": 90.0,
    "mine_temperate_rain_mm_3d": 50.0,
    "mine_copper_drought_ratio": 0.40,
    "corridor_drought_ratio": 0.65,
    "corridor_wind_kmh": 65.0,
    "port_wind_kmh": 60.0,
    "port_wave_height_m": 3.0,
    "port_grain_rain_mm_3d": 25.0,
    "port_general_rain_mm_3d": 75.0,
    "farm_drought_ratio": 0.55,
    "farm_heat_c": 35.0,
    "farm_flood_mm_3d": 80.0,
}

DEFAULT_CONFIG_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "config",
    "trade_oracle_config.json",
)


TRADE_HUB_PRESETS: List[Dict[str, Any]] = [
    {
        "asset_id": "MINE-CL-ATACAMA",
        "name": "Salar de Atacama Lithium Brine Operations",
        "asset_type": "MINE",
        "commodity": "LITHIUM",
        "region_id": "SOUTH_AMERICA_ANDES",
        "lat": -23.50,
        "lng": -68.25,
        "canopy_loss_pct": 0.0,
    },
    {
        "asset_id": "MINE-ID-MOROWALI",
        "name": "Morowali Nickel Processing & Port",
        "asset_type": "MINE",
        "commodity": "NICKEL",
        "region_id": "SE_ASIA_SULAWESI",
        "lat": -2.82,
        "lng": 122.15,
        "canopy_loss_pct": 0.3,
    },
    {
        "asset_id": "MINE-PE-CERRO",
        "name": "Cerro Verde Copper Mine (Arequipa)",
        "asset_type": "MINE",
        "commodity": "COPPER",
        "region_id": "SOUTH_AMERICA_ANDES",
        "lat": -16.53,
        "lng": -71.58,
        "canopy_loss_pct": 0.0,
    },
    {
        "asset_id": "PORT-PA-PANAMA",
        "name": "Panama Canal (Gatun Lake Transit Corridor)",
        "asset_type": "PORT",
        "commodity": "MARITIME_CORRIDOR",
        "region_id": "CENTRAL_AMERICA",
        "lat": 9.10,
        "lng": -79.92,
        "canopy_loss_pct": 0.1,
    },
    {
        "asset_id": "FARM-BR-8891",
        "name": "Mato Grosso Soy Export Polygon (Sorriso)",
        "asset_type": "FARM",
        "commodity": "SOYBEAN",
        "region_id": "BRAZIL_MATO_GROSSO_SOY",
        "lat": -12.54,
        "lng": -55.72,
        "canopy_loss_pct": 0.4,
    },
    {
        "asset_id": "PORT-BR-SANTOS",
        "name": "Port of Santos Agri & Mineral Terminal",
        "asset_type": "PORT",
        "commodity": "GRAIN_EXPORT",
        "region_id": "BRAZIL_COAST",
        "lat": -23.96,
        "lng": -46.33,
        "canopy_loss_pct": 0.0,
    },
    {
        "asset_id": "FAB-TW-TSMC",
        "name": "TSMC Hsinchu Semiconductor Fab Complex",
        "asset_type": "SMELTER",
        "commodity": "SEMICONDUCTOR",
        "region_id": "TAIWAN_RYUKYU",
        "lat": 24.78,
        "lng": 120.99,
        "canopy_loss_pct": 0.0,
    },
    {
        "asset_id": "PORT-ID-BELAWAN",
        "name": "Port of Belawan Palm Oil & Rubber Hub (Sumatra)",
        "asset_type": "PORT",
        "commodity": "PALM_OIL",
        "region_id": "SE_ASIA_SUMATRA",
        "lat": 3.78,
        "lng": 98.68,
        "canopy_loss_pct": 0.2,
    },
]

UNIFIED_TRADE_HAZARD_SCHEMA: Dict[str, Any] = {
    "schema_version": "trade-hazard-oracle/1.0",
    "subsystems": ["CLIMATE_ORACLE", "SEISMIC_ORACLE"],
    "trade_actions": ["CLEAR", "CAUTION", "REROUTE", "HOLD_COMPLIANCE"],
    "hazard_types": [
        "NOMINAL",
        "HEATWAVE",
        "FLOOD_PRECIP",
        "DROUGHT",
        "HIGH_WIND",
        "HIGH_SWELL",
        "DEFORESTATION",
        "SEISMIC",
    ],
    "required_fields": [
        "subsystem",
        "asset_id",
        "asset_type",
        "commodity",
        "location",
        "hazard_type",
        "severity_score",
        "trade_action",
        "force_majeure_eligible",
        "eudr_compliant",
        "bft_verified",
        "oracle_proof",
        "timestamp",
    ],
}

_MONTH_KEYS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


class BoundedTTLCache:
    """Thread-safe LRU cache with TTL expiration and bounded memory."""

    def __init__(self, maxsize: int = 1024, ttl_seconds: int = 900):
        self.maxsize = max(1, maxsize)
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._data: OrderedDict[Any, Tuple[float, Any]] = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def get(self, key: Any) -> Optional[Any]:
        now = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return None
            ts, value = entry
            if (now - ts) >= self.ttl_seconds:
                del self._data[key]
                self.misses += 1
                return None
            self._data.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key: Any, value: Any) -> None:
        now = time.time()
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (now, value)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)
                self.evictions += 1

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "size": len(self._data),
                "maxsize": self.maxsize,
                "hits": self.hits,
                "misses": self.misses,
                "evictions": self.evictions,
            }


class TradeClimateOracle:
    """
    Production-hardened, climatology-normalized, multi-source BFT climate & EUDR oracle.
    """

    SUBSYSTEM_ID = "CLIMATE_ORACLE"

    def __init__(
        self,
        security_gate: Optional[AutonomousSecurityGate] = None,
        store: Optional[OracleStateStore] = None,
        webhook_dispatcher: Optional[WebhookDispatcher] = None,
        config_path: Optional[str] = None,
        cache_ttl_seconds: int = 900,
        climatology_ttl_seconds: int = 86400,
        cache_maxsize: int = 1024,
        failure_cooldown_seconds: int = 60,
        request_timeout_seconds: float = 3.5,
    ):
        self.security_gate = security_gate or AutonomousSecurityGate(store=store)
        self.store = store
        self.webhook_dispatcher = webhook_dispatcher
        self.config_path = config_path or DEFAULT_CONFIG_PATH
        self.thresholds: Dict[str, float] = dict(DEFAULT_THRESHOLDS)
        self.presets: List[Dict[str, Any]] = list(TRADE_HUB_PRESETS)
        self.reload_config()

        self.failure_cooldown_seconds = failure_cooldown_seconds
        self.request_timeout_seconds = request_timeout_seconds

        self._session = requests.Session()
        self._weather_cache = BoundedTTLCache(maxsize=cache_maxsize, ttl_seconds=cache_ttl_seconds)
        self._marine_cache = BoundedTTLCache(maxsize=cache_maxsize, ttl_seconds=cache_ttl_seconds)
        self._nasa_daily_cache = BoundedTTLCache(maxsize=cache_maxsize, ttl_seconds=cache_ttl_seconds)
        self._climatology_cache = BoundedTTLCache(maxsize=cache_maxsize, ttl_seconds=climatology_ttl_seconds)

        self._metrics_lock = threading.Lock()
        self._cooldown_until: Dict[str, float] = {}
        self._metrics: Dict[str, int] = {
            "total_assessments": 0,
            "live_open_meteo_ok": 0,
            "open_meteo_fallbacks": 0,
            "live_marine_ok": 0,
            "marine_fallbacks": 0,
            "nasa_climatology_ok": 0,
            "nasa_climatology_fallbacks": 0,
            "nasa_daily_ok": 0,
            "nasa_daily_fallbacks": 0,
            "cooldown_skips": 0,
            "bft_rejections": 0,
        }

    def reload_config(self) -> Dict[str, Any]:
        """Hot-reload external JSON thresholds & hub presets without restarting the service."""
        if not os.path.exists(self.config_path):
            return {"loaded": False, "config_path": self.config_path, "preset_count": len(self.presets)}
        with open(self.config_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        loaded_thresholds = raw.get("thresholds", {})
        if isinstance(loaded_thresholds, dict):
            merged = dict(DEFAULT_THRESHOLDS)
            merged.update({k: float(v) for k, v in loaded_thresholds.items()})
            self.thresholds = merged
        loaded_presets = raw.get("presets")
        if isinstance(loaded_presets, list) and loaded_presets:
            self.presets = loaded_presets
        return {
            "loaded": True,
            "config_path": self.config_path,
            "preset_count": len(self.presets),
            "threshold_count": len(self.thresholds),
        }

    def _inc_metric(self, name: str, delta: int = 1) -> None:
        with self._metrics_lock:
            self._metrics[name] = self._metrics.get(name, 0) + delta

    def _is_in_cooldown(self, provider: str) -> bool:
        with self._metrics_lock:
            until = self._cooldown_until.get(provider, 0.0)
        if time.time() < until:
            self._inc_metric("cooldown_skips")
            return True
        return False

    def _trigger_cooldown(self, provider: str) -> None:
        if self.failure_cooldown_seconds > 0:
            with self._metrics_lock:
                self._cooldown_until[provider] = time.time() + self.failure_cooldown_seconds

    def _fetch_open_meteo(self, lat: float, lng: float) -> Tuple[str, Dict[str, Any]]:
        """Fetch 30-day history + 3-day forecast from Open-Meteo with bounded cache & cooldown."""
        key = (round(lat, 2), round(lng, 2))
        cached = self._weather_cache.get(key)
        if cached is not None:
            return "LIVE_OPEN_METEO_CACHED", cached

        if self._is_in_cooldown("open_meteo"):
            self._inc_metric("open_meteo_fallbacks")
            return "SYNTHETIC_FALLBACK", self._synthetic_weather(lat, lng)

        url = "https://api.open-meteo.com/v1/forecast"
        params = {
            "latitude": key[0],
            "longitude": key[1],
            "current": "temperature_2m,precipitation,wind_speed_10m",
            "daily": "temperature_2m_max,precipitation_sum,wind_speed_10m_max",
            "past_days": 30,
            "forecast_days": 3,
            "timezone": "UTC",
        }
        try:
            resp = self._session.get(url, params=params, timeout=self.request_timeout_seconds)
            resp.raise_for_status()
            data = resp.json()
            current = data.get("current", {})
            daily = data.get("daily", {})

            temps = [float(x) for x in daily.get("temperature_2m_max", [28.0]) if x is not None]
            precips = [float(x) for x in daily.get("precipitation_sum", [0.0]) if x is not None]
            winds = [float(x) for x in daily.get("wind_speed_10m_max", [15.0]) if x is not None]

            precip_3d = sum(precips[-3:]) if precips else 0.0
            precip_30d = sum(precips[:-3]) if len(precips) > 3 else sum(precips)
            temp_max_3d = max(temps[-3:]) if temps else float(current.get("temperature_2m", 25.0))
            temp_30d_avg = (sum(temps[:-3]) / max(1, len(temps[:-3]))) if len(temps) > 3 else temp_max_3d
            wind_max_3d = max(winds[-3:]) if winds else float(current.get("wind_speed_10m", 10.0))

            parsed = {
                "temp_c": round(float(current.get("temperature_2m", temp_max_3d)), 1),
                "precip_mm": round(float(current.get("precipitation", 0.0)), 1),
                "wind_kmh": round(float(current.get("wind_speed_10m", wind_max_3d)), 1),
                "max_temp_3d_c": round(temp_max_3d, 1),
                "temp_30d_avg_c": round(temp_30d_avg, 1),
                "precip_sum_3d_mm": round(precip_3d, 1),
                "precip_30d_mm": round(precip_30d, 1),
                "wind_max_3d_kmh": round(wind_max_3d, 1),
            }
            self._weather_cache.set(key, parsed)
            self._inc_metric("live_open_meteo_ok")
            return "LIVE_OPEN_METEO", parsed
        except Exception:
            self._trigger_cooldown("open_meteo")
            self._inc_metric("open_meteo_fallbacks")
            return "SYNTHETIC_FALLBACK", self._synthetic_weather(lat, lng)

    def _fetch_open_meteo_marine(self, lat: float, lng: float) -> Tuple[str, Optional[Dict[str, float]]]:
        """Fetch 3-day wave & swell height forecast from Open-Meteo Marine API (PORT assets only)."""
        key = (round(lat, 2), round(lng, 2))
        cached = self._marine_cache.get(key)
        if cached is not None:
            return "LIVE_MARINE_CACHED", cached

        if self._is_in_cooldown("open_meteo_marine"):
            self._inc_metric("marine_fallbacks")
            return "MARINE_UNAVAILABLE", None

        url = "https://marine-api.open-meteo.com/v1/marine"
        params = {
            "latitude": key[0],
            "longitude": key[1],
            "daily": "wave_height_max,swell_wave_height_max",
            "forecast_days": 3,
            "timezone": "UTC",
        }
        try:
            resp = self._session.get(url, params=params, timeout=self.request_timeout_seconds)
            resp.raise_for_status()
            daily = resp.json().get("daily", {})
            waves = [float(x) for x in daily.get("wave_height_max", []) if x is not None]
            swells = [float(x) for x in daily.get("swell_wave_height_max", []) if x is not None]
            if not waves and not swells:
                self._inc_metric("marine_fallbacks")
                return "MARINE_UNAVAILABLE", None
            parsed = {
                "wave_height_max_3d_m": round(max(waves), 2) if waves else 0.0,
                "swell_wave_height_max_3d_m": round(max(swells), 2) if swells else 0.0,
            }
            self._marine_cache.set(key, parsed)
            self._inc_metric("live_marine_ok")
            return "LIVE_MARINE", parsed
        except Exception:
            self._trigger_cooldown("open_meteo_marine")
            self._inc_metric("marine_fallbacks")
            return "MARINE_UNAVAILABLE", None

    def _fetch_nasa_power_climatology(self, lat: float, lng: float) -> Tuple[str, Dict[str, float]]:
        """Fetch coordinate-specific multi-year monthly climatology from NASA POWER API."""
        month_idx = datetime.datetime.now(datetime.timezone.utc).month
        key = (round(lat, 2), round(lng, 2), month_idx)
        cached = self._climatology_cache.get(key)
        if cached is not None:
            return "NASA_POWER_CLIMATOLOGY_CACHED", cached

        fallback_baseline = {
            "expected_30d_precip_mm": self._expected_30d_precip_mm(lat),
            "norm_temp_max_c": round(14.0 + 18.0 * math.cos(math.radians(lat)), 1),
        }
        if self._is_in_cooldown("nasa_climatology"):
            self._inc_metric("nasa_climatology_fallbacks")
            return "LATITUDE_BAND_FALLBACK", fallback_baseline

        url = "https://power.larc.nasa.gov/api/temporal/climatology/point"
        params = {
            "parameters": "PRECTOTCORR,T2M_MAX",
            "community": "AG",
            "longitude": key[1],
            "latitude": key[0],
            "format": "JSON",
        }
        try:
            resp = self._session.get(url, params=params, timeout=self.request_timeout_seconds)
            resp.raise_for_status()
            param_data = resp.json().get("properties", {}).get("parameter", {})
            month_key = _MONTH_KEYS[month_idx - 1]
            daily_precip = max(0.0, float(param_data.get("PRECTOTCORR", {}).get(month_key, 2.0)))
            norm_temp_max = float(param_data.get("T2M_MAX", {}).get(month_key, 26.0))
            baseline = {
                "expected_30d_precip_mm": round(daily_precip * 30.0, 1),
                "norm_temp_max_c": round(norm_temp_max, 1),
            }
            self._climatology_cache.set(key, baseline)
            self._inc_metric("nasa_climatology_ok")
            return "NASA_POWER_CLIMATOLOGY", baseline
        except Exception:
            self._trigger_cooldown("nasa_climatology")
            self._inc_metric("nasa_climatology_fallbacks")
            return "LATITUDE_BAND_FALLBACK", fallback_baseline

    def _fetch_nasa_power_recent(self, lat: float, lng: float) -> Optional[Dict[str, float]]:
        """Fetch independent recent daily observation from NASA POWER MERRA-2 for BFT cross-check."""
        key = (round(lat, 2), round(lng, 2))
        cached = self._nasa_daily_cache.get(key)
        if cached is not None:
            return cached

        if self._is_in_cooldown("nasa_daily"):
            self._inc_metric("nasa_daily_fallbacks")
            return None

        end_dt = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)
        start_dt = end_dt - datetime.timedelta(days=4)
        url = "https://power.larc.nasa.gov/api/temporal/daily/point"
        params = {
            "parameters": "PRECTOTCORR,T2M_MAX",
            "community": "AG",
            "longitude": key[1],
            "latitude": key[0],
            "start": start_dt.strftime("%Y%m%d"),
            "end": end_dt.strftime("%Y%m%d"),
            "format": "JSON",
        }
        try:
            resp = self._session.get(url, params=params, timeout=self.request_timeout_seconds)
            resp.raise_for_status()
            param_data = resp.json().get("properties", {}).get("parameter", {})
            precip_vals = [float(v) for v in param_data.get("PRECTOTCORR", {}).values() if v is not None and float(v) >= 0]
            temp_vals = [float(v) for v in param_data.get("T2M_MAX", {}).values() if v is not None and float(v) > -90]
            if not precip_vals or not temp_vals:
                self._inc_metric("nasa_daily_fallbacks")
                return None
            parsed = {
                "precip_3d_mm": round(sum(precip_vals[-3:]), 1),
                "temp_c": round(sum(temp_vals[-3:]) / min(3, len(temp_vals)), 1),
            }
            self._nasa_daily_cache.set(key, parsed)
            self._inc_metric("nasa_daily_ok")
            return parsed
        except Exception:
            self._trigger_cooldown("nasa_daily")
            self._inc_metric("nasa_daily_fallbacks")
            return None

    @staticmethod
    def _synthetic_weather(lat: float, lng: float) -> Dict[str, Any]:
        """Deterministic climatology-aware baseline when offline or rate-limited."""
        lat_factor = math.cos(math.radians(lat))
        phase = math.sin(math.radians(lat * 3.1 + lng * 1.7))
        temp_c = round(14.0 + 18.0 * lat_factor + 3.5 * phase, 1)
        if abs(lat) < 15.0:
            daily_rain_norm = 5.5
        elif 18.0 <= abs(lat) <= 32.0:
            daily_rain_norm = 0.8
        else:
            daily_rain_norm = 2.5
        precip_3d = round(max(0.0, daily_rain_norm * 3.0 + 2.0 * math.cos(math.radians(lng * 2.3))), 1)
        precip_30d = round(daily_rain_norm * 30.0, 1)
        wind_max_3d = round(18.0 + abs(phase) * 16.0, 1)
        return {
            "temp_c": temp_c,
            "precip_mm": round(precip_3d / 6.0, 1),
            "wind_kmh": round(wind_max_3d * 0.7, 1),
            "max_temp_3d_c": round(temp_c + 2.5, 1),
            "temp_30d_avg_c": temp_c,
            "precip_sum_3d_mm": precip_3d,
            "precip_30d_mm": precip_30d,
            "wind_max_3d_kmh": wind_max_3d,
        }

    @staticmethod
    def _expected_30d_precip_mm(lat: float) -> float:
        """Fallback latitude-band 30-day normal precipitation (mm) when offline."""
        abs_lat = abs(lat)
        if abs_lat < 12.0:
            return 160.0
        if abs_lat < 30.0:
            return 45.0
        return 75.0

    @staticmethod
    def _compute_soil_moisture_proxy(temp_c: float, precip_3d_mm: float) -> float:
        """Convert temp & 3-day precipitation into normalized root-zone moisture proxy (%)."""
        return round(max(5.0, min(45.0, 22.0 + (precip_3d_mm * 0.15) - max(0.0, temp_c - 25.0) * 0.4)), 1)

    @staticmethod
    def _compute_data_confidence(
        source_mode: str,
        climatology_mode: str,
        bft_mode: str,
        bft_ok: bool,
        polygon_metrics: Optional[Dict[str, Any]],
        marine_mode: Optional[str],
    ) -> Dict[str, Any]:
        """Compute 4-axis quantitative certainty score for M2M execution gating."""
        # 1. Source Provenance (max 0.35)
        if source_mode in ("LIVE_OPEN_METEO", "LIVE_OPEN_METEO_CACHED", "TELEMETRY_OVERRIDE"):
            source_pts = 0.35
        else:
            source_pts = 0.10

        # 2. Multi-Source BFT Agreement (max 0.35)
        if not bft_ok:
            bft_pts = 0.0
        elif bft_mode == "MULTI_SOURCE_LIVE_BFT":
            bft_pts = 0.35
        else:
            bft_pts = 0.20

        # 3. Climatology Precision (max 0.15)
        if climatology_mode in ("NASA_POWER_CLIMATOLOGY", "NASA_POWER_CLIMATOLOGY_CACHED", "CLIMATOLOGY_OVERRIDE"):
            clim_pts = 0.15
        else:
            clim_pts = 0.07

        # 4. Freshness & Verification Depth (max 0.15)
        depth_pts = 0.10
        if source_mode == "LIVE_OPEN_METEO" or polygon_metrics is not None or marine_mode in ("LIVE_MARINE", "MARINE_OVERRIDE"):
            depth_pts = 0.15

        score = round(min(1.0, source_pts + bft_pts + clim_pts + depth_pts), 2)

        # Hard safety downgrade when BFT fails or offline fallback is active
        if not bft_ok or source_mode == "SYNTHETIC_FALLBACK":
            grade = "LOW"
            recommended_execution = "MANUAL_REVIEW"
        elif score >= 0.80:
            grade = "HIGH"
            recommended_execution = "AUTO"
        elif score >= 0.55:
            grade = "MEDIUM"
            recommended_execution = "AUTO"
        else:
            grade = "LOW"
            recommended_execution = "MANUAL_REVIEW"

        return {
            "score": score,
            "grade": grade,
            "recommended_execution": recommended_execution,
            "factors": {
                "source_provenance": source_pts,
                "bft_agreement": bft_pts,
                "climatology_precision": clim_pts,
                "verification_depth": depth_pts,
            },
        }

    @classmethod
    def _evaluate_trade_impact(
        cls,
        weather: Dict[str, Any],
        lat: float,
        asset_type: str,
        commodity: str,
        climatology: Optional[Dict[str, float]] = None,
        thresholds: Optional[Dict[str, float]] = None,
        marine: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Translate physical weather into asset- and commodity-specific operational trade impact."""
        th = thresholds or DEFAULT_THRESHOLDS
        a_type = asset_type.upper()
        comm = commodity.upper()

        max_temp = weather["max_temp_3d_c"]
        baseline_temp = (climatology or {}).get("norm_temp_max_c", weather.get("temp_30d_avg_c", max_temp))
        temp_anomaly = max_temp - baseline_temp
        precip_3d = weather["precip_sum_3d_mm"]
        precip_30d = weather.get("precip_30d_mm", precip_3d * 10.0)
        wind_3d = weather.get("wind_max_3d_kmh", weather["wind_kmh"])

        expected_30d = (climatology or {}).get("expected_30d_precip_mm", cls._expected_30d_precip_mm(lat))
        effective_expected = max(10.0, expected_30d)
        precip_30d_ratio = precip_30d / effective_expected
        precip_30d_anomaly_pct = round((precip_30d_ratio - 1.0) * 100.0, 1)

        scores: List[Tuple[str, float, str, str]] = []

        if a_type == "MINE" and comm == "LITHIUM":
            profile = "MINE:LITHIUM_BRINE"
            rain_score = max(0.0, (precip_3d - th["lithium_rain_mm_3d"]) * 2.2)
            scores.append(("FLOOD_PRECIP", rain_score, "BRINE_DILUTION_RISK", f"Unexpected 3d rainfall ({precip_3d:.1f}mm) dilutes solar evaporation ponds"))

        elif a_type == "MINE":
            profile = f"MINE:{comm}"
            rain_threshold = th["mine_tropical_rain_mm_3d"] if expected_30d >= 120.0 else th["mine_temperate_rain_mm_3d"]
            flood_score = max(0.0, (precip_3d - rain_threshold) * 1.1)
            scores.append(("FLOOD_PRECIP", flood_score, "HAUL_ROAD_FLOOD_RISK", f"Heavy 3d rainfall ({precip_3d:.1f}mm > {rain_threshold:.0f}mm) risks pit flooding & high-moisture ore halt"))
            if comm in ("COPPER", "GOLD"):
                water_deficit_score = max(0.0, (th["mine_copper_drought_ratio"] - precip_30d_ratio) * 140.0) if expected_30d >= 40.0 else 0.0
                scores.append(("DROUGHT", water_deficit_score, "WATER_SUPPLY_SHORTAGE", f"30d precipitation at {precip_30d_ratio*100:.0f}% of local norm ({expected_30d:.0f}mm) strains ore processing water"))

        elif a_type == "PORT" and comm == "MARITIME_CORRIDOR":
            profile = "PORT:MARITIME_CORRIDOR"
            draft_score = max(0.0, (th["corridor_drought_ratio"] - precip_30d_ratio) * 135.0)
            wind_score = max(0.0, (wind_3d - th["corridor_wind_kmh"]) * 1.8)
            scores.append(("DROUGHT", draft_score, "DRAFT_RESTRICTION_RISK", f"30d basin rainfall ({precip_30d:.1f}mm vs {expected_30d:.0f}mm norm, {precip_30d_anomaly_pct:+.1f}%) threatens lock/draft capacity"))
            scores.append(("HIGH_WIND", wind_score, "VESSEL_TRANSIT_SUSPENSION", f"Gale-force gusts ({wind_3d:.1f} km/h) disrupt pilotage & lock approaches"))
            if marine and marine.get("wave_height_max_3d_m", 0.0) > 0.0:
                wave_m = marine["wave_height_max_3d_m"]
                wave_score = max(0.0, (wave_m - th["port_wave_height_m"]) * 28.0)
                scores.append(("HIGH_SWELL", wave_score, "HIGH_SWELL_BERTH_HALT", f"3d max wave height ({wave_m:.1f}m > {th['port_wave_height_m']:.1f}m) disrupts canal approach & pilotage"))

        elif a_type == "PORT":
            profile = f"PORT:{comm}"
            wind_score = max(0.0, (wind_3d - th["port_wind_kmh"]) * 1.7)
            scores.append(("HIGH_WIND", wind_score, "CRANE_AND_BERTH_DELAY", f"Terminal wind gusts ({wind_3d:.1f} km/h > {th['port_wind_kmh']:.0f} km/h) risk gantry crane shutdown"))
            rain_thresh = th["port_grain_rain_mm_3d"] if comm in ("GRAIN_EXPORT", "SOYBEAN", "CORN", "WHEAT", "SUGAR") else th["port_general_rain_mm_3d"]
            rain_score = max(0.0, (precip_3d - rain_thresh) * 1.3)
            scores.append(("FLOOD_PRECIP", rain_score, "SHIPLOADING_HALT_RISK", f"3d rainfall ({precip_3d:.1f}mm > {rain_thresh:.0f}mm) halts open-hatch cargo loading"))
            if marine and marine.get("wave_height_max_3d_m", 0.0) > 0.0:
                wave_m = marine["wave_height_max_3d_m"]
                wave_score = max(0.0, (wave_m - th["port_wave_height_m"]) * 28.0)
                scores.append(("HIGH_SWELL", wave_score, "HIGH_SWELL_BERTH_HALT", f"3d max wave height ({wave_m:.1f}m > {th['port_wave_height_m']:.1f}m) risks vessel berthing & unloading halt"))

        else:
            profile = f"FARM:{comm}"
            drought_score = max(0.0, (th["farm_drought_ratio"] - precip_30d_ratio) * 145.0) if expected_30d >= 25.0 else 0.0
            heat_score = max(0.0, (max_temp - th["farm_heat_c"]) * 5.5) + max(0.0, (temp_anomaly - 5.0) * 4.0)
            flood_score = max(0.0, (precip_3d - th["farm_flood_mm_3d"]) * 1.1)
            scores.append(("DROUGHT", drought_score, "CROP_MOISTURE_STRESS", f"30d rainfall deficit ({precip_30d_anomaly_pct:+.1f}% vs {expected_30d:.0f}mm local norm) stresses yield"))
            scores.append(("HEATWAVE", heat_score, "THERMAL_YIELD_STRESS", f"Peak 3d temp ({max_temp:.1f}°C, {temp_anomaly:+.1f}°C vs local norm) risks pollination/crop loss"))
            scores.append(("FLOOD_PRECIP", flood_score, "HARVEST_FIELD_FLOODING", f"Excess 3d rain ({precip_3d:.1f}mm) blocks harvest & inland trucking"))

        hazard_type, top_score, op_impact, rationale = max(scores, key=lambda x: x[1])
        severity = round(min(100.0, top_score), 1)
        if severity < 15.0:
            hazard_type = "NOMINAL"
            op_impact = "NOMINAL_OPERATIONS"
            rationale = f"Weather within operational tolerance for {profile}"

        estimated_delay_days = round((severity / 100.0) * 10.0, 1) if severity >= 25.0 else 0.0
        throughput_capacity_pct = round(max(15.0, 100.0 - severity * 0.75), 1)

        return {
            "hazard_type": hazard_type,
            "severity_score": severity,
            "impact_assessment": {
                "profile_used": profile,
                "operational_impact": op_impact,
                "estimated_delay_days": estimated_delay_days,
                "throughput_capacity_pct": throughput_capacity_pct,
                "anomaly_metrics": {
                    "precip_3d_mm": precip_3d,
                    "precip_30d_mm": precip_30d,
                    "expected_30d_precip_mm": expected_30d,
                    "precip_30d_anomaly_pct": precip_30d_anomaly_pct,
                    "max_temp_3d_c": max_temp,
                    "norm_temp_max_c": baseline_temp,
                    "wind_max_3d_kmh": wind_3d,
                    "wave_height_max_3d_m": marine.get("wave_height_max_3d_m") if marine else None,
                    "swell_wave_height_max_3d_m": marine.get("swell_wave_height_max_3d_m") if marine else None,
                },
                "impact_rationale": rationale,
            },
        }

    def assess_asset(
        self,
        asset_id: str,
        lat: Optional[float] = None,
        lng: Optional[float] = None,
        asset_type: str = "PORT",
        commodity: str = "GENERAL",
        region_id: Optional[str] = None,
        polygon_id: Optional[str] = None,
        geojson_polygon: Optional[Dict[str, Any]] = None,
        canopy_loss_pct: float = 0.0,
        use_live_feed: bool = True,
        telemetry_override: Optional[Dict[str, Any]] = None,
        climatology_override: Optional[Dict[str, float]] = None,
        secondary_feed_override: Optional[Dict[str, float]] = None,
        marine_override: Optional[Dict[str, float]] = None,
    ) -> Dict[str, Any]:
        """Evaluate asset-specific climate/marine impact, multi-source BFT consensus, and data confidence."""
        self._inc_metric("total_assessments")
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        polygon_metrics = None
        if geojson_polygon is not None:
            polygon_metrics = parse_geojson_polygon(geojson_polygon)
            if lat is None:
                lat = polygon_metrics["centroid_lat"]
            if lng is None:
                lng = polygon_metrics["centroid_lng"]

        if lat is None or lng is None:
            raise ValueError("Either (lat, lng) or geojson_polygon must be provided")

        if telemetry_override is not None:
            source_mode = "TELEMETRY_OVERRIDE"
            weather = telemetry_override
        elif use_live_feed:
            source_mode, weather = self._fetch_open_meteo(lat, lng)
        else:
            source_mode, weather = "SYNTHETIC_BASELINE", self._synthetic_weather(lat, lng)

        if climatology_override is not None:
            climatology_mode = "CLIMATOLOGY_OVERRIDE"
            climatology = climatology_override
        elif use_live_feed:
            climatology_mode, climatology = self._fetch_nasa_power_climatology(lat, lng)
        else:
            climatology_mode = "LATITUDE_BAND_BASELINE"
            climatology = {
                "expected_30d_precip_mm": self._expected_30d_precip_mm(lat),
                "norm_temp_max_c": weather.get("temp_30d_avg_c", weather["temp_c"]),
            }

        marine_mode = None
        marine_data = None
        if asset_type.upper() == "PORT":
            if marine_override is not None:
                marine_mode = "MARINE_OVERRIDE"
                marine_data = marine_override
            elif use_live_feed:
                marine_mode, marine_data = self._fetch_open_meteo_marine(lat, lng)

        impact = self._evaluate_trade_impact(
            weather,
            lat,
            asset_type,
            commodity,
            climatology=climatology,
            thresholds=self.thresholds,
            marine=marine_data,
        )
        impact["impact_assessment"]["climatology_source"] = climatology_mode
        if marine_mode:
            impact["impact_assessment"]["marine_source"] = marine_mode
        hazard_type = impact["hazard_type"]
        severity = impact["severity_score"]

        # EUDR compliance check when agricultural or polygon audit is supplied
        eudr_compliant = True
        eudr_verdict = "NOT_APPLICABLE"
        if asset_type.upper() == "FARM" or polygon_id or geojson_polygon is not None or canopy_loss_pct > 0.0:
            eudr_compliant, _, eudr_verdict = self.security_gate.audit_eudr_compliance(
                region_id=region_id or f"GEO_{round(lat, 1)}_{round(lng, 1)}",
                farm_polygon_id=polygon_id or asset_id,
                canopy_cover_loss_pct=canopy_loss_pct,
            )
            if not eudr_compliant:
                hazard_type = "DEFORESTATION"
                severity = max(severity, 85.0)
                impact["impact_assessment"]["operational_impact"] = "EUDR_CUSTOMS_BLOCK"
                impact["impact_assessment"]["impact_rationale"] = eudr_verdict

        # Multi-source BFT verification: Primary (Open-Meteo) vs Secondary (NASA POWER MERRA-2)
        primary_sm = self._compute_soil_moisture_proxy(weather["temp_c"], weather["precip_sum_3d_mm"])
        nasa_recent = (
            secondary_feed_override
            if secondary_feed_override is not None
            else (self._fetch_nasa_power_recent(lat, lng) if use_live_feed else None)
        )
        if nasa_recent is not None:
            secondary_sm = self._compute_soil_moisture_proxy(nasa_recent["temp_c"], nasa_recent["precip_3d_mm"])
            bft_mode = "MULTI_SOURCE_LIVE_BFT"
            bft_nodes = [
                {"node": "OPEN_METEO_ECMWF", "soil_moisture_pct": primary_sm},
                {"node": "NASA_POWER_MERRA2", "soil_moisture_pct": secondary_sm},
                {"node": "CLIMATOLOGY_ANCHOR", "soil_moisture_pct": round((primary_sm + secondary_sm) / 2.0, 1)},
            ]
        else:
            bft_mode = "SINGLE_SOURCE_FALLBACK_BFT"
            bft_nodes = [
                {"node": "OPEN_METEO_ECMWF", "soil_moisture_pct": primary_sm},
                {"node": "CLIMATOLOGY_ANCHOR", "soil_moisture_pct": primary_sm},
            ]

        bft_ok, _, bft_verdict = self.security_gate.verify_oracle_consensus(asset_id, bft_nodes)
        if not bft_ok:
            self._inc_metric("bft_rejections")

        if self.security_gate.circuit_breaker_active:
            trade_action = "HOLD_COMPLIANCE"
            bft_ok = False
            bft_verdict = f"BLOCKED: Circuit breaker active ({self.security_gate.circuit_breaker_reason})"
        elif not eudr_compliant:
            trade_action = "HOLD_COMPLIANCE"
        elif severity >= 70.0:
            trade_action = "REROUTE"
        elif severity >= 35.0:
            trade_action = "CAUTION"
        else:
            trade_action = "CLEAR"

        force_majeure = severity >= 75.0 and hazard_type in ("FLOOD_PRECIP", "HEATWAVE", "DROUGHT", "HIGH_WIND", "HIGH_SWELL")
        data_confidence = self._compute_data_confidence(
            source_mode=source_mode,
            climatology_mode=climatology_mode,
            bft_mode=bft_mode,
            bft_ok=bft_ok,
            polygon_metrics=polygon_metrics,
            marine_mode=marine_mode,
        )
        poly_digest = polygon_metrics["polygon_hash"] if polygon_metrics else "POINT"
        proof_payload = f"{self.SUBSYSTEM_ID}:{asset_id}:{lat:.4f}:{lng:.4f}:{poly_digest}:{hazard_type}:{severity}:{now_iso}"
        proof_hash = "0x" + hashlib.sha256(proof_payload.encode()).hexdigest()

        result = {
            "subsystem": self.SUBSYSTEM_ID,
            "schema_version": UNIFIED_TRADE_HAZARD_SCHEMA["schema_version"],
            "asset_id": asset_id,
            "asset_type": asset_type.upper(),
            "commodity": commodity.upper(),
            "location": {"lat": lat, "lng": lng, "region_id": region_id},
            "polygon_metrics": polygon_metrics,
            "source_mode": source_mode,
            "bft_mode": bft_mode,
            "telemetry": weather,
            "marine_telemetry": marine_data,
            "hazard_type": hazard_type,
            "severity_score": severity,
            "trade_action": trade_action,
            "force_majeure_eligible": force_majeure,
            "data_confidence": data_confidence,
            "impact_assessment": impact["impact_assessment"],
            "eudr_compliant": eudr_compliant,
            "eudr_verdict": eudr_verdict,
            "bft_verified": bft_ok,
            "bft_verdict": bft_verdict,
            "oracle_proof": proof_hash,
            "timestamp": now_iso,
        }
        if self.store is not None:
            self.store.record_oracle_proof(result)
        if self.webhook_dispatcher is not None:
            self.webhook_dispatcher.notify_if_needed(result)
        return result

    def assess_route(self, waypoints: List[Dict[str, Any]], use_live_feed: bool = True) -> Dict[str, Any]:
        """Evaluate an end-to-end multi-waypoint trade route concurrently while preserving order."""

        def _eval_waypoint(idx_wp: Tuple[int, Dict[str, Any]]) -> Dict[str, Any]:
            idx, wp = idx_wp
            return self.assess_asset(
                asset_id=wp.get("asset_id", f"WP-{idx + 1}"),
                lat=wp.get("lat"),
                lng=wp.get("lng"),
                asset_type=wp.get("asset_type", "PORT"),
                commodity=wp.get("commodity", "GENERAL"),
                region_id=wp.get("region_id"),
                polygon_id=wp.get("polygon_id"),
                geojson_polygon=wp.get("geojson_polygon"),
                canopy_loss_pct=float(wp.get("canopy_loss_pct", 0.0)),
                use_live_feed=use_live_feed,
            )

        if len(waypoints) <= 1:
            assessments = [_eval_waypoint((0, waypoints[0]))] if waypoints else []
        else:
            max_workers = min(8, len(waypoints))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                assessments = list(pool.map(_eval_waypoint, enumerate(waypoints)))

        max_severity = max((a["severity_score"] for a in assessments), default=0.0)
        total_delay_days = round(sum(a["impact_assessment"]["estimated_delay_days"] for a in assessments), 1)
        min_capacity_pct = min((a["impact_assessment"]["throughput_capacity_pct"] for a in assessments), default=100.0)
        min_confidence = min((a["data_confidence"]["score"] for a in assessments), default=1.0)
        route_exec = (
            "MANUAL_REVIEW"
            if any(a["data_confidence"]["recommended_execution"] == "MANUAL_REVIEW" for a in assessments)
            else "AUTO"
        )

        any_hold = any(a["trade_action"] == "HOLD_COMPLIANCE" for a in assessments)
        any_reroute = any(a["trade_action"] == "REROUTE" for a in assessments)
        any_caution = any(a["trade_action"] == "CAUTION" for a in assessments)

        if any_hold:
            route_action = "HOLD_COMPLIANCE"
        elif any_reroute:
            route_action = "REROUTE"
        elif any_caution:
            route_action = "CAUTION"
        else:
            route_action = "CLEAR"

        return {
            "subsystem": self.SUBSYSTEM_ID,
            "waypoint_count": len(assessments),
            "route_trade_action": route_action,
            "recommended_execution": route_exec,
            "min_confidence_score": min_confidence,
            "max_severity_score": max_severity,
            "estimated_total_delay_days": total_delay_days,
            "bottleneck_capacity_pct": min_capacity_pct,
            "all_eudr_compliant": all(a["eudr_compliant"] for a in assessments),
            "force_majeure_triggered": any(a["force_majeure_eligible"] for a in assessments),
            "waypoints": assessments,
        }

    def get_operational_metrics(self) -> Dict[str, Any]:
        """Return live feed health, fallback ratio, cache utilization, and cooldown state."""
        now = time.time()
        with self._metrics_lock:
            counts = dict(self._metrics)
            active_cooldowns = {
                k: round(v - now, 1) for k, v in self._cooldown_until.items() if v > now
            }

        live_attempts = counts["live_open_meteo_ok"] + counts["open_meteo_fallbacks"]
        fallback_ratio = round(counts["open_meteo_fallbacks"] / live_attempts, 3) if live_attempts > 0 else 0.0

        return {
            "counts": counts,
            "open_meteo_fallback_ratio": fallback_ratio,
            "degraded_feeds": bool(active_cooldowns) or (live_attempts >= 3 and fallback_ratio >= 0.5),
            "active_cooldowns_sec": active_cooldowns,
            "caches": {
                "weather": self._weather_cache.stats(),
                "marine": self._marine_cache.stats(),
                "nasa_daily": self._nasa_daily_cache.stats(),
                "climatology": self._climatology_cache.stats(),
            },
        }
