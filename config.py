from __future__ import annotations
import os
from dataclasses import dataclass
from decimal import Decimal
from dotenv import load_dotenv

load_dotenv()

SYMBOLS = ("BTC", "ETH", "SOL", "DOGE", "HYPE", "SUI", "ZEC", "GOLD")
# DeepX testnet perpetual market IDs; use IDs directly to avoid REST symbol alias lookup.
MARKET_IDS = {"BTC": 2, "ETH": 3, "SOL": 4, "DOGE": 6, "HYPE": 7, "ZEC": 8, "SUI": 9, "GOLD": 10}
QUOTE_DECIMALS = 6  # USDC quote precision
LOW_EQUITY_SYMBOLS = ("SOL", "BTC", "ETH", "GOLD")
MANUAL_RANGES = (
    (1000,1250),(1250,1500),(1500,2000),(2000,2500),(2500,3000),
    (3000,3500),(3500,4000),(4000,4500),(4500,5000),(5000,6000),(6000,7000),
)

def _d(name: str, default: str) -> Decimal:
    return Decimal(os.getenv(name, default))

@dataclass(frozen=True)
class Settings:
    net: str = os.getenv("NET", "testnet")
    substrate_ws: str = os.getenv("SUBSTRATE_WS", "")
    private_key: str = os.getenv("PRIVATE_KEY", "")
    subaccount: str = os.getenv("SUBACCOUNT", "")
    wallet_address: str = os.getenv("WALLET_ADDRESS", "")
    enable_live_trading: bool = os.getenv("ENABLE_LIVE_TRADING", "true").lower() == "true"
    equity_threshold: Decimal = _d("EQUITY_THRESHOLD_USD", "500")
    low_equity_leverage: Decimal = _d("LOW_EQUITY_LEVERAGE", "25")
    low_equity_utilization: Decimal = _d("LOW_EQUITY_UTILIZATION", "0.90")
    high_post_only: int = int(os.getenv("HIGH_EQUITY_POST_ONLY", "1"))
    high_min_notional: Decimal = _d("HIGH_EQUITY_MIN_NOTIONAL", "2000")
    high_max_notional: Decimal = _d("HIGH_EQUITY_MAX_NOTIONAL", "2250")
    default_min_notional: Decimal = _d("DEFAULT_NOTIONAL_MIN", "2000")
    default_max_notional: Decimal = _d("DEFAULT_NOTIONAL_MAX", "2250")
    max_mark_ticks: int = int(os.getenv("MAX_MARK_TICKS", "3"))
    poll_seconds: float = float(os.getenv("WORKER_POLL_SECONDS", "0.75"))
    api_timeout: float = float(os.getenv("API_TIMEOUT_SECONDS", "8"))
    weekly_timezone: str = os.getenv("WEEKLY_TIMEZONE", "Asia/Dhaka")
    weekly_start_weekday: int = int(os.getenv("WEEKLY_START_WEEKDAY", "0"))
    weekly_start_hour: int = int(os.getenv("WEEKLY_START_HOUR", "6"))

settings = Settings()
