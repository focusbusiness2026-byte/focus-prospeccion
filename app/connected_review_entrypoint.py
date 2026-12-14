"""Existing Render copy's entry point, based on the current official main."""
import os

from app.replica_runtime import activate_replica, waiting_app

if os.environ.get("REPLICA_ACTIVE") == "1":
    from app.config import get_settings
    app = activate_replica(get_settings(), os.environ)
else:
    app = waiting_app()
