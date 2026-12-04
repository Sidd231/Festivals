"""
Discrete-Event Inventory Replenishment & Cost Simulation
--------------------------------------------------------
Addresses Reviewer 1 (Comment 5) & Reviewer 2 (Comment 5):
Simulates daily inventory replenishment across all 500 (store, item) SKUs over
the 2017 holdout horizon (365 days) comparing:
  (a) Naive Historical Moving Average (causal 7-day trailing average)
  (b) XGBoost without festival features
  (c) Tuned Culturally-Aware XGBoost

Equations & Normalized Cost Parameters:
  c_h = 1.0, c_o = 15.0, c_s = 8.0, L = 1, Q_min = 5, m = 5, C_max = 250
  SS_{s,i,t}    = 1.65 * sigma_d * sqrt(L)
  Q_raw_{s,i,t} = max(0, sum_{tau=t}^{t+L-1} y_hat_{s,i,tau} + SS_{s,i,t} - I_{s,i,t})
  Q_{s,i,t}     = min(C_max - I_{s,i,t}, ceil(max(Q_raw_{s,i,t}, Q_min) / m) * m) * I(Q_raw_{s,i,t} > 0)
"""

import numpy as np
import pandas as pd


def compute_naive_moving_average_2017(full_df, window=7):
    """
    Compute causal trailing moving average predictions for 2017 strictly from
    past sales (shifted by 1 day per (store, item) so zero 2017 leakage occurs).
    """
    ordered = full_df.sort_values(["store", "item", "date"]).copy()
    ordered["ma_pred"] = (
        ordered.groupby(["store", "item"])["sales"]
        .transform(lambda s: s.shift(1).rolling(window=window, min_periods=1).mean())
    )
    ma_2017 = ordered.loc[ordered["year"] == 2017].sort_values(["date", "store", "item"])
    return ma_2017["ma_pred"].to_numpy(dtype=np.float64)


def simulate_inventory_policy(
    dates_sorted_test_df,
    y_pred,
    pre_2017_df,
    c_h=1.0,
    c_o=15.0,
    c_s=8.0,
    lead_time=1,
    q_min=5.0,
    pack_multiple=5.0,
    c_max=250.0,
    z_service=1.65,
):
    """
    Run vectorized discrete-event daily inventory simulation across all
    (store, item) pairs on the chronologically sorted 2017 holdout test set.
    """
    # Historical demand std and mean per (store, item) computed strictly pre-2017
    hist_stats = (
        pre_2017_df.groupby(["store", "item"])["sales"]
        .agg(["std", "mean"])
        .rename(columns={"std": "sigma_d", "mean": "hist_mean"})
    )

    test_keys = dates_sorted_test_df[["date", "store", "item", "sales", "impact_scale"]].copy()
    test_keys["pred"] = np.maximum(0.0, np.asarray(y_pred, dtype=np.float64))

    unique_dates = np.sort(test_keys["date"].unique())
    sku_index = hist_stats.index
    n_days = len(unique_dates)
    n_skus = len(sku_index)

    # Reshape into (n_days, n_skus) matrices ordered by (date, store, item)
    ordered = test_keys.sort_values(["date", "store", "item"])
    actual_mat = ordered["sales"].to_numpy(dtype=np.float64).reshape(n_days, n_skus)
    pred_mat = ordered["pred"].to_numpy(dtype=np.float64).reshape(n_days, n_skus)
    fest_mask_mat = (ordered["impact_scale"].to_numpy(dtype=np.float64) > 0).reshape(n_days, n_skus)

    # Align SKU stats with sorted (store, item) order
    sku_ordered = ordered[["store", "item"]].iloc[:n_skus].set_index(["store", "item"]).index
    stats_aligned = hist_stats.loc[sku_ordered]
    sigma_d = stats_aligned["sigma_d"].to_numpy(dtype=np.float64)
    hist_mean = stats_aligned["hist_mean"].to_numpy(dtype=np.float64)

    safety_stock = z_service * sigma_d * np.sqrt(lead_time)
    inventory = np.clip(hist_mean + safety_stock, 0.0, c_max).copy()

    total_holding_cost = 0.0
    total_ordering_cost = 0.0
    total_stockout_cost = 0.0
    total_stockout_vol = 0.0
    fest_stockout_vol = 0.0
    zero_stockout_cycles = 0

    for t in range(n_days):
        t_end = min(n_days, t + lead_time)
        horizon_forecast = pred_mat[t:t_end].sum(axis=0)
        if t + lead_time > n_days:
            # Pad boundary horizon with last available forecast if L > remaining days
            horizon_forecast += pred_mat[-1] * (t + lead_time - n_days)

        q_raw = np.maximum(0.0, horizon_forecast + safety_stock - inventory)
        trigger = q_raw > 0.0

        q_rounded = np.ceil(np.maximum(q_raw, q_min) / pack_multiple) * pack_multiple
        q_order = np.where(trigger, np.minimum(np.maximum(0.0, c_max - inventory), q_rounded), 0.0)

        avail_inventory = inventory + q_order
        demand = actual_mat[t]

        stockout = np.maximum(0.0, demand - avail_inventory)
        ending_inventory = np.maximum(0.0, avail_inventory - demand)

        total_holding_cost += float(np.sum(c_h * ending_inventory))
        total_ordering_cost += float(np.sum(c_o * (q_order > 0.0)))
        total_stockout_cost += float(np.sum(c_s * stockout))

        total_stockout_vol += float(np.sum(stockout))
        fest_stockout_vol += float(np.sum(stockout[fest_mask_mat[t]]))
        zero_stockout_cycles += int(np.sum(stockout == 0.0))

        inventory = ending_inventory

    total_cost = total_holding_cost + total_ordering_cost + total_stockout_cost
    total_cycles = n_days * n_skus
    cycle_service_level = 100.0 * zero_stockout_cycles / total_cycles
    total_demand = float(np.sum(actual_mat))
    fill_rate = 100.0 * (1.0 - total_stockout_vol / total_demand)

    return {
        "total_cost": total_cost,
        "holding_cost": total_holding_cost,
        "ordering_cost": total_ordering_cost,
        "stockout_cost": total_stockout_cost,
        "total_stockout_vol": total_stockout_vol,
        "fest_stockout_vol": fest_stockout_vol,
        "cycle_service_level_pct": cycle_service_level,
        "fill_rate_pct": fill_rate,
    }


