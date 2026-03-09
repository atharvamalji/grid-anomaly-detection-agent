"""Real EIA-930 MISO (2024-2025) benchmark:
  1. Baseline: repo's current AnomalyDetector (raw IsolationForest)
  2. 4-Week Median + Quantile GBR + Flatline Rule
  3. Day-Ahead Forecast Residual (D - DF) + Quantile GBR + Flatline Rule
"""
import numpy as np
import pandas as pd
from pathlib import Path
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from grid_agent.models.isolation_forest import AnomalyDetector

CSV_PATH = Path(__file__).resolve().parent / "data" / "raw" / "miso_hourly_2024_2025.csv"


def load_miso() -> pd.DataFrame:
    raw = pd.read_csv(CSV_PATH)
    raw["timestamp"] = pd.to_datetime(raw["period"], utc=True)
    raw["value"] = pd.to_numeric(raw["value"], errors="coerce")
    piv = raw.pivot_table(index="timestamp", columns="type", values="value", aggfunc="mean").sort_index()
    piv = piv.rename(columns={"D": "value", "DF": "forecast"}).reset_index()
    piv["region"] = "MISO"
    piv["value"] = piv["value"].interpolate().bfill().ffill()
    piv["forecast"] = piv["forecast"].interpolate().bfill().ffill()
    return piv


def add_features(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["hour_of_day"] = out["timestamp"].dt.hour
    out["day_of_week"] = out["timestamp"].dt.day_of_week
    out["rolling_mean_24h"] = out["value"].rolling(24, min_periods=1).mean()
    out["rolling_std_24h"] = out["value"].rolling(24, min_periods=1).std().fillna(0.0)
    out["deviation_from_last_week"] = (out["value"] - out["value"].shift(168)).fillna(0.0)
    lags = pd.concat([out["value"].shift(168 * k) for k in (1, 2, 3, 4)], axis=1)
    out["median_4w"] = lags.median(axis=1).bfill()
    out["residual_4w"] = out["value"] - out["median_4w"]
    out["residual_df"] = out["value"] - out["forecast"]
    out["rolling_std_3h"] = out["value"].rolling(3, min_periods=3).std().fillna(1.0)
    return out


def inject_faults(df: pd.DataFrame, rate: float = 0.02, seed: int = 7) -> tuple[pd.DataFrame, np.ndarray]:
    rng = np.random.default_rng(seed)
    out = df.copy()
    n = len(out)
    labels = np.zeros(n, dtype=int)
    chosen = rng.choice(np.arange(168 * 4, n - 6), size=int(n * rate), replace=False)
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


def eval_quantile(name: str, train_df, val_df, test_df, cols, target, flatline_mask, y_true, pct=99.7):
    q_lo = HistGradientBoostingRegressor(loss="quantile", quantile=0.01, max_depth=4, max_iter=150, random_state=42)
    q_hi = HistGradientBoostingRegressor(loss="quantile", quantile=0.99, max_depth=4, max_iter=150, random_state=42)
    q_lo.fit(train_df[cols], train_df[target])
    q_hi.fit(train_df[cols], train_df[target])

    v_lo, v_hi, v_r = q_lo.predict(val_df[cols]), q_hi.predict(val_df[cols]), val_df[target].to_numpy()
    margin = float(np.percentile(np.maximum(0.0, np.maximum(v_lo - v_r, v_r - v_hi)), pct))

    t_lo, t_hi, t_r = q_lo.predict(test_df[cols]), q_hi.predict(test_df[cols]), test_df[target].to_numpy()
    spread = np.maximum(t_lo - t_r, t_r - t_hi)
    pred = np.clip((spread > margin).astype(int) + flatline_mask, 0, 1)
    scores = np.maximum(0.0, spread) / (margin + 1e-6) + flatline_mask * 10.0
    report(name, y_true, pred, scores)


def main():
    raw = load_miso()
    # Train: Jan-Sep 2024 | Val: Oct-Dec 2024 | Test: Full 2025
    train_raw = raw.iloc[:6600].reset_index(drop=True)
    val_raw = raw.iloc[6600:8784].reset_index(drop=True)
    test_raw, y_true = inject_faults(raw.iloc[8784:].reset_index(drop=True), rate=0.02)

    train_df = add_features(train_raw)
    val_df = add_features(val_raw)
    test_df = add_features(test_raw)

    print(f"Real MISO data | Train: {len(train_df):,} | Val: {len(val_df):,} | Test: {len(test_df):,}")

    # Deterministic flatline mask
    fl = (test_df["rolling_std_3h"].to_numpy() < 1e-6).astype(int)
    flatline_mask = np.zeros_like(fl)
    for i in np.where(fl == 1)[0]:
        flatline_mask[max(0, i - 2) : i + 1] = 1

    # 1. Baseline
    base = AnomalyDetector(contamination=0.02, random_state=42)
    base.fit(train_df)
    res = base.predict(test_df)
    b_pred = np.array([int(r.is_anomaly) for r in res])
    b_scores = np.array([-s for s in base.model.decision_function(base._prepare(test_df))])
    report("1. Baseline (raw IsolationForest)", y_true, b_pred, b_scores)

    # 2. 4-week median + Quantile GBR + flatline
    eval_quantile(
        "2. 4-Week Median + Quantile GBR + Flatline",
        train_df, val_df, test_df,
        ["hour_of_day", "day_of_week", "median_4w"], "residual_4w",
        flatline_mask, y_true, pct=99.7,
    )

    # 3. Real EIA Day-Ahead Forecast Residual (D - DF) + Quantile GBR + flatline
    eval_quantile(
        "3. Day-Ahead Forecast (D-DF) + Quantile GBR + Flatline",
        train_df, val_df, test_df,
        ["hour_of_day", "day_of_week", "forecast"], "residual_df",
        flatline_mask, y_true, pct=99.7,
    )


if __name__ == "__main__":
    main()
