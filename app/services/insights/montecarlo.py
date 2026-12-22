"""Monte Carlo price simulations (geometric Brownian motion) with numpy.

Parameters come from daily log returns r_t = ln(S_t / S_{t-1}): m = mean(r), s = std(r). Each simulated day adds
an independent N(m, s^2) log return, so S_t = S_0 * exp(sum of returns) - the discrete form of GBM with drift
mu = m + s^2/2 and volatility sigma = s (annualised x252 / sqrt(252), x365 for crypto).

Outputs: percentile fan (5/25/50/75/95 per day), distribution of final prices, probability of loss, expected and
median return, Value-at-Risk and Conditional VaR (expected shortfall) at 95% and 99%.
Limits: paths <= LIMITS["monte_carlo_paths"], horizon <= LIMITS["monte_carlo_days"] (ValueError otherwise).
"""

from __future__ import annotations

import asyncio
import math
from datetime import date, timedelta
from typing import Any

import numpy as np

from app.core.limits import LIMITS

PERCENTILES = (5, 25, 50, 75, 95)
MIN_RETURNS = 20
MIN_PATHS = 10
DEFAULT_LOOKBACK = 756  # ~3 trading years
MAX_CHART_POINTS = 260


def check_limits(days: int, paths: int) -> tuple[int, int]:
    days, paths = int(days), int(paths)
    max_days, max_paths = LIMITS["monte_carlo_days"], LIMITS["monte_carlo_paths"]
    if days < 1 or days > max_days:
        raise ValueError(f"horizon must be between 1 and {max_days} days (got {days})")
    if paths < MIN_PATHS or paths > max_paths:
        raise ValueError(f"paths must be between {MIN_PATHS} and {max_paths} (got {paths})")
    return days, paths


def estimate_params(closes: Any, *, lookback: int = DEFAULT_LOOKBACK) -> dict[str, float]:
    """Daily log-return mean/std from the last ``lookback`` returns."""
    arr = np.asarray([c for c in closes if c is not None], dtype=np.float64)
    arr = arr[np.isfinite(arr) & (arr > 0)]
    if arr.size < MIN_RETURNS + 1:
        raise ValueError(f"need at least {MIN_RETURNS + 1} daily prices to estimate drift and volatility "
                         f"(have {arr.size})")
    arr = arr[-(lookback + 1):]
    rets = np.diff(np.log(arr))
    m = float(np.mean(rets))
    s = float(np.std(rets, ddof=1))
    if not math.isfinite(m) or not math.isfinite(s) or s <= 0:
        raise ValueError("price history is flat or invalid - cannot estimate volatility")
    return {"mu_daily": m, "sigma_daily": s, "returns": int(rets.size), "last_price": float(arr[-1])}


def _sample_index(days: int, max_points: int = MAX_CHART_POINTS) -> np.ndarray:
    """Day indices (0 = today) to plot: evenly spaced, always including the first and last day."""
    if days + 1 <= max_points:
        return np.arange(days + 1)
    idx = np.unique(np.linspace(0, days, max_points).round().astype(int))
    return idx


def simulate(s0: float, mu: float, sigma: float, days: int, paths: int, seed: int | None = None) -> dict[str, Any]:
    """Run the simulation (CPU-bound; call through :func:`simulate_async` from async code)."""
    days, paths = check_limits(days, paths)
    if not (s0 > 0 and math.isfinite(s0)):
        raise ValueError("start price must be positive")
    if not (sigma >= 0 and math.isfinite(sigma) and math.isfinite(mu)):
        raise ValueError("invalid drift/volatility")
    rng = np.random.default_rng(seed)
    shocks = rng.standard_normal((paths, days), dtype=np.float32)
    shocks *= np.float32(sigma)
    shocks += np.float32(mu)
    np.cumsum(shocks, axis=1, out=shocks)
    np.exp(shocks, out=shocks)
    shocks *= np.float32(s0)
    prices = shocks  # (paths, days) price on day 1..days
    pct = np.percentile(prices, PERCENTILES, axis=0).astype(np.float64)  # (5, days)
    pct = np.maximum.accumulate(pct, axis=0)  # guard float noise: keep 5<=25<=50<=75<=95 exactly
    final = prices[:, -1].astype(np.float64)
    returns = final / s0 - 1.0

    def var_cvar(level: float) -> tuple[float, float]:
        q = float(np.percentile(returns, 100 - level))
        tail = returns[returns <= q]
        cvar = float(-tail.mean()) if tail.size else max(0.0, -q)
        return max(0.0, -q), max(0.0, cvar)

    var95, cvar95 = var_cvar(95)
    var99, cvar99 = var_cvar(99)
    idx = _sample_index(days)
    fan: dict[str, list[float]] = {}
    for i, p in enumerate(PERCENTILES):
        series = np.concatenate([[s0], pct[i]])
        fan[str(p)] = [float(round(v, 6)) for v in series[idx]]
    counts, edges = np.histogram(final, bins=min(30, max(8, int(math.sqrt(paths)))))
    final_pct = {str(p): float(np.percentile(final, p)) for p in PERCENTILES}
    return {
        "start_price": float(s0), "days": days, "paths": paths, "seed": seed,
        "mu_daily": float(mu), "sigma_daily": float(sigma),
        "day_index": [int(i) for i in idx], "percentiles": fan, "final": {**final_pct, "mean": float(final.mean())},
        "prob_loss": float(np.mean(final < s0)), "prob_gain_10": float(np.mean(returns >= 0.10)),
        "prob_loss_20": float(np.mean(returns <= -0.20)),
        "expected_return": float(returns.mean()), "median_return": float(np.median(returns)),
        "var95": var95, "cvar95": cvar95, "var99": var99, "cvar99": cvar99,
        "histogram": {"counts": [int(c) for c in counts], "edges": [float(e) for e in edges]},
    }


