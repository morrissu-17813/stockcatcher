import os
import json
import time
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta, timezone, time as datetime_time

import numpy as np
import pandas as pd

from dotenv import load_dotenv
import requests
import urllib3

_ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(dotenv_path=_ENV_PATH)

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
FUGLE_API_KEY = "NTMyNDYzMzItZDkxYS00MmQwLThiMGEtMTY2NjkyZTM4MTExIGYzNDRjNWNmLTdhYWQtNDc4Ny1hODVmLTQ5ZjZhOWUwYjYzZA=="
FINMIND_TOKEN = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ1c2VyX2lkIjoiRVNCMTc4MTMiLCJlbWFpbCI6Im0yOTk0MDUwOUBob3RtYWlsLmNvbSJ9.iGsA_PLkanve2aATgXU-RD2i7RKOHSLzMEmASMBOcDE"
TELEGRAM_BOT_TOKEN = "8480482512:AAGin83kwa61oa5F5rBj4NQMow-C9jsbJug"
TELEGRAM_CHAT_ID = "1087480334"
HTTP_SESSION = requests.Session()
VERIFY_SSL = True
TAIPEI_TIMEZONE = timezone(timedelta(hours=8))
MARKET_OPEN = datetime_time(9, 0)
MARKET_CLOSE = datetime_time(13, 30)
MONITOR_STOP_TIME = datetime_time(13, 35)
MONITOR_SCAN_INTERVAL_SECONDS = 10
OFF_MARKET_REFRESH_INTERVAL_SECONDS = 60
MONITOR_STATUS_LOG_INTERVAL_SECONDS = 60
TRADING_MINUTES_PER_DAY = 270
FUBON_RANK_URL = "https://warrants.fbs.com.tw/want/data/getWRankResult.aspx"
FUBON_RANK_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://warrants.fbs.com.tw/want/wRank.aspx",
}
KLINE_TIMEFRAME_MINUTES = 5
KLINE_VOLUME_MULTIPLIER = 2.5
OPENING_KLINE_VOLUME_MULTIPLIER = 2.5
KLINE_MIN_VOLUME_HISTORY = 5
WARRANT_VOLUME_GROWTH_PERCENT = 20.0
WARRANT_VOLUME_GROWTH_MINIMUM = 500
WARRANT_POOL_QUOTA = 50
TELEGRAM_ALERT_COOLDOWN_MINUTES = 30
INSIDER_SIGNAL_CACHE_SECONDS = 3600
TDCC_SIGNAL_CACHE_SECONDS = 21600
TDCC_UNAVAILABLE_CACHE_SECONDS = 300
TDCC_MAX_REPORT_AGE_DAYS = 14
EFFECTIVE_3K_MIN_VOLUME_RATIO = 2.5
SAME_TIME_VOLUME_LOOKBACK_DAYS = 5
SAME_TIME_VOLUME_RATIO_THRESHOLD = 1.3
AA_K3_VOLUME_RATIO_THRESHOLD = 4.0
AA_SAME_TIME_VOLUME_RATIO_THRESHOLD = 2.0
MIS_ROLLING_WINDOW_SECONDS = 60
MIS_MAX_WINDOW_SECONDS = 75
MIS_MIN_SURGE_AMOUNT = 2_000_000
WARRANT_POOL_SNAPSHOT_FILE = os.path.join(
    os.path.dirname(__file__), "warrant_hot_pool_snapshot.json"
)
# Keyed by (symbol, current trade date).  Previous-session 5-minute OHLCV never
# changes during the current session, so it is safe to fetch once and reuse.
PREVIOUS_SESSION_5M_CACHE: Dict[tuple[str, str], List[Dict[str, Any]]] = {}
PREVIOUS_SESSION_5M_CACHE_LOCK = Lock()


def request_get(url: str, **kwargs):
    """GET 重試；僅在本機憑證鏈失敗時降級 SSL 驗證。"""
    global VERIFY_SSL
    last_error = None
    for attempt in range(3):
        try:
            response = HTTP_SESSION.get(url, verify=VERIFY_SSL, **kwargs)
            response.raise_for_status()
            return response
        except requests.exceptions.SSLError as error:
            last_error = error
            VERIFY_SSL = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except requests.RequestException as error:
            last_error = error
            if attempt < 2:
                time.sleep(attempt + 1)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"GET request failed without an exception: {url}")


def request_post(url: str, **kwargs):
    """POST 重試並沿用 SSL fallback。"""
    global VERIFY_SSL
    last_error = None
    for attempt in range(3):
        try:
            response = HTTP_SESSION.post(url, verify=VERIFY_SSL, **kwargs)
            response.raise_for_status()
            return response
        except requests.exceptions.SSLError as error:
            last_error = error
            VERIFY_SSL = False
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        except requests.RequestException as error:
            last_error = error
            if attempt < 2:
                time.sleep(attempt + 1)
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"POST request failed without an exception: {url}")


def get_taipei_now() -> datetime:
    return datetime.now(TAIPEI_TIMEZONE)


def is_market_hours(now: Optional[datetime] = None) -> bool:
    current = now or get_taipei_now()
    return current.weekday() < 5 and MARKET_OPEN <= current.time() <= MARKET_CLOSE


def is_opening_noise_period(now: Optional[datetime] = None) -> bool:
    current = now or get_taipei_now()
    return current.weekday() < 5 and MARKET_OPEN <= current.time() < datetime_time(9, 15)


def get_market_elapsed_minutes(now: Optional[datetime] = None) -> float:
    """回傳當日自 09:00 起的盤中分鐘數，供今日量能年化預估使用。"""
    current = now or get_taipei_now()
    market_open_at = datetime.combine(current.date(), MARKET_OPEN, tzinfo=TAIPEI_TIMEZONE)
    market_close_at = datetime.combine(current.date(), MARKET_CLOSE, tzinfo=TAIPEI_TIMEZONE)
    if current <= market_open_at:
        return 1.0
    elapsed = (min(current, market_close_at) - market_open_at).total_seconds() / 60
    return max(1.0, elapsed)


def get_monitor_stop_at(started_at: Optional[datetime] = None) -> datetime:
    """取得本次手動啟動後的下一個交易日13:35停止時間。"""
    current = started_at or get_taipei_now()
    stop_date = current.date()
    if current.weekday() >= 5 or current.time() >= MONITOR_STOP_TIME:
        stop_date += timedelta(days=1)
        while stop_date.weekday() >= 5:
            stop_date += timedelta(days=1)
    return datetime.combine(stop_date, MONITOR_STOP_TIME, tzinfo=TAIPEI_TIMEZONE)


def detect_effective_3k_breakout(
    bars: List[Dict[str, Any]],
    volume_multiplier: float = KLINE_VOLUME_MULTIPLIER,
    diagnostics: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    """判斷 K3 突破 K1/K2，並以 K3 前五根量能與前二十根均線確認。"""
    if len(bars) < 21:
        if diagnostics is not None:
            diagnostics["insufficient_bars"] = 1
        return None

    first_bar, second_bar, third_bar = bars[-3:]
    bars_before_k3 = bars[:-1]
    previous_bars = bars_before_k3[-20:]

    breakout_price = max(float(first_bar["high"]), float(second_bar["high"]))
    previous_volume_bars = bars_before_k3[-5:]
    previous_average_volume = sum(float(bar["volume"]) for bar in previous_volume_bars) / len(previous_volume_bars)
    required_volume = previous_average_volume * max(
        volume_multiplier,
        EFFECTIVE_3K_MIN_VOLUME_RATIO,
    )
    third_close = float(third_bar["close"])
    third_volume = float(third_bar["volume"])
    if third_close <= breakout_price:
        if diagnostics is not None:
            diagnostics["price_not_breaking"] = 1
        return None
    if third_volume < required_volume:
        if diagnostics is not None:
            diagnostics["k3_volume_below_threshold"] = 1
        return None

    return {
        "bar_time": third_bar["date"],
        "breakout_price": breakout_price,
        "close": third_close,
        "volume": third_volume,
        "required_volume": required_volume,
        "volume_ratio": third_volume / previous_average_volume if previous_average_volume else 0.0,
        "ma5": sum(float(bar["close"]) for bar in previous_bars[-5:]) / 5,
        "ma20": sum(float(bar["close"]) for bar in previous_bars) / len(previous_bars),
        "stop_price": min(float(first_bar["low"]), float(second_bar["low"]), float(third_bar["low"])),
    }


def fetch_previous_session_5m_bars(
    symbol: str,
    current_trade_date: Any,
    diagnostics: Optional[Dict[str, int]] = None,
) -> List[Dict[str, Any]]:
    """Fetch and cache the final 20 completed 5-minute bars of the prior session.

    The intraday endpoint normally starts at today's open.  Pulling this small
    historical seed lets the 5-minute MA20 be valid as soon as today's third
    completed bar is available, without repeatedly calling a historical API.
    """
    cache_key = (symbol, current_trade_date.isoformat())
    with PREVIOUS_SESSION_5M_CACHE_LOCK:
        cached = PREVIOUS_SESSION_5M_CACHE.get(cache_key)
    if cached is not None:
        return cached

    start_date = current_trade_date - timedelta(days=10)
    end_date = current_trade_date - timedelta(days=1)
    try:
        response = request_get(
            f"https://api.fugle.tw/marketdata/v1.0/stock/historical/candles/{symbol}",
            headers={"X-API-KEY": FUGLE_API_KEY},
            params={
                "timeframe": str(KLINE_TIMEFRAME_MINUTES),
                "from": start_date.isoformat(),
                "to": end_date.isoformat(),
                "fields": "open,high,low,close,volume",
                "sort": "asc",
            },
            timeout=10,
        )
        payload = response.json()
        raw_bars = payload.get("data", payload.get("candles", []))
        if not isinstance(raw_bars, list):
            raise ValueError("invalid historical 5-minute candle payload")

        parsed: List[Dict[str, Any]] = []
        for raw_bar in raw_bars:
            try:
                bar = dict(raw_bar)
                bar["date"] = pd.to_datetime(bar["date"], utc=True)
                for field in ("high", "low", "close", "volume"):
                    bar[field] = float(bar[field])
                if bar["date"].tz_convert("Asia/Taipei").date() < current_trade_date:
                    parsed.append(bar)
            except (KeyError, TypeError, ValueError):
                continue
    except (requests.RequestException, ValueError, TypeError) as exc:
        if diagnostics is not None:
            diagnostics["previous_session_unavailable"] = 1
        print(f"[跨日MA20] {symbol} 前一交易日5分K取得失敗: {exc}", flush=True)
        return []

    parsed.sort(key=lambda bar: bar["date"])
    if not parsed:
        if diagnostics is not None:
            diagnostics["previous_session_unavailable"] = 1
        return []

    previous_session_date = max(
        bar["date"].tz_convert("Asia/Taipei").date() for bar in parsed
    )
    previous_session_bars = [
        bar for bar in parsed
        if bar["date"].tz_convert("Asia/Taipei").date() == previous_session_date
    ][-20:]
    if len(previous_session_bars) < 20 and diagnostics is not None:
        diagnostics["previous_session_insufficient"] = 1

    with PREVIOUS_SESSION_5M_CACHE_LOCK:
        PREVIOUS_SESSION_5M_CACHE[cache_key] = previous_session_bars
    return previous_session_bars


def fetch_effective_3k_breakout(
    symbol: str,
    volume_multiplier: float = KLINE_VOLUME_MULTIPLIER,
    diagnostics: Optional[Dict[str, int]] = None,
) -> Optional[Dict[str, Any]]:
    """從 Fugle 取得5分K，只使用已收盤資料判斷有效3K。"""
    if not FUGLE_API_KEY:
        if diagnostics is not None:
            diagnostics["missing_api_key"] = 1
        return None

    url = f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/candles/{symbol}"
    response = request_get(
        url,
        headers={"X-API-KEY": FUGLE_API_KEY},
        params={"timeframe": str(KLINE_TIMEFRAME_MINUTES), "limit": "200"},
        timeout=20,
    )
    response.raise_for_status()
    payload = response.json()
    raw_bars = payload.get("data", payload.get("candles", []))
    if not isinstance(raw_bars, list):
        if diagnostics is not None:
            diagnostics["invalid_candle_payload"] = 1
        return None

    completed_bars: List[Dict[str, Any]] = []
    now_timestamp = get_taipei_now().timestamp()
    for raw_bar in raw_bars:
        try:
            bar = dict(raw_bar)
            bar["date"] = pd.to_datetime(bar["date"], utc=True)
            for field in ("high", "low", "close", "volume"):
                bar[field] = float(bar[field])
            if bar["date"].timestamp() + KLINE_TIMEFRAME_MINUTES * 60 <= now_timestamp:
                completed_bars.append(bar)
        except (KeyError, TypeError, ValueError):
            continue

    completed_bars.sort(key=lambda bar: bar["date"])
    current_trade_date = get_taipei_now().date()
    today_completed_bars = [
        bar for bar in completed_bars
        if bar["date"].tz_convert("Asia/Taipei").date() == current_trade_date
    ]
    # Before the current session itself has 21 completed bars, seed MA20 with
    # the previous session's final 20 bars.  K1/K2/K3 remain today's bars.
    if len(today_completed_bars) < 21:
        previous_session_bars = fetch_previous_session_5m_bars(
            symbol, current_trade_date, diagnostics=diagnostics
        )
        completed_bars = previous_session_bars + today_completed_bars
        ma20_source = "previous_session_plus_today"
    else:
        completed_bars = today_completed_bars
        ma20_source = "today_only"
    signal = detect_effective_3k_breakout(
        completed_bars,
        volume_multiplier,
        diagnostics=diagnostics,
    )
    if signal is not None:
        signal["ma20_source"] = ma20_source
        signal["completed_day_volume"] = sum(
            float(bar["volume"])
            for bar in today_completed_bars
        )
    return signal


def fetch_effective_3k_breakouts(
    symbols: List[str],
    volume_multiplier: float = KLINE_VOLUME_MULTIPLIER,
    max_workers: int = 5,
    failures: Optional[List[str]] = None,
    diagnostics: Optional[Dict[str, Dict[str, int]]] = None,
) -> Dict[str, Dict[str, Any]]:
    """並行取得命中標的的已收盤5分K，避免逐檔等待 Fugle 網路回應。"""
    results: Dict[str, Dict[str, Any]] = {}
    if not symbols:
        return results

    def fetch_with_diagnostics(symbol: str):
        symbol_diagnostics: Dict[str, int] = {}
        signal = fetch_effective_3k_breakout(
            symbol,
            volume_multiplier,
            diagnostics=symbol_diagnostics,
        )
        return signal, symbol_diagnostics

    with ThreadPoolExecutor(max_workers=min(max_workers, len(symbols))) as executor:
        futures = {
            executor.submit(fetch_with_diagnostics, symbol): symbol
            for symbol in symbols
        }
        for future in as_completed(futures):
            symbol = futures[future]
            try:
                signal, symbol_diagnostics = future.result()
                if diagnostics is not None:
                    diagnostics[symbol] = symbol_diagnostics
            except requests.HTTPError as exc:
                if failures is not None:
                    status_code = exc.response.status_code if exc.response is not None else "unknown"
                    failures.append(f"{symbol}:HTTP_{status_code}")
                continue
            except Exception as exc:
                if failures is not None:
                    failures.append(f"{symbol}:{type(exc).__name__}")
                continue
            if signal:
                results[symbol] = signal
    return results


def send_telegram_message(text: str, chat_id: Optional[str] = None, token: Optional[str] = None) -> Dict[str, Any]:
    """Send a plain text message to Telegram. Defaults to the project .env config, but accepts overrides."""
    bot_token = (token or TELEGRAM_BOT_TOKEN).strip()
    target_chat_id = str(chat_id or TELEGRAM_CHAT_ID).strip()
    if not bot_token:
        raise ValueError("TELEGRAM_BOT_TOKEN is missing.")
    if not target_chat_id:
        raise ValueError("TELEGRAM_CHAT_ID is missing.")

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": target_chat_id,
        "text": text,
        "parse_mode": "Markdown",
        "disable_web_page_preview": True,
    }
    response = request_post(url, data=payload, timeout=15)
    try:
        result = response.json()
    except ValueError:
        result = {"ok": False, "description": response.text}
    return {"status_code": response.status_code, "body": result}


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip().replace("*", "").replace("臺", "台").replace(" ", "")
    return text


