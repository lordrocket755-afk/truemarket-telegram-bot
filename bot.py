"""True Markets Orderbook Arena Telegram trading bot.

Limit-order manual trading + automated 2-minute buy/sell loop, dry-run by default.
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from decimal import Decimal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import rules
from engine import Engine, TradeError, to_dec, usd
from rules import D, fmt
from store import Store
from tmauth import AuthError, TrueMarketsAuth, load_key_from_env
from tmclient import ARENA_SYMBOLS, LOW_LIQ_SYMBOLS, TMError, TrueMarketsClient

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("truemarket.bot")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def env_bool(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def allowed_ids_from_env() -> set[int]:
    raw = os.environ.get("ALLOWED_TELEGRAM_USER_IDS", "")
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


# ---------------- access control ----------------
def is_authorized(store: Store, user_id: int) -> bool:
    env_ids = allowed_ids_from_env()
    if env_ids:
        return user_id in env_ids
    owner = store.get_setting("owner_id")
    if owner:
        return user_id == int(owner)
    first = store.get_setting("first_user_id")
    if not first:
        store.set_setting("first_user_id", str(user_id))
        return True
    return user_id == int(first)


async def guard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    store: Store = context.application.bot_data["store"]
    user = update.effective_user
    if user and is_authorized(store, user.id):
        return True
    log.warning("ignored unauthorized user %s", user.id if user else "?")
    return False


# ---------------- keyboards ----------------
def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Markets", callback_data="m:all"),
         InlineKeyboardButton("🔥 10× books", callback_data="m:10x")],
        [InlineKeyboardButton("📑 Orders", callback_data="orders"),
         InlineKeyboardButton("💰 Balance", callback_data="balance")],
        [InlineKeyboardButton("📦 Positions", callback_data="positions"),
         InlineKeyboardButton("📊 Volume", callback_data="volume")],
        [InlineKeyboardButton("📈 Stats", callback_data="stats"),
         InlineKeyboardButton("⚙️ Limits", callback_data="limits")],
        [InlineKeyboardButton("🤖 Auto Trade", callback_data="auto"),
         InlineKeyboardButton("🛑 Stop Auto", callback_data="autostop")],
        [InlineKeyboardButton("🤖 Auto status", callback_data="autostatus"),
         InlineKeyboardButton("🛑 STOP ALL (kill switch)", callback_data="stop")],
    ])


def markets_keyboard(symbols: list[str]) -> InlineKeyboardMarkup:
    rows = []
    row = []
    for s in symbols:
        label = f"{s} 10×" if s in LOW_LIQ_SYMBOLS else s
        row.append(InlineKeyboardButton(label, callback_data=f"s:{s}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("All", callback_data="m:all"),
                 InlineKeyboardButton("10× only", callback_data="m:10x"),
                 InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def symbol_keyboard(sym: str, engine: Engine) -> InlineKeyboardMarkup:
    lim = engine.limits()["max_order"]
    amounts = [a for a in (D(5), D(10), D(25), D(50)) if a <= lim][:3] or [lim]
    rows = [[InlineKeyboardButton(f"Buy ${fmt(a)}", callback_data=f"b:{sym}:{fmt(a)}") for a in amounts]]
    rows.append([InlineKeyboardButton("Sell 50% (limit)", callback_data=f"s50:{sym}"),
                 InlineKeyboardButton("Sell all (limit)", callback_data=f"sa:{sym}")])
    rows.append([InlineKeyboardButton("⚡ Market sell all", callback_data=f"ms:{sym}"),
                 InlineKeyboardButton("🤖 Auto…", callback_data=f"au:{sym}")])
    rows.append([InlineKeyboardButton("⬅️ Markets", callback_data="m:all"),
                 InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


AUTO_MARKETS = ["NVDAC", "TSLAC", "AMZNC", "AAPLC", "GOOGLC", "MSTRC", "METAC", "PLTRC", "SPCXC", "MUC",
                "NVDA", "TSLA", "MSFTC", "AMDC", "HOODC", "QQQ", "SPY", "MSTR", "SNDKC", "ANTC"]
AUTO_SIZES = [D(5), D(10), D(15), D(20), D(25)]
AUTO_DELAYS = [(30, "30s"), (60, "1 min"), (120, "2 min"), (300, "5 min")]


def auto_running_rows(engine: Engine) -> list[list[InlineKeyboardButton]]:
    rows = []
    for j in engine.auto_status():
        rows.append([InlineKeyboardButton(f"🛑 Stop {j['symbol']} auto", callback_data=f"axs:{j['symbol']}")])
    return rows


def auto_market_keyboard(engine: Engine) -> InlineKeyboardMarkup:
    rows, row = [], []
    for sym in AUTO_MARKETS:
        row.append(InlineKeyboardButton(sym, callback_data=f"am:{sym}"))
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows += auto_running_rows(engine)
    rows.append([InlineKeyboardButton("🤖 Auto status", callback_data="autostatus"),
                 InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def auto_size_keyboard(sym: str, engine: Engine) -> InlineKeyboardMarkup:
    lim = engine.limits()["max_order"]
    sizes = [a for a in AUTO_SIZES if a <= lim] or [lim]
    rows = [[InlineKeyboardButton(f"${fmt(a)}", callback_data=f"as:{sym}:{fmt(a)}") for a in sizes]]
    rows.append([InlineKeyboardButton("⬅️ Markets", callback_data="auto"),
                 InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def auto_delay_keyboard(sym: str, amt: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(label, callback_data=f"ad:{sym}:{amt}:{sec}") for sec, label in AUTO_DELAYS[:2]],
            [InlineKeyboardButton(label, callback_data=f"ad:{sym}:{amt}:{sec}") for sec, label in AUTO_DELAYS[2:]]]
    rows.append([InlineKeyboardButton("⬅️ Size", callback_data=f"am:{sym}"),
                 InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def auto_confirm_keyboard(sym: str, amt: str, delay: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("▶️ Start Auto Trade", callback_data=f"ag:{sym}:{amt}:{delay}")],
        [InlineKeyboardButton("⬅️ Delay", callback_data=f"as:{sym}:{amt}"),
         InlineKeyboardButton("❌ Cancel", callback_data="menu")],
    ])


def auto_running_keyboard(engine: Engine) -> InlineKeyboardMarkup:
    rows = auto_running_rows(engine)
    rows.append([InlineKeyboardButton("🤖 Start another", callback_data="auto"),
                 InlineKeyboardButton("🛑 Stop Auto", callback_data="autostop")])
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="menu")])
    return InlineKeyboardMarkup(rows)


def delay_label(sec) -> str:
    sec = int(float(sec))
    return f"{sec}s" if sec < 60 else (f"{sec // 60} min" if sec % 60 == 0 else f"{sec // 60}m {sec % 60}s")


def auto_menu_text(engine: Engine) -> str:
    text = (f"<b>🤖 Auto Trade</b> · {mode_tag(engine)}\n\n"
            "The bot trades by itself: limit <b>buy at the live ask</b> → hold for the delay → "
            "limit <b>sell at the live bid</b> → repeat until you tap 🛑 Stop Auto.\n\n"
            "<b>Step 1/3:</b> pick a market 👇")
    jobs = engine.auto_status()
    if jobs:
        text += "\n\n" + auto_status_text(engine)
    text += "\n\nOr type: <code>/auto TSLAC 10 120</code> (symbol, USD per trade, delay seconds)"
    return text


# ---------------- formatting ----------------
def esc(s) -> str:
    return html.escape(str(s))


def mode_tag(engine: Engine) -> str:
    return "🧪 DRY-RUN (paper)" if engine.is_dry else "🔴 LIVE (real funds)"


def order_line(o: dict) -> str:
    px = fmt(o["price"]) if o["price"] else "mkt"
    filled = f" filled {fmt(o['filled_qty'])}" if o["filled_qty"] else ""
    return (f"<code>{esc(o['id'])}</code> {esc(o['side'].upper())} {esc(o['symbol'])} {esc(o['type'])} "
            f"{fmt(o['qty'])} @ {px} · {esc(o['status'])}{filled}")


def order_result(o: dict, engine: Engine) -> str:
    tag = "🧪 " if o["mode"] == "dry" else "🔴 "
    px = o["avg_price"] or o["price"]
    val = (o["filled_qty"] or o["qty"]) * (px or D(0))
    lines = [f"{tag}<b>{esc(o['side'].upper())} {esc(o['symbol'])}</b> ({esc(o['type'])})",
             f"Order <code>{esc(o['id'])}</code> · status <b>{esc(o['status'])}</b>",
             f"Qty {fmt(o['qty'])}" + (f" · price {fmt(o['price'])}" if o["price"] else "")
             + (f" · avg fill {fmt(o['avg_price'])}" if o["avg_price"] else ""),
             f"Value ≈ {usd(val)}"]
    q = o.get("quote")
    if q:
        def f(v):
            return fmt(v) if v else "-"
        lines.append(f"Live book: bid {f(q.get('bid'))} · ask {f(q.get('ask'))} · mid {f(q.get('mid'))}")
        basis = o.get("price_basis")
        if o.get("price") and basis and basis != "market":
            label = "your price" if basis == "explicit" else basis
            lines.append(f"Limit price {fmt(o['price'])} ({label})")
    if o["status"] == "active":
        lines.append("Resting on the book. /orders to track, /cancel " + esc(o["id"]) + " to cancel.")
    return "\n".join(lines)


HELP = """<b>True Markets Arena trading bot</b>

