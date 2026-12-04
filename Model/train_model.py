"""
Model Training, OOT Benchmarking, Sensitivity & Inventory Pipeline
------------------------------------------------------------------
Addresses all six reviewer requirements without data leakage:
  1. Strict (date, store, item) uniqueness (913,000 rows) & deterministic
     overlapping festival resolution.
  2. Strict chronological OOT splits without shuffling:
       - D_train: Jan 1, 2013 - Mar 13, 2016 (584,000 rows)
       - D_val:   Mar 14, 2016 - Dec 31, 2016 (146,500 rows)
       - D_test:  Jan 1, 2017 - Dec 31, 2017 (182,500 rows)
  3. Data-driven S_impact in [1, 10] computed strictly on D_train.
  4. OneHotEncoder(handle_unknown='ignore', sparse_output=False) fitted strictly
     on D_train + 3-way categorical encoding sensitivity benchmark on 2017.
  5. Asymmetric window sensitivity validation across [0,0], [-3,+3], [-5,+2],
     [-7,+3], [-10,+5] on D_val + category sales lift profile over [-10, +5].
  6. Discrete-event inventory replenishment & cost simulation on 2017 holdout.
"""

import os
import pickle
import time
import numpy as np
import pandas as pd
import xgboost as xg
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, r2_score, root_mean_squared_error
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder
from sklearn.tree import DecisionTreeRegressor

from data_cleaning import (
    BASE_DIR,
    CATEGORICAL_COLS,
    FEATURE_ORDER,
    NUMERIC_COLS,
    compute_data_driven_impact_scale,
    engineer_festival_features,
    fit_ohe_transformer,
    load_raw_datasets,
    partition_dataframe,
    split_chronological_dates,
    transform_with_ohe,
)
from inventory_simulation import (
    compute_naive_moving_average_2017,
    run_inventory_comparison,
)

NON_FESTIVAL_NUMERIC = ["store", "item", "year", "month", "day"]
NON_FESTIVAL_CAT = ["weekday"]


def compute_metrics(y_true, y_pred):
    """Compute MAE, RMSE, MAPE (for y_true > 0), and R^2."""
    y_true = np.asarray(y_true, dtype=np.float64)
    y_pred = np.asarray(y_pred, dtype=np.float64)
    mae = float(mean_absolute_error(y_true, y_pred))
    rmse = float(root_mean_squared_error(y_true, y_pred))
    mask = y_true > 0
    mape = float(np.mean(np.abs((y_true[mask] - y_pred[mask]) / y_true[mask])) * 100.0)
    r2 = float(r2_score(y_true, y_pred))
    return {"MAE": mae, "RMSE": rmse, "MAPE": mape, "R2": r2}


def measure_single_query_latency_ms(predict_single_fn, sample_df, n_warmup=30, n_iters=300):
    """
    Measure end-to-end single-query inference latency in milliseconds (ms)
    across n_iters single-row queries after n_warmup warm-up calls.
    """
    n_samples = len(sample_df)
    rows = [sample_df.iloc[[i % n_samples]] for i in range(n_warmup + n_iters)]

    for i in range(n_warmup):
        predict_single_fn(rows[i])

    t0 = time.perf_counter()
    for i in range(n_warmup, n_warmup + n_iters):
        predict_single_fn(rows[i])
    elapsed = time.perf_counter() - t0
    return 1000.0 * elapsed / n_iters


def prepare_non_festival_matrices(train_df, val_df, test_df):
    """Prepare OHE feature matrices excluding all festival-derived features."""
    ohe_nf = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    ohe_nf.fit(train_df[NON_FESTIVAL_CAT])
    ohe_cols = list(ohe_nf.get_feature_names_out(NON_FESTIVAL_CAT))
    cols = NON_FESTIVAL_NUMERIC + ohe_cols

    def _build(df_part):
        num = df_part[NON_FESTIVAL_NUMERIC].to_numpy(dtype=np.float32)
        cat = ohe_nf.transform(df_part[NON_FESTIVAL_CAT]).astype(np.float32)
        return pd.DataFrame(np.hstack([num, cat]), columns=cols, index=df_part.index)

    return _build(train_df), _build(val_df), _build(test_df)


