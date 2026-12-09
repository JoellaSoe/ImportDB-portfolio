"""The web login, TOTP challenge, account, and user-administration handlers."""

import logging
import os
import secrets
import time

from flask import abort, current_app, flash, redirect, render_template, request, send_from_directory, session, url_for
from flask_login import UserMixin, current_user, login_required, login_user, logout_user
from werkzeug.security import check_password_hash, generate_password_hash

from auth_security import password_strength_errors, pending_2fa_is_valid, safe_next_path, verify_totp
from db import execute_insert, execute_query, fetch_all, fetch_one
from forms import ChangePasswordForm, CreateUserForm
from roles import ROLE_ADMIN, ROLE_SUPERUSER, ROLE_USER
from security import pii_access_required

DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(32))


@login_required
def change_password():
    # Never allow password changes in demo
    if os.getenv("DEMO_MODE") == "1":
        abort(403)

    form = ChangePasswordForm()

    if form.validate_on_submit():
        row = fetch_one(
            "SELECT id, username, password_hash FROM users WHERE id = %s",
            (current_user.id,),
        )
        if not row:
            flash("User not found.", "error")
            return redirect(url_for('index'))

        if not check_password_hash(row['password_hash'], form.current_password.data):
            form.current_password.errors.append("Current password is incorrect.")
            return render_template('account_change_password.html', form=form), 400

        policy_errors = password_strength_errors(form.new_password.data, row["username"])
        if policy_errors:
            form.new_password.errors.extend(policy_errors)
            return render_template('account_change_password.html', form=form), 400

        if check_password_hash(row['password_hash'], form.new_password.data):
            form.new_password.errors.append("Choose a password you have not already been using.")
            return render_template('account_change_password.html', form=form), 400

        new_hash = generate_password_hash(form.new_password.data)
        updated = execute_query(
            """
            UPDATE users
            SET password_hash = %s,
                must_change_password = 0,
                password_changed_at = UTC_TIMESTAMP()
            WHERE id = %s
            """,
            (new_hash, current_user.id)
        )
        if not updated:
            flash("Password could not be updated.", "error")
            return render_template('account_change_password.html', form=form), 500

        logout_user()
        session.clear()
        flash("Password updated. Please log in again.", "success")
        return redirect(url_for('login'))

    return render_template('account_change_password.html', form=form)


@login_required
@pii_access_required
def manage_users():
    if os.getenv("DEMO_MODE") == "1":
        abort(403)

    form = CreateUserForm()
    if form.validate_on_submit():
        username = form.username.data.strip()
        role = form.role.data

        if role not in (ROLE_USER, ROLE_ADMIN):
            abort(400)

        policy_errors = password_strength_errors(form.password.data, username)
        if policy_errors:
            form.password.errors.extend(policy_errors)
        elif fetch_one("SELECT id FROM users WHERE username = %s", (username,)):
            form.username.errors.append("That username already exists.")
        else:
            user_id = execute_insert(
                """
                INSERT INTO users
                    (username, password_hash, role, must_change_password, password_changed_at, is_active)
                VALUES (%s, %s, %s, 1, NULL, 1)
                """,
                (username, generate_password_hash(form.password.data), role),
            )
            if user_id is not None:
                flash(f"User {username} created. They must change their password at first login.", "success")
                return redirect(url_for("manage_users"))

            flash("The user could not be created.", "error")

    users = fetch_all(
        """
        SELECT id, username, role, must_change_password, password_changed_at, is_active
        FROM users
        ORDER BY is_active DESC, username
        """
    )
    return render_template("admin_users.html", form=form, users=users)


def editable_user(user_id):
    user = fetch_one(
        "SELECT id, username, role, is_active FROM users WHERE id = %s",
        (user_id,),
    )
    if not user:
        abort(404)
    if int(user.get("role") or 0) == ROLE_SUPERUSER:
        abort(403)
    return user


@login_required
@pii_access_required
def update_user_role(user_id):
    if os.getenv("DEMO_MODE") == "1":
        abort(403)

    user = editable_user(user_id)
    role = request.form.get("role", type=int)
    if role not in (ROLE_USER, ROLE_ADMIN):
        abort(400)

    if not execute_query(
        "UPDATE users SET role = %s WHERE id = %s AND role <> %s",
        (role, user_id, ROLE_SUPERUSER),
    ):
        flash("The role could not be updated.", "error")
    else:
        role_name = "Admin" if role == ROLE_ADMIN else "User"
        flash(f"{user['username']} is now a {role_name}.", "success")
    return redirect(url_for("manage_users"))


