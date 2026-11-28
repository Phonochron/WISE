"""Prediction and data APIs."""

from flask import Blueprint, current_app, jsonify, request

from ..alert_system import get_expiry_alerts
from ..analytics import get_stock_efficiency
from ..dashboard import get_branch_performance, get_critical_products
from ..prediction_engine import predict_single_product
from ..validation import InputValidationError
from .access import branch_scope
from .batch import load_processed_data

bp = Blueprint("api", __name__)


@bp.route("/api/predict", methods=["POST"])
def api_predict():
    """
    API untuk memprediksi risiko food waste satu produk.
    Body (JSON) berisi fitur numerik yang dipakai model, contoh:
    {
        "Initial_Stock": 100,
        "Sold_Quantity": 60,
        "Remaining_Stock": 40,
        "Expiry_Days_Left": 3,
        "Price": 25000,
        "Discount_Applied": 10,
        "Temperature_(°C)": 27.5,
        "Historical_Avg_Sales": 50
    }
    """
    data = request.get_json(silent=True)

    try:
        result = predict_single_product(data)
        return jsonify(result)
    except InputValidationError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception:
        current_app.logger.exception("Prediction failed")
        return jsonify({"error": "Prediction failed"}), 500


@bp.route("/api/data/critical")
def api_critical_products():
    """
    API untuk mengembalikan daftar produk kritis (High risk).
    Nanti bisa dipakai di front-end (AJAX) untuk render tabel.
    """
    df = branch_scope(load_processed_data())
    critical_products = get_critical_products(df, top_n=50)
    return jsonify(critical_products.to_dict(orient="records"))


@bp.route("/api/data/alerts")
def api_alerts():
    """
    API untuk mengembalikan daftar alert produk mendekati kadaluarsa.
    """
    df = branch_scope(load_processed_data())
    alerts = get_expiry_alerts(df)
    return jsonify(alerts.to_dict(orient="records"))


@bp.route("/api/data/branches")
def api_branch_performance():
    """
    API untuk performa per cabang (branch).
    """
    df = branch_scope(load_processed_data())
    perf = get_branch_performance(df)
    return jsonify(perf.to_dict(orient="records"))


@bp.route("/api/data/stock_efficiency")
def api_stock_efficiency():
    """
    API untuk efisiensi stok per kategori.
    """
    df = branch_scope(load_processed_data())
    stock_eff = get_stock_efficiency(df)
    return jsonify(stock_eff.to_dict(orient="records"))
