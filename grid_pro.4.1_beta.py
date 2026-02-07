# =========================================
# VERSION: grid_pro4_STABLE               =
# STATUS: LOCKED (DO NOT EDIT ON MAINNET) =
# DATE: 2026-01-29                        =
# =========================================
#!/usr/bin/env python3
import os
import sys
import time
import json
import math
import pandas as pd
from dc.commands.risk import equity
import numpy as np
from dataclasses import dataclass
from datetime import datetime, timezone, date, timedelta, time as dtime
from typing import Optional, Dict, Any, Tuple, List
import ccxt
import logging

from discord_notifier import send_discord

# =========================
# LOGGING
# =========================

LOG_LEVEL = os.getenv("GRIDBOT_LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("cuncibot.grid")
logger.info("STARTED | CUNCIBOT GRID | VERSION v4.0 | grid_pro4_STABLE")

# =========================
# KONFIG
# =========================

CFG: Dict[str, Any] = {
    "exchange": {
        "testnet": False,
        "recv_window": 20000,
        "defaultType": "linear",
        "leverage": 7,
        "marginMode": "isolated",
    },
    "market": {
        "symbol": "SOL/USDT:USDT",
        "timeframe": "30m",
        "ohlcv_limit": 300,
        "poll_seconds": 10,
        "min_order_usdt": 5,
        "max_backoff_sec": 60,
    },
    "grid": {
        "lookback_bars": 48,
        "atr_period": 14,
        "atr_buffer": 0.8,
        "max_grids": 17,
        "min_step_pct": 0.0025,
        "order_count_cap": 28,
        "post_only": False,
        "refill_ratio": 0.5,
        "min_atr_pct": 0.0025,
    },
    "regime": {
        "adx_period": 14,
        "adx_on": 32.0,
        "adx_off": 24.0,
    },
    "risk": {
        "equity_usdt_assumed": 80.0,
        "use_balance_fetch": True,
        "max_net_pos_equity_ratio": 0.5,  # (most nem használod aktívan; logika marad)
        "range_break_buffer_pct": 0.006,  # (most nem használod aktívan; logika marad)
        "daily_dd_pct": 0.05,
        "grid_equity_ratio": 0.85,  # korábban hardcode volt; most CFG-ből
        "sl_streak_max": 3,
        "sl_streak_pause_min": 60,
    },
    "adx": {
        "cooldown_sec": 60,
        "period": 14,
        "threshold": 25,
        "sideways_level": 20,
        "trend_level": 25,
    },
    "trailing": {"distance_pct": 0.01},
    "logging": {
        "jsonl_path": "grid_bot_log.jsonl",
    },
    "api": {
        # Javaslat: env-ből olvasd. Példa:
        # export BYBIT_API_KEY="..."
        # export BYBIT_API_SECRET="..."
        "apiKey": os.getenv("BYBIT_API_KEY", ""),
        "secret": os.getenv("BYBIT_API_SECRET", ""),
    },
}


# =========================
# SEGÉDEK
# =========================


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_today() -> date:
    return utc_now().date()


def safe_float(x, default: Optional[float] = None) -> Optional[float]:
    try:
        if x is None:
            return default
        return float(x)
    except Exception:
        return default


def handle_sl_streak(pnl_pct: float, current_streak: int) -> tuple[int, float]:
    """Visszaadja az új streak számot és a pause időpontját (ha kell)."""
    if pnl_pct >= -0.001:
        return 0, 0.0  # Profitnál nullázunk

    new_streak = current_streak + 1
    pause_ts = 0.0

    if new_streak >= int(CFG["risk"].get("sl_streak_max", 3)):
        pause_min = int(CFG["risk"].get("sl_streak_pause_min", 30))
        pause_ts = time.time() + (pause_min * 60)
        logger.warning(f"SL STREAK LIMIT ELÉRVE ({new_streak}) -> Pause: {pause_min}m")

    return new_streak, pause_ts


def log_jsonl(path: str, obj: Dict[str, Any]) -> None:
    payload = dict(obj)
    payload["ts_utc"] = utc_now().isoformat()
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception as e:
        # logging nem dőlhet el a bot miatt
        try:
            sys.stderr.write(f"log_jsonl error: {e}\n")
        except Exception:
            pass


def clamp_int(x: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, x))


def _pos_contracts(p: Optional[Dict[str, Any]]) -> float:
    """Robusztus pozíció-méret kinyerés (ccxt/Bybit mező-eltérések miatt)."""
    if not p:
        return 0.0
    for k in ("contracts", "contractSize", "size", "positionAmt"):
        v = p.get(k)
        fv = safe_float(v, default=None)
        if fv is not None and fv != 0:
            return float(fv)
    info = p.get("info") or {}
    for k in ("size", "positionAmt", "qty"):
        fv = safe_float(info.get(k), default=None)
        if fv is not None and fv != 0:
            return float(fv)
    return 0.0


def get_position(ex: ccxt.Exchange, symbol: str) -> Optional[Dict[str, Any]]:
    """Pozíció lekérdezése adott szimbólumra, tőzsde-független formátumkezeléssel."""

    def normalize(s: str) -> str:
        """Eltávolítja a szükségtelen karaktereket az összehasonlításhoz."""
        return s.replace("/", "").replace(":USDT", "").upper()

    try:
        positions = ex.fetch_positions([symbol])
        target_normalized = normalize(symbol)

        for p in positions:
            # Megpróbáljuk kinyerni a szimbólumot több helyről is
            raw_symbol = p.get("symbol") or p.get("info", {}).get("symbol")

            if not raw_symbol:
                continue

            # Összehasonlítás a tisztított formátumok alapján
            if normalize(raw_symbol) == target_normalized:
                return p

    except Exception:
        # A logger.exception automatikusan hozzáadja a hiba részleteit (traceback)
        logger.exception("Hiba a pozíció lekérdezésekor (%s)", symbol)

    return None


def place_reduce_only_conditional_market(
    ex: ccxt.Exchange,
    symbol: str,
    side: str,
    amount: float,
    trigger_price: float,
) -> Optional[Dict[str, Any]]:
    """Bybit V5 'conditional market' reduce-only order (védelmi SL jelleggel).

    Bybit V5-ben a trigger paraméterekhez a triggerPrice + triggerDirection páros használatos.
    CCXT-ben a stopPrice -> triggerPrice változás is releváns.
    """
    if amount <= 0 or trigger_price <= 0:
        logger.error(
            "Invalid SL params: amount=%s trigger_price=%s",
            amount,
            trigger_price,
        )
        return None
    try:
        # triggerDirection: 1 = rises to triggerPrice, 2 = falls to triggerPrice
        # Long SL: SELL trigger on FALL (2). Short SL: BUY trigger on RISE (1).
        td = 2 if side.lower() == "sell" else 1

        params = {
            "category": "linear",
            "reduceOnly": True,
            "orderFilter": "StopOrder",
            "triggerPrice": float(trigger_price),
            "triggerDirection": int(td),
            # Bybit gyakran igényli a triggerBy mezőt; ha nem kell, ignorálja
            "triggerBy": "MarkPrice",
        }

        return ex.create_order(
            symbol=symbol,
            type="market",
            side=side,
            amount=float(amount),
            price=None,
            params=params,
        )
    except Exception:
        logger.exception(
            f"Hiba a conditional reduce-only market ordernél ({side} @ {trigger_price})"
        )
        return None


def check_existing_stop_loss(ex, symbol) -> bool:
    """
    Precízen ellenőrzi, hogy van-e aktív Stop Loss (reduce-only kondicionális order).
    """
    try:
        # A 'linear' kategória a Bybit/OKX-nél fontos, más tőzsdéknél figyelmen kívül hagyják
        orders = ex.fetch_open_orders(symbol, params={"category": "linear"}) or []

        for o in orders:
            # 1. SZŰRÉS: Csak a kondicionális (stop/trigger) orderek érdekelnek minket
            # A CCXT egységesített mezői: 'triggerPrice' vagy 'stopPrice'
            trigger_price = o.get("triggerPrice") or o.get("stopPrice")

            # 2. SZŰRÉS: Csak a Reduce-Only (vagy Close-On-Trigger) típus
            # Megnézzük a gyári mezőt, majd az 'info' alatti nyers tőzsdei választ is
            info = o.get("info", {})
            side = o.get("side") or info.get("side") or "".lower()
            is_reduce_only = (
                o.get("reduceOnly") is True
                or str(info.get("reduceOnly")).lower() == "true"
                or info.get("closeOnTrigger") is True
            )

            # Ha mindkét feltétel teljesül, megvan az SL
            if trigger_price and is_reduce_only:
                logger.info(
                    "[CHECK_SL] Talált SL | symbol=%s | side=%s | trigger=%s",
                    symbol,
                    side or "UNKNOWN",
                    trigger_price,
                )
                # Opcionális: ellenőrizheted, hogy az order státusza 'open' vagy 'untriggered'
                return True

    except Exception:
        logger.exception(f"[CHECK_SL] Hiba a lekérés során (%s)", symbol)
        # Hiba esetén False-al térünk vissza, hogy a startup_reconcile
        # inkább tegyen be egy új SL-t, mintsem védelem nélkül hagyja a pozíciót.

    return False


