"""The scanner: turn market data + signals + risk into logged candidates."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

from killer_options_bot.brokers.base import MarketData
from killer_options_bot.config import Config, StrategyConfig
from killer_options_bot.indicators import realized_vol, rsi, sma
from killer_options_bot.models import (
    Bar,
    Candidate,
    OptionContract,
    Quote,
    RiskDecision,
    Side,
)
from killer_options_bot.risk import RiskEngine
from killer_options_bot.storage import Storage


@dataclass
class Signal:
    side: Side | None
    note: str
    #: Underlying price at which the setup is invalidated (None = no level).
    stop_level: float | None = None


@dataclass(frozen=True)
class ScanNote:
    """What happened to one (strategy, symbol) during a scan.

    ``stage`` is one of: held, midday, no_signal, side_blocked, conflict,
    no_contract, rejected, allowed.
    """

    strategy: str
    symbol: str
    stage: str
    detail: str = ""


_STAGE_LABELS = (
    ("allowed", "allowed"),
    ("rejected", "rejected"),
    ("no_contract", "no contract"),
    ("side_blocked", "side not allowed"),
    ("conflict", "conflict"),
    ("no_signal", "no signal"),
    ("held", "already held"),
    ("midday", "midday skip"),
)


def _signal_category(detail: str) -> str:
    """Group signal notes ('No edge: last 1.0 vs ...') by their leading label."""
    head = detail.split(":", 1)[0].strip()
    return head[:48] or "no signal"


def summarize_scan(
    notes: list[ScanNote], strategies: list[str], detail: bool = False
) -> list[str]:
    """Condense scan notes into one line per strategy (plus detail lines).

    The compact line answers "where did this strategy's scan end?" -- e.g.
    ``default: 9 scanned | rejected 1 | no signal 8 (No edge x5, ...)``.
    With ``detail`` the symbols that got furthest (rejected / no contract /
    side blocked) are listed with their reasons.
    """
    lines: list[str] = []
    for name in strategies:
        mine = [n for n in notes if n.strategy == name]
        if not mine:
            continue
        parts = [f"{name}: {len(mine)} scanned"]
        for stage, label in _STAGE_LABELS:
            hits = [n for n in mine if n.stage == stage]
            if not hits:
                continue
            text = f"{label} {len(hits)}"
            if stage == "no_signal":
                cats: dict[str, int] = {}
                for n in hits:
                    key = _signal_category(n.detail)
                    cats[key] = cats.get(key, 0) + 1
                top = sorted(cats.items(), key=lambda kv: -kv[1])[:3]
                text += " (" + ", ".join(f"{k} x{v}" for k, v in top) + ")"
            parts.append(text)
        lines.append(" | ".join(parts))
        if detail:
            for stage, label in _STAGE_LABELS:
                if stage in ("no_signal", "held", "midday"):
                    continue
                for n in mine:
                    if n.stage == stage:
                        lines.append(f"  {label} {n.symbol}: {n.detail}")
    return lines


def _sma_slope_ok(
    values: list[float], period: int, lookback: int, *, up: bool
) -> bool:
    """True if the SMA is sloping the desired way over ``lookback`` bars.

    ``lookback <= 0`` disables the check (always True). Otherwise compare the
    current SMA to the SMA ``lookback`` bars ago: for ``up`` it must be higher
    (rising trend), for a down trade it must be lower. If there is not enough
    history to measure the older SMA the check fails closed (no trade).
    """
    if lookback <= 0:
        return True
    now = sma(values, period)
    past = sma(values[:-lookback], period)
    if now is None or past is None:
        return False
    return now > past if up else now < past


def _weekly_trend(daily_closes: list[float], bar_days: int, period: int) -> str | None:
    """Approximate higher-timeframe trend from daily closes.

    Buckets daily closes into ``bar_days``-day groups (a synthetic weekly bar
    when ``bar_days`` is 5) and compares the most recent bucket's close to a
    ``period``-bucket SMA. Returns "up", "down", or None when there isn't
    enough history to decide -- callers must NOT block a trade on None, only
    on an actual opposing trend.
    """
    if bar_days <= 0 or len(daily_closes) < bar_days:
        return None
    weekly = list(reversed(daily_closes[::-1][::bar_days]))
    ma = sma(weekly, period)
    if ma is None:
        return None
    return "up" if weekly[-1] >= ma else "down"


def _near_level(
    closes: list[float], lookback: int, price: float, buffer_pct: float
) -> str | None:
    """Flag when ``price`` is TESTING a prior swing level, not through it.

    Uses the min/max close over the ``lookback`` daily bars BEFORE today (the
    current bar is excluded from the level itself) as a simple support/
    resistance proxy, and only flags a level when price sits within
    ``buffer_pct`` of it on either side. Without excluding today, a fresh
    breakout day's own close IS the lookback max/min, so it always compared
    as "at resistance/support" against itself and blocked every momentum
    trade on the exact days it should fire; a price that has already cleared
    the level by more than the buffer is a breakout, not a rejection zone,
    and returns None (allowed).
    """
    history = closes[:-1]
    if lookback <= 0 or len(history) < lookback:
        return None
    window = history[-lookback:]
    lo, hi = min(window), max(window)
    if lo > 0 and lo * (1 - buffer_pct) <= price <= lo * (1 + buffer_pct):
        return "support"
    if hi > 0 and hi * (1 - buffer_pct) <= price <= hi * (1 + buffer_pct):
        return "resistance"
    return None


def _recent_reversal(closes: list[float], streak: int) -> str | None:
    """Detect a fresh short-term reversal the smoothed RSI/SMA gates miss.

    Wilder's RSI and a 20-day SMA both lag: after a strong multi-day rally,
    a handful of down days barely dents either one, so ``momentum_signal``
    can still read "healthy uptrend" days into an actual rollover. This looks
    at the raw last ``streak`` + 1 closes and flags "down" when each of the
    last ``streak`` bars closed lower than the one before (a fresh pullback
    streak, regardless of what RSI/SMA say), or "up" for the mirror bounce
    case. ``streak`` <= 0 disables the check (always None).
    """
    if streak <= 0 or len(closes) < streak + 1:
        return None
    window = closes[-(streak + 1):]
    if all(window[i] < window[i - 1] for i in range(1, len(window))):
        return "down"
    if all(window[i] > window[i - 1] for i in range(1, len(window))):
        return "up"
    return None


def _rsi_allows(r: float, s, up: bool) -> bool:
    if s.rsi_sanity_only:
        return r <= s.rsi_max if up else r >= 100 - s.rsi_max
    return s.rsi_min <= r <= s.rsi_max if up else r < s.rsi_min


def _rsi_note(r: float, s, up: bool) -> str:
    if s.rsi_sanity_only:
        ceiling = s.rsi_max if up else 100 - s.rsi_max
        return (
            f"RSI {r:.1f} <= {ceiling:.0f} sanity ceiling"
            if up
            else f"RSI {r:.1f} >= {ceiling:.0f} sanity floor"
        )
    return (
        f"RSI {r:.1f} in [{s.rsi_min:.0f},{s.rsi_max:.0f}]"
        if up
        else f"RSI {r:.1f} < {s.rsi_min:.0f}"
    )


def _avg_daily_move(closes: list[float], period: int = 10) -> float | None:
    """Mean absolute close-to-close change over the last ``period`` sessions."""
    if len(closes) < period + 1:
        return None
    window = closes[-(period + 1):]
    return sum(abs(window[i] - window[i - 1]) for i in range(1, len(window))) / period


def _momentum_stop(quote: Quote, s, side: Side) -> float | None:
    """Invalidation level ``momentum_stop_mult`` average daily moves against us."""
    if s.momentum_stop_mult <= 0:
        return None
    move = _avg_daily_move(quote.closes)
    if move is None or move <= 0:
        return None
    offset = s.momentum_stop_mult * move
    return quote.last - offset if side is Side.CALL else quote.last + offset


def momentum_signal(quote: Quote, cfg: Config) -> Signal:
    """Very simple momentum gate.

    Long call when price is above its SMA and RSI sits in a healthy band.
    Long put when price is below its SMA and RSI is weak.
    Otherwise, no trade.

    Quality gates make it far pickier when configured:

    - ``trend_buffer_pct``: price must sit at least this fraction BEYOND the SMA
      (not merely on the right side of it), so borderline noise near the mean
      does not trigger a trade.
    - ``slope_lookback``: the SMA itself must be sloping in the trade direction
      over that many bars, so we only buy calls in a rising trend and puts in a
      falling one.
    - ``weekly_bar_days`` / ``weekly_sma_period``: refuse to fight an obvious
      higher-timeframe trend (e.g. no PUT while the synthetic weekly trend is
      still up).
    - ``sr_lookback`` / ``sr_buffer_pct``: refuse a PUT sitting at recent
      support or a CALL sitting at recent resistance, where a bounce/rejection
      is the more likely next move.
    - ``reversal_streak_days``: refuse a CALL/PUT when the raw closes show a
      fresh multi-day reversal streak against the trade, even if the smoothed
      RSI/SMA gates above still read bullish/bearish (they lag a rollover for
      several days after a strong prior run).
    """
    s = cfg.signal
    ma = sma(quote.closes, s.sma_period)
    r = rsi(quote.closes, s.rsi_period)
    if ma is None or r is None:
        return Signal(None, "Insufficient history for signal")

    upper = ma * (1 + s.trend_buffer_pct)
    lower = ma * (1 - s.trend_buffer_pct)
    if (
        quote.last > upper
        and _rsi_allows(r, s, up=True)
        and _sma_slope_ok(quote.closes, s.sma_period, s.slope_lookback, up=True)
    ):
        if _weekly_trend(quote.closes, s.weekly_bar_days, s.weekly_sma_period) == "down":
            return Signal(
                None,
                f"Bullish setup rejected: higher-timeframe trend still down "
                f"(last {quote.last:.2f} > SMA{s.sma_period} {ma:.2f})",
            )
        if _near_level(quote.closes, s.sr_lookback, quote.last, s.sr_buffer_pct) == "resistance":
            return Signal(
                None, f"Bullish setup rejected: price {quote.last:.2f} at resistance"
            )
        if _recent_reversal(quote.closes, s.reversal_streak_days) == "down":
            return Signal(
                None,
                f"Bullish setup rejected: {s.reversal_streak_days} straight "
                f"down days (fresh pullback)",
            )
        return Signal(
            Side.CALL,
            f"Bullish: last {quote.last:.2f} > SMA{s.sma_period} {ma:.2f} "
            f"(+{s.trend_buffer_pct:.1%} buffer), {_rsi_note(r, s, True)}",
            stop_level=_momentum_stop(quote, s, Side.CALL),
        )
    if (
        quote.last < lower
        and _rsi_allows(r, s, up=False)
        and _sma_slope_ok(quote.closes, s.sma_period, s.slope_lookback, up=False)
    ):
        if _weekly_trend(quote.closes, s.weekly_bar_days, s.weekly_sma_period) == "up":
            return Signal(
                None,
                f"Bearish setup rejected: higher-timeframe trend still up "
                f"(last {quote.last:.2f} < SMA{s.sma_period} {ma:.2f})",
            )
        if _near_level(quote.closes, s.sr_lookback, quote.last, s.sr_buffer_pct) == "support":
            return Signal(
                None, f"Bearish setup rejected: price {quote.last:.2f} at support"
            )
        extension = (ma - quote.last) / ma * 100
        if s.put_max_extension_pct > 0 and extension > s.put_max_extension_pct:
            return Signal(
                None,
                f"Bearish setup rejected: extended {extension:.1f}% below "
                f"SMA{s.sma_period} (> {s.put_max_extension_pct:g}%, bounce risk)",
            )
        if _recent_reversal(quote.closes, s.reversal_streak_days) == "up":
            return Signal(
                None,
                f"Bearish setup rejected: {s.reversal_streak_days} straight "
                f"up days (fresh bounce)",
            )
        return Signal(
            Side.PUT,
            f"Bearish: last {quote.last:.2f} < SMA{s.sma_period} {ma:.2f} "
            f"(-{s.trend_buffer_pct:.1%} buffer), {_rsi_note(r, s, False)}",
            stop_level=_momentum_stop(quote, s, Side.PUT),
        )
    return Signal(
        None,
        f"No edge: last {quote.last:.2f} vs SMA{s.sma_period} {ma:.2f}, "
        f"RSI {r:.1f}",
    )


def intraday_momentum_signal(quote: Quote, cfg: Config) -> Signal:
    """Momentum on intraday bars, for same-day (0DTE) trades.

    Identical in spirit to ``momentum_signal`` but evaluated on the current
    session's intraday bars (``quote.intraday``) with shorter SMA/RSI periods,
    so a same-day directional move is detectable within the session rather than
    off stale daily closes. Returns no trade when there is not yet enough
    intraday history (e.g. right after the open).
    """
    s = cfg.signal
    bars = quote.intraday
    ma = sma(bars, s.intraday_sma_period)
    r = rsi(bars, s.intraday_rsi_period)
    if ma is None or r is None:
        return Signal(
            None, f"Insufficient intraday history ({len(bars)} bars)"
        )
    price = bars[-1]
    upper = ma * (1 + s.trend_buffer_pct)
    lower = ma * (1 - s.trend_buffer_pct)
    if (
        price > upper
        and _rsi_allows(r, s, up=True)
        and _sma_slope_ok(bars, s.intraday_sma_period, s.slope_lookback, up=True)
    ):
        return Signal(
            Side.CALL,
            f"Intraday bullish: {price:.2f} > SMA{s.intraday_sma_period} "
            f"{ma:.2f} (+{s.trend_buffer_pct:.1%}), {_rsi_note(r, s, True)}",
        )
    if (
        price < lower
        and _rsi_allows(r, s, up=False)
        and _sma_slope_ok(bars, s.intraday_sma_period, s.slope_lookback, up=False)
    ):
        return Signal(
            Side.PUT,
            f"Intraday bearish: {price:.2f} < SMA{s.intraday_sma_period} "
            f"{ma:.2f} (-{s.trend_buffer_pct:.1%}), {_rsi_note(r, s, False)}",
        )
    return Signal(
        None,
        f"No intraday edge: {price:.2f} vs SMA{s.intraday_sma_period} "
        f"{ma:.2f}, RSI {r:.1f}",
    )


def intraday_reversal_signal(quote: Quote, cfg: Config) -> Signal:
    """RSI mean-reversion fade for 0DTE range-bound sessions.

    Fires the OPPOSITE direction of ``intraday_momentum``:

    - RSI overbought (> reversal_rsi_max) + price extended above SMA → buy PUT
      (fade the high, expect snap-back to the mean)
    - RSI oversold (< reversal_rsi_min) + price extended below SMA → buy CALL
      (bounce candidate)

    Requires the RSI to already be turning back off the extreme (vs. the
    prior bar) before entering -- without this, live trades kept firing while
    price was still extending, so the stop hit within minutes/hours instead
    of the reversion ever playing out.

    Useful during consolidation days when momentum strategies chop and
    intraday extremes consistently snap back to VWAP / SMA.
    """
    s = cfg.signal
    bars = quote.intraday
    ma = sma(bars, s.intraday_sma_period)
    r = rsi(bars, s.intraday_rsi_period)
    r_prev = rsi(bars[:-1], s.intraday_rsi_period)
    if ma is None or r is None or r_prev is None:
        return Signal(
            None, f"Insufficient intraday history ({len(bars)} bars)"
        )
    price = bars[-1]
    upper = ma * (1 + s.trend_buffer_pct)
    lower = ma * (1 - s.trend_buffer_pct)
    if price > upper and r > s.reversal_rsi_max:
        if r >= r_prev:
            return Signal(
                None,
                f"Bearish fade rejected: RSI {r:.1f} still rising from "
                f"{r_prev:.1f} (extreme not turning yet)",
            )
        return Signal(
            Side.PUT,
            f"Reversal fade bearish: {price:.2f} > SMA{s.intraday_sma_period} "
            f"{ma:.2f} (+{s.trend_buffer_pct:.1%}), RSI {r:.1f} > "
            f"{s.reversal_rsi_max:.0f} turning down from {r_prev:.1f}",
        )
    if price < lower and r < s.reversal_rsi_min:
        if r <= r_prev:
            return Signal(
                None,
                f"Bullish bounce rejected: RSI {r:.1f} still falling from "
                f"{r_prev:.1f} (extreme not turning yet)",
            )
        return Signal(
            Side.CALL,
            f"Reversal bounce bullish: {price:.2f} < SMA{s.intraday_sma_period} "
            f"{ma:.2f} (-{s.trend_buffer_pct:.1%}), RSI {r:.1f} < "
            f"{s.reversal_rsi_min:.0f} turning up from {r_prev:.1f}",
        )
    return Signal(
        None,
        f"No reversal edge: {price:.2f} vs SMA{s.intraday_sma_period} "
        f"{ma:.2f}, RSI {r:.1f}",
    )


def daily_reversal_signal(quote: Quote, cfg: Config) -> Signal:
    """RSI mean-reversion fade on DAILY closes, for a chop-friendly weekly trade.

    Same idea as ``intraday_reversal_signal`` but evaluated on daily bars (like
    ``momentum_signal``) so it can hold for several days rather than exiting
    same-session. Trending/momentum systems tend to whipsaw in a range-bound
    market; fading RSI extremes back toward the SMA is usually the better fit
    for that regime, at the cost of missing genuine breakouts.

    - RSI overbought (> reversal_rsi_max) + price extended above SMA → buy PUT
      (fade the high, expect reversion toward the mean)
    - RSI oversold (< reversal_rsi_min) + price extended below SMA → buy CALL
      (bounce candidate)

    Deliberately has no trend/slope gate (unlike ``momentum_signal``) since a
    reversion trade is, by definition, betting against the recent direction.

    Requires the RSI to already be turning back off the extreme (vs. the
    prior daily close) before entering -- without this, live trades kept
    buying into a still-falling/still-rising move and stopped out before any
    reversion had a chance to play out.
    """
    s = cfg.signal
    ma = sma(quote.closes, s.sma_period)
    r = rsi(quote.closes, s.rsi_period)
    r_prev = rsi(quote.closes[:-1], s.rsi_period)
    if ma is None or r is None or r_prev is None:
        return Signal(None, "Insufficient history for signal")

    upper = ma * (1 + s.trend_buffer_pct)
    lower = ma * (1 - s.trend_buffer_pct)
    if quote.last > upper and r > s.reversal_rsi_max:
        if r >= r_prev:
            return Signal(
                None,
                f"Bearish fade rejected: RSI {r:.1f} still rising from "
                f"{r_prev:.1f} (extreme not turning yet)",
            )
        return Signal(
            Side.PUT,
            f"Reversal fade bearish: last {quote.last:.2f} > SMA{s.sma_period} "
            f"{ma:.2f} (+{s.trend_buffer_pct:.1%}), RSI {r:.1f} > "
            f"{s.reversal_rsi_max:.0f} turning down from {r_prev:.1f}",
        )
    if quote.last < lower and r < s.reversal_rsi_min:
        if r <= r_prev:
            return Signal(
                None,
                f"Bullish bounce rejected: RSI {r:.1f} still falling from "
                f"{r_prev:.1f} (extreme not turning yet)",
            )
        return Signal(
            Side.CALL,
            f"Reversal bounce bullish: last {quote.last:.2f} < SMA{s.sma_period} "
            f"{ma:.2f} (-{s.trend_buffer_pct:.1%}), RSI {r:.1f} < "
            f"{s.reversal_rsi_min:.0f} turning up from {r_prev:.1f}",
        )
    return Signal(
        None,
        f"No reversal edge: last {quote.last:.2f} vs SMA{s.sma_period} "
        f"{ma:.2f}, RSI {r:.1f}",
    )


def strat_bar_type(bar: Bar, prev: Bar) -> str:
    """Classify ``bar`` relative to ``prev`` using TheSTRAT bar taxonomy.

    - ``"1"``  inside bar: does not exceed the prior bar's high or low.
    - ``"2up"`` directional up: takes out the prior high but not the prior low.
    - ``"2down"`` directional down: takes out the prior low but not the prior high.
    - ``"3"``  outside bar: takes out BOTH the prior high and low.
    """
    breaks_high = bar.high > prev.high
    breaks_low = bar.low < prev.low
    if breaks_high and breaks_low:
        return "3"
    if breaks_high:
        return "2up"
    if breaks_low:
        return "2down"
    return "1"


def _avg_range(bars: list[Bar], period: int) -> float | None:
    """Average high-low range of the last ``period`` bars (a simple ATR)."""
    if period <= 0 or len(bars) < period:
        return None
    window = bars[-period:]
    return sum(b.range for b in window) / period


def _combo_stop_level(
    side: Side, inside: Bar, setup: Bar, price: float, mode: str
) -> float:
    """Underlying level that invalidates a STRAT combo, always on the losing
    side of ``price``: the inside bar's opposite extreme, or the setup bar's
    50% line when ``mode`` is "setup_mid" and that line is tighter."""
    if side is Side.CALL:
        if mode == "setup_mid" and inside.low < setup.midpoint < price:
            return setup.midpoint
        return inside.low
    if mode == "setup_mid" and price < setup.midpoint < inside.high:
        return setup.midpoint
    return inside.high


def _prior_day_bar(quote: Quote) -> Bar | None:
    """Most recent daily bar from a session before today's intraday bars."""
    today = quote.bars[-1].session_date if quote.bars else ""
    for bar in reversed(quote.daily_bars):
        if not today or not bar.session_date or bar.session_date < today:
            return bar
    return None