def _safe_cast(value: Any, cast_type: type, default: Any = 0):
    try:
        if isinstance(value, str):
            value = value.replace(",", "").replace("+", "").strip()
            if value in {"", "--", "-", "N/A", "null"}:
                return default
        return cast_type(value)
    except (TypeError, ValueError):
        return default


class FundamentalChipDataLayer:
    """
    免費資料層：內部人 > 三大法人 > 融資
    優先級：內部人買超 (最重要) > 三大法人淨買超 > 融資買超
    """

    @staticmethod
    def fetch_insider_buy_data(lookback_days: int = 30) -> Dict[str, Dict[str, Any]]:
        """
        從 FinMind API 抓董監事及經理人員進出持股(內部人買超)。
        使用 FinMind 免費 API，替代掉壞掉的 TWSE t187ap51_L。
        """
        try:
            if not FINMIND_TOKEN:
                return {}
            
            # FinMind API: 董監事法人購買股數(buy_volume)
            # Dataset: TaiwanStockInsiderTrading
            url = "https://api.finmindtrade.com/api/v4/data"
            headers = {"Authorization": f"Bearer {FINMIND_TOKEN}"}
            
            params = {
                "dataset": "TaiwanStockInsiderTrading",
                "data_id": "",  # 空值表示查詢全市場
                "start_date": (pd.Timestamp.now() - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d"),
                "end_date": pd.Timestamp.now().strftime("%Y-%m-%d"),
            }
            
            response = requests.get(url, headers=headers, params=params, timeout=30)
            if response.status_code != 200:
                return {}
            
            data = response.json()
            if data.get("status") != 0 or "data" not in data:
                return {}
            
            rows = data.get("data", [])
            if not isinstance(rows, list):
                return {}
        except Exception as e:
            print(f"[FinMind 內部人 API] 錯誤: {e}")
            return {}

        result: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue

            try:
                sid = str(row.get("stock_id", "")).strip()
                if not sid or len(sid) != 4:
                    continue
                
                # FinMind 返回的數據結構
                # "buy_volume" 購買股數 > "sell_volume" 賣出股數 = 買超
                buy_vol = float(row.get("buy_volume", 0))
                sell_vol = float(row.get("sell_volume", 0))
                net_buy = buy_vol - sell_vol
                
                # 只記錄買超的
                if net_buy <= 0:
                    continue
                
                date_str = row.get("date", "")
                person = row.get("trust_name", "") or row.get("name", "內部人")
                
                if sid not in result:
                    result[sid] = {
                        "symbol": sid,
                        "net_buy": 0.0,
                        "buy_count": 0,
                        "last_date": None,
                        "buy_names": [],
                        "buy_dates": set(),
                    }

                result[sid]["net_buy"] += net_buy
                result[sid]["buy_count"] += 1
                result[sid]["last_date"] = date_str
                if date_str:
                    result[sid]["buy_dates"].add(str(date_str)[:10])
                if person not in result[sid]["buy_names"]:
                    result[sid]["buy_names"].append(person)

            except Exception:
                continue

        for item in result.values():
            dates = sorted(item.pop("buy_dates", set()), reverse=True)
            streak = 0
            expected_date = pd.Timestamp(dates[0]) if dates else None
            for date_text in dates:
                current_date = pd.Timestamp(date_text)
                if expected_date is not None and current_date == expected_date:
                    streak += 1
                    expected_date -= pd.Timedelta(days=1)
                elif expected_date is not None and current_date < expected_date:
                    break
            item["buy_streak"] = streak
        return result

    @staticmethod
    def fetch_three_institutional_buy(lookback_days: int = 30) -> Dict[str, Dict[str, Any]]:
        """
        合併 TWSE 與 TPEx 最新三大法人資料。
        TPEx API 為當日快照，欄位使用其明細表的明確欄位索引。
        """
        result: Dict[str, Dict[str, Any]] = {}
        cutoff = pd.Timestamp.now() - pd.Timedelta(days=lookback_days)

        def add_row(sid: Any, foreign: Any, investment: Any, dealer: Any, date_str: Any) -> None:
            symbol = str(sid).strip()
            if not re.fullmatch(r"\d{4}", symbol):
                return
            parsed_date = pd.to_datetime(date_str, errors="coerce") if date_str else pd.NaT
            if pd.notna(parsed_date) and parsed_date.tzinfo is None and parsed_date < cutoff:
                return

            foreign_value = _safe_cast(foreign, float, 0.0)
            investment_value = _safe_cast(investment, float, 0.0)
            dealer_value = _safe_cast(dealer, float, 0.0)
            item = result.setdefault(symbol, {
                "symbol": symbol,
                "foreign": 0.0,
                "investment": 0.0,
                "dealer": 0.0,
                "net_buy": 0.0,
                "last_date": None,
            })
            item["foreign"] += foreign_value
            item["investment"] += investment_value
            item["dealer"] += dealer_value
            item["net_buy"] += foreign_value + investment_value + dealer_value
            item["last_date"] = str(date_str)

        try:
            response = requests.get(
                "https://openapi.twse.com.tw/v1/opendata/t187ap40_L",
                timeout=30,
            )
            response.raise_for_status()
            rows = response.json()
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict):
                        add_row(
                            row.get("股票代號"),
                            row.get("外資買賣超", 0),
                            row.get("投信買賣超", 0),
                            row.get("自營商買賣超", 0),
                            row.get("成交日期", ""),
                        )
        except (requests.RequestException, ValueError, TypeError):
            pass

        try:
            response = requests.get(
                "https://www.tpex.org.tw/web/stock/3insti/daily_trade/3itrade_hedge_result.php",
                params={"l": "zh-tw", "o": "json"},
                headers={"User-Agent": FUBON_RANK_HEADERS["User-Agent"], "Referer": "https://www.tpex.org.tw/"},
                timeout=30,
            )
            response.raise_for_status()
            payload = response.json()
            table = payload.get("tables", [])[0]
            for row in table.get("data", []):
                if not isinstance(row, list) or len(row) < 23:
                    continue
                add_row(
                    row[0],
                    row[10],
                    row[13],
                    row[22],
                    payload.get("date", ""),
                )
        except (requests.RequestException, ValueError, TypeError, IndexError, KeyError):
            pass

        return result

    @staticmethod
    def fetch_margin_buy(lookback_days: int = 30) -> Dict[str, Dict[str, Any]]:
        """
        從 TWSE 開放資料抓融資買超(大戶杠杆買進)。
        """
        try:
            url = "https://openapi.twse.com.tw/v1/opendata/t187ap49_L"
            response = requests.get(url, timeout=30)
            if response.status_code != 200:
                return {}
            rows = response.json()
            if not isinstance(rows, list):
                return {}
        except Exception:
            return {}

        result: Dict[str, Dict[str, Any]] = {}
        cutoff = pd.Timestamp.now() - pd.Timedelta(days=lookback_days)
        for row in rows:
            if not isinstance(row, dict):
                continue

            date_str = row.get("成交日期", "")
            try:
                if date_str:
                    row_date = pd.to_datetime(date_str, format="%Y/%m/%d", errors="coerce")
                    if row_date is None or row_date < cutoff:
                        continue
            except Exception:
                pass

            sid = str(row.get("股票代號", "")).strip()
            if not sid or len(sid) != 4:
                continue

            net_buy = _safe_cast(row.get("融資買超", 0), float, 0.0)
            if sid not in result:
                result[sid] = {
                    "symbol": sid,
                    "net_buy": 0.0,
                    "last_date": None,
                }

            result[sid]["net_buy"] += net_buy
            result[sid]["last_date"] = date_str

        return result

    @staticmethod
    def fetch_tdcc_big_holder_changes(
        symbols: List[str],
        now: Optional[datetime] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch recent TDCC 400-lot holder ratios and their report-to-report change."""
        valid_symbols = sorted({str(symbol).strip() for symbol in symbols if re.fullmatch(r"\d{4}", str(symbol).strip())})
        if not valid_symbols or not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
            return {}

        try:
            response = request_get(
                f"{SUPABASE_URL}/rest/v1/tdcc_history",
                headers={
                    "apikey": SUPABASE_SERVICE_ROLE_KEY,
                    "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
                },
                params={
                    "select": "symbol,date,ratio_400k,ratio_1000k",
                    "symbol": f"in.({','.join(valid_symbols)})",
                    "order": "date.desc,symbol.asc",
                    "limit": "1000",
                },
                timeout=10,
            )
            rows = response.json()
            if not isinstance(rows, list):
                return {}
        except (requests.RequestException, ValueError, TypeError) as exc:
            print(f"[TDCC大戶] Supabase 查詢失敗: {type(exc).__name__}", flush=True)
            return {}

        current_date = (now or get_taipei_now()).date()
        grouped: Dict[str, Dict[str, Dict[str, float]]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            symbol = str(row.get("symbol", "")).strip()
            report_date = str(row.get("date", "")).strip()
            parsed_date = (
                pd.to_datetime(report_date, format="%Y%m%d", errors="coerce")
                if re.fullmatch(r"\d{8}", report_date)
                else pd.to_datetime(report_date, errors="coerce")
            )
            if not re.fullmatch(r"\d{4}", symbol) or pd.isna(parsed_date):
                continue
            report_day = parsed_date.date()
            if report_day > current_date:
                continue
            grouped.setdefault(symbol, {})[report_date] = {
                "date_ordinal": float(report_day.toordinal()),
                "ratio_400k": _safe_cast(row.get("ratio_400k"), float, -1.0),
                "ratio_1000k": _safe_cast(row.get("ratio_1000k"), float, -1.0),
            }

        results: Dict[str, Dict[str, Any]] = {}
        for symbol in valid_symbols:
            reports = grouped.get(symbol, {})
            ordered_dates = sorted(
                reports,
                key=lambda report_date: reports[report_date]["date_ordinal"],
                reverse=True,
            )
            if len(ordered_dates) < 2:
                continue

            latest_date, previous_date = ordered_dates[:2]
            latest = reports[latest_date]
            previous = reports[previous_date]
            latest_day = datetime.fromordinal(int(latest["date_ordinal"])).date()
            if (current_date - latest_day).days > TDCC_MAX_REPORT_AGE_DAYS:
                continue
            if latest["ratio_400k"] < 0 or previous["ratio_400k"] < 0:
                continue

            results[symbol] = {
                "tdcc_available": True,
                "tdcc_latest_date": latest_date,
                "tdcc_previous_date": previous_date,
                "big_holder_ratio_400k": latest["ratio_400k"],
                "big_holder_ratio_1000k": latest["ratio_1000k"],
                "big_holder_change_400k_pp": round(
                    latest["ratio_400k"] - previous["ratio_400k"], 2
                ),
                "big_holder_change_1000k_pp": (
                    round(latest["ratio_1000k"] - previous["ratio_1000k"], 2)
                    if latest["ratio_1000k"] >= 0 and previous["ratio_1000k"] >= 0
                    else None
                ),
            }
        return results

    @classmethod
    def rank_by_priority(cls, symbol_list: List[str]) -> Dict[str, Dict[str, Any]]:
        """
        優先級排序：內部人買超 > 三大法人 > 融資買超
        返回每檔股票的籌碼信號強度評分
        """
        insider = cls.fetch_insider_buy_data(lookback_days=30)
        three_inst = cls.fetch_three_institutional_buy(lookback_days=30)
        margin = cls.fetch_margin_buy(lookback_days=30)

        result = {}
        for sid in symbol_list:
            sid = str(sid).strip()
            score = 0.0
            signals = {}

            if sid in insider and insider[sid]["net_buy"] > 0:
                insider_score = min(100.0, insider[sid]["net_buy"] / 1000.0)
                score += insider_score * 0.6
                signals["insider"] = {
                    "net_buy": insider[sid]["net_buy"],
                    "buy_count": insider[sid]["buy_count"],
                    "names": insider[sid]["buy_names"],
                    "score_contribution": insider_score * 0.6,
                }

            if sid in three_inst and three_inst[sid]["net_buy"] > 0:
                inst_score = min(100.0, three_inst[sid]["net_buy"] / 50_000_000.0)
                score += inst_score * 0.3
                signals["institutional"] = {
                    "foreign": three_inst[sid]["foreign"],
                    "investment": three_inst[sid]["investment"],
                    "dealer": three_inst[sid]["dealer"],
                    "net_buy": three_inst[sid]["net_buy"],
                    "score_contribution": inst_score * 0.3,
                }

            if sid in margin and margin[sid]["net_buy"] > 0:
                margin_score = min(100.0, margin[sid]["net_buy"] / 50_000_000.0)
                score += margin_score * 0.1
                signals["margin"] = {
                    "net_buy": margin[sid]["net_buy"],
                    "score_contribution": margin_score * 0.1,
                }

            if score > 0:
                result[sid] = {
                    "symbol": sid,
                    "chip_score": min(100.0, score),
                    "signals": signals,
                    "priority_rank": len([s for s in signals.keys() if signals[s].get("net_buy", 0) > 0]),
                }

        sorted_result = dict(sorted(result.items(), key=lambda item: item[1]["chip_score"], reverse=True))
        return sorted_result


class SignalResult(dict):
    """簡單資料結果格式，方便 Telegram / LINE 直接序列化輸出。"""

    def __getattr__(self, item):
        return self.get(item)


class TechnicalSignalEngine:
    """
    兩階段技術指標系統：
    1) 盤前預算：抓近 60 天歷史 K 線，算好技術指標與壓力/支撐位。
    2) 盤中：不再向網路 API 請求歷史資料，只更新記憶體中的即時 K 棒。

    這樣可以做到「完全無延遲」的盤中技術判斷，因為計算都是在記憶體內執行。
    """

    def __init__(self, api_key: Optional[str] = None, timezone_offset: int = 8):
        self.api_key = api_key or FUGLE_API_KEY
        self.timezone_offset = timezone_offset
        self.cache: Dict[str, pd.DataFrame] = {}
        self.live_history: Dict[str, Dict[str, Any]] = {}

    def _now_tw(self) -> datetime:
        return datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=self.timezone_offset)))

    def _request_json(self, url: str, params: Optional[Dict[str, Any]] = None, timeout: int = 10) -> Dict[str, Any]:
        headers = {"X-API-KEY": self.api_key}
        response = request_get(url, headers=headers, params=params or {}, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"Fugle API request failed: {response.status_code} {response.text}")
        payload = response.json()
        if isinstance(payload, dict):
            return payload
        return {"data": payload}

    def fetch_historical_candles(
        self,
        symbol: str,
        timeframe: str = "D",
        lookback_days: int = 60,
        include_ohlcv: bool = True,
    ) -> pd.DataFrame:
        """
        盤前執行：一次抓取近 N 天歷史 K 線，預先算好技術指標。
        """
        symbol = str(symbol).strip()
        if not self.api_key:
            raise ValueError("FUGLE_API_KEY is not configured. Set FUGLE_API_KEY in env or .env")

        url = f"https://api.fugle.tw/marketdata/v1.0/stock/historical/candles/{symbol}"
        params = {"fields": "open,high,low,close,volume", "timeframe": timeframe}
        response = self._request_json(url, params=params)

        candles = response.get("candles", response.get("data", []))
        if not candles:
            raise ValueError(f"No historical candles returned for symbol {symbol}.")

        df = pd.DataFrame(candles)
        if df.empty:
            return df

        for col in ["open", "high", "low", "close", "volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"], utc=True)
            df = df.sort_values("date").reset_index(drop=True)

        if lookback_days and "date" in df.columns:
            cutoff = pd.Timestamp.now(tz="UTC").tz_convert("Asia/Taipei") - pd.Timedelta(days=lookback_days)
            df = df[df["date"] >= cutoff].copy()

        if "volume" not in df.columns:
            df["volume"] = 0.0

        df = self._normalize_ohlcv(pd.DataFrame(df))
        self.cache[symbol] = df
        return df

    def _normalize_ohlcv(self, df: pd.DataFrame) -> pd.DataFrame:
        df = df.copy()
        df.columns = [str(c).strip() for c in df.columns]

        for c in ["open", "high", "low", "close", "volume"]:
            if c in df.columns:
                df[c] = pd.to_numeric(df[c], errors="coerce")

        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"], utc=True)
        else:
            df["date"] = pd.date_range(start=datetime.now() - timedelta(days=len(df)), periods=len(df), freq="D")

        df = df.sort_values("date").reset_index(drop=True)
        if "close" in df.columns:
            df["close"] = df["close"].replace(0, np.nan)
            df = df.dropna(subset=["close"]).reset_index(drop=True)
        return df

    def fetch_latest_quote(self, symbol: str) -> Dict[str, Any]:
        """只讀取即時報價，不抓歷史資料。"""
        url = f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/quote/{symbol}"
        payload = self._request_json(url)
        if "lastPrice" not in payload and "data" in payload and isinstance(payload["data"], dict):
            payload = payload["data"]
        return payload

    def fetch_intraday_candles(self, symbol: str, timeframe: int = 5, limit: int = 200) -> pd.DataFrame:
        """盤中僅抓最近 1~2 個時間窗的 intraday K 棒，不會抓 60 天歷史。"""
        url = f"https://api.fugle.tw/marketdata/v1.0/stock/intraday/candles/{symbol}"
        params = {"timeframe": str(timeframe), "limit": str(limit)}
        payload = self._request_json(url, params=params)
        data = payload.get("data", payload.get("candles", []))
        df = pd.DataFrame(data)
        if df.empty:
            return df
        for col in ["open", "high", "low", "close", "volume"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        if "date" in df.columns:
            df["date"] = pd.to_datetime(df["date"])
        return df.sort_values("date").reset_index(drop=True)

    @staticmethod
    def _sma(series: pd.Series, length: int) -> pd.Series:
        return series.rolling(window=length, min_periods=length).mean()

    @staticmethod
    def _ema(series: pd.Series, length: int) -> pd.Series:
        return series.ewm(span=length, adjust=False).mean()

    @staticmethod
    def _rsi(series: pd.Series, length: int = 14) -> pd.Series:
        delta = series.diff()
        gain = delta.clip(lower=0).rolling(window=length).mean()
        loss = (-delta.clip(upper=0)).rolling(window=length).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi = 100 - (100 / (1 + rs))
        rsi = rsi.fillna(50.0)
        return rsi

    @staticmethod
    def _macd(series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
        fast_ema = series.ewm(span=fast, adjust=False).mean()
        slow_ema = series.ewm(span=slow, adjust=False).mean()
        macd = fast_ema - slow_ema
        signal_line = macd.ewm(span=signal, adjust=False).mean()
        hist = macd - signal_line
        out = pd.DataFrame({
            "MACD_12_26_9": macd,
            "MACD": macd,
            "MACDs_12_26_9": signal_line,
            "MACDs": signal_line,
            "MACDh_12_26_9": hist,
            "MACDh": hist,
        })
        return out

    @staticmethod
    def _stoch(high: pd.Series, low: pd.Series, close: pd.Series, k: int = 14, d: int = 3) -> pd.DataFrame:
        rolling_high = high.rolling(window=k, min_periods=k).max()
        rolling_low = low.rolling(window=k, min_periods=k).min()
        pct_k = ((close - rolling_low) / (rolling_high - rolling_low).replace(0, np.nan)) * 100
        pct_k = pct_k.fillna(50.0)
        pct_d = pct_k.ewm(span=d, adjust=False).mean()
        return pd.DataFrame({
            f"STOCHk_{k}_{d}": pct_k,
            f"STOCHd_{k}_{d}": pct_d,
            "STOCHk": pct_k,
            "STOCHd": pct_d,
        })

    @staticmethod
    def _atr(high: pd.Series, low: pd.Series, close: pd.Series, length: int = 14) -> pd.Series:
        prev_close = close.shift(1)
        tr = pd.concat([
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ], axis=1).max(axis=1)
        return tr.rolling(window=length, min_periods=length).mean()

    @staticmethod
    def _bbands(close: pd.Series, length: int = 20, std: float = 2.0) -> pd.DataFrame:
        ma = close.rolling(window=length, min_periods=length).mean()
        std_dev = close.rolling(window=length, min_periods=length).std(ddof=0)
        upper = ma + (std_dev * std)
        lower = ma - (std_dev * std)
        return pd.DataFrame({
            "BBANDS_upper": upper,
            "BBANDS_middle": ma,
            "BBANDS_lower": lower,
        })

    def add_technical_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        計算全套盤中/盤後技術指標，且保證不需要額外網路請求。
        """
        df = self._normalize_ohlcv(df).copy()

        if df.empty:
            return df

        # 均線
        df["MA5"] = self._sma(df["close"], 5)
        df["MA10"] = self._sma(df["close"], 10)
        df["MA20"] = self._sma(df["close"], 20)
        df["MA60"] = self._sma(df["close"], 60)

        # EMA
        df["EMA12"] = self._ema(df["close"], 12)
        df["EMA26"] = self._ema(df["close"], 26)

        # RSI / MACD / KD
        df["RSI14"] = self._rsi(df["close"], 14)
        df["RSI6"] = self._rsi(df["close"], 6)

        macd = self._macd(df["close"], 12, 26, 9)
        for col in macd.columns:
            df[col] = macd[col]

        stoch = self._stoch(df["high"], df["low"], df["close"], 14, 3)
        for col in stoch.columns:
            df[col] = stoch[col]

        # 波動率與布林帶
        df["ATR14"] = self._atr(df["high"], df["low"], df["close"], 14)
        bb = self._bbands(df["close"], 20, 2)
        for col in bb.columns:
            df[col] = bb[col]

        # 成交量動能
        df["VOL_MA5"] = self._sma(df["volume"], 5)
        df["VOL_MA20"] = self._sma(df["volume"], 20)
        df["VOL_RATIO"] = df["volume"] / df["VOL_MA20"].replace(0, np.nan)

        # 壓力 / 支撐位：統計前 20 根 K 棒高低點
        df["壓力價_20"] = df["high"].rolling(window=20, min_periods=5).max().shift(1)
        df["支撐價_20"] = df["low"].rolling(window=20, min_periods=5).min().shift(1)
        df["壓力價_10"] = df["high"].rolling(window=10, min_periods=3).max().shift(1)
        df["支撐價_10"] = df["low"].rolling(window=10, min_periods=3).min().shift(1)

        # 3K / 5K 突破
        df["前3K最高位"] = df["high"].rolling(window=3, min_periods=3).max().shift(1)
        df["前5K最高位"] = df["high"].rolling(window=5, min_periods=5).max().shift(1)
        df["前3K最低位"] = df["low"].rolling(window=3, min_periods=3).min().shift(1)
        df["is_3k_breakout"] = (df["close"] > df["前3K最高位"]).fillna(False)
        df["is_5k_breakout"] = (df["close"] > df["前5K最高位"]).fillna(False)

        # 盤中 K 棒強弱判斷
        df["body_ratio"] = np.where(
            df["close"] > df["open"],
            (df["close"] - df["open"]) / np.maximum(df["high"] - df["low"], 1e-6),
            (df["open"] - df["close"]) / np.maximum(df["high"] - df["low"], 1e-6),
        )

        df["技術分數"] = 0.0
        df.loc[df["close"] > df["MA20"], "技術分數"] += 25
        df.loc[df["close"] > df["MA5"], "技術分數"] += 15
        df.loc[df["RSI14"] >= 50, "技術分數"] += 15
        df.loc[df["RSI14"] >= 70, "技術分數"] -= 10
        df.loc[df["is_3k_breakout"], "技術分數"] += 30
        df.loc[df["is_5k_breakout"], "技術分數"] += 20
        df.loc[df["VOL_RATIO"].fillna(0) > 1.5, "技術分數"] += 15
        df.loc[df["MACDh"].fillna(0) > 0, "技術分數"] += 10

        df["技術分數"] = df["技術分數"].clip(0, 100)
        return df

    def build_signal_snapshot(self, symbol: str, df: Optional[pd.DataFrame] = None) -> SignalResult:
        """根據最新 K 線狀態，產出單一股票的技術面快照。"""
        if df is None:
            df = self.cache.get(symbol)
        if df is None:
            raise ValueError(f"No cached historical data for symbol {symbol}. Call preload_symbols() first.")

        data = self.add_technical_features(df)
        latest = data.iloc[-1].copy()

        score = float(latest.get("技術分數", 0.0))
        rsi = float(latest.get("RSI14", 50.0))
        macd = float(latest.get("MACD_12_26_9", latest.get("MACD", 0.0)))
        signal = float(latest.get("MACDs_12_26_9", latest.get("MACDs", 0.0)))
        hist = float(latest.get("MACDh_12_26_9", latest.get("MACDh", 0.0)))

        result = SignalResult(
            {
                "symbol": symbol,
                "date": str(latest.get("date")),
                "close": float(latest.get("close", 0.0)),
                "daily_close": float(latest.get("close", 0.0)),
                "open": float(latest.get("open", 0.0)),
                "high": float(latest.get("high", 0.0)),
                "low": float(latest.get("low", 0.0)),
                "volume": float(latest.get("volume", 0.0)),
                "ma5": float(latest.get("MA5", 0.0)),
                "ma10": float(latest.get("MA10", 0.0)),
                "ma20": float(latest.get("MA20", 0.0)),
                "ma60": float(latest.get("MA60", 0.0)),
                "rsi14": rsi,
                "rsi6": float(latest.get("RSI6", 0.0)),
                "macd": macd,
                "macd_signal": signal,
                "macd_hist": hist,
                "atr14": float(latest.get("ATR14", 0.0)),
                "pressure_20": float(latest.get("壓力價_20", 0.0)),
                "support_20": float(latest.get("支撐價_20", 0.0)),
                "is_3k_breakout": bool(latest.get("is_3k_breakout", False)),
                "is_5k_breakout": bool(latest.get("is_5k_breakout", False)),
                "daily_is_3k_breakout": bool(latest.get("is_3k_breakout", False)),
                "daily_is_5k_breakout": bool(latest.get("is_5k_breakout", False)),
                "volume_ratio": float(latest.get("VOL_RATIO", 0.0)),
                "score": score,
                "daily_score": score,
                "trend": self._score_to_trend(score, rsi, macd, hist),
            }
        )
        return result

    def _score_to_trend(self, score: float, rsi: float, macd: float, hist: float) -> str:
        if score >= 80:
            return "超強偏多"
        if score >= 65:
            return "偏多續強"
        if score >= 50:
            return "中性偏多"
        if score >= 35:
            return "震盪整理"
        if rsi > 70 and macd < 0:
            return "短線過熱"
        if hist < 0:
            return "弱勢整理"
        return "偏空"

    def preload_symbols(self, symbols: List[str], lookback_days: int = 60, timeframe: str = "D") -> Dict[str, pd.DataFrame]:
        """盤前批次載入：一次抓取每個股票的歷史日 K 線。"""
        loaded = {}
        for symbol in symbols:
            try:
                df = self.fetch_historical_candles(symbol, timeframe=timeframe, lookback_days=lookback_days)
                loaded[symbol] = self.add_technical_features(df)
            except Exception as exc:
                print(f"[warning] preload failed for {symbol}: {exc}")
        self.cache.update(loaded)
        return loaded

    def update_live_bar(self, symbol: str, live_price: float, high: Optional[float] = None, low: Optional[float] = None, volume: float = 0.0) -> Dict[str, Any]:
        """
        盤中增量更新：不重新抓歷史資料，只更新當前記憶體內的最新 K 棒（或即時 tick），用於毫秒級計算。
        """
        symbol = str(symbol).strip()
        if symbol not in self.live_history:
            self.live_history[symbol] = {
                "last_price": float(live_price),
                "high": float(high or live_price),
                "low": float(low or live_price),
                "close": float(live_price),
                "volume": float(volume),
                "updated_at": datetime.now(),
            }
        else:
            hist = self.live_history[symbol]
            hist["last_price"] = float(live_price)
            hist["close"] = float(live_price)
            hist["high"] = max(float(hist.get("high", live_price)), float(high or live_price or hist.get("high", live_price)))
            hist["low"] = min(float(hist.get("low", live_price)), float(low or live_price or hist.get("low", live_price)))
            hist["volume"] = float(hist.get("volume", 0.0)) + float(volume)
            hist["updated_at"] = datetime.now()

        if symbol not in self.cache:
            self.cache[symbol] = pd.DataFrame([
                {
                    "date": pd.Timestamp.now(tz="Asia/Taipei"),
                    "open": float(live_price),
                    "high": float(high or live_price),
                    "low": float(low or live_price),
                    "close": float(live_price),
                    "volume": float(volume),
                }
            ])
        else:
            last_row = self.cache[symbol].iloc[-1].copy()
            last_row["date"] = pd.Timestamp.now(tz="Asia/Taipei")
            last_row["high"] = max(float(last_row.get("high", live_price)), float(high or live_price or last_row.get("high", live_price)))
            last_row["low"] = min(float(last_row.get("low", live_price)), float(low or live_price or last_row.get("low", live_price)))
            last_row["close"] = float(live_price)
            last_row["volume"] = float(last_row.get("volume", 0.0)) + float(volume)
            self.cache[symbol] = pd.concat([self.cache[symbol], pd.DataFrame([last_row])], ignore_index=True)

        signal = self.build_signal_snapshot(symbol, self.cache[symbol])
        return dict(signal)

    def detect_breakout_candidates(self, symbols: List[str], min_score: float = 58.0) -> List[Dict[str, Any]]:
        """找出符合 3K/5K 突破 + 技術分數門檻的股票。"""
        candidates: List[Dict[str, Any]] = []
        for symbol in symbols:
            try:
                snapshot = self.build_signal_snapshot(symbol)
            except Exception:
                continue
            if float(snapshot.get("score", 0.0) or 0.0) >= min_score and (
                bool(snapshot.get("is_3k_breakout")) or bool(snapshot.get("is_5k_breakout"))
            ):
                candidates.append(dict(snapshot))
        candidates.sort(key=lambda item: item.get("score", 0), reverse=True)
        return candidates

    def evaluate_alert_triggers(
        self,
        symbol: str,
        snapshot: Optional[Dict[str, Any]] = None,
        chip: Optional[Dict[str, Any]] = None,
        insider: Optional[Dict[str, Any]] = None,
        effective_3k: Optional[Dict[str, Any]] = None,
        min_score: float = 60.0,
        min_volume_ratio: float = SAME_TIME_VOLUME_RATIO_THRESHOLD,
    ) -> Dict[str, Any]:
        """
        累積式觸發優先級：
        - Tier 1 (基礎): 技術分數達標 + 日線多頭型態 + 5日同時段量比達標 -> 發送
        - Tier 2 (進階): Tier1 + 內部人買超存在 -> 直接發送
        - Tier 3 (終極): Tier2 + insider 連買(3天+) + TDCC 400張以上戶持股比例上升 -> 發送
        """
        if snapshot is None:
            snapshot = dict(self.build_signal_snapshot(symbol))

        chip = {
            "foreign": float(chip.get("foreign", 0.0) if chip else 0.0),
            "investment": float(chip.get("investment", 0.0) if chip else 0.0),
            "dealer": float(chip.get("dealer", 0.0) if chip else 0.0),
            "big_holder": float(chip.get("big_holder", 0.0) if chip else 0.0),
            "net_buy": float(chip.get("net_buy", 0.0) if chip else 0.0),
            "tdcc_available": bool(chip.get("tdcc_available", False) if chip else False),
            "big_holder_ratio_400k": float(chip.get("big_holder_ratio_400k", 0.0) if chip else 0.0),
            "big_holder_ratio_1000k": float(chip.get("big_holder_ratio_1000k", 0.0) if chip else 0.0),
            "big_holder_change_400k_pp": float(chip.get("big_holder_change_400k_pp", 0.0) if chip else 0.0),
            "big_holder_change_1000k_pp": float(chip.get("big_holder_change_1000k_pp", 0.0) if chip else 0.0),
            "tdcc_latest_date": str(chip.get("tdcc_latest_date", "") if chip else ""),
            "tdcc_previous_date": str(chip.get("tdcc_previous_date", "") if chip else ""),
        }
        insider = {
            "net_buy": float(insider.get("net_buy", 0.0) if insider else 0.0),
            "buy_count": int(insider.get("buy_count", 0) if insider else 0),
            "buy_streak": int(insider.get("buy_streak", 0) if insider else 0),
            "annotation": str(insider.get("annotation", "買超") if insider else "買超"),
        }

        close_price = float(snapshot.get("daily_close", snapshot.get("close", 0.0)))
        daily_score = float(snapshot.get("daily_score", snapshot.get("score", 0.0)))
        intraday_score = float(snapshot.get("intraday_score", 0.0))
        volume_ratio = float(snapshot.get("volume_ratio", 0.0))
        same_time_volume_available = bool(snapshot.get("same_time_volume_available", True))
        trend = snapshot.get("trend", "")
        is_3k_breakout = bool(snapshot.get("daily_is_3k_breakout", snapshot.get("is_3k_breakout", False)))
        is_5k_breakout = bool(snapshot.get("daily_is_5k_breakout", snapshot.get("is_5k_breakout", False)))
        ma5 = float(snapshot.get("ma5", 0.0))
        ma20 = float(snapshot.get("ma20", 0.0))
        rsi14 = float(snapshot.get("rsi14", 0.0))
        macd_hist = float(snapshot.get("macd_hist", 0.0))

        same_time_volume_flag = (
            same_time_volume_available and volume_ratio >= min_volume_ratio
        )
        score_threshold = daily_score >= min_score
        # Daily trend uses daily-bar values only; intraday confirmation is evaluated separately.
        daily_bullish = (
            (ma5 > 0 and ma20 > 0 and close_price > ma5 > ma20) or
            is_3k_breakout or is_5k_breakout or
            (rsi14 > 50 and macd_hist > 0)
        )
        tier1_base = score_threshold and daily_bullish and same_time_volume_flag
        three_k_confirmed = effective_3k is not None
        if three_k_confirmed:
            tier1_base = tier1_base and bool(effective_3k)

        # Tier 2: 進階 (Tier1 + 內部人買超)
        tier1_insider = insider.get("net_buy", 0.0) > 0
        tier2_advanced = tier1_base and tier1_insider

        # TDCC stores the share percentage held by 400-lot accounts, not shares bought.
        big_holder_change_400k_pp = float(chip["big_holder_change_400k_pp"])
        tdcc_big_holder_accumulating = (
            chip["tdcc_available"] and big_holder_change_400k_pp > 0.0
        )
        is_consecutive_buy = insider.get("buy_streak", 0) >= 3  # 3天連買
        tier3_ultimate = tier2_advanced and tdcc_big_holder_accumulating and is_consecutive_buy

        # 優先級判斷 (從高到低)
        tier_level = 0
        should_send = False
        trigger_reason = ""

        if tier3_ultimate:
            should_send = True
            tier_level = 3
            trigger_reason = (
                f"有效3K + 內部人連買 + 400張以上戶持股比"
                f"增加{big_holder_change_400k_pp:+.2f}百分點"
            )
        elif tier2_advanced:
            should_send = True
            tier_level = 2
            trigger_reason = "有效3K + 內部人買超"
        elif tier1_base:
            should_send = True
            tier_level = 1
            trigger_reason = "有效3K + 技術條件達標"
        else:
            should_send = False
            tier_level = 0
            trigger_reason = "未符合任何觸發條件"

        if insider["buy_streak"] >= 3:
            annotation = "連三買"
        elif insider["buy_count"] >= 2:
            annotation = "連買"
        elif insider["net_buy"] > 0:
            annotation = "買超"
        else:
            annotation = insider["annotation"] or "買超"

        return {
            "symbol": symbol,
            "should_send": bool(should_send),
            "trigger_reason": trigger_reason,
            "tier_level": int(tier_level),
            "tier1_base": bool(tier1_base),
            "tier1_insider": bool(tier1_insider),
            "tier2_advanced": bool(tier2_advanced),
            "tier3_ultimate": bool(tier3_ultimate),
            "effective_3k": effective_3k,
            "three_k_confirmed": three_k_confirmed,
            "tdcc_big_holder_accumulating": bool(tdcc_big_holder_accumulating),
            "daily_score_passed": bool(score_threshold),
            "daily_bullish": bool(daily_bullish),
            "same_time_volume_available": same_time_volume_available,
            "same_time_volume_flag": bool(same_time_volume_flag),
            "is_consecutive_buy": bool(is_consecutive_buy),
            "volume_ratio": volume_ratio,
            "score": daily_score,
            "daily_score": daily_score,
            "intraday_score": intraday_score,
            "annotation": annotation,
            "chip": chip,
            "insider": insider,
            "snapshot": snapshot,
            "reason": [
                f"Tier1基礎: 日線分數{daily_score:.1f} + 日線型態" if tier1_base else "未達日線分數或型態條件",
                f"盤中確認分數: {intraday_score:.1f}",
                (
                    f"同時段量能旗標: {'達標' if same_time_volume_flag else '未達標'} "
                    f"({volume_ratio:.2f}x / {min_volume_ratio:.2f}x)"
                    if same_time_volume_available
                    else "同時段量能旗標: 無歷史基準"
                ),
                f"Tier2進階: 內部人買超{insider.get('net_buy', 0):.0f}" if tier1_insider else "無內部人買超",
                (
                    f"Tier3終極: 400張以上戶持股比變化{big_holder_change_400k_pp:+.2f}百分點"
                    if tdcc_big_holder_accumulating
                    else "TDCC 400張以上戶持股比未增加或資料不可用"
                ),
                f"內部人連買記錄: {insider.get('buy_streak', 0)}天",
            ],
        }

    def build_trigger_message(
        self,
        symbol: str,
        snapshot: Optional[Dict[str, Any]] = None,
        chip: Optional[Dict[str, Any]] = None,
        insider: Optional[Dict[str, Any]] = None,
        effective_3k: Optional[Dict[str, Any]] = None,
    ) -> str:
        """組合 Telegram 主動通知格式，展示累積式優先級觸發原因 + nstock 超連結。"""
        decision = self.evaluate_alert_triggers(
            symbol,
            snapshot=snapshot,
            chip=chip,
            insider=insider,
            effective_3k=effective_3k,
        )
        if decision["snapshot"] is None:
            decision["snapshot"] = {}
        snap = decision["snapshot"]
        trigger_reason = decision.get("trigger_reason", "")
        tier_level = decision.get("tier_level", 0)
        daily_score = float(snap.get("daily_score", snap.get("score", 0.0)))
        intraday_score = float(snap.get("intraday_score", 0.0))

        tier_markers = {
            0: "",
            1: "🟡 Tier 1 基礎觸發 (技術條件)",
            2: "🟠 Tier 2 進階觸發 (加內部人買超)",
            3: "🔴 Tier 3 終極觸發 (加大戶+連買)",
        }
        tier_marker = tier_markers.get(tier_level, "")
        volume_flag = decision["same_time_volume_flag"]
        volume_available = decision["same_time_volume_available"]
        if volume_available:
            volume_flag_line = (
                f"📈 同時段量能旗標: {'✅ 達標' if volume_flag else '⚪ 未達標'} "
                f"({float(snap.get('volume_ratio', 0.0)):.2f}x / {SAME_TIME_VOLUME_RATIO_THRESHOLD:.1f}x)\n"
            )
        else:
            volume_flag_line = "📈 同時段量能旗標: 無歷史基準\n"
        
        # nstock 超連結
        nstock_url = f"https://www.nstock.tw/stock_info?stock_id={symbol}"
        stock_name = str(snap.get("name", "")).strip()
        stock_label = f"{symbol} {stock_name}".strip()
        effective_3k_line = ""
        if effective_3k:
            effective_3k_line = (
                f"  有效3K: 收盤 {float(effective_3k['close']):.2f} "
                f"> 前兩K高點 {float(effective_3k['breakout_price']):.2f}, "
                f"K3量比 {float(effective_3k['volume_ratio']):.2f}x\n"
            )

        return (
            f"*{tier_marker}*\n"
            f"📈 *標的：* [{stock_label}]({nstock_url})\n"
            f"💰 現價: {float(snap.get('close', 0.0)):.2f}\n"
            f"🎯 觸發原因: {trigger_reason}\n"
            f"{volume_flag_line}"
            f"─────────\n"
            f"📊 技術面:\n"
            f"  趨勢: {snap.get('trend', 'N/A')}\n"
            f"  分數: 日線 {daily_score:.1f} / 盤中 {intraday_score:.1f}\n"
            f"  量能比: {float(snap.get('volume_ratio', 0.0)):.2f}x\n"
            f"{effective_3k_line}"
            f"═════════════════════"
        )

    def send_signal_alert(
        self,
        symbol: str,
        snapshot: Optional[Dict[str, Any]] = None,
        chip: Optional[Dict[str, Any]] = None,
        insider: Optional[Dict[str, Any]] = None,
        effective_3k: Optional[Dict[str, Any]] = None,
        chat_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Only send Telegram when the trigger conditions are satisfied."""
        if snapshot is None:
            snapshot = dict(self.build_signal_snapshot(symbol))

        if effective_3k is None:
            return {
                "status_code": 200,
                "body": {"ok": False, "reason": "effective_3k_required"},
            }

        decision = self.evaluate_alert_triggers(
            symbol,
            snapshot=snapshot,
            chip=chip,
            insider=insider,
            effective_3k=effective_3k,
        )
        if not decision["should_send"]:
            return {
                "status_code": 200,
                "body": {"ok": False, "reason": "trigger_not_met", "decision": decision},
            }

        msg = self.build_trigger_message(
            symbol,
            snapshot=snapshot,
            chip=chip,
            insider=insider,
            effective_3k=effective_3k,
        )
        return send_telegram_message(msg, chat_id=chat_id, token=TELEGRAM_BOT_TOKEN)


class WarrantReverseMonitor:
    """
    以「現股急拉 + 外盤大單」逆向監控權證熱度，持續維持免費版核心思路：
    不監控 20,000 檔權證，而是監控 400~500 檔現股，當現股爆量敲外盤與急拉時，反查對應權證。
    """

    def __init__(self, quota: int = WARRANT_POOL_QUOTA, group_size: int = 20):
        self.quota = quota
        self.group_size = group_size
        self.volume_history: Dict[str, List[Dict[str, float]]] = {}
        self._state_lock = Lock()
        self.last_pool_metadata: Dict[str, Dict[str, Any]] = {}
        self.latest_quotes: Dict[str, Dict[str, Any]] = {}
        self.baseline_pool_metadata: Dict[str, Dict[str, Any]] = {}

    def load_pool_snapshot(self) -> Dict[str, Dict[str, Any]]:
        """讀取最後一次成功的熱門池，供隔日盤前作為基準。"""
        try:
            with open(WARRANT_POOL_SNAPSHOT_FILE, "r", encoding="utf-8") as file:
                payload = json.load(file)
            stocks = payload.get("stocks", {})
            if not isinstance(stocks, dict):
                return {}
            return {
                sid: metadata
                for sid, metadata in stocks.items()
                if re.fullmatch(r"\d{4}", sid) and isinstance(metadata, dict)
            }
        except (OSError, ValueError, TypeError):
            return {}

    def save_pool_snapshot(self, stocks: Dict[str, Dict[str, Any]]) -> None:
        """保存成功熱門池，避免隔日盤前富邦榜為空時失去標的。"""
        serializable_stocks = {}
        for sid, metadata in stocks.items():
            item = dict(metadata)
            if item.get("call_put_ratio") == float("inf"):
                item["call_put_ratio"] = "Infinity"
            serializable_stocks[sid] = item
        payload = {
            "saved_at": get_taipei_now().isoformat(timespec="seconds"),
            "stocks": serializable_stocks,
        }
        with open(WARRANT_POOL_SNAPSHOT_FILE, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2, allow_nan=False)

    def fetch_official_previous_day_underlyings(
        self, excluded_symbols: set[str], limit: int
    ) -> Dict[str, Dict[str, Any]]:
        """彙總 TWSE/TPEX 前一交易日認購權證成交資料後補足標的。"""
        if limit <= 0:
            return {}
        try:
            listed_rows = request_get(
                "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                timeout=300,
            ).json()
            otc_rows = request_get(
                "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes",
                timeout=300,
            ).json()
            basic_rows = request_get(
                "https://openapi.twse.com.tw/v1/opendata/t187ap37_L",
                timeout=600,
            ).json()
            trade_rows = request_get(
                "https://openapi.twse.com.tw/v1/opendata/t187ap42_L",
                timeout=600,
            ).json()
            tpex_issue_rows = request_get(
                "https://www.tpex.org.tw/openapi/v1/tpex_warrant_issue",
                timeout=600,
            ).json()
            tpex_trade_rows = request_get(
                "https://www.tpex.org.tw/openapi/v1/tpex_warrant_daily_quts",
                timeout=600,
            ).json()
        except (requests.RequestException, ValueError, TypeError) as exc:
            print(f"[官方昨日權證池] 補足失敗: {exc}")
            return {}

        name_to_stock: Dict[str, Dict[str, Any]] = {}
        for row in listed_rows if isinstance(listed_rows, list) else []:
            sid = str(row.get("Code", "")).strip()
            name = _norm_text(row.get("Name", ""))
            if re.fullmatch(r"\d{4}", sid) and name:
                name_to_stock[name] = {
                    "sid": sid,
                    "name": str(row.get("Name", "")).strip(),
                    "price": row.get("ClosingPrice", "-"),
                }
        for row in otc_rows if isinstance(otc_rows, list) else []:
            sid = str(row.get("SecuritiesCompanyCode", "")).strip()
            name = _norm_text(row.get("CompanyName", ""))
            if re.fullmatch(r"\d{4}", sid) and name:
                name_to_stock[name] = {
                    "sid": sid,
                    "name": str(row.get("CompanyName", "")).strip(),
                    "price": row.get("Close", "-"),
                }

        warrant_to_stock: Dict[str, Dict[str, Any]] = {}
        for row in basic_rows if isinstance(basic_rows, list) else []:
            if "認購" not in str(row.get("權證類型", "")):
                continue
            warrant_code = str(row.get("權證代號", "")).strip()
            stock = name_to_stock.get(_norm_text(row.get("標的證券/指數", "")))
            if warrant_code and stock:
                warrant_to_stock[warrant_code] = stock

        stats: Dict[str, Dict[str, Any]] = {}

        def add_warrant_trade(
            sid: str,
            name: str,
            price: Any,
            volume: Any,
            amount: Any,
            market: str,
        ) -> None:
            if not re.fullmatch(r"\d{4}", sid) or sid in excluded_symbols:
                return
            trade_volume = _safe_cast(volume, int, 0)
            trade_amount = _safe_cast(amount, float, 0.0)
            if trade_volume <= 0 or trade_amount <= 0:
                return
            item = stats.setdefault(
                sid,
                {
                    "name": name or sid,
                    "price": str(price or "-"),
                    "call_volume": 0,
                    "put_volume": 0,
                    "call_put_ratio": float("inf"),
                    "official_turnover": 0.0,
                    "official_markets": set(),
                },
            )
            item["call_volume"] += trade_volume
            item["official_turnover"] += trade_amount
            item["official_markets"].add(market)

        twse_trade_rows = trade_rows if isinstance(trade_rows, list) else []
        twse_latest_date = max(
            (str(row.get("交易日期", "")) for row in twse_trade_rows),
            default="",
        )
        for row in twse_trade_rows:
            if str(row.get("交易日期", "")) != twse_latest_date:
                continue
            stock = warrant_to_stock.get(str(row.get("權證代號", "")).strip())
            if not stock:
                continue
            add_warrant_trade(
                stock["sid"],
                stock["name"],
                stock["price"],
                row.get("成交張數"),
                row.get("成交金額"),
                "TWSE",
            )

        tpex_call_codes = {
            str(row.get("Code", "")).strip()
            for row in tpex_issue_rows if isinstance(tpex_issue_rows, list)
            if isinstance(row, dict) and str(row.get("Type", "")).strip() == "認購"
        }
        tpex_rows = tpex_trade_rows if isinstance(tpex_trade_rows, list) else []
        tpex_latest_date = max(
            (str(row.get("Date", "")) for row in tpex_rows),
            default="",
        )
        for row in tpex_rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("Date", "")) != tpex_latest_date:
                continue
            warrant_code = str(row.get("Code", "")).strip()
            if warrant_code not in tpex_call_codes:
                continue
            add_warrant_trade(
                str(row.get("UnderlyingStockCode", "")).strip(),
                str(row.get("UnderlyingStock", "")).strip(),
                row.get("UnderlyingStockClosePrice", "-"),
                row.get("TradeVol."),
                row.get("TradeValue"),
                "TPEX",
            )

        for item in stats.values():
            item["official_markets"] = "+".join(sorted(item["official_markets"]))

        ranked = sorted(
            stats.items(),
            key=lambda item: (item[1]["official_turnover"], item[1]["call_volume"]),
            reverse=True,
        )[:limit]
        return dict(ranked)

    def fetch_hot_warrant_underlyings(self, quota: Optional[int] = None) -> List[str]:
        """
        參考 test_catchWarrant.py：從富邦權證成交量榜彙總認購/認售量，
        過濾到期日、價外幅度與認購認售比後，映射回前 quota 檔現股。
        """
        limit = quota or self.quota
        min_days_to_expiry = 30
        max_otm_percent = 30
        min_call_put_ratio = 1.5
        target_stocks: Dict[str, Dict[str, Any]] = {}

        try:
            for callput in ("C", "P"):
                page = 1
                total_pages = 1
                while page <= total_pages:
                    response = request_get(
                        FUBON_RANK_URL,
                        params={"rank": "sumvol_desc", "callput": callput, "page": page},
                        headers=FUBON_RANK_HEADERS,
                        timeout=20,
                    )
                    response.raise_for_status()
                    if page == 1:
                        page_match = re.search(r"totPage:'(\d+)'", response.text)
                        total_pages = int(page_match.group(1)) if page_match else 1

                    for record in re.findall(r"\{([^{}]+)\}", response.text):
                        fields: Dict[str, str] = {}
                        for field_name in ("ulcode", "ulsname", "idx_cp", "days", "iom", "sumvol"):
                            field_match = re.search(
                                rf"\b{field_name}:\s*(?:'([^']*)'|([^,}}]+))",
                                record,
                            )
                            if field_match:
                                fields[field_name] = (
                                    field_match.group(1)
                                    if field_match.group(1) is not None
                                    else field_match.group(2).strip()
                                )

                        stock_code = fields.get("ulcode", "")
                        if not re.fullmatch(r"\d{4}", stock_code):
                            continue
                        days = int(_safe_cast(fields.get("days"), float, 0))
                        moneyness = _safe_cast(fields.get("iom"), float, 0.0)
                        volume = int(_safe_cast(fields.get("sumvol"), float, 0))
                        if days < min_days_to_expiry or moneyness < -max_otm_percent:
                            continue

                        stock = target_stocks.setdefault(
                            stock_code,
                            {
                                "name": "".join(fields.get("ulsname", "").split()),
                                "price": fields.get("idx_cp", "-"),
                                "call_volume": 0,
                                "put_volume": 0,
                            },
                        )
                        stock["call_volume" if callput == "C" else "put_volume"] += volume
                    page += 1
        except (requests.RequestException, ValueError, TypeError) as exc:
            print(f"[富邦權證池] 取得失敗: {exc}")
            cached_pool = dict(self.baseline_pool_metadata or self.load_pool_snapshot())
            if len(cached_pool) < limit:
                cached_pool.update(
                    self.fetch_official_previous_day_underlyings(
                        set(cached_pool), limit - len(cached_pool)
                    )
                )
            self.baseline_pool_metadata = dict(list(cached_pool.items())[:limit])
            self.last_pool_metadata = dict(list(cached_pool.items())[:limit])
            if self.last_pool_metadata:
                self.save_pool_snapshot(self.last_pool_metadata)
            return list(self.last_pool_metadata)

        for stock_code in list(target_stocks):
            stock = target_stocks[stock_code]
            call_volume = stock["call_volume"]
            put_volume = stock["put_volume"]
            ratio = call_volume / put_volume if put_volume > 0 else float("inf")
            if call_volume == 0 or ratio < min_call_put_ratio:
                del target_stocks[stock_code]
                continue
            stock["call_put_ratio"] = ratio

        ranked = sorted(
            target_stocks.items(),
            key=lambda item: (item[1]["call_volume"], item[1]["put_volume"]),
            reverse=True,
        )
        live_pool = dict(ranked)
        if not self.baseline_pool_metadata:
            self.baseline_pool_metadata = self.load_pool_snapshot()
        if len(self.baseline_pool_metadata) < limit:
            official_pool = self.fetch_official_previous_day_underlyings(
                set(self.baseline_pool_metadata),
                limit - len(self.baseline_pool_metadata),
            )
            self.baseline_pool_metadata.update(official_pool)
            if official_pool:
                print(f"[官方昨日權證池] 補入 {len(official_pool)} 檔")

        baseline_ranked = sorted(
            self.baseline_pool_metadata.items(),
            key=lambda item: _safe_cast(item[1].get("call_volume"), int, 0),
            reverse=True,
        )[:limit]
        frozen_baseline = dict(baseline_ranked)
        self.baseline_pool_metadata = frozen_baseline
        merged_pool = dict(frozen_baseline)
        for stock_code, metadata in live_pool.items():
            merged_pool[stock_code] = metadata

        self.last_pool_metadata = merged_pool
        if live_pool:
            next_baseline = dict(
                sorted(
                    live_pool.items(),
                    key=lambda item: _safe_cast(item[1].get("call_volume"), int, 0),
                    reverse=True,
                )[:limit]
            )
            if len(next_baseline) < limit:
                for stock_code, metadata in frozen_baseline.items():
                    next_baseline.setdefault(stock_code, metadata)
                    if len(next_baseline) >= limit:
                        break
            self.save_pool_snapshot(next_baseline)
        return list(self.last_pool_metadata)

    def build_stock_groups(self, symbols: List[str]) -> List[List[str]]:
        groups = []
        for i in range(0, len(symbols), self.group_size):
            groups.append(symbols[i : i + self.group_size])
        return groups

    def _scan_group(self, group: List[str]) -> List[Dict[str, Any]]:
        """MIS 快照：每組 20 檔，針對 5 秒內成交量暴增與急拉判斷可能的避險訊號。"""
        if not group:
            return []

        valid_symbols = [sid for sid in group if re.fullmatch(r"\d{4}", sid)]
        ex_ch = "|".join(
            f"{exchange}_{sid}.tw"
            for sid in valid_symbols
            for exchange in ("tse", "otc")
        )
        if not ex_ch:
            return []

        try:
            res = request_get(
                f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}",
                timeout=3,
            )
            payload = res.json()
            rows = payload.get("msgArray", [])
        except Exception:
            return []

        triggered: List[Dict[str, Any]] = []
        for stock in rows:
            sid = str(stock.get("c", "")).strip()
            if not sid:
                continue
            current_price = _safe_cast(stock.get("z"), float, 0.0)
            total_vol = int(_safe_cast(stock.get("v"), float, 0.0))
            ask_values = str(stock.get("a", "")).split("_")
            ask_price_1 = _safe_cast(ask_values[0] if ask_values else None, float, 0.0)
            if current_price <= 0:
                continue
            observed_at = time.monotonic()
            with self._state_lock:
                self.latest_quotes[sid] = {
                    "name": str(stock.get("n", "")).strip(),
                    "current_price": current_price,
                    "total_volume": total_vol,
                    "trade_time": str(stock.get("t", "")).strip(),
                    "is_warrant_surge": False,
                    "surge_amount": 0.0,
                }
                history = self.volume_history.setdefault(sid, [])
                history.append({
                    "observed_at": observed_at,
                    "vol": float(total_vol),
                    "price": float(current_price),
                })
                cutoff = observed_at - MIS_ROLLING_WINDOW_SECONDS
                # 保留「60 秒前最近一筆」；不累積無限制的歷史快照。
                while len(history) > 1 and history[1]["observed_at"] <= cutoff:
                    history.pop(0)

                baseline = history[0]
                window_seconds = observed_at - baseline["observed_at"]
                # 網路延遲／暫停太久時，不以過舊快照誤判，直接重新暖機。
                if window_seconds > MIS_MAX_WINDOW_SECONDS:
                    history[:] = [history[-1]]
                    continue

                if window_seconds >= MIS_ROLLING_WINDOW_SECONDS:
                    baseline_vol = float(baseline["vol"])
                    baseline_price = float(baseline["price"])
                    diff_vol = total_vol - baseline_vol
                    diff_amount = diff_vol * current_price * 1000
                    if (
                        diff_vol > 0
                        and diff_amount >= MIS_MIN_SURGE_AMOUNT
                        and current_price >= baseline_price
                    ):
                        self.latest_quotes[sid]["is_warrant_surge"] = True
                        self.latest_quotes[sid]["surge_amount"] = diff_amount
                        triggered.append(
                            {
                                "sid": sid,
                                "name": stock.get("n", ""),
                                "current_price": current_price,
                                "diff_vol": diff_vol,
                                "diff_amount": diff_amount,
                                "window_seconds": window_seconds,
                                "ask_price_1": ask_price_1,
                                "total_vol": total_vol,
                            }
                        )
        return triggered

    def scan_mis_for_warrant_hedge(self, symbols: List[str]) -> List[Dict[str, Any]]:
        """整批掃描現股，找出符合外盤大單消耗 + 急拉的標的，供權證重點參考。"""
        self.latest_quotes = {}
        results: List[Dict[str, Any]] = []
        groups = self.build_stock_groups(symbols)
        if not groups:
            return results
        # 每組請求各自有 timeout/retry；並行後單組暫時失敗不會阻塞其他組。
        with ThreadPoolExecutor(max_workers=min(3, len(groups))) as executor:
            futures = [executor.submit(self._scan_group, group) for group in groups]
            for future in as_completed(futures):
                try:
                    results.extend(future.result())
                except Exception as exc:
                    print(f"[MIS] 群組快照失敗: {exc}", flush=True)
        results.sort(key=lambda item: item["diff_amount"], reverse=True)
        return results


class WarrantTelegramAlertRunner:
    """
    真正可用版：
    1) 產生 50 檔熱門現股池
    2) 用 MIS 逆向掃描現股急拉與大單消耗
    3) 反查對應權證熱點
    4) 合併技術指標 + 籌碼 + 內部買超
    5) 符合條件才直接發 Telegram 主動通知
    """

    def __init__(self, quota: int = WARRANT_POOL_QUOTA, group_size: int = 20, chat_id: Optional[str] = None):
        self.quota = quota
        self.group_size = group_size
        self.chat_id = chat_id or TELEGRAM_CHAT_ID
        self.monitor = WarrantReverseMonitor(quota=quota, group_size=group_size)
        self.engine = TechnicalSignalEngine(api_key=FUGLE_API_KEY)
        self.chip_layer = FundamentalChipDataLayer()
        self.warrant_pool_metadata: Dict[str, Dict[str, Any]] = {}
        self.sent_signals: set[str] = set()
        self.last_alert_at: Dict[str, datetime] = {}
        self.last_effective_3k: Dict[str, Dict[str, Any]] = {}
        self.intraday_volume_history_cache: Dict[str, List[Dict[str, Any]]] = {}
        self.insider_signal_cache: Dict[str, Dict[str, Any]] = {}
        self.insider_signal_cache_expires_at = 0.0
        self.tdcc_big_holder_cache: Dict[str, Dict[str, Any]] = {}
        self.tdcc_big_holder_cache_expires_at: Dict[str, float] = {}

    @staticmethod
    def _fallback_underlyings() -> List[str]:
        return [
            "2330", "2454", "2317", "3008", "2881", "2383", "2379", "2303", "2891", "6505",
            "4938", "3034", "2412", "2882", "3231", "2368", "2357", "2474", "3494", "2449",
            "3711", "3661", "3105", "3103", "2880", "2884", "3090", "2408", "2347", "2345",
        ]

    def build_hot_underlying_pool(self, custom_symbols: Optional[List[str]] = None) -> List[str]:
        if custom_symbols:
            return [str(symbol).strip() for symbol in custom_symbols if re.fullmatch(r"\d{4}", str(symbol).strip())]

        pool = self.monitor.fetch_hot_warrant_underlyings(self.quota)
        if not pool:
            return list(self.warrant_pool_metadata)

        previous_pool = self.warrant_pool_metadata
        current_pool = self.monitor.last_pool_metadata
        for symbol, stock in current_pool.items():
            previous_volume = int(previous_pool.get(symbol, {}).get("call_volume", 0))
            current_volume = int(stock.get("call_volume", 0))
            volume_change = current_volume - previous_volume
            growth_percent = volume_change / previous_volume * 100 if previous_volume > 0 else 0.0
            stock["warrant_volume_change"] = volume_change
            stock["warrant_volume_growth_percent"] = growth_percent
            stock["is_warrant_volume_accelerating"] = (
                previous_volume > 0
                and volume_change >= WARRANT_VOLUME_GROWTH_MINIMUM
                and growth_percent >= WARRANT_VOLUME_GROWTH_PERCENT
            )
        self.warrant_pool_metadata = current_pool
        return pool

    def build_startup_status_message(self, pool: Optional[List[str]] = None) -> str:
        """建立啟動LOG/測試通知，列出熱門池前五檔與現價。"""
        symbols = pool if pool is not None else self.build_hot_underlying_pool()
        top_symbols = symbols[:5]

        lines = [
            "【啟動測試】權證現股監控系統",
            f"啟動時間: {get_taipei_now():%Y-%m-%d %H:%M:%S}",
            f"監控池檔數: {len(symbols)}",
            "熱門池前五檔:",
        ]
        if not top_symbols:
            lines.append("  無法取得熱門權證池資料")
            return "\n".join(lines)

        for index, symbol in enumerate(top_symbols, start=1):
            info = self.warrant_pool_metadata.get(symbol, {})
            quote = self.monitor.latest_quotes.get(symbol, {})
            price = quote.get("current_price", "--")
            name = quote.get("name") or info.get("name", "--")
            lines.append(
                f"{index}. {symbol} {name}"
                f"｜價格 {price}"
            )
        return "\n".join(lines)

    def send_startup_test_notification(self, pool: Optional[List[str]] = None) -> Dict[str, Any]:
        """每次啟動發送一次池資料測試通知，不代表交易訊號。"""
        message = self.build_startup_status_message(pool)
        print(message)
        try:
            return send_telegram_message(message, chat_id=self.chat_id, token=TELEGRAM_BOT_TOKEN)
        except (requests.RequestException, ValueError) as exc:
            print(f"[啟動測試通知] 發送失敗: {exc}")
            return {"status_code": 0, "body": {"ok": False, "error": str(exc)}}

    def log_monitoring_status(self, pool: Optional[List[str]] = None) -> None:
        """輸出全池 MIS 最新成交價、急拉旗標與有效3K狀態。"""
        symbols = pool if pool is not None else list(self.warrant_pool_metadata)
        quotes = self.monitor.latest_quotes
        print(f"[監控LOG {get_taipei_now():%Y-%m-%d %H:%M:%S}] 池子 {len(symbols)} 檔", flush=True)
        print("股號     股名                 MIS現價     急拉    成交時間    3K突破價", flush=True)
        for symbol in symbols:
            info = self.warrant_pool_metadata.get(symbol, {})
            quote = quotes.get(symbol, {})
            current_price = quote.get("current_price", "--")
            effective_3k = self.last_effective_3k.get(symbol)
            surge_flag = "🚀" if quote.get("is_warrant_surge") else "--"
            trade_time = quote.get("trade_time") or "--"
            breakout_price = (
                f"{float(effective_3k['breakout_price']):.2f}"
                if effective_3k else "--"
            )
            print(
                f"{symbol:<8}"
                f"{str(quote.get('name') or info.get('name') or '--')[:18]:<20}"
                f"{str(current_price):>10}"
                f"{surge_flag:>8}"
                f"{str(trade_time):>12}"
                f"{breakout_price:>14}"
                , flush=True
            )

    def build_warrant_alert_message(
        self,
        stock_code: str,
        stock: Dict[str, Any],
        signal: Dict[str, Any],
        grade: str,
        is_warrant_surge: bool,
        snapshot: Optional[Dict[str, Any]] = None,
        alert_mode: str = "mis_confirmed",
    ) -> str:
        """建立權證量能＋有效3K的 Telegram 訊息。"""
        grade_badges = {"A": "🎯 A", "AA": "🔥 AA", "AAA": "🚀 AAA"}
        snapshot = snapshot or {}
        volume_ratio = float(snapshot.get("volume_ratio", signal.get("volume_ratio", 0.0)))
        daily_score = float(snapshot.get("daily_score", snapshot.get("score", 0.0)))
        intraday_score = float(snapshot.get("intraday_score", 0.0))
        trend = str(snapshot.get("trend", "N/A"))
        tier_level = int(snapshot.get("tier_level", 0))
        tier_trigger_reason = str(snapshot.get("trigger_reason", "")).strip()
        same_time_volume_available = bool(snapshot.get("same_time_volume_available", True))
        same_time_volume_flag = (
            same_time_volume_available
            and volume_ratio >= SAME_TIME_VOLUME_RATIO_THRESHOLD
        )
        surge_reason = "現股量能急增" if is_warrant_surge else "未偵測到現股量能急增"
        if alert_mode == "fast_3k":
            trigger_reason = (
                f"有效3K突破、第3K量能{float(signal['volume_ratio']):.2f}x、"
                f"現價站上5分K MA20（{float(signal['ma20']):.2f}）"
            )
            if tier_level >= 2 and tier_trigger_reason:
                trigger_reason = f"{tier_trigger_reason}；{trigger_reason}"
        else:
            trigger_reason = (
                f"量能{volume_ratio:.2f}x 、 日線分數{daily_score:.1f}、"
                f"{surge_reason}、{trend}"
            )
        message_lines = [
            "🚨 [訊號觸發]",
            f"🎯 *核心策略：* 🎫 [權證主力標的] 有效3K突破 {grade_badges[grade]}",
            f"🏷️ *通知分級：* Tier {tier_level}" if tier_level else "",
            "━━━━━━━━━━━━",
            f"📈 *標的：* [{stock_code} {stock['name']}](https://www.nstock.tw/stock_info?stock_id={stock_code})",
            f"💰 *現價：* `{float(stock['price']):.2f}`",
            f"🎯 *觸發原因：* {trigger_reason}",
            f"📐 *3K收盤／突破價：* `{float(signal['close']):.2f}` / `{float(signal['breakout_price']):.2f}`",
            f"📊 *第3K量能：* `{float(signal['volume']):,.0f}張`（5分K均量的 `{float(signal['volume_ratio']):.2f}x`）",
            f"🧮 *分數：* 日線 `{daily_score:.1f}` / 盤中 `{intraday_score:.1f}`",
            (
                f"📈 *5日同時段量比：* `{volume_ratio:.2f}x`\n"
                f"🏷️ *同時段量能旗標：* {'✅ 達標' if same_time_volume_flag else '⚪ 未達標'} "
                f"（門檻 `{SAME_TIME_VOLUME_RATIO_THRESHOLD:.1f}x`）"
                if same_time_volume_available
                else "📈 *5日同時段量比：* `N/A`\n🏷️ *同時段量能旗標：* 無歷史基準"
            ),
            f"🗓️ *昨日預估量比：* `{float(snapshot.get('estimated_volume_ratio', 0.0)):.2f}x`",
            f"🎫 *認購量增：* `{int(stock.get('warrant_volume_change', 0)):+,}` "
            f"(`{float(stock.get('warrant_volume_growth_percent', 0.0)):+.1f}%`)",
            "━━━━━━━━━━━━",
            f"⏰ {get_taipei_now():%H:%M:%S}",
        ]
        return "\n".join(message_lines)

    def refresh_monitoring_status(self, pool: Optional[List[str]] = None) -> None:
        """非盤中也刷新行情與3K狀態，但不執行交易訊號或Telegram通知。"""
        symbols = pool if pool is not None else list(self.warrant_pool_metadata)
        try:
            self.monitor.scan_mis_for_warrant_hedge(symbols)
        except Exception as exc:
            print(f"[監控LOG] MIS快照更新失敗: {exc}", flush=True)

        try:
            self.last_effective_3k = fetch_effective_3k_breakouts(symbols)
        except Exception as exc:
            print(f"[監控LOG] 5分K更新失敗: {exc}", flush=True)
            self.last_effective_3k = {}
        self.log_monitoring_status(symbols)

    def _fetch_real_chip_signal(
        self,
        symbol: str,
        insider: Optional[Dict[str, Dict[str, Any]]] = None,
        three_inst: Optional[Dict[str, Dict[str, Any]]] = None,
        margin: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """回傳指定現股的真實籌碼資料，不以急拉金額推估籌碼。"""
        try:
            insider = insider if insider is not None else FundamentalChipDataLayer.fetch_insider_buy_data(lookback_days=30)
            three_inst = three_inst if three_inst is not None else FundamentalChipDataLayer.fetch_three_institutional_buy(lookback_days=30)
            margin = margin if margin is not None else FundamentalChipDataLayer.fetch_margin_buy(lookback_days=30)
        except Exception:
            return {}

        symbol = str(symbol).strip()
        result = {
            "foreign": 0.0,
            "investment": 0.0,
            "dealer": 0.0,
            "big_holder": 0.0,
            "net_buy": 0.0,
            "insider_net_buy": 0.0,
            "insider_buy_count": 0,
            "insider_buy_streak": 0,
            "insider_names": [],
            "source": "",
        }

        insider_data = insider.get(symbol, {})
        institutional_data = three_inst.get(symbol, {})
        margin_data = margin.get(symbol, {})
        result["insider_net_buy"] = float(insider_data.get("net_buy", 0.0))
        result["insider_buy_count"] = int(insider_data.get("buy_count", 0))
        result["insider_buy_streak"] = int(insider_data.get("buy_streak", 0))
        result["insider_names"] = insider_data.get("buy_names", [])
        result["foreign"] = float(institutional_data.get("foreign", 0.0))
        result["investment"] = float(institutional_data.get("investment", 0.0))
        result["dealer"] = float(institutional_data.get("dealer", 0.0))
        result["net_buy"] = float(institutional_data.get("net_buy", 0.0))
        result["big_holder"] = float(margin_data.get("net_buy", 0.0))
        sources = []
        if insider_data.get("net_buy", 0.0) > 0:
            sources.append(f"內部人買超({len(insider_data.get('buy_names', []))}位)")
        if institutional_data.get("net_buy", 0.0) > 0:
            sources.append("三大法人")
        if margin_data.get("net_buy", 0.0) > 0:
            sources.append("融資")
        result["source"] = "+".join(sources)

        return result

    def _get_cached_insider_buy_data(self) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        if now >= self.insider_signal_cache_expires_at:
            self.insider_signal_cache = FundamentalChipDataLayer.fetch_insider_buy_data(
                lookback_days=30
            )
            self.insider_signal_cache_expires_at = now + INSIDER_SIGNAL_CACHE_SECONDS
        return self.insider_signal_cache

    def _get_cached_tdcc_big_holder_changes(
        self, symbols: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        now = time.monotonic()
        symbols = list(dict.fromkeys(str(symbol).strip() for symbol in symbols))
        expired_symbols = [
            symbol for symbol in symbols
            if now >= self.tdcc_big_holder_cache_expires_at.get(symbol, 0.0)
        ]
        if expired_symbols:
            fresh_data = FundamentalChipDataLayer.fetch_tdcc_big_holder_changes(expired_symbols)
            for symbol in expired_symbols:
                data = fresh_data.get(symbol, {"tdcc_available": False})
                self.tdcc_big_holder_cache[symbol] = data
                ttl = (
                    TDCC_SIGNAL_CACHE_SECONDS
                    if data.get("tdcc_available")
                    else TDCC_UNAVAILABLE_CACHE_SECONDS
                )
                self.tdcc_big_holder_cache_expires_at[symbol] = now + ttl
        return {
            symbol: self.tdcc_big_holder_cache.get(symbol, {"tdcc_available": False})
            for symbol in symbols
        }

    @staticmethod
    def _score_intraday_setup(
        snapshot: Dict[str, Any],
        effective_3k: Dict[str, Any],
        same_time_volume_flag: bool,
    ) -> Dict[str, Any]:
        """Return a descriptive confirmation score; it is not an alert gate."""
        current_price = float(snapshot.get("close", 0.0))
        k3_volume_ratio = float(effective_3k.get("volume_ratio", 0.0))
        components = {
            "effective_3k": 30,
            "above_5m_ma20": 25 if current_price > float(effective_3k["ma20"]) else 0,
            "holding_k3_close": 15 if current_price >= float(effective_3k["close"]) else 0,
            "k3_volume_strength": 15 if k3_volume_ratio >= 1.5 else 0,
            "same_time_volume_flag": 15 if same_time_volume_flag else 0,
        }
        return {"score": sum(components.values()), "components": components}

    def _safe_snapshot(self, symbol: str, hit: Dict[str, Any]) -> Dict[str, Any]:
        if symbol not in self.engine.cache:
            self.engine.fetch_historical_candles(symbol, timeframe="D", lookback_days=60)
        daily_df = self.engine.cache[symbol]
        if "date" in daily_df.columns:
            daily_dates = pd.to_datetime(daily_df["date"], utc=True).dt.tz_convert("Asia/Taipei").dt.date
            completed_daily_df = daily_df.loc[daily_dates < get_taipei_now().date()]
            if completed_daily_df.empty:
                raise ValueError(f"No completed daily candles available for {symbol}.")
            daily_df = completed_daily_df
        signal = dict(self.engine.build_signal_snapshot(symbol, daily_df))
        last_price = _safe_cast(hit.get("current_price"), float, 0.0)
        total_volume = _safe_cast(hit.get("total_vol"), float, 0.0)
        if last_price <= 0 or total_volume <= 0:
            raise ValueError(f"MIS 即時資料不完整: {symbol}")
        estimated_daily_volume = (
            total_volume * 1000 * TRADING_MINUTES_PER_DAY / get_market_elapsed_minutes()
        )
        previous_day_volume = float(signal.get("volume", 0.0))
        signal["daily_close"] = float(signal.get("daily_close", signal.get("close", 0.0)))
        signal["daily_score"] = float(signal.get("daily_score", signal.get("score", 0.0)))
        estimated_volume_ratio = (
            estimated_daily_volume / previous_day_volume if previous_day_volume > 0 else 0.0
        )
        signal.update({
            "name": str(hit.get("name") or self.monitor.latest_quotes.get(symbol, {}).get("name") or symbol).strip(),
            "close": last_price,
            "volume": total_volume,
            "previous_day_volume": previous_day_volume,
            "estimated_daily_volume": estimated_daily_volume,
            "estimated_volume_ratio": estimated_volume_ratio,
            "date": str(get_taipei_now()),
        })
        return signal

    def _get_same_time_volume_baseline(
        self,
        symbol: str,
        current_volume: float,
        now: Optional[datetime] = None,
    ) -> Optional[Dict[str, Any]]:
        """以近五個交易日同一盤中時間的累積 5 分 K 成交量中位數作為量比基準。"""
        current = now or get_taipei_now()
        history = self.intraday_volume_history_cache.get(symbol)
        if history is None:
            end_date = current.date() - timedelta(days=1)
            start_date = end_date - timedelta(days=21)
            try:
                response = request_get(
                    f"https://api.fugle.tw/marketdata/v1.0/stock/historical/candles/{symbol}",
                    headers={"X-API-KEY": FUGLE_API_KEY},
                    params={
                        "timeframe": str(KLINE_TIMEFRAME_MINUTES),
                        "from": start_date.isoformat(),
                        "to": end_date.isoformat(),
                        "fields": "volume",
                        "sort": "asc",
                    },
                    timeout=20,
                )
                payload = response.json()
                raw_bars = payload.get("data", payload.get("candles", []))
                history = list(raw_bars) if isinstance(raw_bars, list) else []
            except (requests.RequestException, ValueError, TypeError) as exc:
                print(f"[5日同時段量比] {symbol} 歷史量能取得失敗: {exc}")
                return None
            self.intraday_volume_history_cache[symbol] = history

        completed_cutoff = current - timedelta(
            minutes=current.minute % KLINE_TIMEFRAME_MINUTES,
            seconds=current.second,
            microseconds=current.microsecond,
        )
        daily_volumes: Dict[Any, float] = {}
        for raw_bar in history:
            try:
                bar_time = pd.to_datetime(raw_bar["date"], utc=True).tz_convert("Asia/Taipei")
                if bar_time.date() >= current.date() or bar_time.time() >= completed_cutoff.time():
                    continue
                daily_volumes[bar_time.date()] = daily_volumes.get(bar_time.date(), 0.0) + float(raw_bar["volume"])
            except (KeyError, TypeError, ValueError):
                continue

        recent_dates = sorted(daily_volumes, reverse=True)[:SAME_TIME_VOLUME_LOOKBACK_DAYS]
        if len(recent_dates) < SAME_TIME_VOLUME_LOOKBACK_DAYS:
            print(f"[5日同時段量比] {symbol} 歷史交易日不足，僅略過量能旗標")
            return None
        samples = [daily_volumes[trade_date] for trade_date in recent_dates]
        median_volume = float(np.median(samples))
        if median_volume <= 0:
            return None
        return {
            "median_volume": median_volume,
            "volume_ratio": float(current_volume) / median_volume,
            "sample_volumes": samples,
        }

    def run_cycle(self, custom_symbols: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """執行一輪現股逆向掃描並主動發送 Telegram，返回所有觸發訊號。優先使用真實的內部人 + 法人買超資料。"""
        cycle_started = time.perf_counter()
        self.last_effective_3k = {}
        pool = self.build_hot_underlying_pool(custom_symbols)
        mis_started = time.perf_counter()
        hits = self.monitor.scan_mis_for_warrant_hedge(pool)
        mis_elapsed = time.perf_counter() - mis_started
        if not hits:
            print(
                f"[掃描診斷] MIS命中=0/{len(pool)}; MIS={mis_elapsed:.2f}s; "
                f"總耗時={time.perf_counter() - cycle_started:.2f}s",
                flush=True,
            )
            return []

        symbols = [str(hit.get("sid", "")).strip() for hit in hits[:20]]
        volume_multiplier = (
            OPENING_KLINE_VOLUME_MULTIPLIER
            if is_opening_noise_period()
            else KLINE_VOLUME_MULTIPLIER
        )
        fugle_failures: List[str] = []
        kline_diagnostics: Dict[str, Dict[str, int]] = {}
        fugle_started = time.perf_counter()
        effective_3k_by_symbol = fetch_effective_3k_breakouts(
            symbols,
            volume_multiplier,
            failures=fugle_failures,
            diagnostics=kline_diagnostics,
        )
        fugle_elapsed = time.perf_counter() - fugle_started
        self.last_effective_3k = effective_3k_by_symbol
        kline_rejections: Dict[str, int] = {}
        for symbol_diagnostics in kline_diagnostics.values():
            for reason, count in symbol_diagnostics.items():
                kline_rejections[reason] = kline_rejections.get(reason, 0) + count
        chip_candidate_symbols = [
            str(hit.get("sid", "")).strip()
            for hit in hits[:20]
            if str(hit.get("sid", "")).strip() in effective_3k_by_symbol
            and float(hit.get("current_price", 0.0))
            > float(effective_3k_by_symbol[str(hit.get("sid", "")).strip()]["ma20"])
        ]
        insider_by_symbol = (
            self._get_cached_insider_buy_data() if chip_candidate_symbols else {}
        )
        tdcc_by_symbol = (
            self._get_cached_tdcc_big_holder_changes(chip_candidate_symbols)
            if chip_candidate_symbols else {}
        )

        alerts: List[Dict[str, Any]] = []
        rejected = {
            "no_3k": 0,
            "ma20": 0,
            "duplicate": 0,
            "cooldown": 0,
            "snapshot": 0,
            "score": 0,
            "telegram": 0,
        }
        volume_flags = {"passed": 0, "below_threshold": 0, "unavailable": 0}
        for hit in hits[:20]:
            symbol = str(hit.get("sid", "")).strip()
            if not symbol:
                continue

            effective_3k = effective_3k_by_symbol.get(symbol)
            if not effective_3k:
                rejected["no_3k"] += 1
                continue
            if float(hit.get("current_price", 0.0)) <= float(effective_3k["ma20"]):
                rejected["ma20"] += 1
                continue
            signal_key = f"{symbol}:{effective_3k['bar_time']}"
            if signal_key in self.sent_signals:
                rejected["duplicate"] += 1
                continue
            last_alert_at = self.last_alert_at.get(symbol)
            if (
                last_alert_at is not None
                and get_taipei_now() - last_alert_at < timedelta(minutes=TELEGRAM_ALERT_COOLDOWN_MINUTES)
            ):
                rejected["cooldown"] += 1
                continue

            try:
                snapshot = self._safe_snapshot(symbol, hit)
            except (requests.RequestException, ValueError, TypeError) as exc:
                print(f"[即時快照] {symbol} 取得失敗: {exc}")
                rejected["snapshot"] += 1
                continue
            same_time_baseline = self._get_same_time_volume_baseline(
                symbol,
                float(effective_3k["completed_day_volume"]),
            )
            snapshot["effective_3k"] = effective_3k
            snapshot["same_time_volume_available"] = same_time_baseline is not None
            snapshot["same_time_volume_median"] = (
                same_time_baseline["median_volume"] if same_time_baseline else None
            )
            snapshot["same_time_volume_ratio"] = (
                same_time_baseline["volume_ratio"] if same_time_baseline else None
            )
            same_time_volume_flag = bool(
                same_time_baseline
                and same_time_baseline["volume_ratio"] >= SAME_TIME_VOLUME_RATIO_THRESHOLD
            )
            snapshot["same_time_volume_flag"] = same_time_volume_flag
            snapshot["volume_ratio"] = (
                same_time_baseline["volume_ratio"] if same_time_baseline else 0.0
            )
            snapshot["effective_3k_confirmed"] = True
            intraday_score = self._score_intraday_setup(
                snapshot,
                effective_3k,
                same_time_volume_flag,
            )
            snapshot["intraday_score"] = intraday_score["score"]
            snapshot["intraday_score_components"] = intraday_score["components"]
            insider_signal = insider_by_symbol.get(symbol, {})
            tdcc_signal = tdcc_by_symbol.get(symbol, {"tdcc_available": False})
            decision = self.engine.evaluate_alert_triggers(
                symbol,
                snapshot=snapshot,
                chip=tdcc_signal,
                insider=insider_signal,
                effective_3k=effective_3k,
            )
            snapshot["tier_level"] = decision["tier_level"]
            snapshot["trigger_reason"] = decision["trigger_reason"]
            snapshot.update(tdcc_signal)
            same_time_ratio_text = (
                f"{snapshot['volume_ratio']:.2f}x"
                if decision["same_time_volume_available"]
                else "N/A"
            )
            tdcc_change = tdcc_signal.get("big_holder_change_400k_pp")
            tdcc_change_text = f"{float(tdcc_change):+.2f}pp" if tdcc_change is not None else "N/A"
            print(
                f"[候選評估] {symbol}: daily_score={decision['daily_score']:.1f}/60 "
                f"daily_bullish={decision['daily_bullish']} "
                f"intraday_score={decision['intraday_score']:.1f} "
                f"K3_volume={float(effective_3k.get('volume_ratio', 0.0)):.2f}x "
                f"same_time={same_time_ratio_text} "
                f"TDCC400={tdcc_change_text} "
                f"insider_streak={decision['insider']['buy_streak']} "
                f"tier={decision['tier_level']} send={decision['should_send']}",
                flush=True,
            )
            if not decision["same_time_volume_available"]:
                volume_flags["unavailable"] += 1
            else:
                volume_flags[
                    "passed" if decision["same_time_volume_flag"] else "below_threshold"
                ] += 1
            if not decision["should_send"]:
                if float(snapshot.get("score", 0.0)) < 60.0:
                    rejected["score"] += 1
                continue

            warrant_info = self.warrant_pool_metadata.get(symbol, {})
            is_aa_strength = (
                float(effective_3k.get("volume_ratio", 0.0)) >= AA_K3_VOLUME_RATIO_THRESHOLD
                and float(snapshot.get("volume_ratio", 0.0)) >= AA_SAME_TIME_VOLUME_RATIO_THRESHOLD
            )
            warrant_grade = "AA" if is_aa_strength else "A"
            alert_stock = {
                **warrant_info,
                "name": str(hit.get("name") or snapshot.get("name") or symbol).strip(),
                "price": float(hit["current_price"]),
            }
            message = self.build_warrant_alert_message(
                stock_code=symbol,
                stock=alert_stock,
                signal=effective_3k,
                grade=warrant_grade,
                is_warrant_surge=bool(
                    self.monitor.latest_quotes.get(symbol, {}).get("is_warrant_surge")
                ),
                snapshot=snapshot,
                alert_mode="fast_3k",
            )
            try:
                payload = send_telegram_message(message, chat_id=self.chat_id, token=TELEGRAM_BOT_TOKEN)
            except (requests.RequestException, ValueError) as exc:
                print(f"[Telegram] {symbol} 發送失敗: {exc}", flush=True)
                rejected["telegram"] += 1
                continue
            if payload.get("body", {}).get("ok"):
                self.sent_signals.add(signal_key)
                self.last_alert_at[symbol] = get_taipei_now()
            else:
                rejected["telegram"] += 1
            alerts.append({
                "symbol": symbol,
                "hit": hit,
                "signal_key": signal_key,
                "warrant_grade": warrant_grade,
                "warrant_volume_change": warrant_info.get("warrant_volume_change", 0),
                "warrant_volume_growth_percent": warrant_info.get("warrant_volume_growth_percent", 0.0),
                "chip_source": "+".join(
                    source for source, present in (
                        ("FinMind內部人", float(insider_signal.get("net_buy", 0.0)) > 0),
                        ("Supabase TDCC", bool(tdcc_signal.get("tdcc_available"))),
                    ) if present
                ),
                "real_chip": {
                    "insider": insider_signal,
                    "tdcc": tdcc_signal,
                },
                "decision": decision,
                "telegram": payload,
            })
        print(
            f"[掃描診斷] MIS命中={len(hits)}/{len(pool)}({mis_elapsed:.2f}s); "
            f"Fugle有效3K={len(effective_3k_by_symbol)}/{len(symbols)} "
            f"API失敗={len(fugle_failures)}({fugle_elapsed:.2f}s); "
            f"3K未通過={kline_rejections}; "
            f"略過={rejected}; 同時段量能旗標={volume_flags}; 通知={len(alerts)}; "
            f"總耗時={time.perf_counter() - cycle_started:.2f}s",
            flush=True,
        )
        if fugle_failures:
            print(f"[Fugle錯誤標的] {', '.join(fugle_failures)}", flush=True)
        return alerts


def example_usage():
    """示例：盤前載入 + 即時更新。"""
    engine = TechnicalSignalEngine(api_key=FUGLE_API_KEY)

    symbols = ["2330", "2317", "2454"]
    data = engine.preload_symbols(symbols, lookback_days=90)
    print("[盤前預算完成]", {k: list(v.columns) for k, v in data.items()})

    for symbol in symbols:
        snapshot = engine.build_signal_snapshot(symbol)
        print(json.dumps({
            "symbol": symbol,
            "score": snapshot["score"],
            "trend": snapshot["trend"],
            "rsi14": snapshot["rsi14"],
            "is_3k_breakout": snapshot["is_3k_breakout"],
            "price": snapshot["close"],
        }, ensure_ascii=False, indent=2))

    # 盤中增量更新：不重新抓歷史資料，只在記憶體更新價格
    engine.update_live_bar("2330", live_price=905.0, high=910.0, low=900.0, volume=15000)
    engine.update_live_bar("2330", live_price=912.0, high=915.0, low=908.0, volume=22000)
    print(json.dumps(engine.build_signal_snapshot("2330"), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    # 定時執行 loop：每 10 秒掃一次盤中現股急拉信號
    # 支援每天 09:00 ~ 13:30 盤中自動監控

    runner = WarrantTelegramAlertRunner(quota=WARRANT_POOL_QUOTA, group_size=20, chat_id=TELEGRAM_CHAT_ID)
    
    print("=" * 60)
    print("🚀 權證現股即時逆向監控啟動")
    print("=" * 60)
    print(f"📊 Telegram 通知地址: {runner.chat_id}")
    print(f"💰 FinMind Token: 已設置" if FINMIND_TOKEN else "⚠️ FinMind Token: 未設置")
    print(f"🔑 Fugle API: 已設置" if FUGLE_API_KEY else "⚠️ Fugle API: 未設置")
    print("=" * 60)
    print()

    try:
        pool = runner.build_hot_underlying_pool()
    except Exception as exc:
        print(f"[啟動] 熱門權證池取得失敗: {exc}", flush=True)
        pool = []
    try:
        runner.monitor.scan_mis_for_warrant_hedge(pool)
    except Exception as exc:
        print(f"[啟動] MIS快照取得失敗: {exc}", flush=True)
    try:
        runner.last_effective_3k = fetch_effective_3k_breakouts(pool)
    except Exception as exc:
        print(f"[啟動] 5分K取得失敗: {exc}", flush=True)
        runner.last_effective_3k = {}
    runner.log_monitoring_status(pool)
    try:
        startup_result = runner.send_startup_test_notification(pool)
    except Exception as exc:
        print(f"[啟動測試通知] 發送失敗: {exc}", flush=True)
        startup_result = {"body": {"ok": False}}
    print(f"[啟動測試通知] Telegram ok={startup_result.get('body', {}).get('ok', False)}")

    cycle_count = 0
    last_pool_refresh = time.time()
    last_off_market_refresh = time.monotonic()
    last_status_log = time.monotonic()
    monitor_stop_at = get_monitor_stop_at()
    last_wait_log = 0.0
    print(f"[監控狀態] 已啟動，預計停止時間: {monitor_stop_at:%Y-%m-%d %H:%M:%S}")
    
    try:
        while True:
            cycle_started_monotonic = time.monotonic()
            cycle_count += 1
            now = get_taipei_now()

            if now >= monitor_stop_at:
                print(f"\n⏰ [{now:%Y-%m-%d %H:%M:%S}] 已到監控停止時間，監控停止")
                break

            if not is_market_hours(now):
                print(
                    f"\n⏳ [{now:%Y-%m-%d %H:%M:%S}] 監控持續運作，等待盤中"
                    f" (掃描時段: 09:00-13:30，停止: {monitor_stop_at:%H:%M:%S})",
                    flush=True,
                )
                if time.monotonic() - last_off_market_refresh >= OFF_MARKET_REFRESH_INTERVAL_SECONDS:
                    runner.refresh_monitoring_status(pool)
                    last_off_market_refresh = time.monotonic()
                time.sleep(10)
                continue

            print(f"\n🔄 [週期 #{cycle_count}] {now:%Y-%m-%d %H:%M:%S}")
            
            # 每 5 分鐘刷新一次現股池（防止市場變化導致池子過舊）
            if time.time() - last_pool_refresh > 300:
                print("  📊 刷新熱門現股池...")
                pool_refresh_started = time.perf_counter()
                pool = runner.build_hot_underlying_pool()
                last_pool_refresh = time.time()
                print(
                    f"  ✅ 現股池更新: {len(pool)} 檔 {pool[:5]}... "
                    f"耗時={time.perf_counter() - pool_refresh_started:.2f}s",
                    flush=True,
                )
            
            if pool is None:
                pool = runner.build_hot_underlying_pool()
            
            # 執行一輪 MIS 逆向掃描
            try:
                alerts = runner.run_cycle(pool)
                if alerts:
                    print(f"  🎯 命中 {len(alerts)} 筆觸發信號!")
                    for alert in alerts:
                        sid = alert.get("symbol", "?")
                        chip_src = alert.get("chip_source", "未知")
                        tier = alert["decision"].get("tier_level", 0)
                        print(f"     - {sid} (Tier {tier}, 籌碼源: {chip_src})")
                else:
                    print("  ❌ 無符合條件的觸發信號")
            except Exception as e:
                print(f"  ⚠️  掃描異常: {e}")
            finally:
                if time.monotonic() - last_status_log >= MONITOR_STATUS_LOG_INTERVAL_SECONDS:
                    runner.log_monitoring_status(pool)
                    last_status_log = time.monotonic()
            
            # 固定掃描起始間隔，避免每輪處理時間再額外累加 10 秒。
            remaining_sleep = max(
                0.0,
                MONITOR_SCAN_INTERVAL_SECONDS - (time.monotonic() - cycle_started_monotonic),
            )
            print(f"  ⏳ 等待 {remaining_sleep:.1f} 秒...")
            if remaining_sleep > 0:
                time.sleep(remaining_sleep)
    
    except KeyboardInterrupt:
        print("\n\n📍 使用者停止監控")
    except Exception as e:
        print(f"\n❌ 致命錯誤: {e}")
        import traceback
        traceback.print_exc()
    finally:
        print("=" * 60)
        print("✅ 監控已停止")
        print("=" * 60)