<b>Manual (limit orders)</b>
/markets [10x|all] – the 20 Arena books with live prices
/buy &lt;symbol&gt; &lt;usd&gt; [price] – limit buy (price defaults to live price)
/sell &lt;symbol&gt; &lt;qty|all&gt; [price] – limit sell
/msell &lt;symbol&gt; &lt;qty|all&gt; – market sell
/orders – open orders
/cancel &lt;id|all&gt; – cancel order(s)
/balance · /positions · /volume · /stats

<b>Automation</b>
🤖 Tap <b>Auto Trade</b> below to start with buttons
/auto – open the Auto Trade picker
/auto &lt;symbol&gt; &lt;usd&gt; [delay_sec=120] [max_cycles=0] – start directly
/auto stop [symbol|all] · /auto status
🛑 Stop Auto – stops loops (a held position is sold first)
/stop – emergency kill switch (stops loops, cancels all orders)

<b>Safety</b>
/mode [dry|live] · /limits · /setlimit &lt;max_order|max_vol|max_loss&gt; &lt;usd&gt;
"""


# ---------------- views ----------------
async def markets_text(engine: Engine, which: str) -> tuple[str, list[str]]:
    assets = await engine.client.arena_assets()
    syms = [s for s in ARENA_SYMBOLS if which != "10x" or s in LOW_LIQ_SYMBOLS]
    prices = await asyncio.gather(*(engine.client.price(s) for s in syms), return_exceptions=True)
    lines = [f"<b>Orderbook Arena books</b> · {mode_tag(engine)}", "<pre>SYM     PRICE      24h    STATUS"]
    for s, p in zip(syms, prices):
        a = assets.get(s)
        status = "n/a" if not a else ("ok" if a.get("tradeable") else "NOT TRADEABLE")
        if isinstance(p, Exception):
            price_s, chg_s = "?", ""
        else:
            price_s = f"{p['last']:.2f}"
            chg_s = f"{p['change_24h_pct']:+.1f}%" if p.get("change_24h_pct") is not None else ""
        badge = " 10x" if s in LOW_LIQ_SYMBOLS else ""
        lines.append(f"{s:<7} {price_s:>8} {chg_s:>7}  {status}{badge}")
    lines.append("</pre>")
    lines.append("10x = low-liquidity book (10× Arena points). Tap a symbol to trade.")
    return "\n".join(lines), syms


async def symbol_text(engine: Engine, sym: str) -> str:
    a = await engine.arena_asset(sym)
    p = await engine.client.price(sym)
    held = await engine.available(sym, "sell")
    badge = " · 🔥 10× low-liquidity book" if sym in LOW_LIQ_SYMBOLS else ""
    chg = f" ({p['change_24h_pct']:+.2f}% 24h)" if p.get("change_24h_pct") is not None else ""
    return (f"<b>{esc(sym)}</b> – {esc(a.get('name', ''))}{badge}\n"
            f"Live price {fmt(p['last'])}{chg}\n"
            f"Tradeable: {'yes' if a.get('tradeable') else 'NO'} · {mode_tag(engine)}\n"
            f"You hold {fmt(max(held, D(0)))} {esc(sym)}\n\n"
            f"Or type: /buy {esc(sym)} 10   /sell {esc(sym)} all   /msell {esc(sym)} all")


async def orders_text(engine: Engine) -> str:
    orders = await engine.open_orders()
    if not orders:
        return f"No open orders. · {mode_tag(engine)}"
    return f"<b>Open orders</b> · {mode_tag(engine)}\n" + "\n".join(order_line(o) for o in orders)


async def balance_text(engine: Engine) -> str:
    if engine.is_dry:
        cash, qty, cost = engine.paper_state()
        res_usdc, _ = engine.paper_reserved()
        lines = [f"<b>Balance</b> · {mode_tag(engine)}",
                 f"USDC total {usd(cash)} · available {usd(cash - res_usdc)}"]
        for s, q in sorted(qty.items()):
            if q > 0:
                lines.append(f"{esc(s)}: {fmt(q)}")
        return "\n".join(lines)
    bals = await engine.client.balances()
    lines = [f"<b>Balance</b> · {mode_tag(engine)}"]
    for b in bals:
        tot = D(str(b.get("total") or 0))
        if tot == 0:
            continue
        venue = b.get("venue") or ""
        lines.append(f"{esc(b.get('symbol'))} ({esc(venue)}): {fmt(tot)} · avail {fmt(D(str(b.get('available') or 0)))}")
    return "\n".join(lines) if len(lines) > 1 else lines[0] + "\nNo balances."


async def positions_text(engine: Engine) -> str:
    lines = [f"<b>Positions</b> · {mode_tag(engine)}"]
    holdings: dict[str, D] = {}
    cost: dict[str, D] = {}
    tracked_qty: dict[str, D] = {}
    if engine.is_dry:
        _, holdings, cost = engine.paper_state()
    else:
        for b in await engine.client.balances():
            s = str(b.get("symbol", "")).upper()
            if s in ARENA_SYMBOLS:
                holdings[s] = holdings.get(s, D(0)) + D(str(b.get("total") or 0))
        q: dict[str, D] = {}
        c: dict[str, D] = {}
        for o in engine.store.filled_orders_chrono("live"):
            fq = D(o["filled_qty"])
            px = D(o["avg_price"] or o["price"] or 0)
            if o["side"] == "buy":
                q[o["symbol"]] = q.get(o["symbol"], D(0)) + fq
                c[o["symbol"]] = c.get(o["symbol"], D(0)) + fq * px
            else:
                held = q.get(o["symbol"], D(0))
                if held > 0:
                    c[o["symbol"]] = c.get(o["symbol"], D(0)) * max(held - fq, D(0)) / held
                q[o["symbol"]] = max(held - fq, D(0))
        cost = c
        tracked_qty = q
    any_pos = False
    for s, qty in sorted(holdings.items()):
        if qty <= 0:
            continue
        any_pos = True
        try:
            last = await engine.live_price(s)
        except Exception:  # noqa: BLE001
            last = None
        basis_qty = qty if engine.is_dry else tracked_qty.get(s, D(0))
        avg = (cost.get(s, D(0)) / basis_qty) if basis_qty > 0 else None
        line = f"{esc(s)}: {fmt(qty)}"
        if last is not None:
            line += f" · {usd(qty * last)}"
        if avg is not None:
            line += f" · avg {fmt(avg)}"
            if last is not None:
                line += f" · uPnL {usd((last - avg) * min(qty, basis_qty))}"
        lines.append(line)
    if not any_pos:
        lines.append("No open positions.")
    return "\n".join(lines)


async def stats_text(engine: Engine) -> str:
    st = await engine.stats()
    return (f"<b>Stats</b> · {mode_tag(engine)}\n"
            f"Fills: {st['fills']} · auto cycles: {st['cycles']}\n"
            f"Volume: {usd(st['volume'])} (maker {usd(st['maker_volume'])}, taker {usd(st['taker_volume'])})\n"
            f"Realized PnL: {usd(st['realized_pnl'])}\n"
            f"Today: volume {usd(st['today_volume'])}, PnL {usd(st['today_pnl'])}\n"
            f"Est. Arena points: {st['points']:,.1f}\n"
            f"<i>Estimate from this bot's fills: 3 pts/$ maker, 1 pt/$ taker, ×10 on low-liquidity books. "
            f"Setter weighting isn't documented.</i>")


async def volume_text(engine: Engine) -> str:
    synced = True
    if not engine.is_dry:
        synced = await engine.sync_live_fills()
    import datetime
    today_start = datetime.datetime.now(datetime.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).timestamp()

    def summarize(mode: str) -> dict:
        rows = engine.store.filled_orders_chrono(mode)
        total = buy_v = sell_v = maker_v = taker_v = today_v = pts = D(0)
        by_sym: dict[str, list] = {}
        for o in rows:
            fq = D(o["filled_qty"] or 0)
            px = D(o["avg_price"] or o["price"] or 0)
            v = fq * px
            total += v
            if o["side"] == "buy":
                buy_v += v
            else:
                sell_v += v
            if o.get("liquidity") == "maker":
                maker_v += v
            else:
                taker_v += v
            if (o.get("updated_at") or o.get("created_at") or 0) >= today_start:
                today_v += v
            if o.get("points"):
                pts += D(o["points"])
            sym = o["symbol"]
            entry = by_sym.setdefault(sym, [D(0), 0])
            entry[0] += v
            entry[1] += 1
        return {
            "total": total, "buy": buy_v, "sell": sell_v,
            "maker": maker_v, "taker": taker_v, "today": today_v,
            "pts": pts, "fills": len(rows), "by_sym": by_sym,
        }

    cur_mode = engine.mode
    other_mode = "live" if cur_mode == "dry" else "dry"
    cur = summarize(cur_mode)
    other = summarize(other_mode)
    lim = engine.limits()

    lines = [
        f"<b>📊 Total Volume</b> · {mode_tag(engine)}",
        f"<b>All-time volume:</b> {usd(cur['total'])} ({cur['fills']} fills)",
        f"  Buy: {usd(cur['buy'])} · Sell: {usd(cur['sell'])}",
        f"  Maker: {usd(cur['maker'])} · Taker: {usd(cur['taker'])}",
        f"<b>Today (UTC):</b> {usd(cur['today'])} / {usd(lim['max_vol'])} cap",
        f"<b>Est. Arena points:</b> {cur['pts']:,.1f}",
    ]
    if not engine.is_dry:
        lines.append("<i>From your True Markets CeFi order history (all filled orders on this account).</i>" if synced
                     else "<i>⚠️ Couldn't reach True Markets order history; showing this bot's locally recorded fills only.</i>")
    if cur["by_sym"]:
        lines.append("\n<b>By token:</b>")
        for sym, (vol, cnt) in sorted(cur["by_sym"].items(), key=lambda kv: kv[1][0], reverse=True)[:8]:
            badge = " 10×" if sym in LOW_LIQ_SYMBOLS else ""
            lines.append(f"  {esc(sym)}{badge}: {usd(vol)} ({cnt} fills)")
    else:
        lines.append("\nNo filled trades yet in this mode.")

    other_label = "Live" if other_mode == "live" else "Demo"
    lines.append(f"\n<i>{other_label} mode total: {usd(other['total'])} ({other['fills']} fills)</i>")
    return "\n".join(lines)


def auto_status_text(engine: Engine) -> str:
    jobs = engine.auto_status()
    lines = [f"<b>Auto loops</b> · {mode_tag(engine)}"]
    if not jobs:
        lines.append("None running.")
    for j in jobs:
        mc = j["max_cycles"] or "∞"
        lines.append(f"{esc(j['symbol'])}: {usd(j['usd'])}/trade · delay {int(j['delay'])}s · cycles {j['done']}/{mc} · {esc(j['state'])}")
    if engine.kill_switch:
        lines.append("🛑 Kill switch is active (cleared by /auto start).")
    recent = engine.store.list_cycles(engine.mode, 5)
    if recent:
        lines.append("\nRecent cycles:")
        for c in recent:
            lines.append(f"#{c['id']} {esc(c['symbol'])} {esc(c['status'])} buy {esc(c['buy_price'])} sell {esc(c['sell_price'] or '-')} "
                         f"PnL {usd(D(c['pnl'])) if c['pnl'] else '-'}")
    return "\n".join(lines)


def limits_text(engine: Engine) -> str:
    lim = engine.limits()
    return (f"<b>Safety limits</b>\nMax order: {usd(lim['max_order'])}\nMax daily volume: {usd(lim['max_vol'])}\n"
            f"Max daily loss: {usd(lim['max_loss'])}\n\nChange with /setlimit max_order 25")


# ---------------- command handlers ----------------
def E(context) -> Engine:
    return context.application.bot_data["engine"]


async def reply(update: Update, text: str, kb=None):
    target = update.effective_message
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
            return
        except Exception as exc:  # noqa: BLE001
            if "not modified" in str(exc).lower():
                return
    await target.reply_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    store: Store = context.application.bot_data["store"]
    uid = update.effective_user.id
    if not allowed_ids_from_env() and not store.get_setting("owner_id"):
        extra = (f"\n\nYour Telegram user ID is <code>{uid}</code>. "
                 "Tap 🔒 Lock to restrict this bot to you, or set ALLOWED_TELEGRAM_USER_IDS.")
        kb = list(main_menu().inline_keyboard) + [[InlineKeyboardButton("🔒 Lock bot to me", callback_data="lock")]]
        await reply(update, HELP + f"\nMode: {mode_tag(E(context))}" + extra, InlineKeyboardMarkup(kb))
        return
    await reply(update, HELP + f"\nMode: {mode_tag(E(context))}", main_menu())


async def cmd_markets(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    which = (context.args[0].lower() if context.args else "all")
    which = "10x" if which in ("10x", "10×", "low") else "all"
    text, syms = await markets_text(E(context), which)
    await reply(update, text, markets_keyboard(syms))


async def cmd_buy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    if len(context.args) < 2:
        await reply(update, "Usage: /buy &lt;symbol&gt; &lt;usd&gt; [price]")
        return
    try:
        price = to_dec(context.args[2], "price") if len(context.args) > 2 else None
        o = await E(context).buy(context.args[0], to_dec(context.args[1], "usd"), price)
        await reply(update, order_result(o, E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_sell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    if len(context.args) < 2:
        await reply(update, "Usage: /sell &lt;symbol&gt; &lt;qty|all&gt; [price]")
        return
    try:
        price = to_dec(context.args[2], "price") if len(context.args) > 2 else None
        o = await E(context).sell(context.args[0], context.args[1], price)
        await reply(update, order_result(o, E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_msell(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    if len(context.args) < 2:
        await reply(update, "Usage: /msell &lt;symbol&gt; &lt;qty|all&gt;")
        return
    try:
        o = await E(context).sell(context.args[0], context.args[1], None, market=True)
        await reply(update, order_result(o, E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_orders(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    try:
        await reply(update, await orders_text(E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    if not context.args:
        await reply(update, "Usage: /cancel &lt;id|all&gt;")
        return
    try:
        if context.args[0].lower() == "all":
            n = await E(context).cancel_all()
            await reply(update, f"Canceled {n} open order(s).", main_menu())
        else:
            o = await E(context).cancel(context.args[0])
            await reply(update, "Canceled:\n" + order_line(o), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    try:
        await reply(update, await balance_text(E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_positions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    try:
        await reply(update, await positions_text(E(context)), main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc))


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    await reply(update, await stats_text(E(context)), main_menu())


async def start_auto_and_reply(update: Update, engine: Engine, sym: str, amount: Decimal, delay: float,
                              max_cycles: int = 0):
    job = await engine.auto_start(sym, amount, delay, max_cycles, update.effective_chat.id)
    await reply(update, f"🤖 <b>Auto Trade started: {esc(job.symbol)}</b> · {mode_tag(engine)}\n"
                        f"{usd(job.usd_per_trade)} per trade · delay {delay_label(job.delay_sec)} · "
                        f"max cycles {job.max_cycles or '∞'}\n"
                        "Each cycle: limit buy at live ask → hold → limit sell at live bid.\n"
                        "You'll get an update after every buy and every completed cycle.\n\n"
                        "Tap 🛑 Stop Auto to stop.",
                auto_running_keyboard(engine))


def parse_delay(raw: str) -> float:
    raw = raw.strip().lower()
    if raw.endswith("m"):
        return float(raw[:-1]) * 60
    if raw.endswith("s"):
        return float(raw[:-1])
    return float(raw)


async def cmd_auto(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    engine = E(context)
    args = list(context.args or [])
    sub = args[0].lower() if args else ""
    try:
        if not args:
            await reply(update, auto_menu_text(engine), auto_market_keyboard(engine))
        elif sub == "stop":
            stopped = await engine.auto_stop(args[1] if len(args) > 1 else "all")
            await reply(update, (("🛑 Stopped: " + ", ".join(stopped)) if stopped else "No matching auto loop running.")
                        + "\n" + auto_status_text(engine), auto_running_keyboard(engine))
        elif sub == "status":
            await reply(update, auto_status_text(engine), auto_running_keyboard(engine))
        else:
            if sub == "start":
                args = args[1:]
            if len(args) < 2:
                await reply(update, auto_menu_text(engine) + "\n\nUsage: /auto &lt;symbol&gt; &lt;usd&gt; [delay_sec] [max_cycles]",
                            auto_market_keyboard(engine))
                return
            delay = parse_delay(args[2]) if len(args) > 2 else 120.0
            max_cycles = int(args[3]) if len(args) > 3 else 0
            await start_auto_and_reply(update, engine, args[0], to_dec(args[1], "usd_per_trade"), delay, max_cycles)
    except (TradeError, TMError, ValueError) as exc:
        await reply(update, "❌ " + esc(exc), auto_market_keyboard(engine))


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    await update.effective_message.reply_text("🛑 Kill switch: stopping all loops and canceling open orders…")
    res = await E(context).emergency_stop()
    held = ", ".join(f"{fmt(D(v))} {s}" for s, v in res["held"].items())
    text = (f"🛑 <b>Emergency stop done</b>\nLoops stopped: {esc(', '.join(res['loops']) or 'none')}\n"
            f"Open orders canceled: {esc(res['canceled'])}")
    if held:
        text += f"\n⚠️ Still held from a loop: {esc(held)}"
    await update.effective_message.reply_text(text, reply_markup=main_menu(), parse_mode=ParseMode.HTML)


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    engine = E(context)
    if not context.args:
        await reply(update, f"Current mode: {mode_tag(engine)}\nUse /mode dry or /mode live.")
        return
    want = context.args[0].lower()
    if want in ("dry", "paper", "dry-run"):
        try:
            engine.set_mode("dry")
            await reply(update, "Switched to 🧪 DRY-RUN (paper).", main_menu())
        except TradeError as exc:
            await reply(update, "❌ " + esc(exc))
        return
    if want == "live":
        if not engine.client.has_key:
            await reply(update, "❌ Live mode needs a True Markets API key. Set TRUEMARKET_API_KEY_JSON or TRUEMARKET_API_KEY_FILE.")
            return
        try:
            await engine.client.auth.access_token()
        except Exception as exc:  # noqa: BLE001
            await reply(update, f"❌ API key check failed ({esc(type(exc).__name__)}). Live mode not enabled.")
            return
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Yes, trade real funds", callback_data="live:yes"),
                                    InlineKeyboardButton("Cancel", callback_data="live:no")]])
        await reply(update, "⚠️ <b>Switch to LIVE mode?</b>\nOrders will use real funds on your True Markets account.", kb)
        return
    await reply(update, "Usage: /mode [dry|live]")


async def cmd_volume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    await reply(update, await volume_text(E(context)), main_menu())


async def cmd_limits(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    await reply(update, limits_text(E(context)))


async def cmd_setlimit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update, context):
        return
    if len(context.args) < 2:
        await reply(update, "Usage: /setlimit &lt;max_order|max_vol|max_loss&gt; &lt;usd&gt;")
        return
    try:
        E(context).set_limit(context.args[0].lower(), to_dec(context.args[1], "usd"))
        await reply(update, limits_text(E(context)))
    except TradeError as exc:
        await reply(update, "❌ " + esc(exc))


# ---------------- callbacks ----------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data0 = q.data or ""
    try:
        if data0.startswith(("b:", "s50:", "sa:", "ms:", "ag:")):
            await q.answer("⏳ Placing order…")
        else:
            await q.answer()
    except Exception:  # noqa: BLE001
        pass
    if not await guard(update, context):
        return
    # Double-tap protection: ignore an identical trade tap repeated within 3 seconds.
    if data0.startswith(("b:", "s50:", "sa:", "ms:", "ag:")) and update.effective_user:
        taps = context.application.bot_data.setdefault("recent_taps", {})
        key = (update.effective_user.id, data0)
        now = time.monotonic()
        if now - taps.get(key, 0.0) < 3.0:
            log.info("ignored double tap %s", data0)
            return
        taps[key] = now
        for k in [k for k, t in taps.items() if now - t > 30]:
            taps.pop(k, None)
    engine = E(context)
    if update.effective_chat:
        context.application.bot_data["store"].set_setting("notify_chat_id", str(update.effective_chat.id))
    store: Store = context.application.bot_data["store"]
    data = q.data or ""
    try:
        if data == "menu":
            await reply(update, HELP + f"\nMode: {mode_tag(engine)}", main_menu())
        elif data.startswith("m:"):
            text, syms = await markets_text(engine, data[2:])
            await reply(update, text, markets_keyboard(syms))
        elif data.startswith("s:"):
            sym = data[2:]
            await reply(update, await symbol_text(engine, sym), symbol_keyboard(sym, engine))
        elif data.startswith("b:"):
            _, sym, amt = data.split(":")
            o = await engine.buy(sym, D(amt))
            await reply(update, order_result(o, engine), symbol_keyboard(sym, engine))
        elif data.startswith("s50:") or data.startswith("sa:"):
            sym = data.split(":")[1]
            avail = await engine.available(sym, "sell")
            qty = avail / 2 if data.startswith("s50:") else avail
            if qty <= 0:
                await reply(update, f"No {esc(sym)} available to sell.", symbol_keyboard(sym, engine))
            else:
                o = await engine.sell(sym, fmt(qty))
                await reply(update, order_result(o, engine), symbol_keyboard(sym, engine))
        elif data.startswith("ms:"):
            sym = data.split(":")[1]
            o = await engine.sell(sym, "all", None, market=True)
            await reply(update, order_result(o, engine), symbol_keyboard(sym, engine))
        elif data.startswith("au:"):
            sym = data.split(":")[1]
            await reply(update, f"<b>🤖 Auto Trade {esc(sym)}</b> · {mode_tag(engine)}\n\n"
                                "<b>Step 2/3:</b> pick the USD size per trade 👇", auto_size_keyboard(sym, engine))
        elif data == "orders":
            await reply(update, await orders_text(engine), main_menu())
        elif data == "balance":
            await reply(update, await balance_text(engine), main_menu())
        elif data == "positions":
            await reply(update, await positions_text(engine), main_menu())
        elif data == "volume":
            await reply(update, await volume_text(engine), main_menu())
        elif data == "stats":
            await reply(update, await stats_text(engine), main_menu())
        elif data == "limits":
            await reply(update, limits_text(engine), main_menu())
        elif data == "autostatus":
            await reply(update, auto_status_text(engine), auto_running_keyboard(engine))
        elif data == "auto":
            await reply(update, auto_menu_text(engine), auto_market_keyboard(engine))
        elif data.startswith("am:"):
            sym = data[3:].upper()
            await engine.arena_asset(sym)
            await reply(update, f"<b>🤖 Auto Trade {esc(sym)}</b> · {mode_tag(engine)}\n\n"
                                "<b>Step 2/3:</b> pick the USD size per trade 👇", auto_size_keyboard(sym, engine))
        elif data.startswith("as:"):
            _, sym, amt = data.split(":")
            await reply(update, f"<b>🤖 Auto Trade {esc(sym)}</b> · ${esc(amt)} per trade\n\n"
                                "<b>Step 3/3:</b> pick how long to hold between buy and sell 👇",
                        auto_delay_keyboard(sym, amt))
        elif data.startswith("ad:"):
            _, sym, amt, delay = data.split(":")
            await reply(update, f"<b>🤖 Confirm Auto Trade</b> · {mode_tag(engine)}\n\n"
                                f"Market: <b>{esc(sym)}</b>\nSize: <b>${esc(amt)}</b> per trade\n"
                                f"Hold: <b>{delay_label(delay)}</b> between buy and sell\n"
                                f"Cycles: until you stop\n\n"
                                "Each cycle: limit buy at the live ask → hold → limit sell at the live bid.\n"
                                + ("⚠️ LIVE: this uses real funds.\n" if not engine.is_dry else "")
                                + "\nTap ▶️ Start Auto Trade to begin.",
                        auto_confirm_keyboard(sym, amt, delay))
        elif data.startswith("ag:"):
            _, sym, amt, delay = data.split(":")
            await start_auto_and_reply(update, engine, sym, D(amt), float(delay), 0)
        elif data == "autostop" or data.startswith("axs:"):
            target = data.split(":", 1)[1] if data.startswith("axs:") else "all"
            if not engine.auto_status():
                await reply(update, "No auto loop is running.\n\n" + auto_status_text(engine), auto_market_keyboard(engine))
            else:
                await reply(update, "🛑 Stopping auto… any position the loop holds is sold first.", None)
                stopped = await engine.auto_stop(target)
                await update.effective_message.reply_text(
                    (("🛑 Auto stopped: " + ", ".join(stopped)) if stopped else "No matching auto loop running.")
                    + "\n\n" + auto_status_text(engine),
                    reply_markup=auto_running_keyboard(engine), parse_mode=ParseMode.HTML)
        elif data == "stop":
            res = await engine.emergency_stop()
            await reply(update, f"🛑 Emergency stop done. Loops stopped: {esc(', '.join(res['loops']) or 'none')} · "
                                f"orders canceled: {esc(res['canceled'])}", main_menu())
        elif data == "lock":
            if allowed_ids_from_env():
                await reply(update, "Access is controlled by ALLOWED_TELEGRAM_USER_IDS.", main_menu())
            else:
                store.set_setting("owner_id", str(update.effective_user.id))
                await reply(update, f"🔒 Locked to user ID <code>{update.effective_user.id}</code>.", main_menu())
        elif data == "live:yes":
            engine.set_mode("live")
            await reply(update, "🔴 LIVE mode enabled. Real funds will be used.", main_menu())
        elif data == "live:no":
            await reply(update, f"Kept {mode_tag(engine)}.", main_menu())
    except (TradeError, TMError) as exc:
        await reply(update, "❌ " + esc(exc), main_menu())


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("handler error: %s", type(context.error).__name__, exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text("⚠️ Something went wrong. Try again.")
        except Exception:  # noqa: BLE001
            pass


# ---------------- app setup ----------------
COMMANDS = {
    "start": cmd_start, "help": cmd_start, "markets": cmd_markets, "buy": cmd_buy, "sell": cmd_sell,
    "msell": cmd_msell, "orders": cmd_orders, "cancel": cmd_cancel, "balance": cmd_balance,
    "positions": cmd_positions, "volume": cmd_volume, "stats": cmd_stats, "auto": cmd_auto, "stop": cmd_stop,
    "mode": cmd_mode, "limits": cmd_limits, "setlimit": cmd_setlimit,
}


def build_app(token: str, engine: Engine, store: Store) -> Application:
    app = Application.builder().token(token).concurrent_updates(True).build()
    app.bot_data["engine"] = engine
    app.bot_data["store"] = store
    for name, fn in COMMANDS.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(on_error)

    async def post_init(application: Application):
        chat = os.environ.get("NOTIFY_CHAT_ID")

        async def notify(text: str):
            target = chat or application.bot_data["store"].get_setting("notify_chat_id")
            if target:
                await application.bot.send_message(int(target), text)
        engine.notify = notify
        try:
            av = await engine.client.availability()
            log.info("True Markets availability from this host: country=%s allowed_asset_classes=%s",
                     av.get("country"), av.get("allowed_asset_classes"))
        except Exception as exc:  # noqa: BLE001
            log.warning("availability check failed: %s", type(exc).__name__)
        engine.client.start_bbo_stream()
        try:
            from telegram import BotCommand
            await application.bot.set_my_commands([
                BotCommand("auto", "🤖 Auto Trade: pick market, size, delay with buttons"),
                BotCommand("stop", "🛑 Emergency stop: stop all loops, cancel all orders"),
                BotCommand("start", "Main menu"),
                BotCommand("markets", "Arena books with live prices"),
                BotCommand("buy", "Limit buy: /buy SYMBOL USD [price]"),
                BotCommand("sell", "Limit sell: /sell SYMBOL QTY|all [price]"),
                BotCommand("orders", "Open orders"),
                BotCommand("balance", "Balances"),
                BotCommand("positions", "Positions"),
                BotCommand("volume", "Traded volume"),
                BotCommand("stats", "Stats"),
            ])
        except Exception as exc:  # noqa: BLE001
            log.warning("set_my_commands failed: %s", type(exc).__name__)
        log.info("bot ready in %s mode", engine.mode)

    app.post_init = post_init
    app.add_handler(MessageHandler(filters.COMMAND, remember_chat), group=1)
    return app


async def remember_chat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    store: Store = context.application.bot_data["store"]
    user = update.effective_user
    if user and update.effective_chat and is_authorized(store, user.id):
        store.set_setting("notify_chat_id", str(update.effective_chat.id))


def build_engine() -> tuple[Engine, Store, TrueMarketsClient]:
    db_path = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "truemarket.db"))
    store = Store(db_path)
    auth = None
    try:
        loaded = load_key_from_env()
        if loaded:
            auth = TrueMarketsAuth(loaded[0], loaded[1], os.environ.get("TRUEMARKET_BASE_URL", "https://api.truemarkets.co"))
            log.info("True Markets API key loaded (key_id %s)", loaded[0])
    except AuthError as exc:
        log.error("True Markets API key could not be loaded: %s", exc)
    client = TrueMarketsClient(auth, os.environ.get("TRUEMARKET_BASE_URL", "https://api.truemarkets.co"))
    engine = Engine(client, store, dry_run_default=env_bool("DRY_RUN", True),
                    fill_timeout=float(os.environ.get("FILL_TIMEOUT_SEC", "30")),
                    poll_interval=float(os.environ.get("POLL_INTERVAL_SEC", "2")))
    return engine, store, client


def start_health_server(engine: Engine, port: int | None = None) -> ThreadingHTTPServer | None:
    """Start a lightweight HTTP health server on 0.0.0.0:$PORT when PORT is set (e.g. Render Web Service)."""
    raw_port = str(port) if port is not None else os.environ.get("PORT", "").strip()
    if not raw_port:
        return None
    bind_port = int(raw_port)

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?", 1)[0] in ("/", "/health"):
                body = json.dumps({"ok": True, "mode": engine.mode}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, format, *args):  # noqa: A002
            return

    server = ThreadingHTTPServer(("0.0.0.0", bind_port), HealthHandler)
    t = threading.Thread(target=server.serve_forever, name="health-http", daemon=True)
    t.start()
    log.info("health server listening on 0.0.0.0:%d", server.server_address[1])
    return server


def main() -> None:
    token = os.environ.get("TRUEMARKET_BOT_TOKEN", "").strip()
    if not token:
        raise SystemExit("TRUEMARKET_BOT_TOKEN is not set")
    engine, store, client = build_engine()
    start_health_server(engine)
    app = build_app(token, engine, store)
    log.info("starting polling")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