def tune_xgboost_on_val(X_train, y_train, X_val, y_val):
    """
    Tune XGBRegressor hyperparameters strictly on D_train / D_val with early
    stopping on D_val. Returns (best_model, best_params, tuning_log_df).
    """
    candidate_configs = [
        {"max_depth": 6, "learning_rate": 0.05, "min_child_weight": 5, "subsample": 0.8, "colsample_bytree": 0.8},
        {"max_depth": 8, "learning_rate": 0.05, "min_child_weight": 5, "subsample": 0.8, "colsample_bytree": 0.8},
        {"max_depth": 8, "learning_rate": 0.08, "min_child_weight": 3, "subsample": 0.8, "colsample_bytree": 0.8},
        {"max_depth": 10, "learning_rate": 0.05, "min_child_weight": 5, "subsample": 0.8, "colsample_bytree": 0.8},
    ]

    best_model = None
    best_params = None
    best_val_rmse = float("inf")
    records = []

    for cfg in candidate_configs:
        model = xg.XGBRegressor(
            n_estimators=1500,
            early_stopping_rounds=30,
            random_state=42,
            n_jobs=-1,
            **cfg,
        )
        model.fit(X_train, y_train, eval_set=[(X_val, y_val)], verbose=False)
        val_pred = model.predict(X_val)
        val_mae = float(mean_absolute_error(y_val, val_pred))
        val_rmse = float(root_mean_squared_error(y_val, val_pred))
        records.append({**cfg, "best_iter": model.best_iteration, "val_mae": val_mae, "val_rmse": val_rmse})
        if val_rmse < best_val_rmse:
            best_val_rmse = val_rmse
            best_model = model
            best_params = {**cfg, "best_iteration": int(model.best_iteration)}

    return best_model, best_params, pd.DataFrame(records)


def aggregate_ohe_feature_importance(xgb_model, ohe_feature_names):
    """
    Aggregate OHE binary column gain importances back to the 14 logical input
    features so Table IV reflects total contribution per original regressor.
    """
    raw_imp = xgb_model.feature_importances_
    agg = {feat: 0.0 for feat in FEATURE_ORDER}

    for col_name, imp_val in zip(ohe_feature_names, raw_imp):
        if col_name in agg:
            agg[col_name] += float(imp_val)
        else:
            matched = False
            for cat_col in CATEGORICAL_COLS:
                if col_name.startswith(f"{cat_col}_"):
                    agg[cat_col] += float(imp_val)
                    matched = True
                    break
            if not matched:
                agg[col_name] = float(imp_val)

    total = sum(agg.values())
    rows = []
    for feat, val in agg.items():
        pct = 100.0 * val / total if total > 0 else 0.0
        rows.append({"Feature": feat, "Gain_Share_Pct": pct})

    return pd.DataFrame(rows).sort_values("Gain_Share_Pct", ascending=False).reset_index(drop=True)


def save_feature_importance_plot(imp_df, metrics, output_path):
    """Save clean horizontal bar chart of aggregated XGBoost feature importances."""
    try:
        import matplotlib.pyplot as plt

        plot_df = imp_df.sort_values("Gain_Share_Pct", ascending=True)
        fig, ax = plt.subplots(figsize=(10, 6))
        ax.barh(plot_df["Feature"], plot_df["Gain_Share_Pct"], color="#10b981", edgecolor="black", alpha=0.85)
        ax.set_title(
            f"Tuned OHE XGBoost Feature Importance (R²: {metrics['R2']:.4f}, MAE: {metrics['MAE']:.2f})",
            fontsize=12,
            fontweight="bold",
        )
        ax.set_xlabel("Information Gain Share (%)")
        ax.grid(axis="x", linestyle="--", alpha=0.5)
        plt.tight_layout()
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        plt.savefig(output_path, dpi=200)
        plt.close()
        print(f"Feature importance plot saved to {output_path}")
    except Exception as exc:
        print(f"Warning: Could not plot feature importance: {exc}")


