"""Confirm native session IDs on the service's existing input resource."""


def confirm_native(session, native_id):
    persist = getattr(session, '_persist_native', None)
    if persist is not None and (session.fresh or session.native_id is None):
        persist(session.id, native_id)
    session.native_id, session.fresh = native_id, False
