"""
VIX Regime Forecaster
=====================
Log-OU + Monte Carlo forecaster for VIX regime probabilities.

Model: log(VIX) ~ Ornstein-Uhlenbeck
  d(log VIX_t) = theta * (mu - log VIX_t) dt + sigma dW_t

Outputs: _vix_regime_forecast.json  (dashboard artifact ONLY -- no brain reads it yet)
Errors:  _vix_regime_forecast.err   (append-only log of gate failures)

Gate philosophy (added 2026-07-09 after operator directive):
  A prior blowup happened when mislabeled IBKR historical data fed into a
  learner, which "learned" nonsense, which the bot then acted on. The gates
  here refuse to WRITE the forecast if ANY of four checks fails. Failure
  means the previous forecast file is preserved unchanged; a distinct
  non-zero exit code (2) tells the caller a gate tripped.

Gates:
  1. DATA:   VIX bars must be in [5, 200], finite, no adjacent day-over-day
             change > 75%. Require >=60 clean bars after filtering.
  2. FIT:    halflife in [1, 365]d, mu_vix in [8, 60], sigma in [0.01, 3.0].
  3. DoD:    no p_* value may move > 25% from yesterday's forecast (skipped
             if prior forecast is > 5 days old to allow weekend/outage gaps).
  4. WRITE:  on ANY gate failure, do NOT overwrite _vix_regime_forecast.json;
             append reason to _vix_regime_forecast.err; exit 2.

Deliberately deferred:
  * Merton jumps for tail correction
  * intl_regime-conditional fits
  * Yahoo ^VIX fallback for pre-2026 history

Exit codes:
  0 = forecast written cleanly
  1 = infrastructure error (traceback -- IBKR down, import failed, etc.)
  2 = gate failure (data suspicious -- forecast NOT written)
"""

from __future__ import annotations
import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
FORECAST_FILE = REPO / "_vix_regime_forecast.json"
ERROR_FILE    = REPO / "_vix_regime_forecast.err"

# Support both `python -m brain.vix_regime_forecaster` (cwd=REPO) AND
# `python vix_regime_forecaster.py` (cwd=brain/). The -m form does NOT add
# brain/ to sys.path, which breaks `from ib_conn import ...` since ib_conn.py
# lives inside brain/. Prepending HERE makes both invocation styles work.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

# ---- Sanity thresholds -------------------------------------------------------

VIX_MIN               = 5.0       # empirical historical low ~9; 5 catches decimal-slip
VIX_MAX               = 200.0     # COVID peak 82, 2008 peak 89; 200 catches decimal-shift up
MAX_DOD_CHANGE        = 0.75      # allow real spikes (March 2020 ~44%) but reject impossible
MIN_CLEAN_BARS        = 60        # need this many post-filter obs for stable fit

HALFLIFE_MIN_DAYS     = 1.0       # theta clamp: too fast = fit failure
HALFLIFE_MAX_DAYS     = 365.0     # theta clamp: too slow = no mean reversion detected
MU_VIX_MIN            = 8.0       # long-run VIX below 8 = fit broken
MU_VIX_MAX            = 60.0      # long-run VIX above 60 = fit broken (persistent panic isn't a regime)
SIGMA_MIN             = 0.01      # log-space diffusion floor
SIGMA_MAX             = 3.0       # log-space diffusion ceiling

MAX_PROB_DOD_CHANGE   = 0.25      # any p_* moving >25% overnight = suspicious
PRIOR_FRESH_DAYS      = 5.0       # skip DoD check if previous forecast older than this


class GateFailure(Exception):
    """Raised when any sanity gate rejects. Distinct from infra errors."""


# ---- Data sanitation ---------------------------------------------------------