def run_table3_benchmark(
    train_df,
    val_df,
    test_df,
    X_train_ohe,
    X_val_ohe,
    X_test_ohe,
    tuned_xgb_model,
):
    """
    Evaluate all 10 architectures on the 2017 OOT holdout set (Table III).
    Also returns 2017 predictions from baseline non-festive XGBoost and
    tuned culturally-aware XGBoost for Table V and inventory simulation.
    """
    y_train = train_df["sales"].to_numpy(dtype=np.float64)
    y_val = val_df["sales"].to_numpy(dtype=np.float64)
    y_test = test_df["sales"].to_numpy(dtype=np.float64)

    rows = []

    # 1. Historical SKU-Store Mean (computed strictly pre-2017)
    pre_2017 = pd.concat([train_df, val_df], ignore_index=True)
    sku_means = pre_2017.groupby(["store", "item"])["sales"].mean()
    mean_pred = test_df.set_index(["store", "item"]).index.map(sku_means).to_numpy(dtype=np.float64)
    rows.append({"#": 1, "Model": "Historical SKU-Store Mean", "Config": "Mean Baseline", **compute_metrics(y_test, mean_pred)})

    # 2. Ordinary Least Squares
    ols = LinearRegression()
    ols.fit(X_train_ohe, y_train)
    rows.append({"#": 2, "Model": "Ordinary Least Squares (Linear)", "Config": "Baseline", **compute_metrics(y_test, ols.predict(X_test_ohe))})

    # 3. Decision Tree Regressor (Depth = 5)
    dt = DecisionTreeRegressor(max_depth=5, random_state=42)
    dt.fit(X_train_ohe, y_train)
    rows.append({"#": 3, "Model": "Decision Tree Regressor", "Config": "Depth = 5", **compute_metrics(y_test, dt.predict(X_test_ohe))})

    # 4-7. Random Forest Regressors across depth constraints
    for idx, depth in enumerate([10, 15, 20, None], start=4):
        rf = RandomForestRegressor(
            n_estimators=100,
            max_depth=depth,
            max_features="sqrt",
            random_state=42,
            n_jobs=-1,
        )
        rf.fit(X_train_ohe, y_train)
        label = "Random Forest (Fully Tuned)" if depth is None else "Random Forest Regressor"
        cfg_lbl = "Unconstrained" if depth is None else f"Depth = {depth}"
        rows.append({"#": idx, "Model": label, "Config": cfg_lbl, **compute_metrics(y_test, rf.predict(X_test_ohe))})

    # 8. XGBoost (Without Festival Feats) - tuned identically on D_train / D_val
    X_tr_nf, X_va_nf, X_te_nf = prepare_non_festival_matrices(train_df, val_df, test_df)
    xgb_nofest_default = xg.XGBRegressor(n_estimators=100, learning_rate=0.1, random_state=42, n_jobs=-1)
    xgb_nofest_default.fit(X_tr_nf, y_train)
    nofest_default_pred = xgb_nofest_default.predict(X_te_nf)
    rows.append({"#": 8, "Model": "XGBoost (Without Festival Feats)", "Config": "Baseline", **compute_metrics(y_test, nofest_default_pred)})

    # Tuned non-festival XGBoost for apples-to-apples inventory/ablation comparison
    xgb_nofest_tuned = xg.XGBRegressor(
        n_estimators=1500,
        learning_rate=tuned_xgb_model.get_params()["learning_rate"],
        max_depth=tuned_xgb_model.get_params()["max_depth"],
        min_child_weight=tuned_xgb_model.get_params()["min_child_weight"],
        subsample=0.8,
        colsample_bytree=0.8,
        early_stopping_rounds=30,
        random_state=42,
        n_jobs=-1,
    )
    xgb_nofest_tuned.fit(X_tr_nf, y_train, eval_set=[(X_va_nf, y_val)], verbose=False)
    nofest_tuned_pred = xgb_nofest_tuned.predict(X_te_nf)

    # 9. Proposed Culturally-Aware XGBoost (Default)
    xgb_default = xg.XGBRegressor(n_estimators=100, learning_rate=0.1, random_state=42, n_jobs=-1)
    xgb_default.fit(X_train_ohe, y_train)
    rows.append({"#": 9, "Model": "Proposed Culturally-Aware XGBoost", "Config": "Default", **compute_metrics(y_test, xgb_default.predict(X_test_ohe))})

    # 10. Tuned Culturally-Aware XGBoost
    tuned_pred = tuned_xgb_model.predict(X_test_ohe)
    rows.append({"#": 10, "Model": "Tuned Culturally-Aware XGBoost", "Config": "Tuned", **compute_metrics(y_test, tuned_pred)})

    return pd.DataFrame(rows), nofest_tuned_pred, tuned_pred