def strat_combo_signal(quote: Quote, cfg: Config) -> Signal:
    """TheSTRAT 2-1-2 / 3-1-2 combos, confirmed by volume and room to S/R.

    bars[-3] is the setup (a 2 or 3 vs. bars[-4]), bars[-2] the inside bar,
    and bars[-1] the trigger: breaking the inside bar's high buys a call, its
    low a put, and price must still be through that level. Continuations and
    reversals both count -- the trigger's break sets the direction.

    Confidence gates:
    - Volume: the setup bar's volume >= ``strat_volume_mult`` x the average of
      the ``strat_atr_period`` bars before it (skipped when the feed has no
      volume).
    - Room: at least ``strat_min_room_ranges`` average bar ranges between
      price and the prior-day high (calls) / low (puts) when that level is
      still ahead -- don't buy straight into support/resistance.
    """
    s = cfg.signal
    bars = quote.bars
    if len(bars) < max(4, s.strat_atr_period + 3):
        return Signal(None, f"Insufficient STRAT bars ({len(bars)})")
    trigger, inside, setup, before = bars[-1], bars[-2], bars[-3], bars[-4]

    if trigger.session_date and (
        inside.session_date != trigger.session_date
        or setup.session_date != trigger.session_date
    ):
        return Signal(None, "No STRAT combo: setup spans the prior session")
    if strat_bar_type(inside, setup) != "1":
        return Signal(None, "No STRAT combo: no inside bar")
    setup_type = strat_bar_type(setup, before)
    if setup_type == "1":
        return Signal(None, "No STRAT combo: setup bar is an inside bar")
    pattern = "3-1-2" if setup_type == "3" else "2-1-2"

    trigger_type = strat_bar_type(trigger, inside)
    if trigger_type == "2up" and trigger.close > inside.high:
        side, label = Side.CALL, trigger_type
    elif trigger_type == "2down" and trigger.close < inside.low:
        side, label = Side.PUT, trigger_type
    else:
        return Signal(None, f"{pattern} waiting: trigger is not a 2 bar")
    name = f"{pattern} ({setup_type}-1-{label})"

    prior_vols = [b.volume for b in bars[-3 - s.strat_atr_period:-3] if b.volume > 0]
    if setup.volume > 0 and prior_vols:
        avg_vol = sum(prior_vols) / len(prior_vols)
        if setup.volume < s.strat_volume_mult * avg_vol:
            return Signal(
                None,
                f"{name} rejected: setup volume {setup.volume:,.0f} < "
                f"{s.strat_volume_mult:g}x avg {avg_vol:,.0f}",
            )

    price = trigger.close
    avg_rng = _avg_range(bars[:-1], s.strat_atr_period) or 0.0
    room_needed = s.strat_min_room_ranges * avg_rng
    level_note = ""
    prior_day = _prior_day_bar(quote)
    if prior_day is not None:
        if side is Side.CALL and price < prior_day.high:
            room = prior_day.high - price
            if room < room_needed:
                return Signal(
                    None,
                    f"{name} rejected: only {room:.2f} below PDH "
                    f"{prior_day.high:.2f} (need {room_needed:.2f})",
                )
        if side is Side.PUT and price > prior_day.low:
            room = price - prior_day.low
            if room < room_needed:
                return Signal(
                    None,
                    f"{name} rejected: only {room:.2f} above PDL "
                    f"{prior_day.low:.2f} (need {room_needed:.2f})",
                )
        level_note = f", PDH {prior_day.high:.2f} / PDL {prior_day.low:.2f}"

    level = inside.high if side is Side.CALL else inside.low
    stop_level = _combo_stop_level(side, inside, setup, price, s.strat_stop_mode)
    return Signal(
        side,
        f"STRAT {name}: price {price:.2f} through inside-bar "
        f"{'high' if side is Side.CALL else 'low'} {level:.2f}, setup volume "
        f"{setup.volume:,.0f}{level_note}, stop {stop_level:.2f}",
        stop_level=stop_level,
    )