def calc_position_size_atr(
    equity: float,
    risk_pct: float,
    atr: float,
    price: float,
    atr_mult: float = 1.5,
    min_usdt: float = 5.0,
) -> float:
    """
    ATR-alapú pozícióméret:
    - equity: aktuális tőke
    - risk_pct: kockáztatott arány (pl. 0.01 = 1%)
    - atr: aktuális ATR
    - price: aktuális ár
    """

    if atr <= 0 or price <= 0 or equity <= 0:
        return 0.0

    risk_usdt = equity * risk_pct
    stop_dist = atr * atr_mult

    qty = risk_usdt / stop_dist
    notional = qty * price

    if notional < min_usdt:
        qty = min_usdt / price

    return qty


# =========================
# INDICATOROK (Explicit logika)
# =========================


def calculate_atr(df: pd.DataFrame, period: int) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close = df["close"]

    prev_close = close.shift(1)

    # Kiszámoljuk a három lehetséges távolságot
    tr_raw = high - low
    tr_h_pc = (high - prev_close).abs()
    tr_l_pc = (low - prev_close).abs()

    # Explicit módon választjuk ki a maximumot
    tr = pd.concat([tr_raw, tr_h_pc, tr_l_pc], axis=1).max(axis=1)

    return tr.rolling(period).mean()


def calculate_adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    close = df["close"]

    # 1. DM (Directional Movement) explicit meghatározása
    diff_high = high.diff()
    diff_low = low.diff() * -1

    # Explicit feltételrendszer np.where használatával (vektorizált döntés)
    plus_dm = np.where((diff_high > diff_low) & (diff_high > 0), diff_high, 0.0)
    minus_dm = np.where((diff_low > diff_high) & (diff_low > 0), diff_low, 0.0)

    # 2. TR (True Range)
    tr = pd.concat(
        [high - low, (high - close.shift(1)).abs(), (low - close.shift(1)).abs()],
        axis=1,
    ).max(axis=1)

    # 3. Wilder-féle simítás (RMA)
    atr_wilder = tr.ewm(alpha=1 / period, adjust=False).mean()
    plus_di_smooth = pd.Series(plus_dm).ewm(alpha=1 / period, adjust=False).mean()
    minus_di_smooth = pd.Series(minus_dm).ewm(alpha=1 / period, adjust=False).mean()

    # 4. DI értékek
    plus_di = 100 * (plus_di_smooth / atr_wilder)
    minus_di = 100 * (minus_di_smooth / atr_wilder)

    # 5. DX és ADX (Explicit nullával való osztás elleni védelem)
    denom = (plus_di + minus_di).replace(0, 1)
    dx = 100 * (abs(plus_di - minus_di) / denom)
    adx = dx.ewm(alpha=1 / period, adjust=False).mean()

    return adx


def check_liquidation_safety(
    ex,
    symbol: str,
    mark: float,
    threshold_pct: float = 0.05,
    pos: Optional[Dict] = None,
) -> bool:
    """Explicit ellenőrzés a likvidációs kockázatra."""
    try:
        p = pos if pos is not None else get_position(ex, symbol)
        if not p:
            return False

        raw_contracts = _pos_contracts(p)
        contracts = float(raw_contracts) if raw_contracts is not None else 0.0
        if contracts == 0:
            return False

        liq_price = safe_float(p.get("liquidationPrice"))
        if liq_price is None or liq_price <= 0:
            return False

        # Itt definiáljuk a 'side'-ot a függvényen belül
        side = str(p.get("side") or p.get("info", {}).get("side", "")).lower()

        if side in ("long", "buy"):
            dist = (mark - liq_price) / mark
        elif side in ("short", "sell"):
            dist = (liq_price - mark) / mark
        else:
            dist = abs(mark - liq_price) / mark

        if dist < 0:
            logger.warning(
                f"VÉSZHELYZET: Az ár átlépte a likvidációs szintet! {symbol}"
            )
            return True

        if dist < threshold_pct:
            # Itt a 'side' változót használjuk, ami már létezik
            log_jsonl(
                CFG["logging"]["jsonl_path"],
                {
                    "event": "LIQUIDATION_RISK",
                    "symbol": symbol,
                    "side": side.upper(),
                    "dist_pct": round(dist * 100, 3),
                },
            )
            send_discord(
                title="VÉSZHELYZET",
                description=(
                    f":warning: **VÉSZHELYZET** :warning:\n"
                    f"Szimbólum: `{symbol}`\n"
                    f"Oldal: `{side.upper()}`\n"
                    f"Távolság likvidációtól: `{round(dist * 100, 3)}%`"
                ),
                color=0xFF0000,
            )

            return True

        return False

    except Exception:
        logger.exception(f"Hiba a likvidáció ellenőrzése során: {symbol}")
        return False


def place_fixed_trend_stop_loss(ex, symbol: str, df):
    """
    Trend esetén ATR alapú STOP LOSS elhelyezése.
    """
    try:
        # ❗ DUPLIKÁCIÓ VÉDELEM
        if check_existing_stop_loss(ex, symbol):
            logger.info("TREND SL már létezik, kihagyva")
            return

        positions = ex.fetch_positions([symbol])

        for p in positions:
            contracts = safe_float(_pos_contracts(p), 0.0)
            if contracts == 0:
                continue

            entry = safe_float(p.get("entryPrice"))
            if not entry or entry <= 0:
                continue

            side_raw = (p.get("side") or "").lower()
            is_long = side_raw in ("long", "buy") or contracts > 0

            atr_series = calculate_atr(df, int(CFG["grid"]["atr_period"]))
            if atr_series is None or len(atr_series) < 2:
                continue

            atr = safe_float(atr_series.iloc[-2])
            if not atr or atr <= 0:
                continue

            atr_mult = 1.5

            if is_long:
                order_side = "sell"
                stop_price = entry - (atr_mult * atr)
                trigger_dir = 2
            else:
                order_side = "buy"
                stop_price = entry + (atr_mult * atr)
                trigger_dir = 1

            amount = abs(contracts)
            mark = safe_float(p.get("markPrice")) or entry

            if is_long and stop_price >= mark:
                stop_price = mark * 0.995
            if not is_long and stop_price <= mark:
                stop_price = mark * 1.005

            stop_price = float(ex.price_to_precision(symbol, stop_price))
            amount = float(ex.amount_to_precision(symbol, amount))

            logger.warning(
                f"TREND ATR SL | {symbol} | side={'LONG' if is_long else 'SHORT'} | stop={stop_price}"
            )

            ex.create_order(
                symbol=symbol,
                type="market",
                side=order_side,
                amount=amount,
                price=None,
                params={
                    "category": "linear",
                    "reduceOnly": True,
                    "orderFilter": "StopOrder",
                    "triggerPrice": stop_price,
                    "triggerDirection": trigger_dir,
                    "triggerBy": "MarkPrice",
                },
            )

            stop_pct = abs(stop_price - entry) / entry

            log_jsonl(
                CFG["logging"]["jsonl_path"],
                {
                    "event": "TREND_STOP_LOSS_PLACED",
                    "symbol": symbol,
                    "side": "LONG" if is_long else "SHORT",
                    # --- KOMPATIBILITÁS ---
                    "entry": round(float(entry), 6),
                    "stop_price": round(float(stop_price), 6),
                    "stop_pct": round(float(stop_pct * 100), 2),
                    "mark": round(float(mark), 6),
                    # --- ÚJ / ATR INFO ---
                    "atr": round(float(atr), 6),
                    "atr_mult": atr_mult,
                    "model": "ATR_TREND_STOP",
                    "ts_utc": utc_now().isoformat(),
                },
            )
            send_discord(
                title="TREND STOP LOSS ELHELYEZVE",
                description=(
                    f":warning: **TREND STOP LOSS ELHELYEZVE** :warning:\n"
                    f"Szimbólum: `{symbol}`\n"
                    f"Oldal: `{'LONG' if is_long else 'SHORT'}`\n"
                    f"Belépési ár: `{round(float(entry), 6)}`\n"
                    f"Stop ár: `{round(float(stop_price), 6)}`\n"
                    f"Stop távolság: `{round(float(stop_pct * 100), 2)}%`\n"
                    f"ATR: `{round(float(atr), 6)}` (x{atr_mult})",
                ),
                color=0xFFA500,
            )

    except Exception:
        logger.exception("Hiba trend stop loss elhelyezésekor")


# =========================
# EXCHANGE WRAPPER (Explicit döntésekkel és API jelzésekkel)
# =========================