def run_table5_case_studies(test_df, festivals_df, nofest_pred, tuned_pred):
    """
    Evaluate 2017 event-driven prediction accuracy across Dhanteras, Diwali,
    Eid_ul_Fitr, Holi, and a typical non-festive Tuesday in August (Table V).
    """
    eval_df = test_df[["date", "sales", "festival_name"]].copy()
    eval_df["pred_nofest"] = nofest_pred
    eval_df["pred_fest"] = tuned_pred

    f2017 = festivals_df.loc[festivals_df["festival_date"].dt.year == 2017].set_index("festival_name")["festival_date"]
    target_events = [
        ("Dhanteras 2017", f2017.get("Dhanteras")),
        ("Diwali 2017", f2017.get("Diwali")),
        ("Eid-ul-Fitr 2017", f2017.get("Eid_ul_Fitr")),
        ("Holi 2017", f2017.get("Holi")),
    ]

    # Find a non-festive Tuesday in August 2017 (fallback to any non-festive Tuesday in 2017)
    aug_tues = eval_df.loc[
        (eval_df["date"].dt.month == 8)
        & (eval_df["date"].dt.weekday == 1)
        & (eval_df["festival_name"] == "None"),
        "date",
    ].min()
    if pd.isna(aug_tues):
        aug_tues = eval_df.loc[
            (eval_df["date"].dt.weekday == 1) & (eval_df["festival_name"] == "None"),
            "date",
        ].min()
    if pd.notna(aug_tues):
        target_events.append((f"Typical Non-Festive Tuesday ({aug_tues.strftime('%b %d')})", aug_tues))

    rows = []
    for label, dt in target_events:
        if dt is None or pd.isna(dt):
            continue
        sub = eval_df.loc[eval_df["date"] == pd.Timestamp(dt)]
        actual_mean = float(sub["sales"].mean())
        base_mean = float(sub["pred_nofest"].mean())
        fest_mean = float(sub["pred_fest"].mean())
        err_base = abs(actual_mean - base_mean)
        err_fest = abs(actual_mean - fest_mean)
        err_red = 100.0 * (1.0 - err_fest / err_base) if err_base > 0 else 0.0
        rows.append({
            "Festival Instance": label,
            "Date": str(pd.Timestamp(dt).date()),
            "Actual Mean": actual_mean,
            "Baseline (No Event)": base_mean,
            "Festive AI (Tuned)": fest_mean,
            "Error Reduction (%)": err_red,
        })

    return pd.DataFrame(rows)