def strat_breakout_signal(quote: Quote, cfg: Config) -> Signal:
    """TheSTRAT directional breakout, gated by displacement + prior-day bias.

    Distilled from the price-action course into three purely mechanical checks
    on OHLC bars (no discretionary chart reading):

    1. STRAT trigger: the last COMPLETED intraday bar is a directional "2" bar
       (``2up`` breaks the prior bar's high, ``2down`` breaks the prior low).
    2. Displacement: that bar's range clears ``strat_displacement_mult`` x the
       average range of the prior ``strat_atr_period`` bars, so we only act on
       an impulse candle, not noise.
    3. Prior-day bias (PDH/PDL): a ``2up`` only trades long when price sits in
       the upper half of the previous day's range (premium / bullish draw); a
       ``2down`` only trades short in the lower half. This keeps entries with
       the daily liquidity draw rather than fading it.
    """
    s = cfg.signal
    bars = quote.bars
    # Need the trigger bar, the bar before it (to type the trigger), and enough
    # history for the displacement baseline.
    needed = max(2, s.strat_atr_period + 1)
    if len(bars) < needed:
        return Signal(None, f"Insufficient STRAT bars ({len(bars)})")

    trigger = bars[-1]
    prev = bars[-2]
    bar_type = strat_bar_type(trigger, prev)
    if bar_type not in ("2up", "2down"):
        return Signal(None, f"No STRAT trigger: last bar is type {bar_type}")

    # Displacement: measure the average range of the bars BEFORE the trigger.
    avg_rng = _avg_range(bars[:-1], s.strat_atr_period)
    if avg_rng is None or avg_rng <= 0:
        return Signal(None, "Insufficient range history for displacement")
    threshold = s.strat_displacement_mult * avg_rng
    if trigger.range < threshold:
        return Signal(
            None,
            f"{bar_type} lacks displacement: range {trigger.range:.2f} "
            f"< {threshold:.2f}",
        )

    # Prior-day high/low bias. daily_bars[-1] is the most recently completed
    # session; without it we cannot establish bias, so decline.
    if not quote.daily_bars:
        return Signal(None, "No prior-day bar for PDH/PDL bias")
    prior_day = _prior_day_bar(quote)
    if prior_day is None:
        return Signal(None, "No prior-day bar for PDH/PDL bias")
    mid = prior_day.midpoint
    price = trigger.close

    if bar_type == "2up":
        if price < mid:
            return Signal(
                None,
                f"2up against bias: {price:.2f} below prior-day mid {mid:.2f}",
            )
        return Signal(
            Side.CALL,
            f"STRAT 2up breakout with displacement (range {trigger.range:.2f} "
            f">= {threshold:.2f}), price {price:.2f} above prior-day mid "
            f"{mid:.2f} [PDH {prior_day.high:.2f}]",
        )
    # 2down
    if price > mid:
        return Signal(
            None,
            f"2down against bias: {price:.2f} above prior-day mid {mid:.2f}",
        )
    return Signal(
        Side.PUT,
        f"STRAT 2down breakdown with displacement (range {trigger.range:.2f} "
        f">= {threshold:.2f}), price {price:.2f} below prior-day mid "
        f"{mid:.2f} [PDL {prior_day.low:.2f}]",
    )