def make_exchange(cfg: Dict[str, Any]) -> ccxt.Exchange:
    """Exchange példányosítása és inicializálása."""
    api_key = cfg["api"]["apiKey"]
    secret = cfg["api"]["secret"]

    # Explicit ellenőrzés a kulcsok meglétére
    if not api_key:
        logger.critical("Hiányzó API kulcs (apiKey)!")
        raise RuntimeError("Hiányzó API kulcs. Ellenőrizd a környezeti változókat.")

    if not secret:
        logger.critical("Hiányzó API secret!")
        raise RuntimeError("Hiányzó API secret. Ellenőrizd a környezeti változókat.")

    ex_config = {
        "apiKey": api_key,
        "secret": secret,
        "enableRateLimit": True,
        "options": {
            "defaultType": cfg["exchange"]["defaultType"],
            "recvWindow": cfg["exchange"]["recv_window"],
        },
    }

    ex = ccxt.bybit(ex_config)

    # Explicit döntés a Sandbox/Testnet módról
    if cfg["exchange"]["testnet"] is True:
        logger.info("Sandbox mód (Testnet) aktiválva.")
        ex.set_sandbox_mode(True)
    else:
        logger.info("ÉLŐ (Mainnet) mód aktiválva.")

    # --- API HÍVÁS JELZÉSE ---
    # load_markets: Letölti a tőzsdei metaadatokat (precízió, szimbólumok)
    logger.info("Piacok betöltése az exchange-ről...")
    ex.load_markets()

    return ex


def set_leverage_margin(ex: ccxt.Exchange, symbol: str, lev: int, mode: str) -> None:
    """Tőkeáttét és margó mód explicit beállítása."""

    # --- API HÍVÁS JELZÉSE (Leverage) ---
    try:
        ex.set_leverage(lev, symbol)
        logger.info(f"Tőkeáttét beállítva: {lev}x ({symbol})")
    except Exception as e:
        logger.warning(
            f"Nem sikerült a tőkeáttétet beállítani (lehet, hogy már ennyi): {e}"
        )

    # --- API HÍVÁS JELZÉSE (Margin Mode) ---
    try:
        ex.set_margin_mode(mode, symbol)
        logger.info(f"Margó mód beállítva: {mode} ({symbol})")
    except Exception as e:
        logger.warning(
            f"Nem sikerült a margó módot beállítani (lehet, hogy már ezen van): {e}"
        )


logger = logging.getLogger(__name__)


def fetch_ohlcv_df(
    ex: ccxt.Exchange,
    symbol: str,
    timeframe: str,
    limit: int,
    retries: int = 3,
    delay: int = 30,
    cache: Optional[dict] = None,
) -> Optional[pd.DataFrame]:
    """
    Stabil, hibatűrő OHLCV lekérő.
    - Retry + delay
    - CCXT hibák kezelése
    - Cikluson belüli cache (NEM globális!)
    """

    cache_key = (symbol, timeframe, limit)
    if cache is not None and cache_key in cache:
        return cache[cache_key]

    for attempt in range(1, retries + 1):
        try:
            bars = ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)

            if not bars:
                logger.warning(
                    "[%s/%s] Üres OHLCV válasz: %s",
                    attempt,
                    retries,
                    symbol,
                )
                return None

            df = pd.DataFrame(
                bars,
                columns=["ts", "open", "high", "low", "close", "volume"],
            )

            df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
            df.set_index("ts", inplace=True)

            # Csak a numerikus oszlopok!
            num_cols = ["open", "high", "low", "close", "volume"]
            df[num_cols] = df[num_cols].astype(float)

            if cache is not None:
                cache[cache_key] = df

            return df

        except (ccxt.NetworkError, ccxt.RateLimitExceeded) as e:
            wait_time = delay
            logger.warning(
                "[%s/%s] OHLCV hiba (%s): %s → várakozás %ss",
                attempt,
                retries,
                symbol,
                e,
                wait_time,
            )
            if attempt < retries:
                time.sleep(wait_time)
            else:
                logger.error("OHLCV retry limit elérve (%s)", symbol)

        except Exception:
            logger.exception("Kritikus OHLCV hiba (%s)", symbol)
            break

    return None


def get_balance_usdt(ex: ccxt.Exchange) -> float:
    """Aktuális USDT egyenleg lekérdezése."""
    try:
        # --- API HÍVÁS JELZÉSE ---
        bal = ex.fetch_balance()

        # Explicit navigáció a Bybit-specifikus adatszerkezetben
        usdt_data = bal.get("USDT", {})
        total_balance = usdt_data.get("total", 0.0)

        return float(total_balance)
    except Exception:
        logger.exception(f"Hiba az egyenleg lekérdezésekor.")
        return 0.0


def cancel_all_orders(ex: ccxt.Exchange, symbol: str) -> None:
    """Összes nyitott order törlése az adott szimbólumon."""
    try:
        logger.info(f"Összes nyitott order törlése: {symbol}")
        # --- API HÍVÁS JELZÉSE ---
        ex.cancel_all_orders(symbol, params={"category": "linear"})
    except Exception:
        logger.exception(f"Hiba az orderek törlésekor ({symbol}).")


def place_limit(
    ex: ccxt.Exchange,
    symbol: str,
    side: str,
    price: float,
    amount: float,
    post_only: bool,
):
    """Limit order elhelyezése explicit paraméterezéssel."""

    params = {
        "category": "linear",
        "reduceOnly": False,
        "timeInForce": "GTC",
    }

    # Explicit döntés a Post-Only módosítóról
    if post_only is True:
        params["postOnly"] = True
        params["timeInForce"] = "PostOnly"
        logger.debug(f"Post-Only mód aktiválva az orderhez ({side})")
    else:
        logger.debug(f"Normál GTC Limit order ({side})")

    try:
        # --- API HÍVÁS JELZÉSE ---
        order = ex.create_order(
            symbol=symbol,
            type="limit",
            side=side,
            amount=float(amount),
            price=float(price),
            params=params,
        )
        return order
    except Exception:
        logger.exception(f"Hiba a limit order elhelyezésekor ({side} @ {price}).")
        return None


# =========================
# STATE (Explicit állapotkezelés)
# =========================


@dataclass
class GridState:
    active: bool = False
    bottom: Optional[float] = None
    top: Optional[float] = None
    step: Optional[float] = None
    grids: int = 0
    started_ts: float = 0.0

    def reset(self) -> None:
        """Explicit állapot törlés."""
        logger.info("GridState alaphelyzetbe állítása.")
        self.active = False
        self.bottom = None
        self.top = None
        self.step = None
        self.grids = 0

    def is_valid(self) -> bool:
        """
        Explicit validációs folyamat.
        Minden hibás állapotnál külön döntés és logolás születik.
        """
        if self.active is False:
            logger.debug("GridState érvénytelen: az állapot nem aktív.")
            return False

        # Mezõk meglétének ellenőrzése
        if self.bottom is None:
            logger.warning("GridState érvénytelen: hiányzó 'bottom' érték.")
            return False
        if self.top is None:
            logger.warning("GridState érvénytelen: hiányzó 'top' érték.")
            return False
        if self.step is None:
            logger.warning("GridState érvénytelen: hiányzó 'step' érték.")
            return False

        # Logikai összefüggések ellenőrzése
        if self.top <= self.bottom:
            logger.error(
                f"GridState hiba: 'top' ({self.top}) nem nagyobb, mint 'bottom' ({self.bottom})."
            )
            return False

        if self.step <= 0:
            logger.error(f"GridState hiba: 'step' ({self.step}) nem pozitív szám.")
            return False

        if self.grids <= 0:
            logger.error(f"GridState hiba: 'grids' száma ({self.grids}) nem pozitív.")
            return False

        return True


@dataclass
class DayState:
    day_utc: date
    start_equity: float
    min_equity: float = 0.0

    def __post_init__(self) -> None:
        self.min_equity = self.start_equity

    def reset_if_new_day(self, current_equity: float) -> bool:
        """
        Explicit döntés a napváltásról.
        """
        today = utc_today()

        if self.day_utc != today:
            logger.info(f"Új nap észlelve: {today}. Állapot frissítése.")
            self.day_utc = today
            self.start_equity = current_equity
            self.min_equity = current_equity
            return True
        else:
            # Maradunk a jelenlegi napnál
            return False

    def update(self, current_equity: float) -> None:
        """
        Explicit döntés a minimum equity frissítéséről.
        """
        if current_equity < self.min_equity:
            logger.info(
                f"Új napi minimum equity: {current_equity} (előző: {self.min_equity})"
            )
            self.min_equity = current_equity
        else:
            # Nem történt negatív irányú elmozdulás a minimumhoz képest
            pass

    @property
    def drawdown(self) -> float:
        """Kiszámított napi drawdown érték."""
        s_equity = float(self.start_equity)
        m_equity = float(self.min_equity)

        # Explicit különbségképzés
        res = s_equity - m_equity
        return res


# =========================
# GRID LOGIKA (Explicit döntésekkel)
# =========================


def calculate_smart_grid_count(equity: float, cfg: Dict[str, Any]) -> int:
    """Kiszámítja, hány grid fér bele a tőkébe. Explicit korlátokkal."""
    ratio = float(cfg["risk"].get("grid_equity_ratio", 0.7))
    usable_equity = float(equity) * ratio
    min_order_cost = float(cfg["market"]["min_order_usdt"])

    # Explicit döntés a tőke alapú korlátról
    if min_order_cost > 0:
        max_by_equity = int(usable_equity / min_order_cost)
    else:
        max_by_equity = 0

    # Explicit összehasonlítás a konfigurációs korlátokkal
    config_max = int(cfg["grid"]["max_grids"])
    order_cap = int(cfg["grid"].get("order_count_cap", 999))

    # Kiválasztjuk a legkisebb korlátot (Explicit módon)
    result = config_max
    if order_cap < result:
        result = order_cap
    if max_by_equity < result:
        result = max_by_equity

    # Minimum 1 grid biztosítása
    if result < 1:
        return 1
    return result