async def simulate_async(s0: float, mu: float, sigma: float, days: int, paths: int,
                         seed: int | None = None) -> dict[str, Any]:
    return await asyncio.to_thread(simulate, s0, mu, sigma, days, paths, seed)


def future_dates(last_day: date, day_index: list[int], *, calendar_days: bool) -> list[str]:
    """Dates for simulated day offsets: business days for exchanges, calendar days for crypto."""
    out = []
    for offset in day_index:
        if calendar_days:
            out.append((last_day + timedelta(days=offset)).isoformat())
        else:
            out.append(str(np.busday_offset(np.datetime64(last_day, "D"), offset, roll="forward")))
    return out


def annualise(mu_daily: float, sigma_daily: float, periods: int) -> tuple[float, float]:
    drift = (mu_daily + 0.5 * sigma_daily ** 2) * periods
    vol = sigma_daily * math.sqrt(periods)
    return drift, vol


def build_spec(symbol: str, sim: dict[str, Any], labels: list[str], *, currency: str = "") -> dict[str, Any]:
    p = sim["percentiles"]
    days, paths = sim["days"], sim["paths"]
    s0 = sim["start_price"]
    fan = {
        "id": "fan", "type": "line", "title": f"{symbol}: simulated price range over {days} days",
        "subtitle": f"{paths:,} simulated paths · shaded bands hold 50% and 90% of the paths",
        "labels": labels, "x_title": "Date", "y_title": f"Price{f' ({currency})' if currency else ''}",
        "format": "number", "decimals": 2,
        "datasets": [
            {"label": "95th percentile", "data": p["95"], "role": "band", "color": 0, "legend": False,
             "fill": False},
            {"label": "5-95% of paths", "tooltip_label": "5th percentile", "data": p["5"], "role": "band",
             "color": 0, "fill": "-1"},
            {"label": "75th percentile", "data": p["75"], "role": "band", "color": 0, "legend": False,
             "fill": False},
            {"label": "25-75% of paths", "tooltip_label": "25th percentile", "data": p["25"], "role": "band",
             "color": 0, "fill": "-1"},
            {"label": "Median path", "tooltip_label": "Median", "data": p["50"], "role": "median", "color": 0},
        ],
        "reference": [{"label": "Today", "value": s0}],
        "note": "Model: geometric Brownian motion with drift and volatility estimated from past daily log returns.",
    }
    counts = sim["histogram"]["counts"]
    edges = sim["histogram"]["edges"]
    hist_labels = [f"{edges[i]:,.2f}-{edges[i + 1]:,.2f}" for i in range(len(counts))]
    hist = {
        "id": "final", "type": "histogram", "title": f"{symbol}: distribution of simulated prices on day {days}",
        "subtitle": (f"Probability of a loss {sim['prob_loss'] * 100:.1f}% · 95% VaR {sim['var95'] * 100:.1f}% · "
                     f"95% CVaR {sim['cvar95'] * 100:.1f}%"),
        "labels": hist_labels, "x_title": "Price at horizon", "y_title": "Paths", "format": "integer",
        "datasets": [{"label": "Simulated paths", "data": counts, "color": 0}],
    }
    return {"version": 1, "charts": [fan, hist]}


