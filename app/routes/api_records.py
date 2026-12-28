"""Public API v1 for maintenance schedules, reminders, parts and notes.

The four record types share one set of rules (who may see them, paging,
validation, error shapes), so each is described by a :class:`Resource` and the
list, create, read, update and delete routes come from that description. Also
here: the vehicle summary and history that give an integration the whole
picture in one call.
"""
from datetime import date, datetime
from urllib.parse import urlparse

from flask import jsonify, request
from werkzeug.exceptions import BadRequest

from app import db
from app.models import (
    MAINTENANCE_TYPES, MaintenanceSchedule, Note, PART_TYPES, RECURRENCE_OPTIONS,
    REMINDER_TYPES, Reminder, Vehicle, VehiclePart,
)
from app.routes.api import api_auth_required, bp, get_api_user
from app.services.maintenance_log import complete_schedule, record_completion
from app.services.maintenance_reminders import close_open_reminders, sync_schedule
from app.services.vehicle_history import vehicle_history

MAX_LIMIT = 500


class ApiError(Exception):
    def __init__(self, message, code='validation_error', status=400):
        super().__init__(message)
        self.response = {'error': message, 'code': code}
        self.status = status


@bp.errorhandler(ApiError)
def _api_error(error):
    return jsonify(error.response), error.status


# ---------------------------------------------------------------------------
# Field types: each takes the JSON value and returns the column value
# ---------------------------------------------------------------------------

class Field:
    """One writable field. ``schema`` is its JSON Schema, also used by the MCP tools."""

    def __init__(self, schema, parse, required=False):
        self.schema = schema
        self.parse = parse
        self.required = required


def text(description, length=None, required=False):
    def parse(name, value):
        if not isinstance(value, str):
            raise ApiError(f'{name} must be text')
        value = value.strip()
        if length and len(value) > length:
            raise ApiError(f'{name} must be at most {length} characters')
        return value or None
    schema = {'type': 'string', 'description': description}
    if length:
        schema['maxLength'] = length
    return Field(schema, parse, required)


def url(description, length):
    base = text(description, length)

    def parse(name, value):
        value = base.parse(name, value)
        # The page shows it as a link, so only web addresses are allowed.
        if value and urlparse(value).scheme.lower() not in ('http', 'https'):
            raise ApiError(f'{name} must start with http:// or https://')
        return value
    return Field(base.schema, parse)


def number(description, integer=False, minimum=0):
    def parse(name, value):
        valid = isinstance(value, (int, float)) and not isinstance(value, bool)
        if valid and integer:
            valid = value == int(value) if abs(value) < 1e12 else False
        # The upper bound also rejects NaN and infinity.
        if not valid or not minimum <= value < 1e12:
            kind = 'a whole number' if integer else 'a number'
            raise ApiError(f'{name} must be {kind} of at least {minimum}')
        return int(value) if integer else float(value)
    schema = {'type': 'integer' if integer else 'number', 'minimum': minimum,
              'description': description}
    return Field(schema, parse)