def adx_allows_grid(df: pd.DataFrame, cfg: Dict[str, Any], last_state: bool) -> bool:
    """Regime detektálás ADX alapján. Explicit állapotátmenetek."""
    r = cfg["regime"]
    adx_series = calculate_adx(df, int(r["adx_period"]))

    # Utolsó lezárt gyertya értékének kinyerése
    val = safe_float(adx_series.iloc[-2], default=None)

    # Explicit döntés: Ha nincs adat, megtartjuk az előző állapotot
    if val is None:
        logger.debug("ADX érték nem elérhető, állapot változatlan.")
        return last_state

    if not math.isfinite(val):
        logger.warning("ADX érték nem véges (NaN/Inf), állapot változatlan.")
        return last_state

    # Explicit küszöbvizsgálat
    if val > float(r["adx_off"]):
        # Túl erős trend, grid kikapcsolása
        return False
    elif val < float(r["adx_on"]):
        # Megfelelő oldalazás, grid engedélyezése
        return True
    else:
        # "Szürke zóna", nincs váltás
        return last_state


def compute_range_and_step(
    df: pd.DataFrame, cfg: Dict[str, Any], grids: int
) -> Optional[Tuple[float, float, float]]:
    """Grid tartomány és lépésköz számítása ATR alapján."""
    g = cfg["grid"]
    working_df = df.copy()

    working_df["atr"] = calculate_atr(working_df, int(g["atr_period"]))
    atr_val = safe_float(working_df["atr"].iloc[-2], default=None)

    # Explicit validáció az ATR-re
    if atr_val is None or atr_val <= 0 or not math.isfinite(atr_val):
        logger.error("ATR számítás sikertelen vagy érvénytelen érték.")
        return None

    lookback = int(g["lookback_bars"])
    window = working_df.iloc[-(lookback + 2) : -2]

    if len(window) < 5:
        logger.warning("Nincs elég adat a window-ban a tartomány számításhoz.")
        return None

    low_val = safe_float(window["low"].min())
    high_val = safe_float(window["high"].max())

    if low_val is None or high_val is None:
        return None

    # Buffer hozzáadása
    buffer_val = float(g["atr_buffer"]) * atr_val
    bottom = float(low_val - buffer_val)
    top = float(high_val + buffer_val)

    if not math.isfinite(bottom) or not math.isfinite(top) or top <= bottom:
        logger.error(f"Érvénytelen tartomány: {bottom} - {top}")
        return None

    mid_price = (top + bottom) / 2.0

    # Explicit lépésköz számítás
    denom = grids - 1
    if denom < 1:
        denom = 1

    raw_step = (top - bottom) / denom
    min_step = mid_price * float(g["min_step_pct"])

    # Explicit kiválasztás a lépésközre
    if raw_step > min_step:
        step = raw_step
    else:
        step = min_step

    # Stabil rebuild: a top értéket a tényleges lépésközhöz igazítjuk
    adjusted_top = bottom + step * (grids - 1)

    return bottom, adjusted_top, step


def _open_order_price_set(ex: ccxt.Exchange, symbol: str) -> Tuple[set, set]:
    """Lekéri a nyitott ordereket és árak szerint szortírozza őket."""
    buy_prices = set()
    sell_prices = set()

    try:
        # --- API HÍVÁS JELZÉSE ---
        # fetch_open_orders: Aktuális függőben lévő ajánlatok lekérése
        oo = ex.fetch_open_orders(symbol, params={"category": "linear"})

        if not oo:
            return buy_prices, sell_prices

        for o in oo:
            side = (o.get("side") or "").lower()
            price_raw = o.get("price")

            if price_raw is None:
                continue

            try:
                p = float(price_raw)
            except (ValueError, TypeError):
                continue

            if side == "buy":
                buy_prices.add(p)
            elif side == "sell":
                sell_prices.add(p)

    except Exception:
        logger.exception(f"Hiba az open order árak lekérésekor ({symbol}).")

    return buy_prices, sell_prices


def ensure_grid_orders(
    ex: ccxt.Exchange,
    symbol: str,
    grid: GridState,
    mark: float,
    equity: float,
    df,
    cfg: Dict[str, Any],
) -> int:
    """Végigellenőrzi és szükség esetén pótolja a hiányzó grid szinteket."""

    if not grid.is_valid():
        return 0

    min_notional = float(cfg["market"]["min_order_usdt"])
    leverage = float(cfg["exchange"].get("leverage", 1))

    # Vásárlóerő számítás
    equity_ratio = float(cfg["risk"].get("grid_equity_ratio", 0.8))
    usable_capital = float(equity) * leverage * equity_ratio
    max_orders = int(cfg["grid"].get("order_count_cap", 50))

    # Ár-létra generálása explicit módon
    prices = []
    current_p = float(grid.bottom)
    limit_p = float(grid.top)
    step_val = float(grid.step)

    # Biztonsági fék a végtelen ciklus ellen
    safety_count = 0
    while current_p <= limit_p + 1e-9 and safety_count < (max_orders + 20):
        # --- API HÍVÁS JELZÉSE (Precízió) ---
        # price_to_precision: Tőzsde-specifikus kerekítés
        try:
            formatted_p = float(ex.price_to_precision(symbol, current_p))
            prices.append(formatted_p)
        except Exception:
            prices.append(current_p)

        current_p += step_val
        safety_count += 1

    unique_prices = sorted(list(set(prices)))

    # Buy és Sell zónák szétválasztása
    buys = [px for px in unique_prices if px < mark * 0.999]
    sells = [px for px in unique_prices if px > mark * 1.001]

    # Explicit pótlás, ha valamelyik oldal üres lenne (szélsőértékek)
    if not buys and unique_prices:
        buys = [unique_prices[0]]
    if not sells and unique_prices:
        sells = [unique_prices[-1]]

    total_planned = len(buys) + len(sells)
    if total_planned > max_orders:
        planned_count = max_orders
    else:
        planned_count = total_planned

    if planned_count <= 0:
        return 0

    per_order_usdt = usable_capital / planned_count
    buy_open, sell_open = _open_order_price_set(ex, symbol)
    placed_count = 0

    # Iteráció a két oldalon
    to_place = []
    for side, plist, open_set in [("buy", buys, buy_open), ("sell", sells, sell_open)]:
        for price in plist:
            if any(abs(price - op) / max(op, 1e-9) < 1e-6 for op in open_set):
                continue

            to_place.append((side, price))

            # 2️⃣ ATR kiszámolása EGYSZER
            atr_series = calculate_atr(df, CFG["grid"]["atr_period"])
            if atr_series is None or len(atr_series) < 2:
                logger.warning("ATR nem elérhető → grid skip")
                return placed_count

            atr = float(atr_series.iloc[-2])
            if atr <= 0:
                return placed_count

            # 3️⃣ Risk alapú méretezés
            risk_pct = float(CFG["risk"].get("risk_per_order_pct", 0.003))
            risk_usdt = equity * risk_pct

            # Duplikáció ellenőrzés (Explicit tolerancia)
            for side, price in to_place:
                if placed_count >= max_orders:
                    break

            try:
                # --- API HÍVÁS JELZÉSE (Precízió és Market Meta) ---
                qty = risk_usdt / (atr * price)
                amt = float(ex.amount_to_precision(symbol, qty))

                # Minimum mennyiség ellenőrzése
                market_info = ex.market(symbol)
                min_amt = float(market_info["limits"]["amount"]["min"] or 0.0)
                if amt < min_amt:
                    continue

                notional = amt * price
                if notional < min_notional:
                    continue

                logger.info(
                    f"Grid order: {side.upper()} {amt} {symbol} @ {price:.4f} | ATR={atr:.4f}"
                )

                # --- API HÍVÁS JELZÉSE ---
                # place_limit -> ex.create_order
                place_limit(
                    ex, symbol, side, price, amt, bool(cfg["grid"]["post_only"])
                )

                placed_count += 1
                logger.info(f"SIKER: {side} @ {price}")
                open_set.add(price)

            except Exception:
                logger.exception(
                    f"Hiba a grid order elhelyezésekor ({side} @ {price})."
                )

    return placed_count


# =========================
# FŐ LOOP ÉS KERESKEDÉSI FUNKCIÓK
# =========================


