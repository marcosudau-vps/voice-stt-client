"""DSW adapters of the settings page (one per authority)."""
from .admin import SAVED_KEY, SCOPE as ADMIN_SCOPE, AdminAdapter
from .app import AppActionsAdapter
from .connection import ConnectionAdapter
from .feedback import FeedbackAdapter
from .local import LocalAdapter
from .profile import ProfileAdapter

__all__ = ["ADMIN_SCOPE", "AdminAdapter", "AppActionsAdapter", "ConnectionAdapter", "FeedbackAdapter",
           "LocalAdapter", "ProfileAdapter", "SAVED_KEY"]
