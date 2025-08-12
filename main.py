import os
import time
import json
from datetime import datetime
from binance.exceptions import BinanceAPIException
from dotenv import load_dotenv
from binance.client import Client

load_dotenv()

api_key = os.getenv("BINANCE_TEST_NET_KEY_API")
api_secret = os.getenv("BINANCE_TEST_NET_KEY_API_SECRET")

if not api_key or not api_secret:
    raise ValueError("Error: api_key or api_secret not provided")

client = Client(api_key, api_secret, testnet=True)
symbol = os.getenv("SYMBOL", "BTCUSDT").upper()

# Strategy and risk parameters
TRADE_QTY = float(os.getenv("TRADE_QTY", "0.001"))
SMA_SHORT = int(os.getenv("SMA_SHORT", "20"))
SMA_LONG = int(os.getenv("SMA_LONG", "50"))
VOL_SMA_SHORT = int(os.getenv("VOL_SMA_SHORT", "20"))
VOL_SMA_LONG = int(os.getenv("VOL_SMA_LONG", "50"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.0045"))  # 0.45%
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "0.009"))  # 0.9%
COOLDOWN_SEC = int(os.getenv("COOLDOWN_SEC", "180"))
USE_BAR_CLOSE = os.getenv("USE_BAR_CLOSE", "true").lower() == "true"
HTF_INTERVAL = os.getenv("HTF_INTERVAL", Client.KLINE_INTERVAL_5MINUTE)
ATR_PERIOD = int(os.getenv("ATR_PERIOD", "14"))
ATR_MULT_SL = float(os.getenv("ATR_MULT_SL", "1.2"))
ATR_MULT_TP = float(os.getenv("ATR_MULT_TP", "2.0"))
_last_trade_ts = 0.0

# Exchange filters cache
_symbol_filters_cache: dict[str, dict] = {}

def _get_symbol_filters(sym: str) -> dict:
    if sym in _symbol_filters_cache:
        return _symbol_filters_cache[sym]
    info = client.get_symbol_info(sym)
    if not info:
        raise ValueError(f"Symbol info not found for {sym}")
    filters = {f["filterType"]: f for f in info.get("filters", [])}
    _symbol_filters_cache[sym] = filters
    return filters

def _round_step(value: float, step: float) -> float:
    if step <= 0:
        return value
    return (int(value / step)) * step

def _apply_symbol_filters(sym: str, side: str, qty: float, price: float | None = None) -> tuple[float, float | None, str | None]:
    """Return (adj_qty, adj_price, error) after applying LOT_SIZE, MIN_NOTIONAL, PRICE_FILTER.
    For market orders, price is only used to validate MIN_NOTIONAL.
    """
    filters = _get_symbol_filters(sym)
    lot = filters.get("LOT_SIZE", {})
    step_size = float(lot.get("stepSize", 0.0) or 0.0)
    min_qty = float(lot.get("minQty", 0.0) or 0.0)
    max_qty = float(lot.get("maxQty", 0.0) or 0.0)
    adj_qty = qty
    if step_size > 0:
        adj_qty = _round_step(adj_qty, step_size)
    if min_qty > 0 and adj_qty < min_qty:
        return adj_qty, price, f"Qty {adj_qty} below minQty {min_qty}"
    if max_qty > 0 and adj_qty > max_qty:
        adj_qty = max_qty

    # MIN_NOTIONAL validation
    min_notional = filters.get("MIN_NOTIONAL") or filters.get("NOTIONAL")
    if min_notional:
        min_not = float(min_notional.get("minNotional") or min_notional.get("notional", 0.0) or 0.0)
        if price is not None and adj_qty * price < min_not:
            return adj_qty, price, f"Notional {adj_qty*price:.4f} below minimum {min_not}"

    # PRICE_FILTER (for limit orders; market we can ignore adjusting price)
    if price is not None:
        pf = filters.get("PRICE_FILTER", {})
        tick = float(pf.get("tickSize", 0.0) or 0.0)
        if tick > 0:
            price = _round_step(price, tick)

    return adj_qty, price, None

