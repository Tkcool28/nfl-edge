"""Binary successor to R4. Keep the frozen Task05D estimator and fit policy."""
from nfl_edge.backtest.totals_bake_off import build_candidate_model

BINARY_TOTALS_VERSION = "ridge-totals-r4-binary-surface-v1-alpha100"
SURFACE_CLASSES = frozenset({"grass", "artificial"})
# Arm B vocabulary from draft PR #155. Whitespace variants normalize here,
# while the original series and its missingness indicator remain untouched.
HISTORICAL_SURFACE_CLASSES = {
    "grass": "grass",
    "artificial": "artificial",
    "a_turf": "artificial",
    "astroturf": "artificial",
    "fieldturf": "artificial",
    "matrixturf": "artificial",
    "sportturf": "artificial",
}


def surface_class(value):
    return HISTORICAL_SURFACE_CLASSES.get(value.strip().lower()) if isinstance(value, str) else None


def binary_totals_predictors(frame):
    """Use an explicit unknown category without changing eligibility or flags."""
    return frame.assign(surface_category=frame["surface_category"].map(
        lambda value: surface_class(value) or "unknown"
    ))


def fit_binary_totals(training, target):
    return build_candidate_model("R4").fit(binary_totals_predictors(training), target)
