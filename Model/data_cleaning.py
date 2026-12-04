"""
Leak-Free Feature Engineering & Data Cleaning Pipeline
------------------------------------------------------
Addresses Reviewer 1 (Comments 2, 3, 4) and Reviewer 2 (Comments 1, 2):
  * Strict chronological sorting by ['date', 'store', 'item']
  * Chronological OOT split without shuffling:
      - D_train: Jan 1, 2013 - Mar 13, 2016 (80% of 2013-2016 dates)
      - D_val:   Mar 14, 2016 - Dec 31, 2016 (20% of 2013-2016 dates)
      - D_test:  Jan 1, 2017 - Dec 31, 2017 (holdout year 2017)
  * Data-driven festival impact scale (S_impact in [1, 10]) computed strictly
    on D_train from relative demand lift over regular non-festive monthly
    baselines (manual impact_scale weights are dropped).
  * Deterministic overlapping festival resolution sorted by highest S_impact
    then closest temporal proximity |delta_t| to festival zenith.
  * Strict primary-key uniqueness at (date, store, item) -> 913,000 rows.
  * Parameterized pre_days / post_days window support for sensitivity testing.
  * OneHotEncoder(handle_unknown='ignore', sparse_output=False) fitted strictly
    on D_train nominal columns.
"""

import os
import pickle
import numpy as np
import pandas as pd
from sklearn.model_selection import train_test_split
from sklearn.preprocessing import OneHotEncoder

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

CATEGORICAL_COLS = ["weekday", "festival_name", "festival_type", "region"]
NUMERIC_COLS = [
    "store",
    "item",
    "year",
    "month",
    "day",
    "impact_scale",
    "is_regional_event",
    "days_to_next_festival",
    "is_festival_day",
    "pre_festival_week",
]
FEATURE_ORDER = [
    "store",
    "item",
    "year",
    "month",
    "day",
    "weekday",
    "festival_name",
    "festival_type",
    "region",
    "impact_scale",
    "is_regional_event",
    "days_to_next_festival",
    "is_festival_day",
    "pre_festival_week",
]


