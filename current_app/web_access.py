"""Role guards for routes using the Flask-Login unauthorized handler."""

from functools import wraps

from flask import abort, current_app
from flask_login import current_user


def roles_required(*roles):
    def wrapper(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return current_app.login_manager.unauthorized()
            if current_user.role not in roles:
                abort(403)  # Forbidden
            return f(*args, **kwargs)
        return wrapped
    return wrapper


def role_required_minimum(min_role):
    def decorator(f):
        @wraps(f)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                return current_app.login_manager.unauthorized()
            # If the user's role < the minimum, forbid access
            if current_user.role < min_role:
                abort(403)
            return f(*args, **kwargs)
        return wrapper
    return decorator