def _candidate_quality(contract: OptionContract, cfg: Config) -> float:
    """Rank a contract's execution quality on a stable 0..1 scale.

    Spread dominates because a percentage point paid round-trip is certain;
    liquidity is discounted and the delta fit is a tie-breaker around the
    midpoint of the strategy's target band.
    """
    f = cfg.filters
    spread_den = max(f.max_spread_pct, 1e-9)
    spread = max(0.0, 1.0 - contract.spread_pct / spread_den)
    midpoint = (f.min_delta + f.max_delta) / 2
    half_band = max((f.max_delta - f.min_delta) / 2, 1e-9)
    delta_fit = max(0.0, 1.0 - abs(abs(contract.delta) - midpoint) / half_band)
    volume = min(1.0, contract.volume / max(1, f.min_volume * 3))
    interest = min(1.0, contract.open_interest / max(1, f.min_open_interest * 2))
    return round(0.45 * spread + 0.20 * delta_fit + 0.20 * interest + 0.15 * volume, 4)


def _best_contract(
    contracts: list[OptionContract], cfg: Config, as_of: date,
    hv: float | None = None,
) -> OptionContract | None:
    """Pick the in-band contract whose delta is closest to the band midpoint.

    Also drops contracts the account could never afford (cost over the max
    trade risk budget) before picking, so a signal on a high-priced
    underlying (e.g. a deep-ITM LEAPS call on TSLA/META) doesn't surface a
    $3k-$17k "candidate" that only exists to be rejected by RiskEngine for
    cost. If every contract in band is unaffordable there is nothing
    actionable here -- decline rather than log noise.
    """
    f = cfg.filters
    max_trade_risk = cfg.account_value * cfg.risk.max_trade_risk_pct
    affordable = [c for c in contracts if c.cost <= max_trade_risk]
    if f.max_iv_hv_ratio > 0 and hv:
        # Contracts with no IV reading (0) are kept rather than guessed at.
        affordable = [
            c for c in affordable
            if c.implied_volatility <= 0
            or c.implied_volatility <= f.max_iv_hv_ratio * hv
        ]
    target_delta = (f.min_delta + f.max_delta) / 2
    in_band = [
        c
        for c in affordable
        if f.min_dte <= c.dte(as_of) <= f.max_dte
        and f.min_delta <= abs(c.delta) <= f.max_delta
    ]
    # Prefer in-band contracts that also clear the liquidity filters: picking
    # purely on delta can land on an illiquid strike that RiskEngine rejects
    # while a tradable one sits right next to it. If none are liquid, fall
    # back to the in-band pick so the rejection is logged with its reasons.
    # Out-of-band contracts are never returned: RiskEngine could only reject
    # them, and they flood the log with junk (e.g. a 224-DTE, 100%-spread
    # strike surfaced for a 7-21 DTE strategy).
    liquid = [
        c
        for c in in_band
        if c.spread_pct <= f.max_spread_pct
        and c.volume >= f.min_volume
        and c.open_interest >= f.min_open_interest
    ]
    pool = liquid or in_band
    if not pool:
        return None
    return min(pool, key=lambda c: abs(abs(c.delta) - target_delta))