def day(description, required=False):
    def parse(name, value):
        try:
            return datetime.strptime(value, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            raise ApiError(f'{name} must be a date like 2026-01-31') from None
    return Field({'type': 'string', 'format': 'date', 'description': description}, parse, required)


def flag(description):
    def parse(name, value):
        if not isinstance(value, bool):
            raise ApiError(f'{name} must be true or false')
        return value
    return Field({'type': 'boolean', 'description': description}, parse)


def choice(description, options, required=False):
    keys = [option[0] for option in options]

    def parse(name, value):
        if value not in keys:
            raise ApiError(f'{name} must be one of: {", ".join(keys)}')
        return value
    return Field({'type': 'string', 'enum': keys, 'description': description}, parse, required)


# ---------------------------------------------------------------------------
# What differs between the record types
# ---------------------------------------------------------------------------

class Resource:
    """``name`` is the word in the route and the list key, ``single`` one of them."""

    # Fields that a null may not clear, because the app relies on a value.
    keep = ()

    def __init__(self, name, single, model, fields, order):
        self.name = name
        self.single = single
        self.model = model
        self.fields = fields
        self.order = order

    def before_save(self, record, changed, user):
        """Finish a new or edited record whose fields have been set."""

    def before_delete(self, record, user):
        """Tidy up whatever depends on a record about to be deleted."""

    def read(self, data, creating):
        """Validated column values for the known fields in ``data``."""
        unknown = sorted(set(data) - set(self.fields))
        if unknown:
            raise ApiError(f'Unknown field: {", ".join(unknown)}. '
                           f'Allowed: {", ".join(self.fields)}')
        values = {}
        for name, field in self.fields.items():
            if name in data:
                value = data[name]
                if value is not None:
                    value = field.parse(name, value)
                if value is None and name in self.keep:
                    raise ApiError(f'{name} cannot be empty')
                values[name] = value
            if field.required and (creating or name in data) and values.get(name) is None:
                raise ApiError(f'{name} is required')
        return values


class MaintenanceResource(Resource):
    keep = ('auto_remind', 'remind_days_before', 'remind_miles_before', 'is_active')
    CYCLE = {'interval_km', 'interval_miles', 'interval_hours', 'interval_months',
             'last_performed_date', 'last_performed_odometer'}

    def before_save(self, record, changed, user):
        if self.CYCLE & set(changed):
            # Start over, so a removed interval does not leave its old due point.
            record.next_due_date = record.next_due_odometer = None
            record.calculate_next_due()
            if record.next_due_date is None and record.interval_months:
                from dateutil.relativedelta import relativedelta
                record.next_due_date = date.today() + relativedelta(months=record.interval_months)
        record_completion(record, user.id)
        db.session.flush()
        sync_schedule(record)

    def before_delete(self, record, user):
        record_completion(record, user.id)
        close_open_reminders(record)


class ReminderResource(Resource):
    keep = ('recurrence', 'recurrence_interval', 'notify_days_before')

    def before_save(self, record, changed, user):
        if 'due_date' in changed:
            record.due_by_date = record.due_date is not None
        if (record.recurrence or 'none') != 'none' and record.due_odometer is not None:
            raise ApiError('A repeating reminder goes by date only. '
                           'For work repeated by distance, add a maintenance schedule')
        if not record.has_date() or record.due_date is None:
            if record.due_odometer is None:
                raise ApiError('due_date or due_odometer is required')
            record.due_by_date = False
            # The column cannot be empty: it records the day this was raised.
            record.due_date = record.due_date or date.today()
        if {'due_date', 'due_odometer'} & set(changed):
            record.notification_sent = False


_READING = "in the vehicle's own odometer unit"

RESOURCES = {resource.name: resource for resource in (
    MaintenanceResource('maintenance', 'maintenance schedule', MaintenanceSchedule, {
        'name': text('What has to be done, such as "Oil change"', 100, required=True),
        'maintenance_type': choice('Kind of work', MAINTENANCE_TYPES, required=True),
        'description': text('Details'),
        'interval_km': number('Repeat every this many kilometres', integer=True, minimum=1),
        'interval_miles': number('Repeat every this many miles', integer=True, minimum=1),
        'interval_hours': number('Repeat every this many engine hours', integer=True, minimum=1),
        'interval_months': number('Repeat every this many months', integer=True, minimum=1),
        'last_performed_date': day('When it was last done'),
        'last_performed_odometer': number(f'Reading when it was last done, {_READING}'),
        'estimated_cost': number('Expected cost'),
        'auto_remind': flag('Create a reminder when it is nearly due'),
        'remind_days_before': number('Days of warning', integer=True),
        'remind_miles_before': number(f'Distance of warning, {_READING}', integer=True),
        'is_active': flag('False pauses the schedule'),
    }, lambda m: (m.next_due_date, m.id)),
    ReminderResource('reminders', 'reminder', Reminder, {
        'title': text('Short title', 100, required=True),
        'reminder_type': choice('Kind of reminder', REMINDER_TYPES, required=True),
        'description': text('Details'),
        'due_date': day('Due on this date. Give this, due_odometer or both'),
        'due_odometer': number(f'Due at this reading, {_READING}'),
        'recurrence': choice('How often it repeats', RECURRENCE_OPTIONS),
        'recurrence_interval': number('Repeat every this many recurrence units', integer=True, minimum=1),
        'notify_days_before': number('Days of warning', integer=True),
    }, lambda m: (m.is_completed, m.due_date, m.id)),
    Resource('parts', 'part', VehiclePart, {
        'name': text('Name, such as "Oil filter"', 100, required=True),
        'part_type': choice('Kind of part', PART_TYPES, required=True),
        'specification': text('Specification, such as "5W-30"', 200),
        'quantity': number('How much or how many'),
        'unit': text('Unit of the quantity, such as "L"', 20),
        'part_number': text('Manufacturer part number', 100),
        'supplier_url': url('Where to buy it', 500),
        'notes': text('Notes'),
    }, lambda m: (m.part_type, m.name, m.id)),
    Resource('notes', 'note', Note, {
        'date': day('Date of the note. Today if left out'),
        'title': text('Title', 200),
        'content': text('The note itself', required=True),
        'odometer': number(f'Reading at the time, {_READING}'),
    }, lambda m: (m.date.desc(), m.id.desc())),
)}
RESOURCES['notes'].keep = ('date',)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _vehicle(vehicle_id):
    vehicle = db.session.get(Vehicle, vehicle_id)
    if vehicle is None or vehicle not in get_api_user().get_all_vehicles():
        raise ApiError('Vehicle not found or access denied', 'not_found', 404)
    return vehicle


def _record(resource, record_id):
    record = db.session.get(resource.model, record_id)
    if record is None or record.vehicle not in get_api_user().get_all_vehicles():
        raise ApiError(f'{resource.single.capitalize()} not found or access denied', 'not_found', 404)
    return record


def _body(optional=False):
    if optional and not request.get_data():
        return {}
    try:
        data = request.get_json()
    except BadRequest:
        data = None
    if not isinstance(data, dict):
        raise ApiError('JSON object required', 'invalid_request')
    return data


def _page():
    limit = request.args.get('limit', 100, type=int)
    return max(1, min(limit, MAX_LIMIT)), max(0, request.args.get('offset', 0, type=int))


def _date_arg(name):
    value = request.args.get(name)
    return day('').parse(name, value) if value else None


def _add_routes(resource):
    @api_auth_required
    def list_records(vehicle_id):
        query = resource.model.query.filter_by(vehicle_id=_vehicle(vehicle_id).id)
        if resource.model is Reminder and request.args.get('completed') != 'true':
            query = query.filter(Reminder.is_completed.isnot(True))
        limit, offset = _page()
        records = query.order_by(*resource.order(resource.model)).offset(offset).limit(limit).all()
        return jsonify({
            resource.name: [record.to_dict() for record in records],
            'count': len(records), 'total': query.count(), 'limit': limit, 'offset': offset,
        })

    @api_auth_required
    def create_record(vehicle_id):
        user, vehicle = get_api_user(), _vehicle(vehicle_id)
        values = resource.read(_body(), creating=True)
        record = resource.model(
            vehicle_id=vehicle.id, user_id=user.id,
            # Leave nulls out, so the column defaults apply.
            **{name: value for name, value in values.items() if value is not None})
        # Nothing is flushed until the record is complete.
        with db.session.no_autoflush:
            if isinstance(resource, ReminderResource):
                resource.before_save(record, values, user)
                db.session.add(record)
            else:
                db.session.add(record)
                resource.before_save(record, values, user)
        db.session.commit()
        return jsonify(record.to_dict()), 201

    @api_auth_required
    def get_record(record_id):
        return jsonify(_record(resource, record_id).to_dict())

    @api_auth_required
    def update_record(record_id):
        record = _record(resource, record_id)
        values = resource.read(_body(), creating=False)
        with db.session.no_autoflush:
            for name, value in values.items():
                setattr(record, name, value)
            try:
                resource.before_save(record, values, get_api_user())
            except ApiError:
                db.session.rollback()
                raise
        db.session.commit()
        return jsonify(record.to_dict())

    @api_auth_required
    def delete_record(record_id):
        record = _record(resource, record_id)
        resource.before_delete(record, get_api_user())
        db.session.delete(record)
        db.session.commit()
        return jsonify({'success': True, 'message': f'{resource.single.capitalize()} deleted'})

    collection = f'/v1/vehicles/<int:vehicle_id>/{resource.name}'
    item = f'/v1/{resource.name}/<int:record_id>'
    for rule, view, action, methods in (
            (collection, list_records, 'list', ['GET']),
            (collection, create_record, 'create', ['POST']),
            (item, get_record, 'get', ['GET']),
            (item, update_record, 'update', ['PUT', 'PATCH']),
            (item, delete_record, 'delete', ['DELETE'])):
        bp.add_url_rule(rule, f'api_{action}_{resource.name}', view, methods=methods)


for _resource in RESOURCES.values():
    _add_routes(_resource)


COMPLETION_FIELDS = {
    'performed_date': day('When it was done. Today if left out'),
    'odometer': number(f"Reading when it was done, {_READING}. The vehicle's latest if left out"),
    'create_expense': flag('Also record an expense for it'),
    'cost': number('What it cost. Records an expense'),
    'vendor': text('Who did it, for the expense', 100),
}


@bp.route('/v1/maintenance/<int:record_id>/complete', methods=['POST'])
@api_auth_required
def api_complete_maintenance(record_id):
    """Record that a schedule's work was done and start its next cycle"""
    schedule = _record(RESOURCES['maintenance'], record_id)
    values = Resource('', '', None, COMPLETION_FIELDS, None).read(_body(optional=True), creating=True)
    cost = values.get('cost')
    expense = complete_schedule(
        schedule, get_api_user().id,
        performed_date=values.get('performed_date'), odometer=values.get('odometer'),
        create_expense=values.get('create_expense', cost is not None),
        cost=schedule.estimated_cost if cost is None else cost, vendor=values.get('vendor'))
    db.session.commit()
    return jsonify({'maintenance': schedule.to_dict(),
                    'expense': expense.to_dict() if expense else None})


@bp.route('/v1/reminders/<int:record_id>/complete', methods=['POST'])
@api_auth_required
def api_complete_reminder(record_id):
    """Mark a reminder done. A repeating one gets its next occurrence."""
    from app.routes.reminders import complete_reminder

    reminder = _record(RESOURCES['reminders'], record_id)
    if reminder.is_completed:
        raise ApiError('The reminder is already completed', 'conflict', 409)
    complete_reminder(reminder)
    db.session.commit()
    return jsonify(reminder.to_dict())


@bp.route('/v1/reminders/<int:record_id>/uncomplete', methods=['POST'])
@api_auth_required
def api_uncomplete_reminder(record_id):
    """Reopen a completed reminder"""
    reminder = _record(RESOURCES['reminders'], record_id)
    reminder.is_completed = False
    reminder.completed_at = None
    db.session.commit()
    return jsonify(reminder.to_dict())


@bp.route('/v1/vehicles/<int:vehicle_id>/history', methods=['GET'])
@api_auth_required
def api_vehicle_history(vehicle_id):
    """
    Consumption, expenses and services on one time axis, oldest first

    Query parameters:
    - start, end: Only this period (YYYY-MM-DD, both included)
    """
    vehicle = _vehicle(vehicle_id)
    start, end = _date_arg('start'), _date_arg('end')
    history = vehicle_history(vehicle, get_api_user())
    for key in ('consumption', 'events'):
        history[key] = [item for item in history[key]
                        if (start is None or item['date'] >= start.isoformat())
                        and (end is None or item['date'] <= end.isoformat())]
    return jsonify(history)


@bp.route('/v1/vehicles/<int:vehicle_id>/summary', methods=['GET'])
@api_auth_required
def api_vehicle_summary(vehicle_id):
    """The vehicle's state today: reading, consumption, costs and what is due"""
    user, vehicle = get_api_user(), _vehicle(vehicle_id)
    consumption = vehicle.get_average_consumption(user.consumption_unit, user.volume_unit)
    recent = vehicle.get_recent_consumption(user.consumption_unit, user.volume_unit)
    per_distance = vehicle.get_cost_per_distance()
    last_fill = vehicle.fuel_logs.order_by(None).order_by(db.desc('date'), db.desc('id')).first()
    schedules = vehicle.maintenance_schedules.filter_by(is_active=True).all()
    reminders = vehicle.reminders.filter(Reminder.is_completed.isnot(True)).all()
    return jsonify({
        'vehicle': {key: value for key, value in vehicle.to_dict().items() if key != 'stats'},
        'today': date.today().isoformat(),
        'units': {
            'odometer': vehicle.get_reading_unit(),
            'volume': user.volume_unit,
            'consumption': vehicle.get_consumption_unit() or user.consumption_unit,
            'currency': user.currency,
        },
        'odometer': vehicle.get_last_odometer(),
        'consumption': {
            'average': round(consumption, 2) if consumption else None,
            'recent': round(recent[0], 2) if recent else None,
        },
        'costs': {
            'fuel': round(vehicle.get_total_fuel_cost(), 2),
            'charging': round(vehicle.get_total_charging_cost(), 2),
            'expenses': round(vehicle.get_total_expense_cost(), 2),
            'per_distance': round(per_distance, 3) if per_distance else None,
        },
        'last_fill_up': last_fill.to_dict(user.consumption_unit, user.volume_unit) if last_fill else None,
        # Work first due first; anything without a date goes last.
        'maintenance': [s.to_dict() for s in sorted(
            schedules, key=lambda s: s.next_due_date or date.max)],
        'reminders': [r.to_dict() for r in sorted(reminders, key=lambda r: r.urgency_days())],
    })
