"""Paper-trading engine: simulate fills, mark-to-market, and apply exit rules.

This is Phase 2. It never touches real money and never sends broker orders.
Fills are simulated at the current option mid price. Exits are driven purely by
the rules in ``config.exits``:

- profit target (option up X% from entry)
- stop loss (option down Y% from entry)
- max holding days
- minimum DTE (exit before the final expiration zone)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable

from killer_options_bot import market
from killer_options_bot.brokers.base import MarketData
from killer_options_bot.config import Config
from killer_options_bot.indicators import fib_extension_levels
from killer_options_bot.models import (
    Candidate,
    CostModel,
    OptionContract,
    PaperPosition,
    PositionStatus,
    Side,
)
from killer_options_bot.storage import Storage

#: Classic Fibonacci extension multiples, nearest-first, mapped onto a
#: strategy's trim rungs in order when ``exits.fib_trim_enabled`` is set.
_FIB_MULTIPLES = (1.272, 1.618, 2.0, 2.618)
_INDEX_RISK_BUCKET = frozenset({"SPY", "QQQ"})


@dataclass
class ManageResult:
    """Outcome of managing a single open position on a given day."""

    position: PaperPosition
    price: float | None
    closed: bool
    reason: str
    trimmed: int = 0
    banked: float = 0.0


def _find_contract(
    data: MarketData,
    underlying: str,
    side: Side,
    option_symbol: str,
    expiration: date | None = None,
) -> OptionContract | None:
    # When the expiration is already known (an existing position), fetch just
    # that date's chain instead of every expiration -- for daily-expiration
    # underlyings like SPY/QQQ, get_option_chain() means dozens of requests.
    fetch = getattr(data, "get_option_chain_for_expiration", None)
    if fetch is not None and expiration is not None:
        contracts = fetch(underlying, side, expiration)
    else:
        contracts = data.get_option_chain(underlying, side)
    for contract in contracts:
        if contract.symbol == option_symbol:
            return contract
    return None


class PaperEngine:
    def __init__(
        self,
        config: Config,
        data: MarketData,
        storage: Storage,
        as_of: date | None = None,
        cost_model: CostModel | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ):
        self.config = config
        self.data = data
        self.storage = storage
        self.as_of = as_of or date.today()
        # Wall clock (US Eastern) for same-day time stops; injectable for tests.
        self._now = now_fn or market.now_eastern
        # When None, fills happen at the mid with no commission (the original
        # behaviour). A CostModel makes entries/exits fill at bid/ask + fees.
        self.cost_model = cost_model

    # --- Fill pricing ------------------------------------------------------

    def _entry_price(self, contract: OptionContract) -> float:
        if self.cost_model is None:
            return contract.mid
        return self.cost_model.entry_fill(contract)

    def _exit_price(self, contract: OptionContract) -> float:
        if self.cost_model is None:
            return contract.mid
        return self.cost_model.exit_fill(contract)

    def _settle_price(self, intrinsic: float) -> float:
        if self.cost_model is None:
            return round(intrinsic, 2)
        return self.cost_model.settle_fill(intrinsic)

    def _exits_for(self, position: PaperPosition):
        """Exit rules for a position, resolved by the strategy that opened it.

        A 0DTE scalp and a LEAPS hold must be managed with different rules, so
        each position is exited under its own strategy's exits. Falls back to
        the base exits when the strategy is unknown (e.g. removed from config).
        """
        for strat in self.config.active_strategies:
            if strat.name == position.strategy:
                return strat.exits
        return self.config.exits

    # --- Opening -----------------------------------------------------------

    def _note_blocked(self, candidate: Candidate, reason: str) -> None:
        """Annotate the candidate row when a guardrail blocks the open.

        No-op when the candidate has no DB id (e.g. constructed in a test or a
        code path that didn't persist it), so callers never need to guard.
        """
        if candidate.id is not None:
            self.storage.mark_candidate_blocked(candidate.id, reason)

    def open_from_candidate(
        self, candidate: Candidate, quantity: int | None = None
    ) -> PaperPosition | None:
        """Open a paper position from an allowed candidate.

        When ``quantity`` is None the size is chosen by the config's position
        sizing (a single contract unless sizing is enabled). Returns None if
        guardrails block the open (max open positions, duplicate symbol, or the
        candidate was not allowed by risk).
        """
        if not candidate.decision.allowed:
            return None
        if self.storage.count_open_positions() >= self.config.risk.max_open_positions:
            self._note_blocked(candidate, "max open positions reached")
            return None

        day_cap = self.config.risk.max_trades_per_day
        if day_cap > 0 and self.storage.trades_today(self.as_of or date.today()) >= day_cap:
            self._note_blocked(candidate, f"account daily limit ({day_cap}) reached")
            return None

        # Per-strategy daily trade limit (0 = unlimited).
        strat_cfg = next(
            (s for s in self.config.active_strategies
             if s.name == (candidate.strategy or "default")),
            None,
        )
        if strat_cfg and strat_cfg.max_trades_per_day > 0:
            as_of = self.as_of or date.today()
            if self.storage.trades_today_for_strategy(candidate.strategy, as_of) >= strat_cfg.max_trades_per_day:
                self._note_blocked(
                    candidate,
                    f"daily limit ({strat_cfg.max_trades_per_day}) reached "
                    f"for {candidate.strategy}",
                )
                return None
        # One position per underlying, GLOBALLY across all strategies: never
        # stack multiple strikes/sides/strategies on the same name at once.
        if self.storage.has_open_underlying(candidate.contract.underlying):
            self._note_blocked(
                candidate,
                f"blocked: already holding {candidate.contract.underlying} "
                "(another strategy)",
            )
            return None
        if candidate.contract.underlying in _INDEX_RISK_BUCKET:
            bucket_open = next(
                (
                    p.underlying
                    for p in self.storage.open_positions()
                    if p.underlying in _INDEX_RISK_BUCKET
                ),
                None,
            )
            if bucket_open is not None:
                self._note_blocked(
                    candidate,
                    f"blocked: index risk bucket already holds {bucket_open} "
                    "(SPY/QQQ are one position)",
                )
                return None

        c = candidate.contract
        entry_price = self._entry_price(c)
        if quantity is None:
            quantity = self.config.contracts_for(
                entry_price * 100,
                strat_cfg.max_trade_risk_pct if strat_cfg else None,
            )
        position = PaperPosition(
            option_symbol=c.symbol,
            underlying=c.underlying,
            side=candidate.side,
            strike=c.strike,
            expiration=c.expiration,
            quantity=quantity,
            entry_price=entry_price,
            entry_date=self.as_of,
            status=PositionStatus.OPEN,
            strategy=candidate.strategy,
            original_quantity=quantity,
            entry_underlying=candidate.underlying_price,
            underlying_stop=candidate.stop_level,
        )
        self.storage.open_position(position)
        return position

    # --- Exit decision -----------------------------------------------------

    def _minutes_in_trade(self, position: PaperPosition) -> float | None:
        """Minutes since a SAME-DAY entry, else None (overnight/backtest)."""
        if not position.entry_time:
            return None
        now = self._now()
        if position.entry_date != now.date() or self.as_of != now.date():
            return None
        try:
            hh, mm, *rest = (int(p) for p in position.entry_time.split(":"))
        except ValueError:
            return None
        entry = now.replace(
            hour=hh, minute=mm, second=rest[0] if rest else 0, microsecond=0
        )
        return (now - entry).total_seconds() / 60.0

    def exit_reason(
        self,
        position: PaperPosition,
        option_price: float,
        eod: bool = False,
        underlying_price: float | None = None,
    ) -> str | None:
        """Return an exit reason if any rule triggers, else None."""
        e = self._exits_for(position)
        pl_pct = position.pl_pct(option_price)

        if e.trailing_enabled:
            # Trailing stop replaces the fixed profit target so the runner can
            # ride. It arms only once profit reaches trail_activate_pct, then
            # exits when the mid gives back trail_pct from its high-water mark.
            #
            # Small accounts almost always size to a single contract, so the
            # trim ladder above can never fire (it requires >= 2 contracts to
            # scale out of). With no partial banking, the trailing stop was
            # the ONLY protection on a winner, and letting it ride all the way
            # to trail_activate_pct + however high the peak went meant giving
            # back the bulk of large gains (e.g. a +126% peak round-tripping
            # to +52%). profit_target_pct now also acts as a hard ceiling: if
            # the position ever reaches it, bank it immediately rather than
            # waiting for a trail_pct giveback from a possibly much higher peak.
            if pl_pct >= e.profit_target_pct:
                return f"profit target hit (+{pl_pct:.0%})"
            peak = position.high_water_mark or position.entry_price
            peak_pl = (peak - position.entry_price) / position.entry_price
            if peak_pl >= e.trail_activate_pct:
                trigger = peak * (1 - e.trail_pct)
                if option_price <= trigger:
                    return (
                        f"trailing stop hit ({pl_pct:+.0%}, "
                        f"peak +{peak_pl:.0%})"
                    )
        elif pl_pct >= e.profit_target_pct:
            return f"profit target hit (+{pl_pct:.0%})"

        # Stop at breakeven once a trim has banked profit: a winner never turns into a loss.
        peak = position.high_water_mark or position.entry_price
        peak_pl = (peak - position.entry_price) / position.entry_price
        if position.trims_done > 0 and option_price <= position.entry_price:
            return f"breakeven stop hit after trim (runner {pl_pct:+.0%})"

        # Profit-locking floor: the higher the peak, the less of it we give back.
        floor = max(
            (r.floor_pct for r in e.ratchet if peak_pl >= r.peak_pct),
            default=None,
        )
        if floor is not None and pl_pct <= floor:
            return (
                f"profit-lock stop hit ({pl_pct:+.0%}, peak +{peak_pl:.0%}, "
                f"floor {floor:+.0%})"
            )

        # Structure stop: the chart level that proves the setup wrong. Pad it
        # a few bps so a wick through the level does not trigger it.
        if (
            e.underlying_stop_enabled
            and position.underlying_stop is not None
            and underlying_price is not None
        ):
            lvl, buf = position.underlying_stop, e.underlying_stop_buffer_pct
            broke = (
                underlying_price <= lvl * (1 - buf)
                if position.side is Side.CALL
                else underlying_price >= lvl * (1 + buf)
            )
            if broke:
                return (
                    f"structure stop hit ({position.underlying} "
                    f"{underlying_price:.2f} through {lvl:.2f}, {pl_pct:+.0%})"
                )

        # Premium stop (the hard backstop once a structure stop is in play).
        if position.trims_done == 0 and pl_pct <= -e.stop_loss_pct:
            return f"stop loss hit ({pl_pct:.0%})"

        # Stalled same-day trade: no follow-through and still red.
        if e.time_stop_minutes > 0 and pl_pct < 0 and peak_pl < e.time_stop_min_peak_pct:
            mins = self._minutes_in_trade(position)
            if mins is not None and mins >= e.time_stop_minutes:
                return (
                    f"time stop ({mins:.0f} min, peak +{peak_pl:.0%}, "
                    f"now {pl_pct:+.0%})"
                )

        # Same-day strategies (max_holding_days=0) must never carry overnight:
        # the calendar check below only fires the NEXT morning, which let a
        # "same-day" 1-DTE position gap -93% overnight (live incident 9/16).
        # The run loop sets eod=True in the session's final minutes.
        if eod and e.max_holding_days == 0:
            return f"end of session, same-day exit ({pl_pct:+.0%})"

        # Calendar-based forced exits (time-in-trade and expiration zone) must
        # not fire on the ENTRY day. Otherwise a same-day / 0DTE strategy
        # (max_holding_days=0, or a 0DTE option where dte==min_dte_exit==0)
        # would be closed on the very first manage tick, seconds after opening,
        # before its profit/stop/trim/trail rules can work. Intraday risk is
        # already covered by the profit target, stop loss and trailing stop
        # above; these two rules only bound how long a trade may be *carried*.
        held = position.holding_days(self.as_of)
        if held >= 1:
            if held >= e.max_holding_days:
                return f"max holding days ({e.max_holding_days}d) reached"
            if position.dte(self.as_of) <= e.min_dte_exit:
                return f"DTE <= {e.min_dte_exit}, exiting expiration zone"
        return None

    # --- Managing open positions ------------------------------------------

    def _fib_levels(
        self, position: PaperPosition
    ) -> tuple[list[float], float] | None:
        """Fib extension price targets + current underlying price, or None.

        Projects classic extension multiples (1.272x, 1.618x, ...) off the
        swing low/high over the last ``signal.sr_lookback`` daily closes
        (the same window the support/resistance entry gate uses), one level
        per configured trim rung. Returns None when fib trims are disabled
        for this strategy or there isn't yet enough close history to measure
        a swing.
        """
        e = self._exits_for(position)
        if not e.fib_trim_enabled:
            return None
        lookback = self.config.signal.sr_lookback
        quote = self.data.get_quote(position.underlying)
        history = quote.closes[:-1] if quote.closes else []
        if lookback <= 0 or len(history) < lookback:
            return None
        window = history[-lookback:]
        low, high = min(window), max(window)
        levels = fib_extension_levels(
            low, high, position.side is Side.CALL, _FIB_MULTIPLES
        )
        levels = levels[: len(e.trims)]
        return (levels, quote.last) if levels else None

    def _rung_ready(
        self,
        position: PaperPosition,
        rung: int,
        pl_pct: float,
        fib_levels: list[float] | None,
        underlying_last: float | None,
    ) -> tuple[bool, str]:
        """Whether trim rung ``rung`` has triggered, and a reason suffix."""
        e = self._exits_for(position)
        if fib_levels is not None and rung < len(fib_levels):
            level = fib_levels[rung]
            hit = (
                underlying_last >= level
                if position.side is Side.CALL
                else underlying_last <= level
            )
            mult = _FIB_MULTIPLES[rung] if rung < len(_FIB_MULTIPLES) else None
            suffix = f"fib {mult}x hit, underlying {underlying_last:.2f}"
            return hit, suffix
        return pl_pct >= e.trims[rung].at_pct, f"{pl_pct:+.0%}"

    def _maybe_trim(
        self, position: PaperPosition, contract
    ) -> tuple[int, float]:
        """Scale out of a winning position per the strategy's trim ladder.

        Sells fractions of the *original* size as profit thresholds are hit,
        banking the realized P/L while leaving a runner. Returns
        ``(contracts_trimmed, dollars_banked)`` for this tick. If a trim would
        take the entire remaining position it becomes a full close (the final
        leg) and ``position.status`` is set to CLOSED. Rungs trigger off the
        option's own pl_pct by default, or off Fibonacci extension levels on
        the underlying when ``exits.fib_trim_enabled`` is set.
        """
        e = self._exits_for(position)
        if not e.trims:
            return 0, 0.0
        orig = position.original_quantity or position.quantity
        pl_pct = position.pl_pct(contract.mid)
        fib = self._fib_levels(position)
        fib_levels, underlying_last = fib if fib is not None else (None, None)

        if orig < 2:
            if not e.trim_exits_single:
                # Nothing to scale out of: let the trailing stop / target
                # manage the whole position so a winner can run.
                return 0, 0.0
            # Cannot scale OUT of a single contract -- but there's still a
            # trim ladder to honor, so treat the first rung as a full exit
            # instead of silently never trimming at all. Otherwise a
            # 1-contract position (the common case at this account size)
            # rides entirely on the looser profit target / trailing stop,
            # giving back most of a big peak before it ever locks in a gain.
            ready, suffix = self._rung_ready(
                position, 0, pl_pct, fib_levels, underlying_last
            )
            if position.trims_done > 0 or not ready:
                return 0, 0.0
            fill = self._exit_price(contract)
            reason = f"trim 1 closed (single contract, {suffix})"
            self.storage.close_position(position.id, fill, self.as_of, reason)
            position.status = PositionStatus.CLOSED
            position.exit_price = fill
            position.exit_date = self.as_of
            position.exit_reason = reason
            return position.quantity, 0.0

        trimmed_total = 0
        banked_total = 0.0
        while position.trims_done < len(e.trims):
            rule = e.trims[position.trims_done]
            ready, suffix = self._rung_ready(
                position, position.trims_done, pl_pct, fib_levels, underlying_last
            )
            if not ready:
                break
            contracts = max(1, int(orig * rule.fraction))
            fill = self._exit_price(contract)
            if contracts >= position.quantity:
                # Trim would empty the position: close the remainder outright.
                reason = (
                    f"trim {position.trims_done + 1} closed runner "
                    f"({suffix})"
                )
                remainder = position.quantity
                self.storage.close_position(
                    position.id, fill, self.as_of, reason
                )
                position.status = PositionStatus.CLOSED
                position.exit_price = fill
                position.exit_date = self.as_of
                position.exit_reason = reason
                return trimmed_total + remainder, banked_total
            # Partial trim: bank the P/L on the sold contracts, keep the rest.
            banked_add = (fill - position.entry_price) * 100 * contracts
            new_qty = position.quantity - contracts
            new_banked = round(position.realized_pl_banked + banked_add, 2)
            new_trims_done = position.trims_done + 1
            self.storage.reduce_position(
                position.id, new_qty, new_banked, new_trims_done
            )
            position.quantity = new_qty
            position.realized_pl_banked = new_banked
            position.trims_done = new_trims_done
            trimmed_total += contracts
            banked_total += banked_add
        return trimmed_total, round(banked_total, 2)

    def manage_position(
        self, position: PaperPosition, eod: bool = False
    ) -> ManageResult:
        contract = _find_contract(
            self.data,
            position.underlying,
            position.side,
            position.option_symbol,
            expiration=position.expiration,
        )
        if contract is None or not contract.has_quote:
            # No contract match, or the broker returned a dead quote (bid=
            # ask=last=0/None). Either way there is no real price to act on
            # here -- treat it the same as "not quoted" (typically at/after
            # expiration). Settle at intrinsic value from the underlying
            # rather than assuming a total loss: an option held to expiry
            # realizes max(0, intrinsic), and a mid-tick data gap must not be
            # read as a fake 100% stop-loss.
            if position.dte(self.as_of) <= 0:
                last = self.data.get_quote(position.underlying).last
                if position.side is Side.CALL:
                    intrinsic = max(0.0, last - position.strike)
                else:
                    intrinsic = max(0.0, position.strike - last)
                settle = self._settle_price(intrinsic)
                self.storage.close_position(
                    position.id, settle, self.as_of, "expired at intrinsic"
                )
                return ManageResult(
                    position, settle, True, "expired at intrinsic"
                )
            return ManageResult(position, None, False, "no price available")

        # Scale out on strength first: bank partial profit before checking the
        # terminal exit on whatever runner remains.
        trimmed, banked = self._maybe_trim(position, contract)
        if position.status is PositionStatus.CLOSED:
            return ManageResult(
                position,
                position.exit_price,
                True,
                position.exit_reason or "trim closed runner",
                trimmed=trimmed,
                banked=banked,
            )

        # Ratchet the high-water mark up as the mid makes new peaks; this feeds
        # the trailing stop. Persist only when it actually advances.
        prev_hwm = position.high_water_mark or position.entry_price
        if contract.mid > prev_hwm:
            position.high_water_mark = contract.mid
            self.storage.update_high_water_mark(position.id, contract.mid)
        prev_lwm = position.low_water_mark or position.entry_price
        if contract.mid < prev_lwm:
            position.low_water_mark = contract.mid
            self.storage.update_low_water_mark(position.id, contract.mid)

        # The underlying is only fetched when a structure stop needs it.
        e = self._exits_for(position)
        underlying_price = None
        if e.underlying_stop_enabled and position.underlying_stop is not None:
            underlying_price = self.data.get_quote(position.underlying).last

        # Exit rules trigger on the current market mid; the actual fill is at
        # the (worse) cost-adjusted exit price.
        reason = self.exit_reason(
            position, contract.mid, eod=eod, underlying_price=underlying_price
        )
        if reason is not None:
            fill = self._exit_price(contract)
            self.storage.close_position(position.id, fill, self.as_of, reason)
            return ManageResult(
                position, fill, True, reason, trimmed=trimmed, banked=banked
            )
        hold_reason = "hold" if trimmed == 0 else f"trimmed {trimmed}"
        return ManageResult(
            position, contract.mid, False, hold_reason,
            trimmed=trimmed, banked=banked,
        )

    def manage_all(self, eod: bool = False) -> list[ManageResult]:
        return [
            self.manage_position(p, eod=eod)
            for p in self.storage.open_positions()
        ]

    # --- Reporting ---------------------------------------------------------

    def mark_to_market(self, position: PaperPosition) -> float | None:
        contract = _find_contract(
            self.data,
            position.underlying,
            position.side,
            position.option_symbol,
            expiration=position.expiration,
        )
        if contract is None or not contract.has_quote:
            return None
        return contract.mid

    def exit_fill_price(self, position: PaperPosition) -> float | None:
        """Cost-aware price to close a position now (for forced closes)."""
        contract = _find_contract(
            self.data,
            position.underlying,
            position.side,
            position.option_symbol,
            expiration=position.expiration,
        )
        if contract is None or not contract.has_quote:
            return None
        return self._exit_price(contract)

    def realized_pl_total(self) -> float:
        closed = sum(
            p.realized_pl() or 0.0 for p in self.storage.closed_positions()
        )
        # Profit already banked from partial exits on still-open runners counts
        # as realized too.
        banked_open = sum(
            p.realized_pl_banked for p in self.storage.open_positions()
        )
        return round(closed + banked_open, 2)
