"""Dashboard, product, import, and reporting routes."""

import secrets
from io import BytesIO
from pathlib import Path

from flask import Blueprint, abort, current_app, g, jsonify, redirect, render_template, request, send_file, session, url_for

from ..alert_system import get_expiry_alerts
from ..analytics import get_stock_efficiency
from ..config import MODEL_PATH
from ..dashboard import get_branch_performance, get_critical_products, get_overview_kpis
from ..data_store import (
    get_active_import, get_product_outcome, get_product_record, get_product_reviews, list_imports,
    list_model_evaluations, list_outcomes, list_prediction_summaries, save_analysis,
    save_product_outcome, save_product_review,
)
from ..import_data import read_uploaded_data
from ..model_monitoring import model_fingerprint
from ..outcome_reporting import OutcomeValidationError, summarize_outcomes, validate_outcome
from ..prediction_engine import run_full_pipeline
from ..product_workflow import ACTION_LABELS, REVIEW_LABELS, RISK_LABELS, filter_products, recommended_actions
from ..validation import InputValidationError
from .access import branch_scope, check_product_scope, is_admin
from .batch import load_processed_batch, load_processed_data, load_sample_analysis

bp = Blueprint("operations", __name__)
DASHBOARD_PREVIEW_SIZE = 20
DEMO_ENDPOINTS = {"operations.dashboard", "operations.products", "operations.product_detail"}


@bp.app_url_defaults
def keep_demo_links(endpoint, values):
    if endpoint in DEMO_ENDPOINTS:
        values.setdefault("demo", bool(g.get("demo")))


@bp.route("/health")
def health():
    return jsonify({"status": "ok"})


@bp.route("/")
def index():
    return render_template("index.html")


@bp.route("/demo", defaults={"demo": True})
@bp.route("/dashboard", defaults={"demo": False})
def dashboard(demo=False):
    """
    Halaman dashboard utama WISE AI:
    - KPI ringkasan
    - Tabel produk kritis
    - Performa per cabang
    - Alert produk mendekati kadaluarsa
    - Analitik efisiensi stok
    """
    active_import, data = load_processed_batch()
    df = branch_scope(data)

    kpis = get_overview_kpis(df)
    critical_products = (
        get_critical_products(df, top_n=DASHBOARD_PREVIEW_SIZE)
        .reset_index(names="row_number")
        .to_dict(orient="records")
    )
    branch_perf = get_branch_performance(df).to_dict(orient="records")
    alerts = get_expiry_alerts(df)
    stock_eff = get_stock_efficiency(df).to_dict(orient="records")

    if active_import and current_app.config["AUTH_REQUIRED"] and g.user["role"] == "branch":
        active_import = {**active_import, "filename": "Batch aktif", "row_count": len(df)}
    return render_template(
        "dashboard.html",
        kpis=kpis,
        critical_products=critical_products,
        branch_perf=branch_perf,
        alerts=alerts.head(DASHBOARD_PREVIEW_SIZE).reset_index(names="row_number").to_dict(orient="records"),
        alert_count=len(alerts),
        stock_eff=stock_eff,
        active_import=active_import,
    )


@bp.route("/demo/products", defaults={"demo": True})
@bp.route("/products", defaults={"demo": False})
def products(demo=False):
    active_import, data = load_processed_batch()
    df = branch_scope(data)
    query = request.args.get("q", "").strip()[:100]
    branches = sorted(df["Branch"].dropna().astype(str).unique().tolist())
    categories = sorted(df["Category"].dropna().astype(str).unique().tolist())
    branch = request.args.get("branch", "")
    category = request.args.get("category", "")
    risk = request.args.get("risk", "")
    attention = request.args.get("attention") == "1"
    if branch not in branches:
        branch = ""
    if category not in categories:
        category = ""
    if risk not in RISK_LABELS:
        risk = ""
    try:
        page = max(1, int(request.args.get("page", "1")))
    except ValueError:
        page = 1

    filtered = filter_products(df, query, branch, category, risk, attention)
    page_size = 25
    total = len(filtered)
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    visible = filtered.iloc[(page - 1) * page_size:page * page_size]
    rows = visible.reset_index(names="row_number").to_dict(orient="records")
    return render_template(
        "products.html", products=rows, total=total, page=page, pages=pages,
        query=query, branch=branch, category=category, risk=risk,
        attention=attention,
        branches=branches, categories=categories, risk_labels=RISK_LABELS,
        import_id=active_import["id"] if active_import else 0,
    )


