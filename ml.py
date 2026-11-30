"""Learned forecasts and patterns (standard library only).

Demand forecasting by model selection
    For every product, weekly demand (issues) is forecast by several methods. Each is tested on the product's own
    history ("backtesting"): standing at 8 past weeks in turn, it forecasts the next 4 weeks without seeing them,
    and its error is measured against what really happened. The method with the smallest error is used.
    Methods: 8-week average, simple exponential smoothing (slow and fast), Holt with damped trend, Croston and
    TSB (for intermittent demand: weeks with nothing, then a large order), and seasonal naive (same weeks last
    year, with 60+ weeks of history). The spread of the backtest errors gives the likely range of the forecast.

Demand pattern (Syntetos-Boylan classification)
    ADI = average weeks between demands, CV2 = squared variation of the demand sizes:
    smooth (regular), erratic (regular but varying sizes), intermittent (occasional, similar sizes),
    lumpy (occasional and varying) - the last two are where Croston / TSB beat ordinary averages.

Unusual quantities, customers' next orders and supplier lead-time spread are computed here too.
"""
import math
import statistics
from datetime import date, timedelta

HORIZON = 4          # weeks forecast and scored
ORIGINS = 12         # backtest origins
TIE = 1.05           # a simpler method within 5% of the best error wins (less chasing of noise)
MIN_WEEKS = 20       # below this: plain average, flagged as limited history

MODEL_NAMES = {"ma8": "Mesatarja 8 javë", "ses_slow": "Zbutje eksponenciale (e ngadaltë)", "ses_fast": "Zbutje eksponenciale (e shpejtë)",
               "holt": "Holt me trend të zbutur", "croston": "Croston", "tsb": "TSB", "snaive": "Sezonale (vitin e kaluar)"}
PATTERN_NAMES = {"smooth": "E rregullt", "erratic": "E ndryshueshme", "intermittent": "E herëpashershme", "lumpy": "Me kokrra", "none": "Pa kërkesë"}


# ---------------------------------------------------------------- forecasting methods: history -> next h weeks
def f_ma8(y, h):
    w = y[-8:]
    return [sum(w) / len(w)] * h


def _ses_level(y, alpha):
    level = sum(y[:4]) / min(4, len(y))
    for v in y:
        level += alpha * (v - level)
    return level


def f_ses_slow(y, h):
    return [_ses_level(y, 0.1)] * h


def f_ses_fast(y, h):
    return [_ses_level(y, 0.3)] * h


def f_holt(y, h, alpha=0.3, beta=0.1, phi=0.9):
    level, trend = y[0], (y[min(3, len(y) - 1)] - y[0]) / max(1, min(3, len(y) - 1))
    for v in y[1:]:
        prev = level
        level = alpha * v + (1 - alpha) * (level + phi * trend)
        trend = beta * (level - prev) + (1 - beta) * phi * trend
    out, damp = [], 0
    for i in range(1, h + 1):
        damp += phi ** i
        out.append(max(level + damp * trend, 0))
    return out


def f_croston(y, h, alpha=0.1):
    size = interval = None
    gap = 1
    for v in y:
        if v > 0:
            size = v if size is None else size + alpha * (v - size)
            interval = gap if interval is None else interval + alpha * (gap - interval)
            gap = 1
        else:
            gap += 1
    if size is None:
        return [0.0] * h
    return [size / interval] * h


def f_tsb(y, h, alpha=0.1, beta=0.1):
    prob = sum(1 for v in y[:8] if v > 0) / min(8, len(y))
    nz = [v for v in y if v > 0]
    if not nz:
        return [0.0] * h
    size = nz[0]
    for v in y:
        prob += beta * ((1 if v > 0 else 0) - prob)
        if v > 0:
            size += alpha * (v - size)
    return [prob * size] * h


def f_snaive(y, h):
    return [y[len(y) - 52 + i] if len(y) - 52 + i < len(y) else y[-1] for i in range(h)]


# simplest first: on a near-tie the earlier one is chosen
METHODS = [("ma8", f_ma8), ("ses_slow", f_ses_slow), ("ses_fast", f_ses_fast), ("croston", f_croston), ("tsb", f_tsb),
           ("holt", f_holt), ("snaive", f_snaive)]


