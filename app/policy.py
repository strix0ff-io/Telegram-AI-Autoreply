from datetime import timedelta

from app.models import now
from app.schemas import ContactSettings


def eligible(owner, cv, conn, settings, job) -> str | None:
    contact = ContactSettings(**cv.settings)
    if not settings.enabled:
        return "disabled"
    if not conn or not conn.enabled or not conn.can_reply or conn.owner_id != owner.id:
        return "connection_not_authorized"
    if not contact.enabled or contact.blacklisted:
        return "contact_blocked"
    if settings.access_mode == "whitelist" and not contact.whitelisted:
        return "not_whitelisted"
    if job.revision != cv.revision or job.settings_revision != owner.settings_revision:
        return "superseded"
    if not cv.last_incoming or now() - cv.last_incoming >= timedelta(hours=24):
        return "reply_window_expired"
    if cv.paused_until and cv.paused_until > now():
        return "manual_pause"
    return None