def partial_derisk(
    ex: ccxt.Exchange,
    symbol: str,
    mark: float,
    pnl_pct_trigger: float = 0.03,
    close_ratio: float = 0.5,
    pos: Optional[Dict] = None,
) -> bool:
    """Részleges profitkivétel explicit döntési logikával."""
    # --- API HÍVÁS JELZÉSE (Ha pos nincs megadva) ---
    if pos is None:
        p = get_position(ex, symbol)
    else:
        p = pos

    if not p:
        return False

    try:
        contracts = float(_pos_contracts(p))
        entry = float(p.get("entryPrice", 0))
    except (TypeError, ValueError):
        return False

    if contracts == 0:
        return False

    # Irány meghatározása explicit módon
    if contracts > 0:
        side_val = 1
        order_side = "sell"
    else:
        side_val = -1
        order_side = "buy"

    current_pnl = (mark - entry) / entry * side_val

    # Explicit döntés a profitkivételről
    if current_pnl >= pnl_pct_trigger:
        amount_to_close = abs(contracts) * close_ratio

        logger.info(
            f"💰 Részleges profit realizálás (PnL: {current_pnl:.2%}) | Mennyiség: {amount_to_close}"
        )

        # --- API HÍVÁS JELZÉSE ---
        ex.create_market_order(
            symbol=symbol,
            side=order_side,
            amount=amount_to_close,
            params={"reduceOnly": True},
        )
        return True

    return False


# def get_position(ex: ccxt.Exchange, symbol: str) -> Optional[Dict]:
#    """Lekéri az aktuális nyitott pozíciót. API hívást tartalmaz."""
#    try:
# --- API HÍVÁS JELZÉSE ---
#        positions = ex.fetch_positions([symbol])

#        for p in positions:
#            if p.get("symbol") == symbol:
#                return p
#        return None
#    except Exception as e:
#        logger.error(f"Hiba a pozíció lekérésekor ({symbol}): {e}")
#       return None


def close_position_market(ex: ccxt.Exchange, symbol: str, pos: Optional[Dict] = None):
    """Pozíció azonnali zárása piaci áron. Explicit irány meghatározás."""
    try:
        p = pos if pos is not None else get_position(ex, symbol)
        if not p:
            return None

        contracts = float(_pos_contracts(p))
        if abs(contracts) < 0.0001:
            return None
        # Explicit irányválasztás
        side = "sell" if contracts > 0 else "buy"
        amount = abs(contracts)
        # --- API HÍVÁS JELZÉSE ---
        return ex.create_market_order(
            symbol=symbol,
            side=side,
            amount=amount,
            params={"reduceOnly": True, "category": "linear"},
        )

    except Exception as e:
        if "current position is zero" in str(e):
            logger.info(f"A pozíció már korábban lezárult: {symbol}")
            return None
        logger.error(f"Hiba a pozíció piaci zárásakor: {e}")
        return None


def sanity_check_cfg(config_to_check: dict) -> None:
    """
    Startup sanity check:
    - hiányzó CFG kulcsok
    - rossz típusok
    - kritikus trading paraméterek
    """

    required = {
        # ADX
        ("adx", "period"): int,
        ("adx", "sideways_level"): (int, float),
        ("adx", "trend_level"): (int, float),
        ("adx", "cooldown_sec"): int,
        # GRID
        ("grid", "atr_period"): int,
        ("grid", "min_step_pct"): (int, float),
        ("grid", "atr_buffer"): (int, float),
        # RISK
        ("risk", "daily_dd_pct"): (int, float),
        ("risk", "grid_equity_ratio"): (int, float),
        # MARKET
        ("market", "poll_seconds"): (int, float),
    }

    for path, expected_type in required.items():
        cur = CFG
        for key in path:
            if key not in cur:
                raise RuntimeError(
                    f"CFG sanity check failed: missing key {'.'.join(path)}"
                )
            cur = cur[key]

        if not isinstance(cur, expected_type):
            raise RuntimeError(
                f"CFG sanity check failed: {'.'.join(path)} "
                f"has invalid type {type(cur).__name__}, expected {expected_type}"
            )

    # extra log – induláskor látod, hogy OK
    logger.info("CFG sanity check OK")