# Trading performance tracking
# Persist trade history next to this script (not the current working directory)
TRADE_HISTORY_FILE = os.path.join(os.path.dirname(__file__), "trade_history.json")


def load_trade_history():
    """Load trade history from file"""
    try:
        with open(TRADE_HISTORY_FILE, "r") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_trade_history(trades):
    """Save trade history to file"""
    with open(TRADE_HISTORY_FILE, "w") as f:
        json.dump(trades, f, indent=2)


def record_trade(side, quantity, price, order_id, timestamp=None):
    """Record a new trade"""
    if timestamp is None:
        timestamp = datetime.now().isoformat()

    trades = load_trade_history()

    trade = {
        "id": order_id,
        "side": side,
        "quantity": quantity,
        "price": price,
        "timestamp": timestamp,
        "value": quantity * price,
    }

    trades.append(trade)
    save_trade_history(trades)
    print(f"Trade recorded: {side} {quantity} BTC at ${price:.2f}")


def calculate_pnl():
    """Calculate realized and unrealized PnL using FIFO matching of buys and sells.

    Returns dict with keys:
    - total_pnl: realized PnL (USDT)
    - total_trades: number of matched sell lots (trades contributing to realized PnL)
    - winning_trades, losing_trades, win_rate
    - open_position_qty, avg_entry_price, unrealized_pnl (based on current price)
    - current_price
    """
    trades = load_trade_history()
    current_price = get_current_price()

    if not trades:
        return {
            "total_pnl": 0.0,
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "win_rate": 0.0,
            "open_position_qty": 0.0,
            "avg_entry_price": 0.0,
            "unrealized_pnl": 0.0,
            "current_price": current_price or 0.0,
        }

    # Sort by timestamp to ensure correct order
    trades_sorted = sorted(trades, key=lambda t: t.get("timestamp", ""))

    open_lots: list[dict] = []  # each: {qty, price}
    realized_pnl = 0.0
    total_matched = 0
    winning = 0
    losing = 0

    for t in trades_sorted:
        side = t["side"].upper()
        qty = float(t["quantity"])
        price = float(t["price"])
        if side == "BUY":
            open_lots.append({"qty": qty, "price": price})
        elif side == "SELL":
            qty_to_close = qty
            trade_pnl = 0.0
            matched = False
            while qty_to_close > 1e-12 and open_lots:
                lot = open_lots[0]
                lot_qty = lot["qty"]
                lot_price = lot["price"]
                take_qty = min(lot_qty, qty_to_close)
                trade_pnl += (price - lot_price) * take_qty
                lot["qty"] -= take_qty
                qty_to_close -= take_qty
                matched = True
                if lot["qty"] <= 1e-12:
                    open_lots.pop(0)
            if matched:
                realized_pnl += trade_pnl
                total_matched += 1
                if trade_pnl > 0:
                    winning += 1
                elif trade_pnl < 0:
                    losing += 1

    open_qty = sum(lot["qty"] for lot in open_lots)
    if open_qty > 0:
        cost_sum = sum(lot["qty"] * lot["price"] for lot in open_lots)
        avg_entry = cost_sum / open_qty
    else:
        avg_entry = 0.0

    unrealized = 0.0
    if current_price is not None and open_qty > 0:
        unrealized = (float(current_price) - avg_entry) * open_qty

    win_rate = (winning / total_matched * 100.0) if total_matched > 0 else 0.0

    return {
        "total_pnl": realized_pnl,
        "total_trades": total_matched,
        "winning_trades": winning,
        "losing_trades": losing,
        "win_rate": win_rate,
        "open_position_qty": open_qty,
        "avg_entry_price": avg_entry,
        "unrealized_pnl": unrealized,
        "current_price": float(current_price) if current_price is not None else 0.0,
    }