def _why_no_contract(
    contracts: list[OptionContract], cfg: Config, as_of: date
) -> str:
    """Explain why ``_best_contract`` found nothing, for the scan report."""
    f = cfg.filters
    if not contracts:
        return "empty option chain"
    budget = cfg.account_value * cfg.risk.max_trade_risk_pct
    in_dte = [c for c in contracts if f.min_dte <= c.dte(as_of) <= f.max_dte]
    in_band = [c for c in in_dte if f.min_delta <= abs(c.delta) <= f.max_delta]
    if not in_band:
        return (
            f"no contract with DTE {f.min_dte}-{f.max_dte} and delta "
            f"{f.min_delta:g}-{f.max_delta:g} ({len(in_dte)} in DTE window of "
            f"{len(contracts)})"
        )
    cheapest = min(c.cost for c in in_band)
    if cheapest > budget:
        return (
            f"{len(in_band)} in-band contracts, cheapest ${cheapest:.0f} "
            f"exceeds ${budget:.0f} per-trade budget"
        )
    return (
        f"{len(in_band)} in-band contracts all above the IV/HV ceiling "
        f"{f.max_iv_hv_ratio:g}x"
    )


#: Entry-signal dispatch by ``StrategyConfig.signal`` name. New signal types
#: (e.g. an intraday/breakout signal for 0DTE) can be registered here.
_SIGNALS = {
    "momentum": momentum_signal,
    "intraday_momentum": intraday_momentum_signal,
    "strat_breakout": strat_breakout_signal,
    "strat_combo": strat_combo_signal,
    "intraday_reversal": intraday_reversal_signal,
    "daily_reversal": daily_reversal_signal,
}

