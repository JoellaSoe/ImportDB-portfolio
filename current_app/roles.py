from functools import wraps
from flask import abort
from flask_login import current_user

ROLE_USER = 0
ROLE_ADMIN = 1
ROLE_SUPERUSER = 2

def role_required_minimum(min_role):
    """
    Decorator to restrict access to users with at least the given role.
    Assumes current_user has a .role attribute (int).
    """
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                abort(401)
            if getattr(current_user, "role", ROLE_USER) < min_role:
                abort(403)
            return f(*args, **kwargs)
        return wrapped
    return decorator