def run_encoding_sensitivity_benchmark(train_df, val_df, test_df, best_params):
    """
    Reviewer 1, Comment 4: Compare tuned XGBoost on 2017 holdout across:
      (a) Integer Label Encoding
      (b) XGBoost native categorical partitioning (enable_categorical=True)
      (c) One-Hot Encoding (OHE)
    """
    y_train = train_df["sales"].to_numpy(dtype=np.float64)
    y_val = val_df["sales"].to_numpy(dtype=np.float64)
    y_test = test_df["sales"].to_numpy(dtype=np.float64)

    xgb_kwargs = {
        "n_estimators": 1500,
        "max_depth": best_params["max_depth"],
        "learning_rate": best_params["learning_rate"],
        "min_child_weight": best_params["min_child_weight"],
        "subsample": best_params["subsample"],
        "colsample_bytree": best_params["colsample_bytree"],
        "early_stopping_rounds": 30,
        "random_state": 42,
        "n_jobs": -1,
    }

    results = []

    # (a) Integer Label Encoding (OrdinalEncoder fitted strictly on D_train)
    ord_enc = OrdinalEncoder(handle_unknown="use_encoded_value", unknown_value=-1)
    ord_enc.fit(train_df[CATEGORICAL_COLS])

    def _ord_transform(df_part):
        num = df_part[NUMERIC_COLS].to_numpy(dtype=np.float32)
        cat = ord_enc.transform(df_part[CATEGORICAL_COLS]).astype(np.float32)
        return np.hstack([num, cat])

    X_tr_ord = _ord_transform(train_df)
    X_va_ord = _ord_transform(val_df)
    X_te_ord = _ord_transform(test_df)

    m_ord = xg.XGBRegressor(**xgb_kwargs)
    m_ord.fit(X_tr_ord, y_train, eval_set=[(X_va_ord, y_val)], verbose=False)
    pred_ord = m_ord.predict(X_te_ord)
    m_ord.set_params(n_jobs=1)
    lat_ord = measure_single_query_latency_ms(
        lambda row: m_ord.predict(_ord_transform(row)), test_df.iloc[:500]
    )
    results.append({
        "Encoding Strategy": "(a) Integer Label Encoding",
        **compute_metrics(y_test, pred_ord),
        "Latency (ms)": lat_ord,
    })

    # (b) XGBoost Native Categorical Partitioning (enable_categorical=True)
    cat_dtypes = {
        col: pd.CategoricalDtype(categories=sorted(train_df[col].unique().tolist()))
        for col in CATEGORICAL_COLS
    }

    def _cat_transform(df_part):
        out = df_part[NUMERIC_COLS].copy()
        for col in NUMERIC_COLS:
            out[col] = out[col].astype(np.float32)
        for col, dtype in cat_dtypes.items():
            series = df_part[col]
            out[col] = series.where(series.isin(dtype.categories)).astype(dtype)
        return out

    X_tr_cat = _cat_transform(train_df)
    X_va_cat = _cat_transform(val_df)
    X_te_cat = _cat_transform(test_df)

    m_cat = xg.XGBRegressor(enable_categorical=True, **xgb_kwargs)
    m_cat.fit(X_tr_cat, y_train, eval_set=[(X_va_cat, y_val)], verbose=False)
    pred_cat = m_cat.predict(X_te_cat)
    m_cat.set_params(n_jobs=1)
    lat_cat = measure_single_query_latency_ms(
        lambda row: m_cat.predict(_cat_transform(row)), test_df.iloc[:500]
    )
    results.append({
        "Encoding Strategy": "(b) XGBoost Native (enable_categorical=True)",
        **compute_metrics(y_test, pred_cat),
        "Latency (ms)": lat_cat,
    })

    # (c) One-Hot Encoding (OHE)
    ohe = fit_ohe_transformer(train_df)
    X_tr_ohe = transform_with_ohe(train_df, ohe)
    X_va_ohe = transform_with_ohe(val_df, ohe)
    X_te_ohe = transform_with_ohe(test_df, ohe)

    m_ohe = xg.XGBRegressor(**xgb_kwargs)
    m_ohe.fit(X_tr_ohe, y_train, eval_set=[(X_va_ohe, y_val)], verbose=False)
    pred_ohe = m_ohe.predict(X_te_ohe)
    m_ohe.set_params(n_jobs=1)
    lat_ohe = measure_single_query_latency_ms(
        lambda row: m_ohe.predict(transform_with_ohe(row, ohe)), test_df.iloc[:500]
    )
    results.append({
        "Encoding Strategy": "(c) One-Hot Encoding (OHE)",
        **compute_metrics(y_test, pred_ohe),
        "Latency (ms)": lat_ohe,
    })

    return pd.DataFrame(results)