def run() -> None:
    """A bot fő vezérlő ciklusa."""
    sanity_check_cfg(CFG)
    logger.info("CFG sanity check OK")
    log_jsonl(CFG["logging"]["jsonl_path"], {"event": "CFG_OK"})

    ex = make_exchange(CFG)
    symbol = CFG["market"]["symbol"]
    tf = CFG["market"]["timeframe"]
    poll_sec = float(CFG["market"]["poll_seconds"])

    set_leverage_margin(
        ex, symbol, int(CFG["exchange"]["leverage"]), str(CFG["exchange"]["marginMode"])
    )

    grid = GridState()

    eq_val = get_balance_usdt(ex)
    initial_daily_equity = (
        eq_val
        if (eq_val is not None and eq_val > 10)
        else float(CFG["risk"]["equity_usdt_assumed"])
    )
    equity = float(initial_daily_equity)
    day = DayState(utc_today(), equity)

    # ADX állapot
    last_regime = True
    SL_STREAK_MAX = int(CFG["risk"].get("sl_streak_max", 3))
    SL_STREAK_PAUSE_MIN = int(CFG["risk"].get("sl_streak_pause_min", 30))
    sl_streak = 0
    sl_pause_until_ts = 0.0
    adx_pause_since = None
    ADX_COOLDOWN_SEC = int(CFG.get("adx", {}).get("cooldown_sec", 60))

    # Trend-pozíciókezelés állapot (csak akkor aktív, ha trend miatt töröltük a gridet)
    trend_ctx_active = False
    trend_ctx_sl_placed = False
    trend_ctx_trailing_active = False
    trend_ctx_peak = None
    trend_ctx_entry = None
    ohlcv_fail_count = 0
    err_count = 0
    max_backoff = int(CFG["market"].get("max_backoff_sec", 60))
    last_grid_build_ts = 0.0

    # API csökkentés: open_orders ritkítás
    open_orders_every_sec = float(
        CFG["grid"].get("open_orders_every_sec", max(10.0, poll_sec))
    )
    last_open_orders_ts = 0.0

    log_jsonl(
        CFG["logging"]["jsonl_path"],
        {
            "event": "START_SESSION",
            "symbol": symbol,
            "tf": tf,
            "start_equity": equity,
            "ts_utc": utc_now().isoformat(),
        },
    )
    send_discord(
        title="▶️ Bot elindult",
        description=f"Symbol: {symbol}\nEquity: {equity:.2f} USDT",
        color=0x3498DB,
    )

    logger.info("--- Cuncibot Professional Engine Started ---")

    def _extract_entry_price(pos: Optional[Dict[str, Any]]) -> Optional[float]:
        """Robusztus entry price kinyerés (CCXT / Bybit kompatibilis)."""
        if not pos:
            return None

        # 1️⃣ CCXT felső szint
        for k in ("entryPrice", "avgPrice"):
            v = safe_float(pos.get(k))
            if v and v > 0:
                return v

        # 2️⃣ Bybit info mezők
        info = pos.get("info") or {}
        for k in (
            "positionAvgPrice",  # 🔥 EZ HIÁNYZOTT
            "avgEntryPrice",
            "entryPrice",
            "avgPrice",
        ):
            v = safe_float(info.get(k))
            if v and v > 0:
                return v

        # 3️⃣ Ha idáig eljut, akkor tényleg nincs
        logger.error(
            f"Trend ctx: ENTRY PRICE NOT FOUND | "
            f"pos_keys={list(pos.keys())} | info_keys={list(info.keys())}"
        )
        return None

    def _reset_trend_ctx() -> None:
        nonlocal trend_ctx_active, trend_ctx_sl_placed, trend_ctx_trailing_active, trend_ctx_peak, trend_ctx_entry, ohlcv_fail_count
        trend_ctx_active = False
        trend_ctx_sl_placed = False
        trend_ctx_trailing_active = False
        trend_ctx_peak = None
        trend_ctx_entry = None
        ohlcv_fail_count = 0

    while True:
        df = None
        try:
            cycle_cache = {}
            now_ts = time.time()
            if sl_pause_until_ts > 0 and now_ts < sl_pause_until_ts:
                remaining = int(sl_pause_until_ts - now_ts)
                if remaining % 60 == 0:
                    logger.info(f"SL szünet aktív, hátralévő idő: {remaining} sec")
                time.sleep(min(poll_sec, 10))
                continue

            # 1) EQUITY / NAP
            eq_now = get_balance_usdt(ex)
            if eq_now is not None and eq_now > 10:
                equity = eq_now

            day.update(equity)

            if day.reset_if_new_day(equity):
                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {
                        "event": "NEW_DAY",
                        "equity": equity,
                        "ts_utc": utc_now().isoformat(),
                        "start_equity": float(
                            equity
                        ),  # napi start az adott pillanatban
                    },
                )
                logger.info(
                    f"NEW_DAY | date={utc_today().isoformat()} | equity={equity:.2f}"
                )
                send_discord(
                    title="📅 ÚJ KERESKEDÉSI NAP",
                    description=(
                        f"**Szimbólum:** {symbol}\n"
                        f"**Dátum:** {utc_today().isoformat()}\n"
                        f"**Egyenleg (Equity):** {equity:.2f} USDT"
                    ),
                    color=0x2ECC71,  # Ez egy szép élénkzöld szín
                )
                initial_daily_equity = equity

            # Daily DD stop
            dd_limit_usdt = initial_daily_equity * float(CFG["risk"]["daily_dd_pct"])
            if day.drawdown >= dd_limit_usdt:
                logger.critical(
                    f"STOP: Napi Drawdown limit elérve ({day.drawdown:.2f} USDT)"
                )
                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {
                        "event": "DAILY_DD_STOP",
                        "equity": equity,
                        "dd_pct": day.drawdown / initial_daily_equity * 100,
                        "ts_utc": utc_now().isoformat(),
                    },
                )
                send_discord(
                    title="🚨 DAILY DD STOP",
                    description=(
                        f"{symbol}\n" f"Drawdown elérve\n" f"Equity: {equity:.2f} USDT"
                    ),
                    color=0xFF0000,
                )

                cancel_all_orders(ex, symbol)
                current_pos = get_position(ex, symbol)
                if current_pos:
                    entry = safe_float(current_pos.get("entryPrice"), 0.0)
                    mark = safe_float(current_pos.get("markPrice"), entry)
                    contracts = safe_float(_pos_contracts(current_pos), 0.0)
                    if contracts > 0:
                        pnl_pct = (
                            (mark - entry) / entry
                            if contracts > 0
                            else (entry - mark) / entry
                        )
                    else:
                        pnl_pct = 0.0

                    close_position_market(ex, symbol, current_pos)
                    sl_streak, sl_pause_until_ts = handle_sl_streak(pnl_pct, sl_streak)
                grid.reset()
                _reset_trend_ctx()  # FIX: ne maradjon rossz state másnapra

                now = utc_now()
                resume_time = datetime.combine(
                    now.date() + timedelta(days=1),
                    dtime(hour=4),
                    tzinfo=timezone.utc,
                )
                logger.info(
                    f"Várakozás a következő kereskedési napig (UTC): {resume_time}"
                )
                while utc_now() < resume_time:
                    time.sleep(300)
                continue

            # 2) OHLCV
            # ===== MARKET DATA =====
            df = fetch_ohlcv_df(
                ex,
                symbol,
                tf,
                int(CFG["market"]["ohlcv_limit"]),
                cache=cycle_cache,
            )

            if df is None or len(df) < 20:
                logger.warning("OHLCV kevés / None, várakozás...")
                ohlcv_fail_count += 1

                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {
                        "event": "OHLCV_INSUFFICIENT",
                        "symbol": symbol,
                        "fail_count": ohlcv_fail_count,
                    },
                )

                # 🔕 Discord only on milestone counts (NO SPAM)
                if ohlcv_fail_count in (1, 5, 10):
                    send_discord(
                        title="⚠️ OHLCV INSUFFICIENT",
                        description=f"**SZIMBÓLUM:** {symbol}\n**HIBASZÁM:** {ohlcv_fail_count}",
                        color=0xFFA500,
                    )

                time.sleep(max(60, poll_sec) if ohlcv_fail_count >= 5 else poll_sec)
                continue

            # ✅ sikeres lekérés → reset
            ohlcv_fail_count = 0

            # ticker → fallback close
            try:
                ticker = ex.fetch_ticker(symbol) or {}
            except Exception as e:
                ticker = {}
                logger.warning(f"Ticker fetch failed ({symbol}): {e}")

            try:
                fallback_close = float(df.iloc[-2]["close"])
            except Exception:
                fallback_close = float(df.iloc[-1]["close"])

            mark = safe_float(ticker.get("mark", ticker.get("last")))
            if mark is None or not math.isfinite(mark) or mark <= 0:
                logger.warning("Mark invalid → fallback to close")
                mark = safe_float(fallback_close)

            if mark is None or mark <= 0:
                logger.error("Mark továbbra is érvénytelen, skip loop")
                time.sleep(poll_sec)
                continue

            mark = float(mark)

            # ===== KÖZPONTI POZÍCIÓ LEKÉRÉS =====
            current_pos = get_position(ex, symbol)

            # ===== LIKVIDÁCIÓS ELLENŐRZÉS =====
            if check_liquidation_safety(
                ex, symbol, mark, threshold_pct=0.05, pos=current_pos
            ):
                logger.critical("LIQUIDATION RISK DETECTED")
                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {
                        "event": "LIQUIDATION_RISK",
                        "symbol": symbol,
                        "mark": mark,
                        "equity": float(equity),
                    },
                )
                send_discord(
                    title="⚠️ LIKVIDÁCIÓS VESZÉLY!",
                    description=(
                        f"**SZIMBÓLUM:** {symbol}\n"
                        f"**AKTUÁLIS ÁR:** {mark:.4f}\n"
                        f"**EQUITY:** {equity:.2f} USDT\n\n"
                        f"🚨 *A rendszer kockázatot észlelt, a ciklus várakozásra váltott!*"
                    ),
                    color=0xFF0000,  # Tiszta piros (Critical)
                )

                time.sleep(max(60.0, poll_sec))
                continue

            # 3) MARK (ticker -> fallback df close)
            used_fallback_mark = False
            try:
                ticker = ex.fetch_ticker(symbol)
                mark = safe_float(ticker.get("mark", ticker.get("last")))
                if mark is None or mark <= 0:
                    raise ValueError("invalid ticker mark/last")
            except Exception:
                used_fallback_mark = True
                logger.warning("MARK fallback: ticker failed, using df.close")
                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {"event": "MARK_FALLBACK", "symbol": symbol},
                )
                mark = safe_float(df.iloc[-1]["close"])

            if mark is None or mark <= 0:
                time.sleep(poll_sec)
                continue

            # 4) POZÍCIÓ (1 API)
            current_pos = get_position(ex, symbol)

            # FIX: liquidation safety-hez lehetőleg friss ticker mark (csak ha fallback volt)
            liq_mark = mark
            if used_fallback_mark:
                try:
                    ticker = ex.fetch_ticker(symbol)
                    liq_mark = (
                        safe_float(ticker.get("mark", ticker.get("last", mark))) or mark
                    )
                except Exception:
                    liq_mark = mark

            if check_liquidation_safety(ex, symbol, liq_mark, pos=current_pos):
                time.sleep(max(60.0, poll_sec))
                continue

            # 5) REGIME (ADX)
            regime = adx_allows_grid(df, CFG, last_regime)
            adx_series = calculate_adx(df, CFG["adx"]["period"])
            # ===== REGIME DETECTION (ADX HYSTERESIS) =====

            df["adx"] = adx_series
            adx_list = [x for x in df["adx"].tolist() if x is not None and x == x]

            if not adx_list:
                regime = last_regime
            elif len(adx_list) < 5:
                regime = "GRID" if adx_list[-1] < 25 else "TREND"
            else:
                last_3_adx = adx_list[-3:]
                last_5_adx = adx_list[-5:]

                if last_regime == "GRID":
                    if all(x > 27 for x in last_3_adx):
                        regime = "TREND"
                    else:
                        regime = "GRID"
                else:
                    if all(x < 22 for x in last_5_adx):
                        regime = "GRID"
                    else:
                        regime = "TREND"

            if regime != last_regime:
                logger.warning(f"REGIME VÁLTÁS: {last_regime} → {regime}")

            last_regime = regime

            # =========================
            # TREND MÓD
            # =========================
            if regime is False:
                # Ha trendben vagyunk és aktív grid volt -> töröljük + trend ctx ON
                if grid.active:
                    logger.info("Trend mód: Nyitott rácsok törlése.")
                    log_jsonl(
                        CFG["logging"]["jsonl_path"],
                        {
                            "event": "GRID_CANCELLED_TREND",
                            "symbol": symbol,
                        },
                    )
                    send_discord(
                        title="🧹 Rácsok törölve (Trend mód)",
                        description=(
                            f"**Szimbólum:** {symbol}\n"
                            f"**Állapot:** Erős trend miatt a nyitott grid orderek törlésre kerültek.\n"
                            f"**Következő lépés:** Trailing stop / ATR stop kezelés aktiválva."
                        ),
                        color=0x95A5A6,  # Szürke (adminisztratív jellegű esemény)
                    )

                    cancel_all_orders(ex, symbol)
                    grid.reset()

                    trend_ctx_active = True
                    trend_ctx_sl_placed = False
                    trend_ctx_trailing_active = False
                    trend_ctx_peak = None
                    MIN_GRID_LIFE_SEC = 600  # 10 perc

                    if (time.time() - grid.started_ts) < MIN_GRID_LIFE_SEC:
                        logger.info("Trend ignored (grid too young)")
                        trend_ctx_active = False

                    # FIX: grid törlés után friss pozíció
                    current_pos = get_position(ex, symbol)

                # Trend ctx csak akkor dolgozik, ha grid törlés történt ebben a trend epizódban
                if trend_ctx_active:
                    logger.info(
                        f"[TREND_CTX ENTER] symbol={symbol} | "
                        f"has_pos={bool(current_pos)} | "
                        f"pos_qty={pos_qty if 'pos_qty' in locals() else 'NA'} | "
                        f"grid_active={grid.active} | "
                        f"mark={mark}"
                    )
                    pos_qty = 0.0
                    if current_pos:
                        pos_qty_raw = _pos_contracts(current_pos)
                        if pos_qty_raw is None:
                            logger.error(
                                "Trend ctx: _pos_contracts None, skipping this loop"
                            )
                            time.sleep(poll_sec)
                            continue
                        try:
                            pos_qty = float(pos_qty_raw)
                        except Exception:
                            logger.error(
                                f"Trend ctx: _pos_contracts invalid ({pos_qty_raw}), skipping this loop"
                            )
                            time.sleep(poll_sec)
                            continue

                    pos_size = abs(pos_qty)
                    logger.info(
                        f"[TREND_CTX] symbol={symbol} | pos_qty={pos_qty:.6f} | mark={mark:.4f}"
                    )
                    log_jsonl(
                        CFG["logging"]["jsonl_path"],
                        {
                            "event": "TREND_CTX_STATUS",
                            "symbol": symbol,
                            "pos_qty": pos_qty,
                            "mark": mark,
                        },
                    )

                    # Ha nincs pozíció, nincs mit kezelni (ctx reset)
                    if pos_size < 1e-6:
                        _reset_trend_ctx()
                    else:
                        is_long = pos_qty > 0
                        entry = _extract_entry_price(current_pos)

                        if entry is None:
                            logger.error(
                                "Trend ctx: Nincs entryPrice/avgPrice, SL/trailing kihagyva ebben a körben."
                            )
                        else:
                            pnl_pct = (
                                (mark - entry) / entry
                                if is_long
                                else (entry - mark) / entry
                            )

                            # ---- VESZTESÉG: ATR-alapú STOP (EGYSZER) ----
                            if pnl_pct <= 0:
                                if not trend_ctx_sl_placed:
                                    sl_side = "sell" if is_long else "buy"

                                    atr_series = calculate_atr(
                                        df, int(CFG["grid"]["atr_period"])
                                    )
                                    atr = (
                                        safe_float(atr_series.iloc[-2])
                                        if atr_series is not None
                                        else None
                                    )

                                    if atr and atr > 0:
                                        raw_sl = (
                                            entry - (1.2 * atr)
                                            if is_long
                                            else entry + (1.2 * atr)
                                        )
                                    else:
                                        raw_sl = (
                                            entry * 0.97 if is_long else entry * 1.03
                                        )

                                    # Safety
                                    if is_long and raw_sl >= mark:
                                        raw_sl = mark * 0.995
                                    if (not is_long) and raw_sl <= mark:
                                        raw_sl = mark * 1.005

                                    sl_price = float(
                                        ex.price_to_precision(symbol, raw_sl)
                                    )
                                    sl_amount = float(
                                        ex.amount_to_precision(symbol, pos_size)
                                    )

                                    place_reduce_only_conditional_market(
                                        ex=ex,
                                        symbol=symbol,
                                        side=sl_side,
                                        amount=sl_amount,
                                        trigger_price=sl_price,
                                    )

                                    trend_ctx_sl_placed = True
                                    logger.info(
                                        f"Trend ctx ATR SL kihelyezve | "
                                        f"side={'LONG' if is_long else 'SHORT'} | "
                                        f"entry={entry:.4f} | atr={atr:.4f} | trigger={sl_price}"
                                    )
                                    log_jsonl(
                                        CFG["logging"]["jsonl_path"],
                                        {
                                            "event": "PROTECTIVE_SL_SET",
                                            "reason": "trend_atr",
                                            "symbol": symbol,
                                            "side": "LONG" if is_long else "SHORT",
                                            "contracts": pos_size,
                                            "entry_price": entry,
                                            "mark": mark,
                                            "sl_price": sl_price,
                                            "pnl_pct": pnl_pct * 100,
                                            "sl_model": "ATR_1.2",
                                            "atr": atr,
                                            "trigger": sl_price,
                                            "ts_utc": utc_now().isoformat(),
                                        },
                                    )
                                    send_discord(
                                        title="🛑 Stop loss kihelyezve",
                                        description=(
                                            f"{symbol}\n"
                                            f"Side: {'LONG' if is_long else 'SHORT'}\n"
                                            f"Entry: {entry:.4f}\n"
                                            f"SL: {sl_price:.4f}"
                                        ),
                                        color=0xE74C3C,
                                    )

                                trend_ctx_trailing_active = False
                                trend_ctx_peak = None

                            # ---- NYERŐ: ATR-alapú trailing (1.8 * ATR%) ----
                            else:
                                atr_series = calculate_atr(
                                    df, int(CFG["grid"]["atr_period"])
                                )
                                if atr_series is None or len(atr_series) < 3:
                                    logger.warning(
                                        "Trend ctx: ATR túl rövid, trailing kihagyva ebben a körben."
                                    )
                                    _reset_trend_ctx()
                                    continue
                                else:
                                    atr = safe_float(atr_series.iloc[-2])
                                    if atr is None or atr <= 0:
                                        logger.error(
                                            "Trend ctx: ATR érvénytelen, trailing kihagyva."
                                        )
                                        _reset_trend_ctx()
                                        continue
                                    else:
                                        atr_pct = atr / mark
                                        trail_dist_pct = (
                                            1.8 * atr_pct
                                        )  # FIX: 1.8 * ATR%

                                        # Biztonsági korlátok
                                        if trail_dist_pct < 0.002:
                                            trail_dist_pct = 0.002
                                        if trail_dist_pct > 0.10:
                                            trail_dist_pct = 0.10

                                        if (not trend_ctx_trailing_active) or (
                                            trend_ctx_peak is None
                                        ):
                                            trend_ctx_trailing_active = True
                                            trend_ctx_peak = float(mark)
                                            logger.info(
                                                f"Trend ctx trailing aktiválva | side={'LONG' if is_long else 'SHORT'} | "
                                                f"peak={trend_ctx_peak:.4f} | dist={trail_dist_pct:.4%}"
                                            )
                                            log_jsonl(
                                                CFG["logging"]["jsonl_path"],
                                                {
                                                    "event": "TREND_TRAILING_START",
                                                    "symbol": symbol,
                                                    "side": (
                                                        "LONG" if is_long else "SHORT"
                                                    ),
                                                    "peak": trend_ctx_peak,
                                                    "distance_pct": trail_dist_pct,
                                                },
                                            )
                                            send_discord(
                                                title="🎯 Trailing Stop Aktiválva",
                                                description=(
                                                    f"**Szimbólum:** {symbol}\n"
                                                    f"**Irány:** `{'LONG 🟢' if is_long else 'SHORT 🔴'}`\n"
                                                    f"**Induló csúcsár:** {trend_ctx_peak:.4f}\n"
                                                    f"**Követési távolság:** {trail_dist_pct:.2%}\n\n"
                                                    f"💰 *A bot mostantól követi a trendet a maximális profit érdekében!*"
                                                ),
                                                color=0x9B59B6,  # Lila (a profitkövetés színe)
                                            )

                                        if is_long:
                                            if mark > trend_ctx_peak:
                                                trend_ctx_peak = float(mark)
                                            stop_price = trend_ctx_peak * (
                                                1.0 - trail_dist_pct
                                            )
                                            triggered = mark <= stop_price
                                            side_txt = "LONG"
                                        else:
                                            if mark < trend_ctx_peak:
                                                trend_ctx_peak = float(mark)
                                            stop_price = trend_ctx_peak * (
                                                1.0 + trail_dist_pct
                                            )
                                            triggered = mark >= stop_price
                                            side_txt = "SHORT"

                                        if triggered:
                                            logger.warning(
                                                f"Trend ctx TRAILING TRIGGER @ {mark} | symbol={symbol} | side={side_txt} | "
                                                f"peak={trend_ctx_peak:.4f} | stop={stop_price:.4f} | dist={trail_dist_pct:.4%}"
                                            )
                                            log_jsonl(
                                                CFG["logging"]["jsonl_path"],
                                                {
                                                    "event": "TREND_TRAILING_TRIGGER",
                                                    "symbol": symbol,
                                                    "side": side_txt,
                                                    "mark": mark,
                                                    "peak": trend_ctx_peak,
                                                    "stop": stop_price,
                                                    "distance_pct": trail_dist_pct,
                                                },
                                            )
                                            send_discord(
                                                title="🏁 Trailing stop trigger",
                                                description=(
                                                    f"{symbol}\n"
                                                    f"Side: {side_txt}\n"
                                                    f"Exit @ {mark:.4f}"
                                                ),
                                                color=0x2ECC71,
                                            )
                                            close_position_market(
                                                ex, symbol, current_pos
                                            )
                                            sl_streak, sl_pause_until_ts = (
                                                handle_sl_streak(pnl_pct, sl_streak)
                                            )
                                            _reset_trend_ctx()

                if trend_ctx_active and regime is True:
                    if pnl_pct > CFG["risk"].get(
                        "min_profit_pct_for_grid_reentry", 0.002
                    ):
                        close_position_market(ex, symbol, current_pos)
                        sl_streak, sl_pause_until_ts = handle_sl_streak(
                            pnl_pct, sl_streak
                        )
                        _reset_trend_ctx()
                        grid.reset()
                        logger.info("Trend ctx: Pozíció nyereséges, grid újraindítása.")
                        log_jsonl(
                            CFG["logging"]["jsonl_path"],
                            {
                                "event": "GRID_REENTRY_AFTER_TREND",
                                "symbol": symbol,
                                "pnl_pct": round(pnl_pct * 100, 4),
                                "sl_streak": sl_streak,
                            },
                        )
                        send_discord(
                            title="🔄 Grid újraindítása (Trend vége)",
                            description=(
                                f"**Profit:** {pnl_pct*100:.2f}%\n"
                                f"**Állapot:** A pozíció nyereséges, a bot visszatér a grid módhoz."
                            ),
                            color=0x27AE60,  # Smaragdzöld (pozitív esemény)
                        )
                        trend_ctx_active = False

                last_regime = False
                time.sleep(poll_sec)
                continue

            # =========================
            # GRID MÓD (SIDEWAYS)
            # =========================

            # Cooldown (trend->sideways)
            if last_regime is False and regime is True:
                if (
                    adx_pause_since
                    and (time.time() - adx_pause_since) < ADX_COOLDOWN_SEC
                ):
                    logger.debug("ADX Cooldown érvényben, várakozás...")
                    time.sleep(poll_sec)
                    continue
                adx_pause_since = None

            _reset_trend_ctx()  # grid módban nincs trend-logic

            # Grid paraméterek számítása
            equity_health = equity / initial_daily_equity
            base_ratio = float(CFG["risk"]["grid_equity_ratio"])
            current_grid_ratio = (
                max(0.5, base_ratio * equity_health)
                if equity_health < 0.9
                else base_ratio
            )

            adj_equity = equity * (current_grid_ratio / base_ratio)
            base_grids = calculate_smart_grid_count(adj_equity, CFG)

            atr_series = calculate_atr(df, CFG["grid"]["atr_period"])
            atr = (
                safe_float(atr_series.iloc[-2])
                if (atr_series is not None and len(atr_series) >= 3)
                else None
            )
            atr_pct = atr / mark if (atr and mark > 0) else 0.0

            # --- OKOS TÉTLENSÉG: TÚL ALACSONY VOLATILITÁS ---
            MIN_ATR_PCT = float(CFG["grid"].get("min_atr_pct", 0.0025))  # 0.25%

            if atr_pct < MIN_ATR_PCT:
                logger.info(
                    f"Grid szünetel: alacsony volatilitás (ATR%={atr_pct:.3%} < {MIN_ATR_PCT:.2%})"
                )
                log_jsonl(
                    CFG["logging"]["jsonl_path"],
                    {
                        "event": "GRID_PAUSED_LOW_VOL",
                        "symbol": symbol,
                        "atr_pct": round(atr_pct * 100, 3),
                        "min_atr_pct": round(MIN_ATR_PCT * 100, 3),
                    },
                )

                # opcionális: csak akkor Discord, ha tényleg váltás történt
                if grid.active:
                    send_discord(
                        title="🧊 Grid szünetel",
                        description=(
                            f"**Szimbólum:** {symbol}\n"
                            f"**ATR%:** {atr_pct:.3%}\n"
                            f"**Állapot:** Volatilitás túl alacsony → várakozás"
                        ),
                        color=0x95A5A6,  # szürke
                    )

                grid.active = False
                time.sleep(poll_sec)
                continue

            if atr_pct < 0.008:
                grids_count = int(base_grids * 0.6)
            elif atr_pct < 0.015:
                grids_count = int(base_grids * 0.8)
            else:
                grids_count = base_grids

            grids_count = max(3, min(grids_count, base_grids))

            rng = compute_range_and_step(df, CFG, grids_count)
            if rng is None:
                time.sleep(poll_sec)
                continue

            bottom, top, step = rng

            drift = 0.0
            drift_limit = 0.02
            if grid.bottom is not None:
                drift = abs(grid.bottom - bottom) / max(bottom, 1e-9)
                # --- Dinamikus drift limit ATR alapján ---
                # atr_pct már feljebb ki van számolva
                if atr_pct < 0.006:
                    drift_limit = 0.025  # low vol → ritkább rebuild
                elif atr_pct < 0.012:
                    drift_limit = 0.020  # medium vol
                else:
                    drift_limit = 0.015  # high vol → gyorsabb rebuild
            else:
                drift_limit = 0.02  # első build

            # --- Grid rebuild túl gyakori szűrés (időalapú) ---
            MIN_REBUILD_SEC = 300  # 5 perc
            now_ts = time.time()

            if not grid.is_valid() or drift > drift_limit:

                # túl gyakori rebuild → skip
                if (now_ts - last_grid_build_ts) < MIN_REBUILD_SEC:
                    logger.debug("Grid rebuild skipped (too frequent)")
                    log_jsonl(
                        CFG["logging"]["jsonl_path"],
                        {
                            "event": "GRID_REBUILD_SKIPPED",
                            "symbol": symbol,
                            "since_last_sec": now_ts - last_grid_build_ts,
                            "min_rebuild_sec": MIN_REBUILD_SEC,
                            "drift": drift,
                            "drift_limit": drift_limit,
                        },
                    )
                    send_discord(
                        title="⏳ Grid Újraépítés Kihagyva",
                        description=(
                            f"**Szimbólum:** {symbol}\n"
                            f"**Drift:** {drift:.2%} (Limit: {drift_limit:.2%})\n"
                            f"**Várakozás:** Még nem telt el a `{MIN_REBUILD_SEC}` mp.\n"
                            f"**Utolsó óta:** {int(now_ts - last_grid_build_ts)} mp"
                        ),
                        color=0xF1C40F,  # Sárga (figyelmeztető jellegű, de nem hiba)
                    )

                    # NEM continue-zunk az egész loopból,
                    # csak nem rebuildelünk
                else:
                    last_grid_build_ts = now_ts

                    logger.info(f"Rács újjáépítése (Drift: {drift:.4f})")
                    cancel_all_orders(ex, symbol)
                    grid.active = True
                    grid.bottom, grid.top, grid.step, grid.grids = (
                        bottom,
                        top,
                        step,
                        grids_count,
                    )
                    grid.started_ts = now_ts
                    ensure_grid_orders(ex, symbol, grid, mark, adj_equity, df, CFG)
            else:
                # FIX: open_orders ritkítva (API csökkentés)
                if (now_ts - last_open_orders_ts) >= open_orders_every_sec:
                    last_open_orders_ts = now_ts
                    try:
                        open_orders = (
                            ex.fetch_open_orders(symbol, params={"category": "linear"})
                            or []
                        )
                        refill_threshold = int(
                            max(
                                1,
                                grids_count
                                * float(CFG["grid"].get("refill_ratio", 0.7)),
                            )
                        )
                        if len(open_orders) < refill_threshold:
                            logger.info(
                                f"Rács utántöltése (Aktív: {len(open_orders)} < Küszöb: {refill_threshold})"
                            )
                            log_jsonl(
                                CFG["logging"]["jsonl_path"],
                                {
                                    "event": "GRID_REFILL",
                                    "symbol": symbol,
                                    "open_orders": len(open_orders),
                                    "threshold": refill_threshold,
                                },
                            )
                            send_discord(
                                title="⛽ Rács utántöltése (Refill)",
                                description=(
                                    f"**Szimbólum:** {symbol}\n"
                                    f"**Nyitott orderek:** {len(open_orders)} (Küszöb: {refill_threshold})\n"
                                    f"**Állapot:** Hiányzó szintek pótolva."
                                ),
                                color=0x34495E,  # Sötétszürke/Kékesszürke
                            )
                            ensure_grid_orders(
                                ex, symbol, grid, mark, adj_equity, df, CFG
                            )
                            log_jsonl(
                                CFG["logging"]["jsonl_path"],
                                {
                                    "event": "GRID_REBUILD",
                                    "symbol": symbol,
                                    "grids": grids_count,
                                    "mark": mark,
                                    "bottom": bottom,
                                    "top": top,
                                    "step": step,
                                    "ts_utc": utc_now().isoformat(),
                                },
                            )

                    except Exception:
                        logger.exception("Hiba a nyitott orderek ellenőrzésekor")

                    # Ezeknek a fő ciklus végén, de a try-on belül kell lenniük
                    last_regime = regime

            err_count = 0
            time.sleep(poll_sec)

        except KeyboardInterrupt:
            logger.info("Bot leállítása felhasználói kérésre.")
            # A leállítási logikát érdemes a KeyboardInterrupt alá tenni
            send_discord(
                title="🛑 Bot leállítva",
                description=(
                    f"**Szimbólum:** {symbol}\n"
                    f"**Állapot:** Felhasználói kérésre a botleállt,"
                    f"az összes nyitott ordert töröltem."
                ),
                color=0x7F8C8D,
            )
            cancel_all_orders(ex, symbol)
            sys.exit(0)

        except Exception as e:
            err_count += 1
            logger.exception("Kritikus hiba a főciklusban")

            if err_count > 10:
                logger.critical("Túl sok hiba, vészleállás.")
                send_discord(
                    title="💀 KRITIKUS VÉSZLEÁLLÁS",
                    description=(
                        f"**{symbol}**: A bot elvérzett {err_count} hiba után.\n"
                        f"Hiba: {str(e)}"
                    ),
                    color=0x000000,
                )
                sys.exit(1)

            # Hiba esetén várakozás a következő próbálkozás előtt
            time.sleep(min(poll_sec * err_count, 60))


if __name__ == "__main__":
    run()