def sanitize_vix_history(closes: np.ndarray) -> np.ndarray:
    """Filter out impossible/mislabeled VIX bars. Raises GateFailure if too few remain."""
    orig_n = len(closes)
    if orig_n == 0:
        raise GateFailure("empty VIX history from IBKR")

    finite_mask = np.isfinite(closes)
    range_mask  = (closes >= VIX_MIN) & (closes <= VIX_MAX)
    keep = finite_mask & range_mask
    dropped_range = int((~keep).sum())
    if dropped_range > 0:
        print(f"[GATE-DATA] dropped {dropped_range} bars outside [{VIX_MIN}, {VIX_MAX}] or non-finite")
    clean = closes[keep]

    if len(clean) < 2:
        raise GateFailure(f"only {len(clean)} bars survived range filter (need >=2)")

    # Adjacent day-over-day change filter: keep first bar, drop bars where |return| > threshold
    ret = np.abs(np.diff(clean)) / clean[:-1]
    ok  = np.concatenate([[True], ret <= MAX_DOD_CHANGE])
    dropped_dod = int((~ok).sum())
    if dropped_dod > 0:
        offenders = np.where(~ok)[0]
        first_few = ", ".join(f"{clean[i-1]:.2f}->{clean[i]:.2f}" for i in offenders[:3])
        print(f"[GATE-DATA] dropped {dropped_dod} bars with DoD change > {MAX_DOD_CHANGE*100:.0f}% ({first_few}...)")
    clean = clean[ok]

    if len(clean) < MIN_CLEAN_BARS:
        raise GateFailure(f"only {len(clean)} clean bars after filters, need >= {MIN_CLEAN_BARS}")

    print(f"[GATE-DATA] {len(clean)}/{orig_n} bars survived cleaning "
          f"(range=[{clean.min():.2f}, {clean.max():.2f}])")
    return clean


# ---- OU fit -----------------------------------------------------------------

def fit_log_ou(log_series: np.ndarray, dt: float = 1.0):
    """Closed-form MLE for OU on log(VIX). Returns (theta, mu, sigma). Raises GateFailure on degeneracy."""
    x = log_series[:-1]
    y = log_series[1:]
    n = len(x)
    if n < 20:
        raise GateFailure(f"need >=20 obs to fit OU, got {n}")

    Sx = float(x.sum()); Sy = float(y.sum())
    Sxx = float((x * x).sum())
    Sxy = float((x * y).sum())
    Syy = float((y * y).sum())

    denom = n * (Sxx - Sxy) - (Sx * Sx - Sx * Sy)
    if denom == 0:
        raise GateFailure("degenerate OU fit (mu denominator = 0)")
    mu = (Sy * Sxx - Sx * Sxy) / denom

    num = Sxy - mu * Sx - mu * Sy + n * mu * mu
    den = Sxx - 2 * mu * Sx + n * mu * mu
    if den <= 0:
        raise GateFailure(f"degenerate OU fit (theta denominator = {den})")
    ratio = num / den
    if not (0 < ratio < 1):
        raise GateFailure(f"no mean-reversion detected (ratio={ratio:.4f} not in (0,1))")
    theta = -math.log(ratio) / dt

    a = math.exp(-theta * dt)
    sig_sq_res = (Syy - 2*a*Sxy + a*a*Sxx
                  - 2*mu*(1-a)*(Sy - a*Sx)
                  + n*mu*mu*(1-a)**2) / n
    if (1 - a * a) <= 0:
        raise GateFailure("degenerate OU fit (a^2 >= 1)")
    sigma_sq = sig_sq_res * 2 * theta / (1 - a * a)
    sigma = math.sqrt(max(sigma_sq, 1e-8))
    return theta, mu, sigma


def sanitize_fit(theta: float, mu: float, sigma: float):
    """Raise GateFailure if the fit landed on impossible parameters."""
    if not all(math.isfinite(v) for v in (theta, mu, sigma)):
        raise GateFailure(f"non-finite fit: theta={theta}, mu={mu}, sigma={sigma}")
    halflife = math.log(2) / theta if theta > 0 else float("inf")
    if not (HALFLIFE_MIN_DAYS <= halflife <= HALFLIFE_MAX_DAYS):
        raise GateFailure(f"halflife {halflife:.2f}d outside [{HALFLIFE_MIN_DAYS}, {HALFLIFE_MAX_DAYS}]")
    mu_vix = math.exp(mu)
    if not (MU_VIX_MIN <= mu_vix <= MU_VIX_MAX):
        raise GateFailure(f"mu_vix {mu_vix:.2f} outside [{MU_VIX_MIN}, {MU_VIX_MAX}]")
    if not (SIGMA_MIN <= sigma <= SIGMA_MAX):
        raise GateFailure(f"sigma {sigma:.4f} outside [{SIGMA_MIN}, {SIGMA_MAX}]")


