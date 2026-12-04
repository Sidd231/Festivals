"""
Prediction service
-------------------
Single source of truth for:
  * loading the trained OHE XGBoost model (XGmodel.pkl)
  * loading the D_train-fitted OneHotEncoder bundle (ohe_encoder.pkl)
    with fallback support for legacy label_encoders.pkl
  * converting raw JSON payloads into the exact numeric + OHE feature matrix
  * running single-query demand predictions
"""

import os
import pickle
import traceback

import numpy as np
import pandas as pd

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # backend/
MODEL_PATH = os.path.join(BASE_DIR, "XGmodel.pkl")

OHE_PATHS = [
    os.path.join(BASE_DIR, "ohe_encoder.pkl"),
    os.path.join(BASE_DIR, "..", "Model", "ohe_encoder.pkl"),
]

ENCODERS_PATHS = [
    os.path.join(BASE_DIR, "..", "Model", "label_encoders.pkl"),
    os.path.join(BASE_DIR, "Model", "label_encoders.pkl"),
    os.path.join(BASE_DIR, "label_encoders.pkl"),
]

FEATURE_ORDER = [
    "store", "item", "year", "month", "day", "weekday",
    "festival_name", "festival_type", "region", "impact_scale",
    "is_regional_event", "days_to_next_festival",
    "is_festival_day", "pre_festival_week",
]

FALLBACK_FESTIVAL_NAMES = [
    "None", "Diwali", "Holi", "Raksha_Bandhan", "Navratri",
    "Eid_ul_Fitr", "Christmas", "Republic_Day", "Independence_Day", "Dussehra",
]
FALLBACK_FESTIVAL_TYPES = ["None", "Major", "Minor", "Shopping_Event"]
FALLBACK_REGIONS = ["None", "National", "North", "South", "East", "West"]

WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def _encode_map(options):
    return {name: i for i, name in enumerate(sorted(options))}


FALLBACK_FESTIVAL_NAME_MAP = _encode_map(FALLBACK_FESTIVAL_NAMES)
FALLBACK_FESTIVAL_TYPE_MAP = _encode_map(FALLBACK_FESTIVAL_TYPES)
FALLBACK_REGION_MAP = _encode_map(FALLBACK_REGIONS)

# Load OHE artifact bundle if present
ohe_bundle = None
for _path in OHE_PATHS:
    if os.path.exists(_path):
        try:
            with open(_path, "rb") as f:
                ohe_bundle = pickle.load(f)
            print(f"[OK] OHE encoder bundle loaded from {_path}")
            break
        except Exception as e:
            print(f"[WARNING] Failed to load OHE bundle from {_path}: {e}")

# Legacy label encoder fallback
encoders = None
if ohe_bundle is None:
    for _path in ENCODERS_PATHS:
        if os.path.exists(_path):
            try:
                with open(_path, "rb") as f:
                    encoders = pickle.load(f)
                print(f"[OK] Legacy label encoders loaded from {_path}")
                break
            except Exception as e:
                print(f"[WARNING] Failed to load encoders from {_path}: {e}")

# Load model once at startup
model = None
try:
    with open(MODEL_PATH, "rb") as f:
        model = pickle.load(f)
    print(f"[OK] Model loaded: {type(model)}")
except Exception as e:
    print("[ERROR] Could not load model:", e)
    traceback.print_exc()


def is_model_loaded():
    return model is not None


def get_model_type_name():
    return type(model).__name__ if model is not None else None


def get_options():
    """Return categorical options for populating frontend dropdowns."""
    if ohe_bundle is not None and "options" in ohe_bundle:
        return ohe_bundle["options"]
    if encoders is not None:
        return {
            "festival_name": list(encoders["festival_name"].classes_),
            "festival_type": list(encoders["festival_type"].classes_),
            "region": list(encoders["region"].classes_),
        }
    return {
        "festival_name": FALLBACK_FESTIVAL_NAMES,
        "festival_type": FALLBACK_FESTIVAL_TYPES,
        "region": FALLBACK_REGIONS,
    }


def _normalize_bool(val):
    return 1.0 if val in (True, "true", "True", "1", 1) else 0.0


def _normalize_weekday(val):
    if isinstance(val, str) and val in WEEKDAY_NAMES:
        return val
    try:
        weekday_idx = int(float(val))
        return WEEKDAY_NAMES[weekday_idx]
    except (ValueError, IndexError, TypeError):
        return "Monday"