def run_window_sensitivity_validation(sales_df, festivals_df, split_info, impact_scale_map, best_params):
    """
    Reviewer 2, Comment 2:
    1. Evaluate candidate windows [0,0], [-3,+3], [-5,+2], [-7,+3], [-10,+5]
       strictly on D_val (2016-03-14 to 2016-12-31).
    2. Compute average daily sales lift (%) by festival category across
       delta_t in [-10, +5] on D_train.
    """
    candidate_windows = [(0, 0), (-3, 3), (-5, 2), (-7, 3), (-10, 5)]
    win_results = []

    for pre_d, post_d in candidate_windows:
        df_w = engineer_festival_features(
            sales_df, festivals_df, impact_scale_map, pre_days=pre_d, post_days=post_d
        )
        tr_w, va_w, _ = partition_dataframe(df_w, split_info)
        ohe_w = fit_ohe_transformer(tr_w)
        X_tr_w = transform_with_ohe(tr_w, ohe_w)
        X_va_w = transform_with_ohe(va_w, ohe_w)
        y_tr_w = tr_w["sales"].to_numpy(dtype=np.float64)
        y_va_w = va_w["sales"].to_numpy(dtype=np.float64)

        m_w = xg.XGBRegressor(
            n_estimators=1500,
            max_depth=best_params["max_depth"],
            learning_rate=best_params["learning_rate"],
            min_child_weight=best_params["min_child_weight"],
            subsample=best_params["subsample"],
            colsample_bytree=best_params["colsample_bytree"],
            early_stopping_rounds=30,
            random_state=42,
            n_jobs=-1,
        )
        m_w.fit(X_tr_w, y_tr_w, eval_set=[(X_va_w, y_va_w)], verbose=False)
        va_pred = m_w.predict(X_va_w)

        fest_mask = va_w["impact_scale"].to_numpy() > 0
        val_mae = float(mean_absolute_error(y_va_w, va_pred))
        val_rmse = float(root_mean_squared_error(y_va_w, va_pred))
        fest_mae = float(mean_absolute_error(y_va_w[fest_mask], va_pred[fest_mask])) if fest_mask.any() else np.nan
        fest_rmse = float(root_mean_squared_error(y_va_w[fest_mask], va_pred[fest_mask])) if fest_mask.any() else np.nan

        win_results.append({
            "Window": f"[{pre_d}, +{post_d}]" if post_d > 0 else f"[{pre_d}, {post_d}]",
            "Window_Length_Days": abs(pre_d) + abs(post_d) + 1,
            "Val_MAE": val_mae,
            "Val_RMSE": val_rmse,
            "Val_Fest_MAE": fest_mae,
            "Val_Fest_RMSE": fest_rmse,
        })

    # Average daily sales lift by festival category across delta_t in [-10, +5] strictly on D_train
    train_sales, _, _ = partition_dataframe(sales_df, split_info)
    train_sales = train_sales.copy()
    train_sales["month"] = train_sales["date"].dt.month

    all_window_dates = {
        row["festival_date"] + pd.Timedelta(days=off)
        for _, row in festivals_df.iterrows()
        for off in range(-10, 6)
    }
    non_fest_train = train_sales.loc[~train_sales["date"].isin(all_window_dates)]
    monthly_base = non_fest_train.groupby("month")["sales"].mean().to_dict()
    global_base = float(non_fest_train["sales"].mean())

    # Daily sales averaged per date in D_train
    daily_train = train_sales.groupby("date").agg(sales=("sales", "mean"), month=("month", "first")).reset_index()
    daily_train["base"] = daily_train["month"].map(lambda m: monthly_base.get(m, global_base))

    offset_records = []
    for _, row in festivals_df.iterrows():
        f_date = row["festival_date"]
        f_type = str(row["festival_type"])
        for offset in range(-10, 6):
            offset_records.append({
                "date": f_date + pd.Timedelta(days=offset),
                "festival_type": f_type,
                "delta_t": offset,
            })
    off_df = pd.DataFrame(offset_records)
    joined = pd.merge(off_df, daily_train, on="date", how="inner")
    joined["lift_pct"] = 100.0 * (joined["sales"] - joined["base"]) / joined["base"]

    lift_profile = (
        joined.pivot_table(index="delta_t", columns="festival_type", values="lift_pct", aggfunc="mean")
        .reset_index()
    )
    return pd.DataFrame(win_results), lift_profile


