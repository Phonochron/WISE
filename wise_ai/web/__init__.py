"""Create and configure the WISE Flask application."""

import os
import secrets
from datetime import timedelta

from flask import Flask

from ..config import BASE_DIR
from . import accounts, api, operations
from .access import access_control, security_headers


def create_app(config: dict | None = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(BASE_DIR / "web" / "templates"),
        static_folder=str(BASE_DIR / "web" / "static"),
    )
    app.config.from_mapping(
        DATABASE_PATH=os.getenv("WISE_DATABASE_PATH", str(BASE_DIR / "instance" / "wise.db")),
        MAX_CONTENT_LENGTH=10 * 1024 * 1024,
        SECRET_KEY=os.getenv("WISE_SECRET_KEY") or secrets.token_hex(32),
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=os.getenv("WISE_SECURE_COOKIES", "false").lower() == "true",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        AUTH_REQUIRED=os.getenv("WISE_AUTH_REQUIRED", "false").lower() == "true",
    )
    if config is not None:
        app.config.update(config)

    app.before_request(access_control)
    app.after_request(security_headers)
    app.register_error_handler(413, operations.file_too_large)
    app.register_blueprint(accounts.bp)
    app.register_blueprint(operations.bp)
    app.register_blueprint(api.bp)
    return app
