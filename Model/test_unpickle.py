import os
import pickle

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL_PATH = os.path.join(BASE_DIR, "backend", "XGmodel.pkl")
OHE_PATH = os.path.join(BASE_DIR, "Model", "ohe_encoder.pkl")

with open(MODEL_PATH, "rb") as f:
    model = pickle.load(f)

print(type(model))
print(model)

if hasattr(model, "n_features_in_"):
    print("Number of features:", model.n_features_in_)

if hasattr(model, "feature_names_in_"):
    print("Feature names count:", len(model.feature_names_in_))

if os.path.exists(OHE_PATH):
    with open(OHE_PATH, "rb") as f:
        bundle = pickle.load(f)
    print("OHE categorical cols:", bundle["categorical_cols"])
    print("OHE numeric cols:", bundle["numeric_cols"])
    print("Recognized festivals:", len(bundle["options"]["festival_name"]))
