"""Writes down what each AI agent changes.

An agent's request carries its key, so every record that request adds, edits or
deletes is noted when it is flushed. The entry is saved in the same transaction
as the change: neither can exist without the other.
"""
import json
from datetime import date, datetime, time

from flask import has_request_context, request
from sqlalchemy import event, inspect

from app import db
from app.models import AgentChange, Attachment, Vehicle
from app.utils import utcnow

# Bookkeeping that says nothing about what the agent did.
SKIPPED_FIELDS = {'id', 'user_id', 'owner_id', 'vehicle_id', 'created_at', 'updated_at'}

# Where a record keeps the words a person knows it by, best first.
LABEL_FIELDS = ('title', 'name', 'original_filename', 'description', 'content', 'station', 'purpose', 'location')


def _plain(value, column):
    if isinstance(value, datetime) and isinstance(column.type, db.Date):
        # A column default can be a moment; only its day is stored.
        value = value.date()
    if isinstance(value, (date, datetime, time)):
        return value.isoformat()
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _label(record):
    for field in LABEL_FIELDS:
        value = getattr(record, field, None)
        if value:
            return str(value)[:200]
    return None


def _vehicle_id(record):
    if isinstance(record, Vehicle):
        return record.id
    if isinstance(record, Attachment) and record.vehicle_id is None:
        # A receipt knows its vehicle only through the record it belongs to.
        parent = record.expense or record.fuel_log
        return parent.vehicle_id if parent else None
    return record.vehicle_id


def _changes(record, action):
    """``{field: [before, after]}``, leaving out what did not change."""
    state = inspect(record)
    changes = {}
    for column in state.mapper.column_attrs:
        if column.key in SKIPPED_FIELDS:
            continue
        if action == 'update':
            history = state.attrs[column.key].history
            if not history.has_changes():
                continue
            before = history.deleted[0] if history.deleted else None
            after = history.added[0] if history.added else None
        else:
            value = state.dict.get(column.key)
            before, after = (None, value) if action == 'create' else (value, None)
        if before != after:
            changes[column.key] = [_plain(value, column.columns[0]) for value in (before, after)]
    return changes


@event.listens_for(db.session, 'after_flush')
def _note_agent_changes(session, flush_context):
    key = getattr(request, 'agent_key', None) if has_request_context() else None
    if key is None:
        return
    rows = []
    for action, records in (('create', session.new), ('update', session.dirty),
                            ('delete', session.deleted)):
        for record in records:
            if not (isinstance(record, Vehicle) or hasattr(record, 'vehicle_id')):
                continue
            changes = _changes(record, action)
            if action == 'update' and not changes:
                continue
            rows.append({
                'user_id': key['user_id'],
                'key_name': key['name'],
                'action': action,
                'record_type': record.__tablename__,
                'record_id': record.id,
                'vehicle_id': _vehicle_id(record),
                'label': _label(record),
                'changes': json.dumps(changes, ensure_ascii=False),
                'created_at': utcnow(),
            })
    if rows:
        session.connection().execute(AgentChange.__table__.insert(), rows)
