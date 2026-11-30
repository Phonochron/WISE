"""Account, authentication, and administration routes."""

import hashlib
import re
import secrets
import time
from threading import Lock

from flask import Blueprint, abort, current_app, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from ..config import is_postgres_url
from ..data_store import (
    TeamJoinError, clear_auth_attempts, create_signup_request, get_active_import, get_user_by_name, list_imports,
    list_model_evaluations, list_signup_requests, list_users, record_auth_attempt, resolve_signup_request, save_team_invite, save_user,
)
from ..data_store import join_team as redeem_team_invite
from .access import client_rate_key, is_admin

bp = Blueprint("accounts", __name__)


@bp.record_once
def _initialize_rate_limit(state):
    state.app.extensions["wise_auth_attempts"] = ({}, Lock())


def _allow_attempt(key: str) -> bool:
    database = current_app.config["DATABASE_PATH"]
    if is_postgres_url(database):
        return record_auth_attempt(database, hashlib.sha256(key.encode()).hexdigest())
    attempts, lock = current_app.extensions["wise_auth_attempts"]
    now = time.monotonic()
    with lock:
        recent = [stamp for stamp in attempts.get(key, []) if now - stamp < 300]
        if len(recent) >= 10:
            return False
        attempts[key] = [*recent, now]
        return True


def _reset_attempts(key: str) -> None:
    database = current_app.config["DATABASE_PATH"]
    if is_postgres_url(database):
        clear_auth_attempts(database, hashlib.sha256(key.encode()).hexdigest())
    else:
        attempts, lock = current_app.extensions["wise_auth_attempts"]
        with lock:
            attempts.pop(key, None)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if not current_app.config["AUTH_REQUIRED"]:
        return redirect(url_for("operations.index"))
    if request.method == "GET":
        session["login_token"] = secrets.token_urlsafe(32)
        return render_template("login.html", login_token=session["login_token"])
    token = request.form.get("login_token", "")
    if not token or not secrets.compare_digest(token, session.get("login_token", "")):
        abort(400)
    key = client_rate_key()
    if not _allow_attempt(key):
        return render_template("login.html", login_token=token, error="Terlalu banyak percobaan. Coba lagi dalam 5 menit."), 429
    username = request.form.get("username", "").strip()[:80]
    password = request.form.get("password", "")
    user = get_user_by_name(current_app.config["DATABASE_PATH"], username)
    if user is None or len(password) > 1024 or not check_password_hash(user["password_hash"], password):
        return render_template("login.html", login_token=token, error="Username atau password tidak valid."), 401
    _reset_attempts(key)
    session.clear()
    session["user_id"] = user["id"]
    session.permanent = True
    return redirect(url_for("accounts.admin" if user["role"] == "admin" else "operations.dashboard"))


@bp.route("/signup", methods=["GET", "POST"])
def signup():
    if not current_app.config["AUTH_REQUIRED"]:
        return redirect(url_for("operations.index"))
    if request.method == "GET":
        session["signup_token"] = secrets.token_urlsafe(32)
        return render_template("signup.html", signup_token=session["signup_token"])
    token = request.form.get("signup_token", "")
    session_token = session.get("signup_token", "")
    if not token or not secrets.compare_digest(token, session_token):
        current_app.logger.warning(
            "signup rejected: session_cookie_present=%s session_token_present=%s form_token_present=%s",
            current_app.config["SESSION_COOKIE_NAME"] in request.cookies,
            bool(session_token),
            bool(token),
        )
        return render_template("signup.html", error="Sesi pendaftaran tidak valid. Buka formulir baru untuk mencoba lagi."), 400
    key = "signup:" + client_rate_key()
    if not _allow_attempt(key):
        return render_template("signup.html", signup_token=token, error="Terlalu banyak percobaan. Coba lagi dalam 5 menit."), 429
    username = request.form.get("username", "").strip()
    branch = request.form.get("branch", "").strip()
    password = request.form.get("password", "")
    confirmation = request.form.get("confirm_password", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username):
        error = "Username harus 3–80 karakter: huruf, angka, titik, garis bawah, atau tanda hubung."
    elif not branch or len(branch) > 120:
        error = "Nama cabang harus diisi (maksimal 120 karakter)."
    elif not 12 <= len(password) <= 1024:
        error = "Password harus 12–1024 karakter."
    elif password != confirmation:
        error = "Konfirmasi password tidak sesuai."
    elif not create_signup_request(current_app.config["DATABASE_PATH"], username, generate_password_hash(password), branch):
        error = "Username sudah digunakan atau menunggu persetujuan."
    else:
        session.pop("signup_token", None)
        return redirect(url_for("accounts.login", registered=1))
    return render_template("signup.html", signup_token=token, error=error), 400


@bp.route("/join", methods=["GET", "POST"])
def join_team():
    if not current_app.config["AUTH_REQUIRED"]:
        return redirect(url_for("operations.index"))
    if request.method == "GET":
        session["join_token"] = secrets.token_urlsafe(32)
        return render_template("join.html", token=session["join_token"])
    token = request.form.get("join_token", "")
    if not token or not secrets.compare_digest(token, session.get("join_token", "")):
        abort(400)
    if not _allow_attempt("join:" + client_rate_key()):
        return render_template("join.html", token=token, error="Terlalu banyak percobaan. Coba lagi dalam 5 menit."), 429
    code = request.form.get("code", "").strip()
    full_name = request.form.get("full_name", "").strip()
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{32}", code):
        error = "Masukkan kode undangan dari pengelola cabang."
    elif not 1 <= len(full_name) <= 120 or not full_name.isprintable():
        error = "Masukkan nama lengkap hingga 120 karakter."
    elif not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username):
        error = "Gunakan 3?80 huruf, angka, titik, garis bawah, atau tanda hubung untuk nama pengguna."
    elif not 12 <= len(password) <= 1024:
        error = "Gunakan kata sandi minimal 12 karakter."
    else:
        try:
            user_id = redeem_team_invite(
                current_app.config["DATABASE_PATH"], code, username, full_name,
                generate_password_hash(password), int(time.time()),
            )
        except TeamJoinError as exc:
            error = str(exc)
        else:
            session.clear()
            session["user_id"] = user_id
            session.permanent = True
            return redirect(url_for("operations.dashboard"), code=303)
    return render_template("join.html", token=token, error=error, full_name=full_name, username=username), 400


