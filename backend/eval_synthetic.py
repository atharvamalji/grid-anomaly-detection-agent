"""Production-style benchmark:
  1. Baseline: repo's current AnomalyDetector (raw value + rolling_mean_24h)
  2. 4-Week Median + GBR Quantile Residual (P01..P99) + Deterministic Flatline Rule
"""
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from grid_agent.models.isolation_forest import AnomalyDetector


def make_base_series(n_hours: int = 8760, seed: int = 42) -> pd.DataFrame:
    """1 full year of realistic hourly MISO-scale load (MW)."""
    rng = np.random.default_rng(seed)
    ts = pd.date_range("2025-01-01", periods=n_hours, freq="h")
    hour = ts.hour.to_numpy()
    dow = ts.day_of_week.to_numpy()

    base = 70_000.0
    diurnal = 12_000.0 * np.sin((hour - 6) * 2 * np.pi / 24)
    weekend = np.where(dow >= 5, -5_000.0, 0.0)
    seasonal = 6_000.0 * np.cos(np.arange(n_hours) * 2 * np.pi / 8760)
    noise = rng.normal(0, 1_200.0, size=n_hours)
    value = base + diurnal + weekend + seasonal + noise
    return pd.DataFrame({"timestamp": ts, "region": "MISO", "value": value})


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["hour_of_day"] = out["timestamp"].dt.hour
    out["day_of_week"] = out["timestamp"].dt.day_of_week
    out["rolling_mean_24h"] = out["value"].rolling(24, min_periods=1).mean()
    out["rolling_std_24h"] = out["value"].rolling(24, min_periods=1).std().fillna(0.0)
    out["deviation_from_last_week"] = (out["value"] - out["value"].shift(168)).fillna(0.0)

    # 4-week same-hour median baseline (completely immune to single lag-echo spikes)
    lags = pd.concat([out["value"].shift(168 * k) for k in (1, 2, 3, 4)], axis=1)
    out["median_4w"] = lags.median(axis=1).bfill()
    out["residual_4w"] = out["value"] - out["median_4w"]
    out["rolling_std_3h"] = out["value"].rolling(3, min_periods=3).std().fillna(1.0)
    return out


def inject_faults(df: pd.DataFrame, rate: float = 0.02, seed: int = 7) -> tuple[pd.DataFrame, np.ndarray]:
    rng = np.random.default_rng(seed)
    out = df.copy()
    n = len(out)
    labels = np.zeros(n, dtype=int)

    n_faults = int(n * rate)
    chosen = rng.choice(np.arange(168 * 4, n - 6), size=n_faults, replace=False)
    for idx in chosen:
        kind = rng.choice(["spike", "drop", "flatline"])
        if kind == "spike":
            out.iloc[idx, out.columns.get_loc("value")] *= rng.uniform(1.22, 1.40)
            labels[idx] = 1
        elif kind == "drop":
            out.iloc[idx, out.columns.get_loc("value")] *= rng.uniform(0.60, 0.78)
            labels[idx] = 1
        else:
            out.iloc[idx : idx + 3, out.columns.get_loc("value")] = out.iloc[idx, out.columns.get_loc("value")]
            labels[idx : idx + 3] = 1
    return out, labels


def report(name: str, y_true: np.ndarray, y_pred: np.ndarray, scores: np.ndarray):
    print(f"\n=== {name} ===")
    print(f"Flagged:   {y_pred.sum()} ({y_pred.mean()*100:.2f}%) | True: {y_true.sum()} ({y_true.mean()*100:.2f}%)")
    print(f"Precision: {precision_score(y_true, y_pred):.3f}")
    print(f"Recall:    {recall_score(y_true, y_pred):.3f}")
    print(f"F1 Score:  {f1_score(y_true, y_pred):.3f}")
    print(f"ROC-AUC:   {roc_auc_score(y_true, scores):.3f}")
    print(f"PR-AUC:    {average_precision_score(y_true, scores):.3f}")


def main():
    raw = make_base_series(n_hours=8760)  # 1 full year
    train_end = int(len(raw) * 0.55)
    val_end = int(len(raw) * 0.75)

    train_raw = raw.iloc[:train_end].reset_index(drop=True)
    val_raw = raw.iloc[train_end:val_end].reset_index(drop=True)
    test_raw, y_true = inject_faults(raw.iloc[val_end:].reset_index(drop=True), rate=0.02)

    train_df = add_features(train_raw)
    val_df = add_features(val_raw)
    test_df = add_features(test_raw)

    # 1. Baseline (current repo AnomalyDetector)
    base = AnomalyDetector(contamination=0.02, random_state=42)
    base.fit(train_df)
    base_res = base.predict(test_df)
    base_pred = np.array([int(r.is_anomaly) for r in base_res])
    base_scores = np.array([-s for s in base.model.decision_function(base._prepare(test_df))])
    report("1. Baseline (raw IsolationForest)", y_true, base_pred, base_scores)

    # 2. 4-week median + GBR Quantile Residual (predict residual_4w = 0 +/- band)
    q_cols = ["hour_of_day", "day_of_week", "median_4w"]
    q_low = HistGradientBoostingRegressor(loss="quantile", quantile=0.01, max_depth=4, max_iter=150, random_state=42)
    q_high = HistGradientBoostingRegressor(loss="quantile", quantile=0.99, max_depth=4, max_iter=150, random_state=42)
    q_low.fit(train_df[q_cols], train_df["residual_4w"])
    q_high.fit(train_df[q_cols], train_df["residual_4w"])

    # Calibrate margin on clean held-out validation split (targets ~0.3% FPR)
    val_lo = q_low.predict(val_df[q_cols])
    val_hi = q_high.predict(val_df[q_cols])
    val_r = val_df["residual_4w"].to_numpy()
    val_spread = np.maximum(val_lo - val_r, val_r - val_hi)
    margin = float(np.percentile(np.maximum(0.0, val_spread), 99.7))

    te_lo = q_low.predict(test_df[q_cols])
    te_hi = q_high.predict(test_df[q_cols])
    te_r = test_df["residual_4w"].to_numpy()
    te_spread = np.maximum(te_lo - te_r, te_r - te_hi)
    resid_flag = (te_spread > margin).astype(int)

    # Deterministic flatline rule: 3 identical consecutive readings
    flatline_hit = (test_df["rolling_std_3h"].to_numpy() < 1e-6).astype(int)
    flatline_mask = np.zeros_like(flatline_hit)
    for i in np.where(flatline_hit == 1)[0]:
        flatline_mask[max(0, i - 2) : i + 1] = 1

    pred = np.clip(resid_flag + flatline_mask, 0, 1)
    scores = np.maximum(0.0, te_spread) / (margin + 1e-6) + flatline_mask * 10.0
    report("2. 4-Week Median + Quantile GBR + Flatline Rule", y_true, pred, scores)


if __name__ == "__main__":
    main()