#: Signals that need the current session's intraday bar CLOSES on the quote.
_INTRADAY_SIGNALS = {"intraday_momentum", "intraday_reversal"}

#: Signals that need OHLC bars (intraday + prior-day) attached to the quote.
_BAR_SIGNALS = {"strat_breakout", "strat_combo"}


def _signal_for(strategy: StrategyConfig, quote: Quote, cfg: Config) -> Signal:
    return _SIGNALS.get(strategy.signal, momentum_signal)(quote, cfg)


class Scanner:
    def __init__(
        self,
        config: Config,
        data: MarketData,
        storage: Storage,
        as_of: date | None = None,
    ):
        self.config = config
        self.data = data
        self.storage = storage
        self.as_of = as_of or date.today()
        self._index_regime_cache: dict[
            str, tuple[Side | None, str, list[Side]]
        ] = {}
        #: Per (strategy, symbol) outcomes for this scanner's lifetime; the
        #: run loop turns them into the "why no trade" report.
        self.notes: list[ScanNote] = []

    def _note(self, strategy: str, symbol: str, stage: str, detail: str = "") -> None:
        self.notes.append(ScanNote(strategy, symbol, stage, detail))

    def _index_regime(
        self, *, intraday: bool
    ) -> tuple[Side | None, str, list[Side]]:
        """SPY/QQQ consensus on the matching timeframe, cached per scan.

        Returns ``(unanimous side or None, description, directional reads)``;
        the last item lets callers tell "neutral" from "opposing".
        """
        key = "intraday" if intraday else "daily"
        if key in self._index_regime_cache:
            return self._index_regime_cache[key]
        sides: list[Side] = []
        notes: list[str] = []
        for symbol in ("SPY", "QQQ"):
            quote = self.data.get_quote(symbol)
            if intraday:
                getter = getattr(self.data, "get_intraday_closes", None)
                bars = getter(symbol, self.config.signal.intraday_interval) if getter else []
                quote = replace(quote, intraday=bars)
                signal = intraday_momentum_signal(quote, self.config)
            else:
                signal = momentum_signal(quote, self.config)
            if signal.side is not None:
                sides.append(signal.side)
            notes.append(
                f"{symbol}={signal.side.value if signal.side is not None else 'neutral'}"
            )
        regime = sides[0] if len(sides) == 2 and sides[0] is sides[1] else None
        detail = ", ".join(notes)
        if regime is None:
            detail += "; no unanimous SPY/QQQ direction"
        result = (regime, detail, sides)
        self._index_regime_cache[key] = result
        return result

    def scan_symbol_strategy(
        self, symbol: str, strategy: StrategyConfig
    ) -> Candidate | None:
        """Scan one symbol under one strategy profile.

        The strategy's own filters/exits drive contract selection and risk, so
        a 0DTE scalp and a LEAPS hold evaluate independently on the same name.
        """
        # One position per underlying, GLOBALLY across all strategies: if ANY
        # strategy already holds this name, there is nothing actionable to
        # scan for -- a new candidate could only be blocked at open. Skip
        # early so we neither log noise (a wall of "already holding" rows) nor
        # spend a chain fetch on it. Changed 2026-10-08 from a per-strategy
        # check (which let e.g. a weekly swing and a 0DTE scalp both hold NVDA
        # at once) after live trades showed that's just doubled-up exposure to
        # the same name, not independent bets. Exit management for open
        # positions runs separately every tick.
        if self.storage.has_open_underlying(symbol):
            self._note(strategy.name, symbol, "held")
            return None

        # Skip the low-volume midday chop window (noon–2 pm ET) when the
        # strategy has skip_midday enabled. Exit management is unaffected;
        # only new entries are suppressed during this window.
        if strategy.skip_midday:
            now_et = datetime.now(ZoneInfo("America/New_York"))
            if 12 <= now_et.hour < 14:
                self._note(strategy.name, symbol, "midday")
                return None

        # A per-strategy view of the config so RiskEngine and contract picking
        # use this strategy's DTE/delta window instead of the base one.
        scfg = replace(self.config, filters=strategy.filters, exits=strategy.exits)
        if strategy.max_trade_risk_pct is not None:
            scfg = replace(
                scfg,
                risk=replace(
                    scfg.risk, max_trade_risk_pct=strategy.max_trade_risk_pct
                ),
            )

        quote = self.data.get_quote(symbol)
        # Intraday strategies (0DTE) need the current session's bars, which the
        # daily quote does not carry. Fetch them on demand when the data source
        # supports it; fall back to an empty list (signal then declines).
        if strategy.signal in _INTRADAY_SIGNALS:
            getter = getattr(self.data, "get_intraday_closes", None)
            bars: list[float] = []
            if getter is not None:
                bars = getter(symbol, scfg.signal.intraday_interval)
            quote = replace(quote, intraday=bars)
        # Price-action strategies (STRAT) need OHLC ranges: the current
        # session's intraday bars for bar typing/displacement plus recent daily
        # bars for prior-day high/low bias. Both are optional on the data
        # source; missing getters just leave the lists empty and the signal
        # declines.
        elif strategy.signal in _BAR_SIGNALS:
            bar_getter = getattr(self.data, "get_intraday_bars", None)
            daily_getter = getattr(self.data, "get_daily_bars", None)
            intraday_bars = (
                bar_getter(symbol, scfg.signal.strat_interval)
                if bar_getter is not None
                else []
            )
            daily_bars = daily_getter(symbol) if daily_getter is not None else []
            quote = replace(quote, bars=intraday_bars, daily_bars=daily_bars)
        signal = _signal_for(strategy, quote, scfg)
        if signal.side is None:
            self._note(strategy.name, symbol, "no_signal", signal.note)
            return None
        if signal.side not in strategy.allowed_sides:
            self._note(
                strategy.name,
                symbol,
                "side_blocked",
                f"{signal.side.value} signal but strategy only allows "
                f"{'/'.join(s.value for s in strategy.allowed_sides)}",
            )
            return None

        # Cadence-mates (e.g. "default" and "weekly_reversion" share a
        # conflict_group) must not hold opposite sides on the same name at
        # once -- a same-account PUT+CALL straddle just cancels itself out.
        if strategy.conflict_group:
            siblings = [
                s.name
                for s in self.config.active_strategies
                if s.conflict_group == strategy.conflict_group
            ]
            if self.storage.has_open_opposite_side(symbol, signal.side, siblings):
                self._note(
                    strategy.name,
                    symbol,
                    "conflict",
                    f"{signal.side.value} would oppose an open position in "
                    f"conflict group '{strategy.conflict_group}'",
                )
                return None

        chain = self.data.get_option_chain(symbol, signal.side)
        contract = _best_contract(
            chain, scfg, self.as_of, hv=realized_vol(quote.closes, 20)
        )
        if contract is None:
            self._note(
                strategy.name,
                symbol,
                "no_contract",
                f"{signal.side.value}: {_why_no_contract(chain, scfg, self.as_of)}",
            )
            return None

        risk = RiskEngine(scfg)
        decision = risk.evaluate(
            contract,
            trades_this_week=self.storage.trades_in_current_week(
                self.as_of, strategy.name
            ),
            as_of=self.as_of,
        )
        regime_note = ""
        if scfg.signal.require_index_confirmation:
            intraday = strategy.signal in _INTRADAY_SIGNALS | _BAR_SIGNALS
            regime, detail, index_sides = self._index_regime(intraday=intraday)
            if scfg.signal.index_neutral_ok:
                # Only an index that actively opposes the trade vetoes it;
                # a neutral (or partly neutral) read lets the trade through.
                if any(s is not signal.side for s in index_sides):
                    decision = RiskDecision(
                        allowed=False,
                        reasons=[
                            *decision.reasons,
                            f"trade {signal.side.value} opposes index regime {detail}",
                        ],
                    )
                else:
                    regime_note = f"; index regime {detail}"
            elif regime is None:
                decision = RiskDecision(
                    allowed=False,
                    reasons=[*decision.reasons, f"index regime unconfirmed: {detail}"],
                )
            elif signal.side is not regime:
                decision = RiskDecision(
                    allowed=False,
                    reasons=[
                        *decision.reasons,
                        f"trade {signal.side.value} opposes index regime {detail}",
                    ],
                )
            else:
                regime_note = f"; index regime {detail}"
        stop_level = signal.stop_level if strategy.exits.underlying_stop_enabled else None
        if stop_level is not None:
            # Hybrid stop: the chart level only works if the premium loss it
            # implies (distance x delta, padded 20% for theta/IV/spread) fits
            # inside the premium backstop -- otherwise the backstop would fire
            # first and the setup's real invalidation is too far to trade.
            est_loss = (
                abs(quote.last - stop_level) * abs(contract.delta) * 1.2
                / max(contract.mid, 0.01)
            )
            if est_loss > strategy.exits.stop_loss_pct:
                too_wide = (
                    f"structure stop {stop_level:.2f} too far: est. "
                    f"-{est_loss:.0%} premium vs {strategy.exits.stop_loss_pct:.0%} backstop"
                )
                decision = RiskDecision(
                    allowed=False, reasons=[*decision.reasons, too_wide]
                )
        quality_score = _candidate_quality(contract, scfg)
        note = f"{signal.note}{regime_note}; entry quality {quality_score:.2f}"
        if strategy.name != "default":
            note = f"[{strategy.name}] {note}"
        candidate = Candidate(
            contract=contract,
            side=signal.side,
            signal_note=note,
            decision=decision,
            max_loss=risk.max_loss(contract),
            strategy=strategy.name,
            underlying_price=quote.last,
            stop_level=stop_level,
            quality_score=quality_score,
        )
        candidate_id = self.storage.record_candidate(candidate)
        c = candidate.contract
        label = f"{signal.side.value} {c.strike:g} {c.dte(self.as_of)}DTE"
        if decision.allowed:
            self._note(strategy.name, symbol, "allowed", label)
        else:
            self._note(
                strategy.name,
                symbol,
                "rejected",
                f"{label}: {'; '.join(decision.reasons)}",
            )
        return replace(candidate, id=candidate_id)

    def scan_symbol(self, symbol: str) -> Candidate | None:
        """Scan a symbol under the first active strategy (compat helper)."""
        for strategy in self.config.active_strategies:
            candidate = self.scan_symbol_strategy(symbol, strategy)
            if candidate is not None:
                return candidate
        return None

    def scan(self) -> list[Candidate]:
        results: list[Candidate] = []
        for strategy in self.config.active_strategies:
            for symbol in self.config.watchlist:
                candidate = self.scan_symbol_strategy(symbol, strategy)
                if candidate is not None:
                    results.append(candidate)
        results.sort(
            key=lambda candidate: (
                candidate.decision.allowed,
                candidate.quality_score,
                -candidate.contract.spread_pct,
            ),
            reverse=True,
        )
        return results

    def scan_strategy(self, strategy: StrategyConfig) -> list[Candidate]:
        """Scan the whole watchlist under a single strategy profile.

        Used by the run loop, which paces each strategy's entry scans on its
        own ``scan_interval_minutes`` while managing exits every tick.
        """
        results: list[Candidate] = []
        for symbol in self.config.watchlist:
            candidate = self.scan_symbol_strategy(symbol, strategy)
            if candidate is not None:
                results.append(candidate)
        results.sort(
            key=lambda candidate: (
                candidate.decision.allowed,
                candidate.quality_score,
                -candidate.contract.spread_pct,
            ),
            reverse=True,
        )
        return results
