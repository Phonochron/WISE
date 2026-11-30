"""Create and configure the WISE Flask application."""

import os
import secrets
from datetime import timedelta

from flask import Flask, g

from ..config import BASE_DIR, get_database_location, is_postgres_url
from ..data_store import request_database_scope
from . import accounts, api, operations
from .access import access_control, security_headers


def create_app(config: dict | None = None) -> Flask:
    on_vercel = os.getenv("VERCEL") == "1" and os.getenv("VERCEL_ENV") != "development"
    database = get_database_location()
    secret = os.getenv("WISE_SECRET_KEY")
    if on_vercel:
        if not is_postgres_url(database):
            raise RuntimeError("Set WISE_DATABASE_URL to a PostgreSQL connection URL")
        if not secret or len(secret) < 32:
            raise RuntimeError("Set a persistent WISE_SECRET_KEY with at least 32 characters")

    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "web" / "templates"),
        static_folder=str(BASE_DIR / "public" / "static"),
        static_url_path="/static",
    )
    app.config.from_mapping(
        DATABASE_PATH=database,
        ON_VERCEL=on_vercel,
        UPLOAD_LIMIT_MB=4 if on_vercel else 10,
        MAX_CONTENT_LENGTH=4_000_000 if on_vercel else 10 * 1024 * 1024,
        SECRET_KEY=secret or secrets.token_hex(32),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=on_vercel or os.getenv("WISE_SECURE_COOKIES", "false").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        AUTH_REQUIRED=on_vercel or os.getenv("WISE_AUTH_REQUIRED", "false").lower() == "true",
    )
    if config is not None:
        app.config.update(config)

    @app.before_request
    def open_database_scope():
        scope = request_database_scope()
        scope.__enter__()
        g.database_scope = scope

    @app.teardown_request
    def close_database_scope(_error):
        scope = g.pop("database_scope", None)
        if scope is not None:
            scope.__exit__(None, None, None)

    app.before_request(access_control)
    app.after_request(security_headers)
    app.register_error_handler(413, operations.file_too_large)
    app.register_blueprint(accounts.bp)
    app.register_blueprint(operations.bp)
    app.register_blueprint(api.bp)
    return app
