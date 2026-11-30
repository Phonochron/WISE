"""Request security and branch access rules."""

import ipaddress
import os
import secrets
import time

import pandas as pd
from flask import abort, current_app, g, jsonify, redirect, request, session, url_for

from ..data_store import get_user_by_id


def is_admin() -> bool:
    return not g.demo and (not current_app.config["AUTH_REQUIRED"] or bool(g.user and g.user["role"] == "admin"))


def client_rate_key() -> str:
    """Use the platform-provided client IP when behind a managed proxy."""
    if current_app.config["ON_VERCEL"] or os.getenv("RAILWAY_ENVIRONMENT_ID"):
        header = "X-Vercel-Forwarded-For" if current_app.config["ON_VERCEL"] else "X-Real-IP"
        forwarded = request.headers.get(header, "")
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return request.remote_addr or "unknown"


def branch_scope(frame: pd.DataFrame) -> pd.DataFrame:
    if not g.demo and current_app.config["AUTH_REQUIRED"] and g.user["role"] == "branch":
        return frame.loc[frame["Branch"] == g.user["branch"]].copy()
    return frame


def check_product_scope(product: dict) -> None:
    if not g.demo and current_app.config["AUTH_REQUIRED"] and g.user["role"] == "branch" and product.get("Branch") != g.user["branch"]:
        abort(404)


def access_control():
    g.started_at = time.perf_counter()
    g.csp_nonce = secrets.token_urlsafe(16)
    g.user = None
    g.demo = bool(request.view_args and request.view_args.get("demo"))
    if request.path == "/api/predict" and request.content_length is not None and request.content_length > 8192:
        return jsonify({"error": "Prediction payload exceeds 8 KB"}), 413
    if request.path in {"/login", "/signup", "/join"} and request.method == "POST" and request.content_length is not None and request.content_length > 4096:
        abort(413)
    if g.demo or not current_app.config["AUTH_REQUIRED"]:
        return None
    if request.endpoint in {"static", "accounts.login", "accounts.signup", "accounts.join_team", "operations.health", "api.api_predict"}:
        return None
    user_id = session.get("user_id")
    if isinstance(user_id, int):
        g.user = get_user_by_id(current_app.config["DATABASE_PATH"], user_id)
    if request.endpoint == "operations.index" and g.user is None:
        return None
    if g.user is None:
        session.clear()
        if request.path.startswith("/api/"):
            return jsonify({"error": "Authentication required"}), 401
        return redirect(url_for("accounts.login"))
    if "review_token" not in session:
        session["review_token"] = secrets.token_urlsafe(32)
    if request.endpoint in {"operations.upload", "operations.export"} and not is_admin():
        abort(403)
    return None


def security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src 'self' 'nonce-{g.csp_nonce}' https://cdn.jsdelivr.net; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; "
        "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
    )
    response.headers["Cache-Control"] = "private, no-store" if current_app.config["AUTH_REQUIRED"] else "no-store"
    if request.path.startswith("/api/") or request.method == "POST":
        current_app.logger.info("request method=%s path=%s status=%s duration_ms=%.1f",
                        request.method, request.path, response.status_code,
                        (time.perf_counter() - g.started_at) * 1000)
    return response