def run_inventory_comparison(full_df, test_df, preds_dict):
    """
    Compare Naive Historical Moving Average, XGBoost without festival features,
    and Tuned Culturally-Aware XGBoost on the 2017 discrete-event simulation.
    """
    pre_2017_df = full_df.loc[full_df["year"] < 2017]
    results = []

    for model_name, y_pred in preds_dict.items():
        metrics = simulate_inventory_policy(test_df, y_pred, pre_2017_df)
        metrics["model"] = model_name
        results.append(metrics)

    res_df = pd.DataFrame(results)
    baseline_tc = float(res_df.loc[0, "total_cost"])
    baseline_fest_so = float(res_df.loc[0, "fest_stockout_vol"])

    res_df["tc_reduction_vs_ma_pct"] = 100.0 * (baseline_tc - res_df["total_cost"]) / baseline_tc
    res_df["fest_stockout_reduction_vs_ma_pct"] = (
        100.0 * (baseline_fest_so - res_df["fest_stockout_vol"]) / baseline_fest_so
        if baseline_fest_so > 0
        else 0.0
    )

    if len(res_df) >= 3:
        nofest_tc = float(res_df.loc[1, "total_cost"])
        nofest_fest_so = float(res_df.loc[1, "fest_stockout_vol"])
        res_df["tc_reduction_vs_nofest_pct"] = 100.0 * (nofest_tc - res_df["total_cost"]) / nofest_tc
        res_df["fest_stockout_reduction_vs_nofest_pct"] = (
            100.0 * (nofest_fest_so - res_df["fest_stockout_vol"]) / nofest_fest_so
            if nofest_fest_so > 0
            else 0.0
        )

    cols = [
        "model",
        "total_cost",
        "holding_cost",
        "ordering_cost",
        "stockout_cost",
        "tc_reduction_vs_ma_pct",
        "fest_stockout_vol",
        "fest_stockout_reduction_vs_ma_pct",
        "cycle_service_level_pct",
        "fill_rate_pct",
    ]
    if "tc_reduction_vs_nofest_pct" in res_df.columns:
        cols.extend(["tc_reduction_vs_nofest_pct", "fest_stockout_reduction_vs_nofest_pct"])

    return res_df[cols]