def _get_product_page_data(import_id: int, row_number: int) -> tuple[dict, str]:
    if row_number < 0:
        abort(404)
    if import_id == 0:
        sample = load_sample_analysis()
        if row_number >= len(sample):
            abort(404)
        return sample.iloc[row_number].to_dict(), "Dataset contoh bawaan"
    stored = get_product_record(current_app.config["DATABASE_PATH"], import_id, row_number)
    if stored is None:
        abort(404)
    return stored["product"], stored["filename"]


@bp.route("/demo/products/<int:row_number>", defaults={"import_id": 0, "demo": True})
@bp.route("/products/<int:import_id>/<int:row_number>", defaults={"demo": False})
def product_detail(import_id: int, row_number: int, demo=False):
    product, source_name = _get_product_page_data(import_id, row_number)
    check_product_scope(product)
    actions = recommended_actions(product)
    if import_id == 0:
        reviews, history = {}, []
        outcome, outcome_history = None, []
    else:
        reviews, history = get_product_reviews(current_app.config["DATABASE_PATH"], import_id, row_number)
        outcome, outcome_history = get_product_outcome(current_app.config["DATABASE_PATH"], import_id, row_number)
    if not demo and "review_token" not in session:
        session["review_token"] = secrets.token_urlsafe(32)
    active_import = None if demo else get_active_import(current_app.config["DATABASE_PATH"])
    return render_template(
        "product_detail.html", product=product, source_name=source_name, actions=actions,
        reviews=reviews, history=history, risk_labels=RISK_LABELS,
        review_labels=REVIEW_LABELS, action_labels=ACTION_LABELS,
        import_id=import_id, row_number=row_number,
        can_review=bool(active_import and active_import["id"] == import_id),
        review_token=session.get("review_token"),
        saved=request.args.get("saved") == "1",
        outcome=outcome, outcome_history=outcome_history,
        outcome_saved=request.args.get("outcome_saved") == "1",
        outcome_error=request.args.get("outcome_error"),
    )


@bp.route("/products/<int:import_id>/<int:row_number>/review", methods=["POST"])
def review_product_action(import_id: int, row_number: int):
    token = request.form.get("review_token", "")
    if not secrets.compare_digest(token, session.get("review_token", "")) or not token:
        abort(400)
    active_import = get_active_import(current_app.config["DATABASE_PATH"])
    if active_import is None or active_import["id"] != import_id:
        abort(404)
    product, _ = _get_product_page_data(import_id, row_number)
    check_product_scope(product)
    action_key = request.form.get("action_key", "")
    status = request.form.get("status", "")
    note = request.form.get("note", "").strip()
    if action_key not in {action["key"] for action in recommended_actions(product)}:
        abort(400)
    if status not in {"approved", "rejected", "completed"} or len(note) > 500:
        abort(400)
    if status == "completed" and not note:
        abort(400)
    save_product_review(current_app.config["DATABASE_PATH"], import_id, row_number, action_key, status, note)
    return redirect(url_for("operations.product_detail", import_id=import_id, row_number=row_number, saved=1))


@bp.route("/products/<int:import_id>/<int:row_number>/outcome", methods=["POST"])
def record_product_outcome(import_id: int, row_number: int):
    token = request.form.get("review_token", "")
    if not token or not secrets.compare_digest(token, session.get("review_token", "")):
        abort(400)
    active_import = get_active_import(current_app.config["DATABASE_PATH"])
    if active_import is None or active_import["id"] != import_id:
        abort(404)
    product, _ = _get_product_page_data(import_id, row_number)
    check_product_scope(product)
    try:
        outcome = validate_outcome(request.form, product["Remaining_Stock"])
    except OutcomeValidationError as exc:
        return redirect(url_for("operations.product_detail", import_id=import_id, row_number=row_number, outcome_error=str(exc)))
    save_product_outcome(current_app.config["DATABASE_PATH"], import_id, row_number, outcome)
    return redirect(url_for("operations.product_detail", import_id=import_id, row_number=row_number, outcome_saved=1))