@bp.route("/logout", methods=["POST"])
def logout():
    token = request.form.get("review_token", "")
    if not token or not secrets.compare_digest(token, session.get("review_token", "")):
        abort(400)
    session.clear()
    return redirect(url_for("accounts.login"))


@bp.route("/account", methods=["GET", "POST"])
def account():
    if not current_app.config["AUTH_REQUIRED"]:
        abort(404)
    error = None
    if request.method == "POST":
        token = request.form.get("review_token", "")
        if not token or not secrets.compare_digest(token, session.get("review_token", "")):
            abort(400)
        current = request.form.get("current_password", "")
        password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        if not check_password_hash(g.user["password_hash"], current):
            error = "Password saat ini tidak sesuai."
        elif not 12 <= len(password) <= 1024:
            error = "Password baru harus 12–1024 karakter."
        elif password != confirmation:
            error = "Konfirmasi password baru tidak sesuai."
        elif password == current:
            error = "Password baru harus berbeda dari password saat ini."
        else:
            save_user(current_app.config["DATABASE_PATH"], g.user["username"],
                      generate_password_hash(password), g.user["role"], g.user["branch"])
            return redirect(url_for("accounts.account", saved=1))
    return render_template("account.html", error=error, saved=request.args.get("saved") == "1",
                           review_token=session["review_token"]), 400 if error else 200


def _admin_page(error: str | None = None, status: int = 200, invite_code: str | None = None):
    database = current_app.config["DATABASE_PATH"]
    return render_template(
        "admin.html", invite_code=invite_code, users=list_users(database), signup_requests=list_signup_requests(database),
        imports=list_imports(database)[:5],
        evaluations=list_model_evaluations(database, limit=5),
        active_import=get_active_import(database), review_token=session["review_token"],
        saved=request.args.get("saved") == "1", error=error,
    ), status


@bp.route("/admin")
def admin():
    if not current_app.config["AUTH_REQUIRED"]:
        abort(404)
    if not is_admin():
        abort(403)
    return _admin_page()


@bp.route("/admin/users", methods=["POST"])
def admin_save_user():
    if not current_app.config["AUTH_REQUIRED"] or not is_admin():
        abort(403)
    token = request.form.get("review_token", "")
    if not token or not secrets.compare_digest(token, session.get("review_token", "")):
        abort(400)
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    role = request.form.get("role", "")
    branch = request.form.get("branch", "").strip() or None
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,80}", username):
        return _admin_page("Username harus 3–80 karakter: huruf, angka, titik, garis bawah, atau tanda hubung.", 400)
    if len(password) < 12 or len(password) > 1024:
        return _admin_page("Password harus 12–1024 karakter.", 400)
    if role not in {"admin", "branch"} or (role == "admin" and branch) or (role == "branch" and (not branch or len(branch) > 120)):
        return _admin_page("Pilih peran yang valid. Akun cabang harus memiliki nama cabang yang tepat.", 400)
    existing = get_user_by_name(current_app.config["DATABASE_PATH"], username)
    if existing and existing["role"] == "admin" and role != "admin":
        admins = [user for user in list_users(current_app.config["DATABASE_PATH"]) if user["role"] == "admin"]
        if len(admins) == 1 or existing["id"] == g.user["id"]:
            return _admin_page("Akun admin terakhir atau akun Anda sendiri tidak dapat diubah menjadi petugas cabang.", 400)
    save_user(current_app.config["DATABASE_PATH"], username, generate_password_hash(password), role, branch)
    return redirect(url_for("accounts.admin", saved=1))


@bp.route("/admin/signup/<int:request_id>", methods=["POST"])
def admin_resolve_signup(request_id: int):
    if not current_app.config["AUTH_REQUIRED"] or not is_admin():
        abort(403)
    token = request.form.get("review_token", "")
    if not token or not secrets.compare_digest(token, session.get("review_token", "")):
        abort(400)
    decision = request.form.get("decision", "")
    if decision not in {"approve", "reject"}:
        abort(400)
    if not resolve_signup_request(current_app.config["DATABASE_PATH"], request_id, decision == "approve"):
        abort(404)
    return redirect(url_for("accounts.admin", reviewed=1))



@bp.route("/admin/invites", methods=["POST"])
def admin_create_invite():
    if not current_app.config["AUTH_REQUIRED"] or not is_admin():
        abort(403)
    token = request.form.get("review_token", "")
    if not token or not secrets.compare_digest(token, session.get("review_token", "")):
        abort(400)
    branch = request.form.get("branch", "").strip()
    if not 1 <= len(branch) <= 120 or not branch.isprintable():
        return _admin_page("Isi nama cabang sesuai data stok.", 400)
    code = secrets.token_urlsafe(24)
    save_team_invite(current_app.config["DATABASE_PATH"], code, branch, int(time.time()) + 7 * 86400)
    return _admin_page(invite_code=code)