def load_raw_datasets(train_path, festivals_path):
    """Load raw sales and festival calendar datasets, dropping manual impact weights."""
    df = pd.read_csv(train_path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values(["date", "store", "item"]).reset_index(drop=True)

    dup_count = int(df.duplicated(subset=["date", "store", "item"]).sum())
    if dup_count > 0:
        raise ValueError(f"Raw sales dataset contains {dup_count} duplicate (date, store, item) keys.")

    fd = pd.read_excel(festivals_path)
    fd["festival_date"] = pd.to_datetime(fd["festival_date"])
    # Remove any manually assigned impact_scale weights (Reviewer 2, Comment 1)
    if "impact_scale" in fd.columns:
        fd = fd.drop(columns=["impact_scale"])

    return df, fd


def split_chronological_dates(df, val_size=0.2, test_year=2017):
    """
    Determine strict non-shuffled chronological split boundaries on unique sorted dates:
      * D_train: first 80% of 2013-2016 dates (Jan 1, 2013 - Mar 13, 2016)
      * D_val:   remaining 20% of 2013-2016 dates (Mar 14, 2016 - Dec 31, 2016)
      * D_test:  all dates in test_year (2017)
    Splitting on unique sorted dates prevents any single calendar day from being
    split across D_train and D_val.
    """
    pre_test_dates = np.sort(df.loc[df["date"].dt.year < test_year, "date"].unique())
    train_dates, val_dates = train_test_split(pre_test_dates, test_size=val_size, shuffle=False)
    train_end_date = pd.Timestamp(train_dates[-1])
    val_start_date = pd.Timestamp(val_dates[0])
    val_end_date = pd.Timestamp(val_dates[-1])

    return {
        "train_end_date": train_end_date,
        "val_start_date": val_start_date,
        "val_end_date": val_end_date,
        "test_year": test_year,
    }


def partition_dataframe(df, split_info):
    """Partition a sorted DataFrame into (train_df, val_df, test_df) without shuffling."""
    train_end = split_info["train_end_date"]
    test_year = split_info["test_year"]

    train_mask = df["date"] <= train_end
    val_mask = (df["date"] > train_end) & (df["date"].dt.year < test_year)
    test_mask = df["date"].dt.year == test_year

    return (
        df.loc[train_mask].reset_index(drop=True),
        df.loc[val_mask].reset_index(drop=True),
        df.loc[test_mask].reset_index(drop=True),
    )


def compute_data_driven_impact_scale(train_sales_df, festivals_df, ref_pre_days=-7, ref_post_days=3):
    """
    Compute data-driven festival impact scale S_impact strictly on D_train:
      L_f = (mu_f - mu_base) / mu_base
    where mu_f is mean daily sales across festival f's 11-day window in D_train,
    and mu_base is the regular non-festive baseline for that calendar month.
    L_f values across all 38 festivals are min-max rescaled onto [1.0, 10.0].
    """
    pre_off = -abs(ref_pre_days)
    post_off = abs(ref_post_days)

    d_train = train_sales_df[["date", "sales"]].copy()
    d_train["month"] = d_train["date"].dt.month

    # Collect all dates in any festival's 11-day window to isolate regular non-festive days
    window_rows = []
    for _, row in festivals_df.iterrows():
        f_date = row["festival_date"]
        f_name = str(row["festival_name"])
        for offset in range(pre_off, post_off + 1):
            window_rows.append({"date": f_date + pd.Timedelta(days=offset), "festival_name": f_name})

    fw_df = pd.DataFrame(window_rows)
    all_fest_dates = set(fw_df["date"])

    non_fest_train = d_train.loc[~d_train["date"].isin(all_fest_dates)]
    monthly_base = non_fest_train.groupby("month")["sales"].mean().to_dict()
    global_base = float(non_fest_train["sales"].mean())

    stats = []
    for fname, grp in fw_df.groupby("festival_name"):
        w_dates = set(grp["date"])
        sub = d_train.loc[d_train["date"].isin(w_dates)]
        if sub.empty:
            raise ValueError(f"Festival '{fname}' has no observations in D_train.")
        mu_f = float(sub["sales"].mean())
        mu_base = float(sub["month"].map(lambda m: monthly_base.get(m, global_base)).mean())
        lift = (mu_f - mu_base) / mu_base if mu_base > 0 else 0.0
        stats.append({
            "festival_name": fname,
            "mu_f": mu_f,
            "mu_base": mu_base,
            "relative_lift": lift,
        })

    stats_df = pd.DataFrame(stats)
    l_min = float(stats_df["relative_lift"].min())
    l_max = float(stats_df["relative_lift"].max())
    if np.isclose(l_max, l_min):
        stats_df["impact_scale"] = 5.5
    else:
        stats_df["impact_scale"] = 1.0 + 9.0 * (stats_df["relative_lift"] - l_min) / (l_max - l_min)

    stats_df = stats_df.sort_values("impact_scale", ascending=False).reset_index(drop=True)
    impact_map = dict(zip(stats_df["festival_name"], stats_df["impact_scale"]))
    return impact_map, stats_df


def engineer_festival_features(sales_df, festivals_df, impact_scale_map, pre_days=-7, post_days=3):
    """
    Expand festival windows across [pre_days, post_days], resolve overlaps
    deterministically by (highest impact_scale, smallest |delta_t|), and merge
    onto sales_df preserving strict (date, store, item) primary-key uniqueness.
    """
    pre_off = -abs(pre_days)
    post_off = abs(post_days)

    expanded_records = []
    for _, row in festivals_df.iterrows():
        f_date = row["festival_date"]
        f_name = str(row["festival_name"])
        s_impact = float(impact_scale_map[f_name])
        for offset in range(pre_off, post_off + 1):
            expanded_records.append({
                "festival_date": f_date + pd.Timedelta(days=offset),
                "festival_name": f_name,
                "festival_type": str(row["festival_type"]),
                "region": str(row["region"]),
                "impact_scale": s_impact,
                "is_regional_event": float(row["is_regional_event"]),
                "days_to_next_festival": float(offset),
                "abs_offset": abs(offset),
                "is_festival_day": 1.0 if offset == 0 else 0.0,
                "pre_festival_week": 1.0 if offset <= 0 else 0.0,
            })

    fd_expanded = pd.DataFrame(expanded_records)
    # Deterministic overlap resolution: highest S_impact first, then closest |delta_t|
    fd_expanded = (
        fd_expanded.sort_values(
            by=["festival_date", "impact_scale", "abs_offset", "festival_name"],
            ascending=[True, False, True, True],
        )
        .drop_duplicates(subset=["festival_date"], keep="first")
        .drop(columns=["abs_offset"])
    )

    merged_df = pd.merge(
        sales_df,
        fd_expanded,
        left_on="date",
        right_on="festival_date",
        how="left",
    ).drop(columns=["festival_date"])

    # Enforce strict primary-key uniqueness at (date, store, item)
    if len(merged_df) != len(sales_df):
        raise AssertionError(f"Row count changed after merge: {len(merged_df)} vs {len(sales_df)}")
    if merged_df.duplicated(subset=["date", "store", "item"]).any():
        raise AssertionError("Duplicate (date, store, item) keys detected after festival merge.")

    merged_df = merged_df.sort_values(["date", "store", "item"]).reset_index(drop=True)

    # Extract calendar features
    merged_df["year"] = merged_df["date"].dt.year
    merged_df["month"] = merged_df["date"].dt.month
    merged_df["day"] = merged_df["date"].dt.day
    merged_df["weekday"] = merged_df["date"].dt.day_name()

    # Non-festive defaults outside any active window (Reviewer 1, Comment 2)
    merged_df["festival_name"] = merged_df["festival_name"].fillna("None")
    merged_df["festival_type"] = merged_df["festival_type"].fillna("None")
    merged_df["region"] = merged_df["region"].fillna("None")
    merged_df["impact_scale"] = merged_df["impact_scale"].fillna(0.0)
    merged_df["is_regional_event"] = merged_df["is_regional_event"].fillna(0.0)
    merged_df["days_to_next_festival"] = merged_df["days_to_next_festival"].fillna(0.0)
    merged_df["is_festival_day"] = merged_df["is_festival_day"].fillna(0.0)
    merged_df["pre_festival_week"] = merged_df["pre_festival_week"].fillna(0.0)

    ordered_cols = ["date", "sales"] + FEATURE_ORDER
    return merged_df[ordered_cols]


def fit_ohe_transformer(train_df):
    """
    Fit OneHotEncoder strictly on D_train nominal features while keeping
    numeric, continuous, and binary features unchanged.
    """
    ohe = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    ohe.fit(train_df[CATEGORICAL_COLS])
    return ohe


def transform_with_ohe(df, ohe):
    """Transform a DataFrame into numeric + one-hot-encoded feature DataFrame."""
    cat_array = ohe.transform(df[CATEGORICAL_COLS])
    ohe_cols = list(ohe.get_feature_names_out(CATEGORICAL_COLS))
    num_array = df[NUMERIC_COLS].to_numpy(dtype=np.float32)
    combined = np.hstack([num_array, cat_array.astype(np.float32)])
    return pd.DataFrame(combined, columns=NUMERIC_COLS + ohe_cols, index=df.index)


def build_clean_dataset(
    train_path,
    festivals_path,
    pre_days=-7,
    post_days=3,
    impact_scale_map=None,
):
    """
    End-to-end leak-free dataset builder returning:
      (full_df, split_info, impact_scale_map, impact_stats_df)
    """
    sales_df, festivals_df = load_raw_datasets(train_path, festivals_path)
    split_info = split_chronological_dates(sales_df)
    train_sales_df, _, _ = partition_dataframe(sales_df, split_info)

    impact_stats_df = None
    if impact_scale_map is None:
        impact_scale_map, impact_stats_df = compute_data_driven_impact_scale(
            train_sales_df, festivals_df, ref_pre_days=-7, ref_post_days=3
        )

    full_df = engineer_festival_features(
        sales_df,
        festivals_df,
        impact_scale_map,
        pre_days=pre_days,
        post_days=post_days,
    )
    return full_df, split_info, impact_scale_map, impact_stats_df


def clean_and_prepare_data(
    train_path,
    festivals_path,
    output_csv_path,
    ohe_artifact_paths,
    pre_days=-7,
    post_days=3,
):
    """
    Run the leak-free data cleaning pipeline, save cleaned_data.csv (preserving
    raw categorical strings + date for chronological splitting and encoding
    sensitivity experiments), and save the D_train-fitted OneHotEncoder bundle.
    """
    print("Loading raw datasets and sorting chronologically by ['date', 'store', 'item']...")
    full_df, split_info, impact_scale_map, impact_stats_df = build_clean_dataset(
        train_path, festivals_path, pre_days=pre_days, post_days=post_days
    )

    train_df, val_df, test_df = partition_dataframe(full_df, split_info)
    print(f"Total deduplicated rows: {len(full_df):,} (unique (date, store, item) enforced)")
    print(
        f"Chronological splits -> "
        f"D_train: {len(train_df):,} ({train_df['date'].min().date()} to {train_df['date'].max().date()}), "
        f"D_val: {len(val_df):,} ({val_df['date'].min().date()} to {val_df['date'].max().date()}), "
        f"D_test: {len(test_df):,} ({test_df['date'].min().date()} to {test_df['date'].max().date()})"
    )

    print("\nData-driven S_impact (computed strictly on D_train, rescaled to [1, 10]):")
    print(impact_stats_df.head(10).to_string(index=False))

    print("\nFitting OneHotEncoder strictly on D_train nominal features...")
    ohe = fit_ohe_transformer(train_df)
    ohe_cols = list(ohe.get_feature_names_out(CATEGORICAL_COLS))
    print(f"OHE generated {len(ohe_cols)} binary columns; total model features = {len(NUMERIC_COLS) + len(ohe_cols)}")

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

    for path in ohe_artifact_paths:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            pickle.dump(artifact_bundle, f)
        print(f"Saved OHE artifact bundle to {path}")

    null_total = int(full_df.isnull().sum().sum())
    if null_total != 0:
        raise AssertionError(f"Unexpected null values remain: {full_df.isnull().sum()}")

    print(f"Saving cleaned dataset ({len(full_df):,} rows) to {output_csv_path}...")
    os.makedirs(os.path.dirname(output_csv_path), exist_ok=True)
    full_df.to_csv(output_csv_path, index=False)
    print("Data cleaning complete!")
    return full_df, artifact_bundle


if __name__ == "__main__":
    clean_and_prepare_data(
        train_path=os.path.join(BASE_DIR, "DataSet", "train.csv"),
        festivals_path=os.path.join(BASE_DIR, "DataSet", "festivals_base.xlsx"),
        output_csv_path=os.path.join(BASE_DIR, "DataSet", "cleaned_data.csv"),
        ohe_artifact_paths=[
            os.path.join(BASE_DIR, "Model", "ohe_encoder.pkl"),
            os.path.join(BASE_DIR, "backend", "ohe_encoder.pkl"),
        ],
    )