@bp.route("/upload", methods=["GET", "POST"])
def upload():
    if request.method == "GET":
        if "review_token" not in session:
            session["review_token"] = secrets.token_urlsafe(32)
        return render_template(
            "upload.html",
            imports=list_imports(current_app.config["DATABASE_PATH"]),
            success=request.args.get("success"),
            review_token=session["review_token"],
        )

    if current_app.config["AUTH_REQUIRED"]:
        token = request.form.get("review_token", "")
        if not token or not secrets.compare_digest(token, session.get("review_token", "")):
            abort(400)

    uploaded_file = request.files.get("data_file")
    if uploaded_file is None or not uploaded_file.filename:
        error = "Pilih file CSV atau XLSX terlebih dahulu."
    else:
        filename = Path(uploaded_file.filename.replace("\\", "/")).name[:120]
        try:
            raw_data = read_uploaded_data(filename, uploaded_file.read())
            analyzed = run_full_pipeline(raw_data)
            import_id = save_analysis(current_app.config["DATABASE_PATH"], filename, analyzed,
                                      model_sha256=model_fingerprint(MODEL_PATH))
        except InputValidationError as exc:
            error = str(exc)
        else:
            return redirect(url_for("operations.upload", success=import_id))

    return render_template(
        "upload.html",
        imports=list_imports(current_app.config["DATABASE_PATH"]),
        error=error,
        review_token=session.get("review_token", ""),
    ), 400


def file_too_large(_error):
    if request.endpoint != "operations.upload":
        return "Request melebihi batas ukuran.", 413
    return render_template(
        "upload.html",
        imports=list_imports(current_app.config["DATABASE_PATH"]),
        error=f'File melebihi batas {current_app.config["UPLOAD_LIMIT_MB"]} MB.',
        review_token=session.get("review_token", ""),
    ), 413


@bp.route("/export")
def export():
    analyzed = load_processed_data().copy()
    for column in analyzed.select_dtypes(include="object").columns:
        analyzed[column] = analyzed[column].map(
            lambda value: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value
        )
    output = BytesIO()
    analyzed.to_excel(output, index=False, engine="openpyxl")
    output.seek(0)
    return send_file(
        output,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name="wise_analysis.xlsx",
    )


@bp.route("/reports")
def reports():
    branch = g.user["branch"] if current_app.config["AUTH_REQUIRED"] and g.user["role"] == "branch" else None
    imports = list_imports(current_app.config["DATABASE_PATH"], branch)
    selected = imports[0] if imports else None
    if request.args.get("import_id"):
        try:
            selected_id = int(request.args["import_id"])
        except ValueError:
            abort(404)
        selected = next((item for item in imports if item["id"] == selected_id), None)
        if selected is None:
            abort(404)
    outcomes, completed = list_outcomes(current_app.config["DATABASE_PATH"], selected["id"], branch) if selected else ([], 0)
    return render_template(
        "reports.html",
        imports=imports, selected=selected, outcomes=outcomes,
        completed=completed, summary=summarize_outcomes(outcomes),
    )


@bp.route("/model-monitoring")
def model_monitoring():
    branch = g.user["branch"] if current_app.config["AUTH_REQUIRED"] and g.user["role"] == "branch" else None
    batches = list_prediction_summaries(current_app.config["DATABASE_PATH"], branch)
    current_sha256 = model_fingerprint(MODEL_PATH)
    return render_template("model_monitoring.html", batches=batches,
                           current_sha256=current_sha256,
                           evaluations=list_model_evaluations(current_app.config["DATABASE_PATH"]) if is_admin() else None)