def yearly_pattern(y):
    """Correlation between each week and the same week a year earlier (needs 60+ weeks)."""
    if len(y) < 60:
        return 0.0
    a, b = y[52:], y[:-52]
    if statistics.pstdev(a) == 0 or statistics.pstdev(b) == 0:
        return 0.0
    ma, mb = statistics.mean(a), statistics.mean(b)
    cov = sum((x - ma) * (z - mb) for x, z in zip(a, b)) / len(a)
    return cov / (statistics.pstdev(a) * statistics.pstdev(b))


def pattern(y):
    nz = [v for v in y if v > 0]
    if not nz:
        return "none", None, None
    adi = len(y) / len(nz)
    cv2 = (statistics.pstdev(nz) / statistics.mean(nz)) ** 2 if len(nz) > 1 else 0.0
    kind = ("smooth" if cv2 < 0.49 else "erratic") if adi < 1.32 else ("intermittent" if cv2 < 0.49 else "lumpy")
    return kind, round(adi, 2), round(cv2, 2)


def _quantile(values, q):
    v = sorted(values)
    if not v:
        return 0.0
    k = (len(v) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def select(y):
    """Backtest every method on the weekly series y and return the best one with its forecast and accuracy."""
    n = len(y)
    kind, adi, cv2 = pattern(y)
    if n < MIN_WEEKS or kind == "none":
        avg = sum(y) / n if n else 0.0
        return {"model": "ma8" if n else None, "forecast": [avg] * HORIZON, "accuracy": None, "mae": None, "baseline_mae": None,
                "range": None, "pattern": kind, "adi": adi, "cv2": cv2, "limited": True, "weeks": n, "scores": {}}
    origins = range(n - HORIZON - ORIGINS + 1, n - HORIZON + 1)
    seasonal = yearly_pattern(y) > 0.3
    scores, residuals = {}, {}
    for name, fn in METHODS:
        if name == "snaive" and not seasonal:             # only with a real yearly pattern, not a lucky copy of last year
            continue
        if name == "holt" and kind in ("intermittent", "lumpy"):
            continue
        errs, res, actual_total = [], [], 0
        for o in origins:
            if o < 12:
                continue
            fc = sum(fn(y[:o], HORIZON))
            act = sum(y[o:o + HORIZON])
            errs.append(abs(fc - act))
            res.append(act - fc)
            actual_total += act
        if errs:
            scores[name] = (sum(errs) / len(errs), sum(errs), actual_total)
            residuals[name] = res
    lowest = min(v[0] for v in scores.values())
    best = next(name for name, _ in METHODS if name in scores and scores[name][0] <= lowest * TIE)
    mae, err_sum, act_sum = scores[best]
    fc = [max(v, 0) for v in dict(METHODS)[best](y, HORIZON)]
    total = sum(fc)
    res = residuals[best]
    rng = (max(min(total + _quantile(res, 0.1), total), 0), max(total + _quantile(res, 0.9), total))
    return {"model": best, "forecast": [round(v, 3) for v in fc], "mae": round(mae, 3),
            "baseline_mae": round(scores["ses_fast"][0], 3) if "ses_fast" in scores else None,
            "accuracy": round(max(0.0, 1 - err_sum / act_sum) * 100, 1) if act_sum > 0 else None,
            "range": [round(rng[0], 1), round(rng[1], 1)], "residual_sd": statistics.pstdev(res) if len(res) > 1 else 0.0,
            "pattern": kind, "adi": adi, "cv2": cv2, "limited": False, "weeks": n, "seasonal": seasonal,
            "scores": {k: round(v[0], 3) for k, v in scores.items()}}


def week_start(d):
    return d - timedelta(days=d.weekday())


def weekly_demand(db, max_weeks=104, today=None):
    """{product_id: [weekly issued qty, oldest first]} over complete weeks, from each product's first movement."""
    today = today or date.today()
    end = week_start(today)                                   # the current, incomplete week is left out
    start = end - timedelta(weeks=max_weeks)
    first = {r[0]: date.fromisoformat(r[1]) for r in db.execute("SELECT product_id, MIN(date(created_at)) FROM movements GROUP BY product_id")}
    sums = {}
    for pid, d, q in db.execute(
            """SELECT m.product_id, date(m.created_at), -SUM(m.qty) FROM movements m
               WHERE m.kind='OUT' AND m.reversal_of IS NULL AND NOT EXISTS (SELECT 1 FROM movements r WHERE r.reversal_of = m.id)
                 AND m.created_at >= ? AND m.created_at < ? GROUP BY m.product_id, date(m.created_at)""",
            (start.isoformat(), end.isoformat())):
        w = (week_start(date.fromisoformat(d)) - start).days // 7
        sums.setdefault(pid, {})[w] = sums.get(pid, {}).get(w, 0) + q
    out = {}
    for pid, f in first.items():
        begin = max(start, week_start(f))
        w0 = (begin - start).days // 7
        weeks = max_weeks - w0
        if weeks <= 0:
            continue
        s = sums.get(pid, {})
        out[pid] = [s.get(w0 + i, 0.0) for i in range(weeks)]
    return out


def forecasts(db, today=None):
    """{product_id: selection result + daily rate and its spread, for the reorder advice}."""
    out = {}
    for pid, y in weekly_demand(db, today=today).items():
        r = select(y)
        r["daily"] = sum(r["forecast"]) / (HORIZON * 7)
        # spread of daily demand implied by the 4-week backtest errors (for safety stock)
        r["sd_daily"] = (r.get("residual_sd") or 0) / math.sqrt(HORIZON * 7) if not r["limited"] else None
        r["history"] = [round(v, 3) for v in y[-52:]]
        out[pid] = r
    return out


# ---------------------------------------------------------------- unusual quantities at booking time
def typical_quantities(db, pid, days=365):
    """Usual size of issues / receipts for a product, learned on the log scale (robust to a few huge ones).
    warn_above: a quantity above it is far outside what this product normally sees (robust z > 3.5)."""
    out = {}
    since = (date.today() - timedelta(days=days)).isoformat()
    for kind in ("OUT", "IN"):
        qs = [abs(r[0]) for r in db.execute(
            "SELECT qty FROM movements WHERE product_id=? AND kind=? AND reversal_of IS NULL AND created_at >= ? AND qty != 0",
            (pid, kind, since))]
        if len(qs) < 8:
            out[kind] = {"n": len(qs), "warn_above": None}
            continue
        logs = [math.log(q) for q in qs]
        med = statistics.median(logs)
        mad = statistics.median(abs(v - med) for v in logs) or 0.1
        out[kind] = {"n": len(qs), "median": round(math.exp(med), 3), "p95": round(_quantile(qs, 0.95), 3),
                     "warn_above": round(max(math.exp(med + 3.5 * mad / 0.6745), _quantile(qs, 0.99) * 1.2), 3)}
    return out


# ---------------------------------------------------------------- customers: when the next order is due
def customer_rhythm(db, today=None, min_orders=4):
    """Per customer: usual gap between orders (median of the gaps between order days), when the next one is due,
    and whether it is overdue by more than the customer's usual variation."""
    today = today or date.today()
    days = {}
    for cid, name, d in db.execute(
            """SELECT m.customer_id, c.name, date(m.created_at) FROM movements m JOIN customers c ON c.id=m.customer_id
               WHERE m.kind='OUT' AND m.reversal_of IS NULL GROUP BY m.customer_id, date(m.created_at) ORDER BY 3"""):
        days.setdefault((cid, name), []).append(date.fromisoformat(d))
    out = []
    for (cid, name), ds in days.items():
        if len(ds) < min_orders:
            continue
        gaps = [(b - a).days for a, b in zip(ds, ds[1:])]
        usual = statistics.median(gaps)
        spread = statistics.median(abs(g - usual) for g in gaps)
        due = ds[-1] + timedelta(days=round(usual))
        late = (today - due).days
        tolerance = max(round(2 * spread), 3)
        out.append({"id": cid, "name": name, "orders": len(ds), "last": ds[-1].isoformat(), "usual_gap": round(usual, 1),
                    "spread": round(spread, 1), "next_due": due.isoformat(), "days_late": late,
                    # "due" only means something for customers who order weekly or less often
                    "status": "late" if late > tolerance else "due" if late >= -3 and usual >= 7 else "ok"})
    rank = {"late": 0, "due": 1, "ok": 2}
    out.sort(key=lambda r: (rank[r["status"]], -r["days_late"]))
    return out