# ---- Monte Carlo simulation -------------------------------------------------

def simulate_paths(x0: float, theta: float, mu: float, sigma: float,
                   horizon_days: int, n_paths: int = 10000,
                   dt: float = 1.0, seed=None) -> np.ndarray:
    rng = np.random.default_rng(seed)
    log_paths = np.empty((n_paths, horizon_days + 1))
    log_paths[:, 0] = x0
    a = math.exp(-theta * dt)
    step_var = sigma * sigma * (1 - math.exp(-2 * theta * dt)) / (2 * theta) if theta > 0 else sigma * sigma * dt
    step_std = math.sqrt(step_var)
    for t in range(horizon_days):
        z = rng.standard_normal(n_paths)
        log_paths[:, t + 1] = log_paths[:, t] * a + mu * (1 - a) + step_std * z
    return np.exp(log_paths)


def compute_regime_probs(paths: np.ndarray,
                         thresholds=(15, 20, 25, 30, 40),
                         horizons=(1, 2, 5, 10, 30)) -> dict:
    _, T_plus_1 = paths.shape
    out = {}
    for h in horizons:
        if h >= T_plus_1:
            continue
        for thr in thresholds:
            out[f"p_below_{thr}_at_{h}d"]        = float((paths[:, h] < thr).mean())
            out[f"p_above_{thr}_at_{h}d"]        = float((paths[:, h] >= thr).mean())
            out[f"p_never_cross_{thr}_in_{h}d"]  = float((paths[:, 1:h+1] < thr).all(axis=1).mean())
    return out


# ---- Day-over-day probability stability check -------------------------------

def check_dod_probability_stability(new_probs: dict) -> None:
    """Refuse if any p_* moves > threshold from yesterday's forecast.
       Skipped if prior forecast is > PRIOR_FRESH_DAYS old (weekend/outage)."""
    if not FORECAST_FILE.exists():
        print("[GATE-DOD] no prior forecast; first run -- skipping DoD check")
        return
    try:
        prev = json.loads(FORECAST_FILE.read_text())
    except Exception as e:
        print(f"[GATE-DOD] prior forecast unreadable ({e}); skipping DoD check")
        return

    try:
        prev_ts = datetime.fromisoformat(prev.get("timestamp", ""))
        age_days = (datetime.now() - prev_ts).total_seconds() / 86400.0
    except Exception:
        age_days = 999.0
    if age_days > PRIOR_FRESH_DAYS:
        print(f"[GATE-DOD] prior forecast is {age_days:.1f}d old (> {PRIOR_FRESH_DAYS}d); skipping DoD check")
        return

    prev_probs = prev.get("probs", {})
    if not prev_probs:
        return

    violations = []
    for k, new_v in new_probs.items():
        if k in prev_probs:
            delta = abs(new_v - prev_probs[k])
            if delta > MAX_PROB_DOD_CHANGE:
                violations.append(f"{k}: {prev_probs[k]:.3f} -> {new_v:.3f} (delta={delta:.3f})")
    if violations:
        raise GateFailure(
            f"day-over-day probability change > {MAX_PROB_DOD_CHANGE}: "
            + "; ".join(violations[:5])
            + (f" (+{len(violations)-5} more)" if len(violations) > 5 else "")
        )


# ---- Error emission ---------------------------------------------------------