@login_required
@pii_access_required
def update_user_status(user_id):
    if os.getenv("DEMO_MODE") == "1":
        abort(403)

    user = editable_user(user_id)
    action = request.form.get("action")
    if action not in {"activate", "deactivate"}:
        abort(400)

    is_active = action == "activate"
    if not execute_query(
        "UPDATE users SET is_active = %s WHERE id = %s AND role <> %s",
        (is_active, user_id, ROLE_SUPERUSER),
    ):
        flash("The account status could not be updated.", "error")
    else:
        state = "reactivated" if is_active else "removed"
        flash(f"{user['username']} was {state}.", "success")
    return redirect(url_for("manage_users"))


def favicon():
    return send_from_directory(
        os.path.join(current_app.root_path, 'static'),
        'favicon.png',
        mimetype='image/png'
    )


class User(UserMixin):
    def __init__(self, id, username, role, must_change_password=False, is_active=True):
        self.id = id
        self.username = username
        self.role = int(role or 0)
        self.must_change_password = bool(must_change_password)
        self.active = bool(is_active)

    @property
    def is_active(self):
        return self.active

    def get_id(self):
        return str(self.id)


def user_from_row(row):
    return User(
        row["id"],
        row["username"],
        row.get("role"),
        row.get("must_change_password", False),
        row.get("is_active", True),
    )


def finish_login(user, two_factor_verified=False):
    session.clear()
    login_user(user, remember=False, fresh=True)
    session.permanent = True
    session["auth_time"] = int(time.time())
    session["two_factor_verified"] = bool(two_factor_verified)


def post_login_destination(user, next_path=None):
    if user.must_change_password:
        return url_for("change_password")
    return safe_next_path(next_path, url_for("search_results"))


def login():
    if current_user.is_authenticated:
        return redirect(post_login_destination(current_user, request.args.get("next")))

    if request.method == 'POST':
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        next_path = safe_next_path(request.form.get("next"), url_for("search_results"))
        session.clear()

        user_data = fetch_one(
            """
            SELECT id, username, password_hash, role, must_change_password, is_active
            FROM users
            WHERE username = %s AND is_active = 1
            """,
            (username,),
        )
        stored_hash = user_data["password_hash"] if user_data else DUMMY_PASSWORD_HASH
        credentials_valid = check_password_hash(stored_hash, password)

        if not user_data or not credentials_valid:
            flash('Invalid username or password.', 'error')
            return render_template('login.html', next_path=next_path), 401

        user = user_from_row(user_data)
        if user.role == ROLE_SUPERUSER:
            if not current_app.config.get("SUPERUSER_TOTP_SECRET"):
                logging.critical("Superuser login blocked: SUPERUSER_TOTP_SECRET is not configured")
                flash("Superuser two-factor authentication is not configured.", "error")
                return render_template('login.html', next_path=next_path), 503

            session.clear()
            session["pending_2fa_user_id"] = user.id
            session["pending_2fa_started_at"] = time.time()
            session["pending_2fa_next"] = next_path
            return redirect(url_for("two_factor_login"))

        finish_login(user, two_factor_verified=False)
        return redirect(post_login_destination(user, next_path))

    return render_template(
        'login.html',
        next_path=safe_next_path(request.args.get("next"), url_for("search_results")),
    )


def two_factor_login():
    pending_user_id = session.get("pending_2fa_user_id")
    if not pending_user_id or not pending_2fa_is_valid(session.get("pending_2fa_started_at")):
        session.clear()
        flash("Your two-factor login expired. Please sign in again.", "error")
        return redirect(url_for("login"))

    user_data = fetch_one(
        """
        SELECT id, username, password_hash, role, must_change_password, is_active
        FROM users
        WHERE id = %s AND is_active = 1
        """,
        (pending_user_id,),
    )
    if not user_data or int(user_data.get("role") or 0) != ROLE_SUPERUSER:
        session.clear()
        abort(403)

    if request.method == 'POST':
        code = request.form.get("code") or ""
        if not verify_totp(current_app.config.get("SUPERUSER_TOTP_SECRET"), code):
            flash("Invalid authentication code.", "error")
            return render_template("login_2fa.html"), 401

        next_path = safe_next_path(
            session.get("pending_2fa_next"),
            url_for("search_results"),
        )
        user = user_from_row(user_data)
        finish_login(user, two_factor_verified=True)
        session["two_factor_verified_at"] = int(time.time())
        return redirect(post_login_destination(user, next_path))

    return render_template("login_2fa.html")


def load_user(user_id):
    user_data = fetch_one(
        """
        SELECT id, username, role, must_change_password, is_active
        FROM users
        WHERE id = %s AND is_active = 1
        """,
        (user_id,),
    )
    return user_from_row(user_data) if user_data else None


@login_required
def logout():
    logout_user()
    session.clear()
    return redirect(url_for('login'))


def unauthorized(e):
    return redirect(url_for('login'))


def forbidden(e):
    return render_template('403.html'), 403