def insight_text(symbol: str, sim: dict[str, Any], params: dict[str, Any], *, periods: int, as_of: str) -> str:
    drift, vol = annualise(sim["mu_daily"], sim["sigma_daily"], periods)
    s0 = sim["start_price"]
    f = sim["final"]
    seed = f", seed {sim['seed']}" if sim.get("seed") is not None else ""
    return "\n".join([
        f"**Monte Carlo simulation for {symbol}** - {sim['paths']:,} paths x {sim['days']} days (GBM{seed}).",
        "",
        f"- Drift {drift * 100:+.1f}%/yr and volatility {vol * 100:.1f}%/yr, estimated from {params['returns']} "
        f"daily log returns up to {as_of}.",
        f"- Start price {s0:,.2f}; median at the horizon {f['50']:,.2f} ({sim['median_return'] * 100:+.1f}%), "
        f"mean {f['mean']:,.2f} ({sim['expected_return'] * 100:+.1f}%).",
        f"- 90% of simulated paths end between {f['5']:,.2f} and {f['95']:,.2f}; half end between {f['25']:,.2f} "
        f"and {f['75']:,.2f}.",
        f"- Probability of ending below today's price: **{sim['prob_loss'] * 100:.1f}%** "
        f"(of losing more than 20%: {sim['prob_loss_20'] * 100:.1f}%; of gaining 10%+: "
        f"{sim['prob_gain_10'] * 100:.1f}%).",
        f"- Value-at-Risk: 95% VaR {sim['var95'] * 100:.1f}%, 99% VaR {sim['var99'] * 100:.1f}% of the position; "
        f"expected shortfall (CVaR) 95% {sim['cvar95'] * 100:.1f}%, 99% {sim['cvar99'] * 100:.1f}%.",
        "",
        "> Hypothetical model: constant drift and volatility and normally distributed log returns. Real markets "
        "have fat tails, gaps and regime changes, so real outcomes can fall outside every band. "
        "**Not financial advice.**",
    ])


# ----------------------------------------------------------------------------- savings projection
def project_savings(*, monthly: float, years: int, annual_return: float, volatility: float, initial: float = 0.0,
                    paths: int = 2000, seed: int | None = None) -> dict[str, Any]:
    """Monthly contributions into a portfolio with an assumed yearly return and volatility (lognormal monthly growth),
    simulated ``paths`` times. "Invest $1,000 a month for 10 years at 7%" used to become a 10-DAY simulation of SPY's
    price: this answers the question the user asked. Returns yearly percentiles (5/25/50/75/95) of the portfolio value,
    the total paid in and the chance of ending below it."""
    months = int(years) * 12
    rng = np.random.default_rng(seed)
    sigma_m = float(volatility) / math.sqrt(12)
    mu_m = math.log1p(float(annual_return)) / 12 - sigma_m ** 2 / 2
    growth = np.exp(rng.normal(mu_m, sigma_m, size=(paths, months))) if sigma_m > 0 else \
        np.full((paths, months), math.exp(mu_m))
    value = np.full(paths, float(initial))
    yearly: list[np.ndarray] = [value.copy()]
    for month in range(months):
        value = value * growth[:, month] + float(monthly)
        if (month + 1) % 12 == 0:
            yearly.append(value.copy())
    stack = np.stack(yearly)  # (years + 1, paths)
    pct = {str(q): [round(float(v), 2) for v in np.percentile(stack, q, axis=1)] for q in (5, 25, 50, 75, 95)}
    paid = [round(float(initial) + float(monthly) * 12 * y, 2) for y in range(int(years) + 1)]
    final = stack[-1]
    return {"years": int(years), "months": months, "paths": int(paths), "monthly": float(monthly),
            "initial": float(initial), "annual_return": float(annual_return), "volatility": float(volatility),
            "seed": seed, "percentiles": pct, "paid_in": paid, "total_paid": paid[-1],
            "final": {k: pct[k][-1] for k in pct} | {"mean": round(float(final.mean()), 2)},
            "prob_below_paid": round(float((final < paid[-1]).mean()), 4)}


def savings_spec(sim: dict[str, Any], *, currency: str = "$") -> dict[str, Any]:
    p = sim["percentiles"]
    labels = [f"Year {y}" for y in range(sim["years"] + 1)]
    prefix = f"{currency} " if len(currency) == 3 and currency.isalpha() else currency  # "EUR 500" / "$500"
    fan = {
        "id": "fan", "type": "line",
        "title": (f"{prefix}{sim['monthly']:,.0f} a month for {sim['years']} years at "
                  f"{sim['annual_return'] * 100:.1f}%"),
        "subtitle": (f"{sim['paths']:,} simulated paths, {sim['volatility'] * 100:.0f}% yearly volatility - shaded "
                     "bands hold 50% and 90% of the paths"),
        "labels": labels, "x_title": "Year", "y_title": f"Portfolio value ({currency})", "format": "number",
        "decimals": 0,
        "datasets": [
            {"label": "95th percentile", "data": p["95"], "role": "band", "color": 0, "legend": False, "fill": False},
            {"label": "5-95% of paths", "tooltip_label": "5th percentile", "data": p["5"], "role": "band", "color": 0,
             "fill": "-1"},
            {"label": "75th percentile", "data": p["75"], "role": "band", "color": 0, "legend": False, "fill": False},
            {"label": "25-75% of paths", "tooltip_label": "25th percentile", "data": p["25"], "role": "band",
             "color": 0, "fill": "-1"},
            {"label": "Median", "data": p["50"], "role": "median", "color": 0},
            {"label": "Paid in", "data": sim["paid_in"], "color": 2},
        ],
        "note": "Model: lognormal monthly growth with the assumed yearly return and volatility; contributions at the "
                "end of each month. Not a forecast.",
    }
    return {"version": 1, "charts": [fan]}