def _normalize_impact_scale(val, festival_name):
    if festival_name == "None":
        return 0.0
    if ohe_bundle is not None and "impact_scale_map" in ohe_bundle:
        impact_map = ohe_bundle["impact_scale_map"]
        if festival_name in impact_map and (val is None or val == "" or float(val) == 0.0):
            return float(impact_map[festival_name])
    num = float(val)
    return num / 10.0 if num > 10.0 else num


def encode_payload_ohe(payload):
    """Convert raw JSON payload into OHE + numeric DataFrame matching training schema."""
    for feat in FEATURE_ORDER:
        if payload.get(feat) is None:
            raise ValueError(f"Missing field: {feat}")

    fest_name = str(payload["festival_name"])
    raw_record = {
        "store": float(payload["store"]),
        "item": float(payload["item"]),
        "year": float(payload["year"]),
        "month": float(payload["month"]),
        "day": float(payload["day"]),
        "weekday": _normalize_weekday(payload["weekday"]),
        "festival_name": fest_name,
        "festival_type": str(payload["festival_type"]),
        "region": str(payload["region"]),
        "impact_scale": _normalize_impact_scale(payload["impact_scale"], fest_name),
        "is_regional_event": _normalize_bool(payload["is_regional_event"]),
        "days_to_next_festival": 0.0 if fest_name == "None" else float(payload["days_to_next_festival"]),
        "is_festival_day": _normalize_bool(payload["is_festival_day"]),
        "pre_festival_week": _normalize_bool(payload["pre_festival_week"]),
    }

    cat_cols = ohe_bundle["categorical_cols"]
    num_cols = ohe_bundle["numeric_cols"]
    ohe = ohe_bundle["ohe"]
    ohe_feature_names = ohe_bundle["ohe_feature_names"]

    cat_df = pd.DataFrame([[raw_record[c] for c in cat_cols]], columns=cat_cols)
    cat_encoded = ohe.transform(cat_df).astype(np.float32)
    num_array = np.array([[raw_record[c] for c in num_cols]], dtype=np.float32)
    X_df = pd.DataFrame(np.hstack([num_array, cat_encoded]), columns=ohe_feature_names)
    return X_df, raw_record


def encode_payload(payload):
    """Legacy label-encoder fallback when ohe_encoder.pkl is unavailable."""
    row = []
    for feat in FEATURE_ORDER:
        val = payload.get(feat)
        if val is None:
            raise ValueError(f"Missing field: {feat}")

        if encoders is not None and feat in encoders:
            le = encoders[feat]
            if feat == "weekday":
                val_str = _normalize_weekday(val)
            elif feat == "impact_scale":
                try:
                    val_num = int(float(val))
                    if val_num > 10:
                        val_num = int(val_num / 10)
                    val_str = str(val_num)
                except ValueError:
                    val_str = "0"
            else:
                val_str = str(val)

            if val_str in le.classes_:
                row.append(le.transform([val_str])[0])
            else:
                fallback_val = "None" if "None" in le.classes_ else ("0" if "0" in le.classes_ else le.classes_[0])
                row.append(le.transform([fallback_val])[0])
        else:
            if feat == "festival_name":
                row.append(FALLBACK_FESTIVAL_NAME_MAP.get(val, FALLBACK_FESTIVAL_NAME_MAP["None"]))
            elif feat == "festival_type":
                row.append(FALLBACK_FESTIVAL_TYPE_MAP.get(val, FALLBACK_FESTIVAL_TYPE_MAP["None"]))
            elif feat == "region":
                row.append(FALLBACK_REGION_MAP.get(val, 0))
            elif feat == "impact_scale":
                try:
                    num = float(val)
                    row.append(num / 10.0 if num > 10 else num)
                except ValueError:
                    row.append(0.0)
            elif feat in ("is_regional_event", "is_festival_day", "pre_festival_week"):
                row.append(_normalize_bool(val))
            else:
                row.append(float(val))
    return row


def _to_json_safe(x):
    if hasattr(x, "item"):
        return x.item()
    if isinstance(x, (np.integer, np.int64, np.int32)):
        return int(x)
    if isinstance(x, (np.floating, np.float64, np.float32)):
        return float(x)
    return x


def run_prediction(payload):
    """Encode payload, run model.predict(), return (prediction, encoded_input)."""
    if ohe_bundle is not None:
        X_df, raw_record = encode_payload_ohe(payload)
        prediction = model.predict(X_df)
        encoded_input = {k: _to_json_safe(v) for k, v in raw_record.items()}
        return float(prediction[0]), encoded_input

    row = encode_payload(payload)
    X = np.array(row).reshape(1, -1)
    prediction = model.predict(X)
    encoded_input = dict(zip(FEATURE_ORDER, (_to_json_safe(x) for x in row)))
    return float(prediction[0]), encoded_input