def display_performance():
    """Display trading performance statistics"""
    pnl_data = calculate_pnl()

    print("\n" + "=" * 50)
    print("TRADING PERFORMANCE SUMMARY")
    print("=" * 50)
    print(f"Realized P&L: ${pnl_data['total_pnl']:.4f}")
    print(f"Completed Trades: {pnl_data['total_trades']}")
    print(f"Winning Trades: {pnl_data['winning_trades']}")
    print(f"Losing Trades: {pnl_data['losing_trades']}")
    print(f"Win Rate: {pnl_data['win_rate']:.1f}%")
    # Open position stats
    if pnl_data["open_position_qty"] > 0:
        print("-" * 50)
        print(
            f"Open Position: {pnl_data['open_position_qty']:.6f} BTC @ ${pnl_data['avg_entry_price']:.2f}"
        )
        print(
            f"Current: ${pnl_data['current_price']:.2f} | Unrealized: ${pnl_data['unrealized_pnl']:.4f}"
        )

    if pnl_data["total_pnl"] > 0:
        print("Status: PROFITABLE 🟢")
    elif pnl_data["total_pnl"] < 0:
        print("Status: LOSSES 🔴")
    else:
        print("Status: BREAK EVEN ⚪")
    print("=" * 50)


def display_trade_history():
    """Display detailed trade history"""
    trades = load_trade_history()

    if not trades:
        print("No trades recorded yet.")
        return

    print("\n" + "=" * 80)
    print("DETAILED TRADE HISTORY")
    print("=" * 80)
    print(
        f"{'Date':<20} {'Side':<6} {'Quantity':<10} {'Price':<10} {'Value':<12} {'ID':<15}"
    )
    print("-" * 80)

    for trade in trades[-10:]:  # Show last 10 trades
        date = datetime.fromisoformat(trade["timestamp"]).strftime("%Y-%m-%d %H:%M:%S")
        print(
            f"{date:<20} {trade['side']:<6} {trade['quantity']:<10.6f} ${trade['price']:<9.2f} ${trade['value']:<11.2f} {trade['id']:<15}"
        )

    print("=" * 80)


def get_balance():
    account_info = client.get_account()
    balances = account_info["balances"]

    for asset in balances:
        if asset["asset"] in ["BTC", "USDT"]:
            print(
                f"{asset['asset']} - Free: {asset['free']}, Locked: {asset['locked']}"
            )


def get_current_price():
    """Return the latest price as float for the configured symbol."""
    try:
        ticker = client.get_symbol_ticker(symbol=symbol)
        price = float(ticker["price"])  # type: ignore[index]
        print(f"Price {symbol}: {price}")
        return price
    except BinanceAPIException as e:
        print(f"Binance API error while fetching price: {e}")
    except Exception as e:
        print(f"Unexpected error while fetching price: {e}")
    return None


def _calc_atr(candles, period: int) -> float | None:
    if len(candles) < period + 1:
        return None
    trs = []
    for i in range(1, len(candles)):
        high = float(candles[i][2])
        low = float(candles[i][3])
        prev_close = float(candles[i-1][4])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    trs = trs[-period:]
    if not trs:
        return None
    return sum(trs) / len(trs)


