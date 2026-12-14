"""Keep records governed by the retired Channels service out of external listener APIs.

Read existing markers only. Without the service's grants and retention checks,
a linked record cannot safely fall back to ordinary interface or intake access.
"""


def _has(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def require_legacy_admission(con, *, provider=None, account=None, adapter=None):
    if not _has(con, 'channel_sources'):
        return
    if adapter is not None:
        match = con.execute('SELECT 1 FROM channel_sources WHERE adapter_id=?', (adapter,))
    else:
        provider = 'gmail' if provider == 'email' else provider
        match = con.execute('SELECT 1 FROM channel_sources WHERE provider=? AND account_ref=?', (provider, account))
    if match.fetchone():
        raise PermissionError('source reserved by a previous Channels installation')


def require_legacy_access(con, receipt_id):
    if _has(con, 'channel_messages') and con.execute(
            'SELECT 1 FROM channel_messages WHERE intake_receipt_id=?', (receipt_id,)).fetchone():
        raise PermissionError('restricted legacy receipt')


def require_request_access(con, request_id):
    if _has(con, 'channel_legacy_refs') and con.execute(
            "SELECT 1 FROM channel_legacy_refs WHERE system='interface' AND old_id=? AND new_kind='message'",
            (str(request_id),)).fetchone():
        raise PermissionError('restricted legacy request')


def visible_requests(con):
    """Filter before LIMIT so hidden requests cannot block later ones."""
    if not _has(con, 'channel_legacy_refs'):
        return ''
    return (" AND NOT EXISTS (SELECT 1 FROM channel_legacy_refs WHERE system='interface'"
            " AND old_id=CAST(interface_requests.id AS TEXT) AND new_kind='message') ")


def visible_events(con, table="intake_events"):
    if table not in ("intake_events", "intake_decisions", "intake_notifications", "e"):
        raise ValueError("unknown receipt table")
    if not _has(con, 'channel_messages'):
        return ''
    return (' AND NOT EXISTS (SELECT 1 FROM channel_messages'
            f' WHERE intake_receipt_id={table}.receipt_id) ')


def restricted_draft(con, row):
    if any(key in row.keys() and row[key] is not None for key in ('payload_hash', 'payload_json')):
        return True
    if row['receipt_id'] is not None and _has(con, 'channel_messages') and con.execute(
            'SELECT 1 FROM channel_messages WHERE intake_receipt_id=?', (row['receipt_id'],)).fetchone():
        return True
    provider = 'gmail' if row['provider'] == 'email' else row['provider']
    return _has(con, 'channel_sources') and con.execute(
        'SELECT 1 FROM channel_sources WHERE provider=? AND (account_ref=? OR id=?)',
        (provider, row['sender'], row['sender'])).fetchone() is not None


def legacy_interface(con, operation, *, runtime=None, actor=None, payload=None):
    """Dispatch authenticated listener operations and enforce workflow ownership."""
    from . import interface, workflow_runs
    payload = dict(payload or {})
    if operation == 'list':
        return interface.list_interfaces(con)
    if operation in ('rebind', 'submit'):
        return getattr(interface, operation)(con, runtime, **payload)
    if operation in ('reply', 'dismiss'):
        workflow_runs.guard_interface_reply(con, payload.get('request_id'), actor)
    if operation in ('requests', 'reply', 'dismiss'):
        return getattr(interface, operation)(con, actor, **payload)
    if operation in ('register', 'fetch', 'ack', 'deregister'):
        return getattr(interface, operation)(con, **payload)
    raise ValueError('unknown interface operation')