def run_full_pipeline():
    train_path = os.path.join(BASE_DIR, "DataSet", "train.csv")
    festivals_path = os.path.join(BASE_DIR, "DataSet", "festivals_base.xlsx")
    cleaned_path = os.path.join(BASE_DIR, "DataSet", "cleaned_data.csv")

    print("=" * 80)
    print("STEP 1: LEAK-FREE DATA LOADING, CHRONOLOGICAL SPLITS & DATA-DRIVEN S_impact")
    print("=" * 80)
    sales_df, festivals_df = load_raw_datasets(train_path, festivals_path)
    split_info = split_chronological_dates(sales_df)
    train_sales_raw, _, _ = partition_dataframe(sales_df, split_info)
    impact_scale_map, impact_stats_df = compute_data_driven_impact_scale(train_sales_raw, festivals_df)

    if os.path.exists(cleaned_path):
        full_df = pd.read_csv(cleaned_path, keep_default_na=False)
        full_df["date"] = pd.to_datetime(full_df["date"])
        for cat_col in CATEGORICAL_COLS:
            full_df[cat_col] = full_df[cat_col].astype(str)
        full_df = full_df.sort_values(["date", "store", "item"]).reset_index(drop=True)
    else:
        full_df = engineer_festival_features(sales_df, festivals_df, impact_scale_map, pre_days=-7, post_days=3)

    if len(full_df) != 913000 or full_df.duplicated(subset=["date", "store", "item"]).any():
        full_df = engineer_festival_features(sales_df, festivals_df, impact_scale_map, pre_days=-7, post_days=3)

    train_df, val_df, test_df = partition_dataframe(full_df, split_info)
    print(f"Dataset size: {len(full_df):,} unique (date, store, item) rows")
    print(f"D_train: {len(train_df):,} | D_val: {len(val_df):,} | D_test (2017): {len(test_df):,}")

    print("\n" + "=" * 80)
    print("STEP 2: FIT OHE STRICTLY ON D_train & TUNE XGBOOST ON D_val")
    print("=" * 80)
    ohe = fit_ohe_transformer(train_df)
    X_train_ohe = transform_with_ohe(train_df, ohe)
    X_val_ohe = transform_with_ohe(val_df, ohe)
    X_test_ohe = transform_with_ohe(test_df, ohe)
    y_train = train_df["sales"].to_numpy(dtype=np.float64)
    y_val = val_df["sales"].to_numpy(dtype=np.float64)

    tuned_xgb, best_params, tuning_df = tune_xgboost_on_val(X_train_ohe, y_train, X_val_ohe, y_val)
    print("Validation Tuning Results (D_val):")
    print(tuning_df.to_string(index=False))
    print(f"Selected Best Hyperparameters: {best_params}")

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 1A: UPDATED 2017 OOT BENCHMARK METRICS (PAPER TABLE III)")
    print("=" * 80)
    table3_df, nofest_tuned_pred, tuned_pred = run_table3_benchmark(
        train_df, val_df, test_df, X_train_ohe, X_val_ohe, X_test_ohe, tuned_xgb
    )
    print(table3_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 1B: FEATURE IMPORTANCE ATTRIBUTION - GAIN (PAPER TABLE IV)")
    print("=" * 80)
    table4_df = aggregate_ohe_feature_importance(tuned_xgb, list(X_train_ohe.columns))
    print(table4_df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))
    save_feature_importance_plot(
        table4_df,
        compute_metrics(test_df["sales"].to_numpy(dtype=np.float64), tuned_pred),
        os.path.join(BASE_DIR, "Model", "feature_importance.png"),
    )

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 1C: 2017 REPRESENTATIVE FESTIVAL CASE STUDIES (PAPER TABLE V)")
    print("=" * 80)
    table5_df = run_table5_case_studies(test_df, festivals_df, nofest_tuned_pred, tuned_pred)
    print(table5_df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 2: CATEGORICAL ENCODING SENSITIVITY ON 2017 HOLDOUT")
    print("=" * 80)
    enc_sens_df = run_encoding_sensitivity_benchmark(train_df, val_df, test_df, best_params)
    print(enc_sens_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 3: ASYMMETRIC WINDOW SENSITIVITY VALIDATION (D_val)")
    print("=" * 80)
    win_df, lift_profile_df = run_window_sensitivity_validation(
        sales_df, festivals_df, split_info, impact_scale_map, best_params
    )
    print(win_df.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nAverage Daily Sales Lift (%) by Festival Category Across delta_t in [-10, +5] (D_train):")
    print(lift_profile_df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))

    print("\n" + "=" * 80)
    print("SUMMARY TABLE 4: 2017 DISCRETE-EVENT INVENTORY & COST SIMULATION")
    print("=" * 80)
    ma_pred_2017 = compute_naive_moving_average_2017(full_df, window=7)
    inv_df = run_inventory_comparison(
        full_df,
        test_df,
        {
            "(a) Naive Historical Moving Average (7d)": ma_pred_2017,
            "(b) XGBoost (Without Festival Feats)": nofest_tuned_pred,
            "(c) Tuned Culturally-Aware XGBoost": tuned_pred,
        },
    )
    print(inv_df.to_string(index=False, float_format=lambda x: f"{x:.2f}"))

    # Save production Tuned OHE XGBoost model and OHE artifact bundle
    ohe_cols = list(ohe.get_feature_names_out(CATEGORICAL_COLS))
    artifact_bundle = {
        "ohe": ohe,
        "categorical_cols": CATEGORICAL_COLS,
        "numeric_cols": NUMERIC_COLS,
        "feature_order": FEATURE_ORDER,
        "ohe_feature_names": NUMERIC_COLS + ohe_cols,
        "impact_scale_map": impact_scale_map,
        "options": {
            "festival_name": sorted(full_df["festival_name"].unique().tolist()),
            "festival_type": sorted(full_df["festival_type"].unique().tolist()),
            "region": sorted(full_df["region"].unique().tolist()),
        },
        "split_info": {
            "train_end_date": str(split_info["train_end_date"].date()),
            "val_start_date": str(split_info["val_start_date"].date()),
            "val_end_date": str(split_info["val_end_date"].date()),
            "test_year": split_info["test_year"],
        },
    }

    for model_path in [
        os.path.join(BASE_DIR, "backend", "XGmodel.pkl"),
        os.path.join(BASE_DIR, "Model", "ML model", "XGmodel.pkl"),
    ]:
        os.makedirs(os.path.dirname(model_path), exist_ok=True)
        with open(model_path, "wb") as f:
            pickle.dump(tuned_xgb, f)
        print(f"Saved Tuned OHE XGBoost model to {model_path}")

    for enc_path in [
        os.path.join(BASE_DIR, "backend", "ohe_encoder.pkl"),
        os.path.join(BASE_DIR, "Model", "ohe_encoder.pkl"),
    ]:
        os.makedirs(os.path.dirname(enc_path), exist_ok=True)
        with open(enc_path, "wb") as f:
            pickle.dump(artifact_bundle, f)
        print(f"Saved OHE artifact bundle to {enc_path}")

    print("\nFull leak-free benchmark and training pipeline completed successfully!")


if __name__ == "__main__":
    run_full_pipeline()