def analyze_market():
    """Analyze market using SMA crossover and volume confirmation.

    - Buy when short SMA crosses above long SMA and volume short > volume long, no open position
    - Sell when short SMA below long SMA OR stop-loss/take-profit hit, with open position
    - Enforce cooldown between trades
    """
    global _last_trade_ts
    interval = Client.KLINE_INTERVAL_1MINUTE
    limit = max(SMA_LONG, VOL_SMA_LONG, ATR_PERIOD + 1) + 5
    candles = client.get_klines(symbol=symbol, interval=interval, limit=limit)

    closes = [float(c[4]) for c in candles]
    vols = [float(c[5]) for c in candles]

    if len(closes) < max(SMA_LONG, VOL_SMA_LONG):
        print("Not enough data to compute indicators; holding.")
        return

    def sma(series: list[float], window: int) -> float:
        return sum(series[-window:]) / window

    # If using bar-close confirmation, drop the last (possibly open) candle
    use_closes = closes[:-1] if USE_BAR_CLOSE and len(closes) > 1 else closes
    use_vols = vols[:-1] if USE_BAR_CLOSE and len(vols) > 1 else vols
    use_candles = candles[:-1] if USE_BAR_CLOSE and len(candles) > 1 else candles

    sma_s = sma(use_closes, SMA_SHORT)
    sma_l = sma(use_closes, SMA_LONG)
    vol_s = sma(use_vols, VOL_SMA_SHORT)
    vol_l = sma(use_vols, VOL_SMA_LONG)
    price = use_closes[-1]
    atr = _calc_atr(use_candles, ATR_PERIOD)

    # Position state from history (FIFO open lots)
    pnl = calculate_pnl()
    open_qty = pnl.get("open_position_qty", 0.0)
    avg_entry = pnl.get("avg_entry_price", 0.0)

    print(
        f"SMA{SMA_SHORT}/{SMA_LONG}: {sma_s:.2f}/{sma_l:.2f} | VolSMA{VOL_SMA_SHORT}/{VOL_SMA_LONG}: {vol_s:.2f}/{vol_l:.2f} | Price: {price:.2f} | OpenQty: {open_qty:.6f}"
    )

    # Higher timeframe trend filter
    try:
        htf_candles = client.get_klines(symbol=symbol, interval=HTF_INTERVAL, limit=max(50, SMA_LONG))
        htf_closes = [float(c[4]) for c in htf_candles]
        # Apply bar-close for HTF as well
        if USE_BAR_CLOSE and len(htf_closes) > 1:
            htf_closes = htf_closes[:-1]
        def htf_sma(window: int) -> float:
            return sum(htf_closes[-window:]) / window
        htf_s = htf_sma(min(20, len(htf_closes))) if len(htf_closes) >= 20 else sma_s
        htf_l = htf_sma(min(50, len(htf_closes))) if len(htf_closes) >= 50 else sma_l
    except Exception:
        htf_s, htf_l = sma_s, sma_l

    trend_ok = htf_s > htf_l

    now = time.time()
    if now - _last_trade_ts < COOLDOWN_SEC:
        remaining = int(COOLDOWN_SEC - (now - _last_trade_ts))
        print(f"Cooldown active ({remaining}s left); holding.")
        return

    # BUY logic
    if open_qty <= 1e-8 and sma_s > sma_l and vol_s > vol_l and trend_ok:
        if USE_BAR_CLOSE:
            # Require last candle to be closed; approximate by checking kline open time cadence
            pass
        print("Signal: BUY (SMA+Vol with HTF trend)")
        # Ensure filters and notional are respected
        adj_qty, _, err = _apply_symbol_filters(symbol, "BUY", TRADE_QTY, price=price)
        if err:
            print(f"Cannot BUY: {err}")
            return
        place_order("BUY", adj_qty)
        _last_trade_ts = time.time()
        return

    # SELL logic
    if open_qty > 1e-8:
        # ATR-based dynamic SL/TP if ATR available; otherwise fallback to pct
        if atr is not None and avg_entry > 0:
            sl_px = avg_entry - ATR_MULT_SL * atr
            tp_px = avg_entry + ATR_MULT_TP * atr
            stop_hit = price <= sl_px
            tp_hit = price >= tp_px
        else:
            stop_hit = avg_entry > 0 and price <= avg_entry * (1 - STOP_LOSS_PCT)
            tp_hit = avg_entry > 0 and price >= avg_entry * (1 + TAKE_PROFIT_PCT)
        trend_down = sma_s < sma_l
        if stop_hit or tp_hit or trend_down:
            reason = (
                "STOP-LOSS" if stop_hit else "TAKE-PROFIT" if tp_hit else "SMA trend down"
            )
            print(f"Signal: SELL ({reason})")
            qty = min(open_qty, TRADE_QTY)
            # round to 6 decimals to meet step sizes for BTC
            qty = float(f"{qty:.6f}")
            if qty > 0:
                adj_qty, _, err = _apply_symbol_filters(symbol, "SELL", qty, price=price)
                if err:
                    print(f"Cannot SELL: {err}")
                    return
                place_order("SELL", adj_qty)
                _last_trade_ts = time.time()
                return

    print("Recommendation: HOLD")