def emit_error(reason: str, context: dict = None) -> None:
    """Append a structured error record; do NOT overwrite forecast."""
    entry = {
        "timestamp": datetime.now().isoformat(),
        "reason": reason,
        "context": context or {},
    }
    try:
        with open(ERROR_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as e:
        print(f"[GATE-FAIL] could not write error file: {e}")
    print(f"[GATE-FAIL] {reason} -- forecast NOT written; previous forecast preserved")


# ---- Data loader ------------------------------------------------------------

def load_vix_history_via_ibkr(days: int = 250) -> np.ndarray:
    """Pull daily VIX closes from IBKR historical using a unique clientId."""
    from ib_conn import IB, Index
    ib = IB()
    ib.connect("127.0.0.1", 4002, clientId=9955, timeout=10)
    try:
        vix = Index("VIX", "CBOE", "USD")
        ib.qualifyContracts(vix)
        bars = ib.reqHistoricalData(
            vix, endDateTime="", durationStr=f"{days} D",
            barSizeSetting="1 day", whatToShow="TRADES",
            useRTH=True, formatDate=1,
        )
        return np.array([b.close for b in bars], dtype=float)
    finally:
        try: ib.disconnect()
        except Exception: pass


# ---- Main -------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--days",    type=int, default=250)
    ap.add_argument("--horizon", type=int, default=30)
    ap.add_argument("--paths",   type=int, default=10000)
    ap.add_argument("--seed",    type=int, default=None)
    ap.add_argument("--dry-run", action="store_true",
                    help="Fit + simulate + all gates but DO NOT WRITE the forecast file")
    args = ap.parse_args()

    try:
        print(f"[FORECAST] loading {args.days} days of VIX history...")
        raw_closes = load_vix_history_via_ibkr(args.days)
        print(f"[FORECAST] raw: {len(raw_closes)} bars")

        # Gate 1: data sanity
        closes = sanitize_vix_history(raw_closes)

        # Fit
        log_closes = np.log(closes)
        theta, mu, sigma = fit_log_ou(log_closes)
        halflife = math.log(2) / theta
        print(f"[FORECAST] fit: theta={theta:.4f} halflife={halflife:.2f}d "
              f"mu_log={mu:.4f} (~VIX {math.exp(mu):.2f}) sigma={sigma:.4f}")

        # Gate 2: fit sanity
        sanitize_fit(theta, mu, sigma)

        # Simulate
        x0 = float(log_closes[-1])
        current = float(closes[-1])
        print(f"[FORECAST] current VIX={current:.2f}, simulating {args.paths} x {args.horizon}d...")
        paths = simulate_paths(x0, theta, mu, sigma, args.horizon, args.paths, seed=args.seed)
        probs = compute_regime_probs(paths)

        # Gate 3: day-over-day probability stability
        check_dod_probability_stability(probs)

        # Build output
        fc = {
            "timestamp": datetime.now().isoformat(),
            "model": "log-OU",
            "current_vix": current,
            "fit_days": int(len(closes)),
            "raw_days": int(len(raw_closes)),
            "params": {
                "theta": float(theta),
                "halflife_days": float(halflife),
                "mu_log": float(mu),
                "mu_vix": float(math.exp(mu)),
                "sigma": float(sigma),
            },
            "horizon_days": int(args.horizon),
            "n_paths": int(args.paths),
            "expected_vix_by_horizon": {
                f"{h}d": float(paths[:, h].mean())
                for h in (1, 2, 5, 10, 30) if h < paths.shape[1]
            },
            "quantiles_at_horizon": {
                f"{h}d": {
                    "p05": float(np.quantile(paths[:, h], 0.05)),
                    "p25": float(np.quantile(paths[:, h], 0.25)),
                    "p50": float(np.quantile(paths[:, h], 0.50)),
                    "p75": float(np.quantile(paths[:, h], 0.75)),
                    "p95": float(np.quantile(paths[:, h], 0.95)),
                } for h in (5, 10, 30) if h < paths.shape[1]
            },
            "probs": probs,
            "gates_passed": ["data", "fit", "dod"],
            "caveats": [
                "no jump component - tail probs likely UNDERESTIMATED",
                "single-regime fit - no intl_regime conditioning yet",
                "log-OU MLE; refit each EOD from IBKR historical",
                "DIAGNOSTIC ONLY - no brain consumes this file yet",
            ],
        }

        # Gate 4: write only after all gates passed
        if args.dry_run:
            print("[FORECAST] --dry-run set; would write:")
            print(json.dumps(fc, indent=2))
            return 0

        FORECAST_FILE.write_text(json.dumps(fc, indent=2))
        print(f"[FORECAST] OK -- wrote {FORECAST_FILE}")
        return 0

    except GateFailure as gf:
        emit_error(str(gf), context={
            "argv": sys.argv[1:],
            "days_requested": args.days,
        })
        return 2

    except Exception as e:
        import traceback
        print(f"[FORECAST] INFRA ERROR: {e}")
        traceback.print_exc()
        emit_error(f"infra: {e.__class__.__name__}: {e}", context={"argv": sys.argv[1:]})
        return 1


if __name__ == "__main__":
    sys.exit(main())
