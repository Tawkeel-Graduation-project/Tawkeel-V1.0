"""In-app notifications (SCRUM-570, story SCRUM-502).

``notify`` and ``link_for`` live in ``services.notifications.service``; they
are not re-exported here because ``app.db.models`` imports this package's types.
"""