def _extract_execution_price(order: dict, fallback_price: float | None = None) -> float | None:
    """Attempt to compute the average execution price from the order response.

    Tries, in order:
    - Average of fills (sum(price*qty)/sum(qty)) if present
    - cummulativeQuoteQty / executedQty if both are present and executedQty > 0
    - fallback_price
    """
    try:
        fills = order.get("fills")
        if fills:
            sum_px_qty = 0.0
            sum_qty = 0.0
            for f in fills:
                # Some responses return strings
                px = float(f.get("price") or 0.0)
                qty = float(f.get("qty") or f.get("quantity") or 0.0)
                sum_px_qty += px * qty
                sum_qty += qty
            if sum_qty > 0:
                return sum_px_qty / sum_qty

        executed_qty = float(order.get("executedQty") or 0.0)
        cumm_quote = float(order.get("cummulativeQuoteQty") or 0.0)
        if executed_qty > 0 and cumm_quote > 0:
            return cumm_quote / executed_qty
    except Exception:
        pass
    return fallback_price


def place_order(side, quantity=0.001):
    account_info = client.get_account()
    balances = account_info["balances"]

    asset = "USDT" if side == "BUY" else "BTC"
    free_balance = 0.0

    for b in balances:
        if b["asset"] == asset:
            free_balance = float(b["free"])
            break

    latest_price = get_current_price()

    if side == "BUY":
        if latest_price is None:
            print("Could not get current price")
            return
        cost = latest_price * quantity

        if free_balance < cost:
            print(
                f"Not enough USDT balance to buy {quantity} BTC (need {cost:.4f}, have {free_balance:.4f})"
            )
            return
    elif side == "SELL":
        if free_balance < quantity:
            print(
                f"Not enough BTC balance to sell {quantity} BTC (have {free_balance:.4f})"
            )
            return

    try:
        # Apply symbol filters before sending order
        adj_qty, _, err = _apply_symbol_filters(symbol, side, quantity, price=latest_price)
        if err:
            print(f"Order blocked: {err}")
            return
        order = client.create_order(
            symbol=symbol, side=side, type=Client.ORDER_TYPE_MARKET, quantity=adj_qty
        )
        print(f"Order placed: {side} {adj_qty} BTC")
        print(order)

        # Determine the best estimate for execution price and record the trade
        exec_price = _extract_execution_price(order, fallback_price=latest_price)
        if exec_price is None:
            print("Warning: Could not determine execution price; skipping trade record.")
        else:
            record_trade(side, adj_qty, float(exec_price), order["orderId"])

    except BinanceAPIException as e:
        print(f"Binance API error: {e}")
    except Exception as e:
        print(f"Other error: {e}")


def run_bot():
    while True:
        print("Running market analysis...")
        analyze_market()
        print("Waiting 60 seconds before next check...\n")
        time.sleep(60)  # пауза на 60 секунд


def main_menu():
    """Main menu for the trading bot"""
    while True:
        print("\n" + "=" * 50)
        print("CRYPTO TRADING BOT")
        print("=" * 50)
        print("1. Check Balance")
        print("2. Get Current Price")
        print("3. Analyze Market")
        print("4. Place Manual Order")
        print("5. View Performance")
        print("6. View Trade History")
        print("7. Run Auto Trading Bot")
        print("8. Exit")
        print("=" * 50)

        choice = input("Enter your choice (1-8): ").strip()

        if choice == "1":
            get_balance()
        elif choice == "2":
            get_current_price()
        elif choice == "3":
            analyze_market()
        elif choice == "4":
            side = input("Enter side (BUY/SELL): ").upper()
            if side in ["BUY", "SELL"]:
                try:
                    quantity = float(
                        input("Enter quantity (default 0.001): ") or "0.001"
                    )
                    place_order(side, quantity)
                except ValueError:
                    print("Invalid quantity")
            else:
                print("Invalid side")
        elif choice == "5":
            display_performance()
        elif choice == "6":
            display_trade_history()
        elif choice == "7":
            print("Starting auto trading bot... Press Ctrl+C to stop")
            try:
                run_bot()
            except KeyboardInterrupt:
                print("\nAuto trading stopped by user")
        elif choice == "8":
            print("Goodbye!")
            break
        else:
            print("Invalid choice. Please try again.")


if __name__ == "__main__":
    main_menu()
