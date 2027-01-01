"""The tools an AI agent gets over MCP.

Each tool is one call to the public API v1, made with the agent's own key. So
an agent can do exactly what that key can do over HTTP: the same validation,
the same role checks and the same change log apply.
"""
import logging
from urllib.parse import urlencode

from flask import current_app

from app import db
from app.models import (
    CHARGER_TYPES, EXPENSE_CATEGORIES, FUEL_TYPES, MAINTENANCE_GROUPS,
    MAINTENANCE_PART_TYPES, TRIP_PURPOSES,
)
from app.routes.api_attachments import ATTACHMENT_FIELDS
from app.routes.api_records import (
    COMPLETION_FIELDS, Field, MAX_LIMIT, RESOURCES, ApiError, Resource, choice, day,
    flag, number, text,
)

logger = logging.getLogger(__name__)

_READING = "in the vehicle's own odometer unit"


def _percent(description):
    base = number(description)

    def parse(name, value):
        if base.parse(name, value) > 100:
            raise ApiError(f'{name} must be a percentage between 0 and 100')
        return value
    return Field({**base.schema, 'maximum': 100}, parse)


# The four older record types, whose routes check less themselves.
LOGS = {resource.name: resource for resource in (
    Resource('fuel', 'fuel log', None, {
        'date': day('Date of the fill-up', required=True),
        'odometer': Field(number('').schema | {'description': f'Reading at the pump, {_READING}'},
                          number('').parse, required=True),
        'volume': number("Amount of fuel, in the account's volume unit"),
        'price_per_unit': number('Price per unit of volume'),
        'total_cost': number('Total paid. Worked out from volume and price if left out'),
        'fuel_type': choice('Fuel', FUEL_TYPES),
        'is_full_tank': flag('False if the tank was not filled up. True if left out'),
        'is_missed': flag('True if an earlier fill-up was never logged'),
        'station': text('Station', 100),
        'notes': text('Notes'),
    }, None),
    Resource('expenses', 'expense', None, {
        'date': day('Date of the expense', required=True),
        'category': choice('Category. Use "repairs" for repairs and "maintenance" for services',
                           EXPENSE_CATEGORIES, required=True),
        'description': text('What it was for', 200, required=True),
        'cost': Field(number('').schema | {'description': 'Amount paid'}, number('').parse, required=True),
        'odometer': number(f'Reading at the time, {_READING}'),
        'vendor': text('Who was paid', 100),
        'notes': text('Notes'),
        'maintenance_group': choice('Kind of service, for category "maintenance"', MAINTENANCE_GROUPS),
        'maintenance_part': choice('Part serviced, for maintenance_group "parts"', MAINTENANCE_PART_TYPES),
    }, None),
    Resource('trips', 'trip', None, {
        'date': day('Date of the trip', required=True),
        'purpose': choice('Purpose', TRIP_PURPOSES, required=True),
        'start_odometer': number(f'Reading at the start, {_READING}. '
                                 'Needed unless start_odometer_reuse_last is true'),
        'start_odometer_reuse_last': flag("Start from the vehicle's latest reading. Only when adding"),
        'end_odometer': number(f'Reading at the end, {_READING}'),
        'start_fuel_level': _percent('Fuel level at the start, in percent'),
        'end_fuel_level': _percent('Fuel level at the end, in percent'),
        'start_location': text('Start', 200),
        'end_location': text('Destination', 200),
        'description': text('Description', 200),
        'notes': text('Notes'),
    }, None),
    Resource('charging', 'charging session', None, {
        'date': day('Date of the session', required=True),
        'start_time': text('Start, as HH:MM', 8),
        'end_time': text('End, as HH:MM', 8),
        'odometer': number(f'Reading at the time, {_READING}'),
        'kwh_added': number('Energy added, in kWh'),
        'start_soc': _percent('Battery level at the start, in percent'),
        'end_soc': _percent('Battery level at the end, in percent'),
        'cost_per_kwh': number('Price per kWh'),
        'total_cost': number('Total paid. Worked out from energy and price if left out'),
        'charger_type': choice('Charger', CHARGER_TYPES),
        'location': text('Place', 200),
        'network': text('Charging network', 100),
        'notes': text('Notes'),
    }, None),
)}

RECORDS = {**LOGS, **RESOURCES}
_TYPES = list(RECORDS)

INSTRUCTIONS = (
    'Data of the vehicles in this logbook: fill-ups, charging, expenses, repairs, '
    'maintenance schedules, reminders, parts, trips and notes. '
    'Start with list_vehicles to get the vehicle ids. get_vehicle_summary answers most '
    'questions about how a vehicle is doing and what is due; get_vehicle_history has '
    'everything that happened to it. '
    'Dates are YYYY-MM-DD. Odometer readings, volumes and money are in the units that '
    'get_vehicle_summary reports, so convert before adding a record in another unit. '
    'Receipts and invoices belong to an expense. Files do not travel over MCP: send them over '
    'HTTP to this server with the same key, as list_attachments explains. '
    'Every change is written down under the name of the key in use.'
)


class Tool:
    def __init__(self, name, title, description, properties, request, required=(),
                 writes=False, destructive=False, idempotent=False):
        self.name = name
        self.writes = writes
        self.properties = properties
        self.required = required
        self._request = request
        self.definition = {
            'name': name,
            'title': title,
            'description': description,
            'inputSchema': {
                'type': 'object',
                'properties': properties,
                'required': list(required),
                'additionalProperties': False,
            },
            'annotations': {
                'title': title,
                'readOnlyHint': not writes,
                'destructiveHint': destructive,
                'idempotentHint': idempotent or not writes,
                'openWorldHint': False,
            },
        }

    def request(self, arguments):
        """``(method, path, body)`` of the API call for these arguments."""
        unknown = sorted(set(arguments) - set(self.properties))
        if unknown:
            raise ApiError(f'Unknown argument: {", ".join(unknown)}')
        for name in self.required:
            if arguments.get(name) is None:
                raise ApiError(f'{name} is required')
        return self._request(dict(arguments))


def _id(arguments, name):
    value = arguments.pop(name)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ApiError(f'{name} must be a whole number')
    return value


def _type(arguments):
    value = arguments.pop('record_type')
    if value not in _TYPES:
        raise ApiError(f'record_type must be one of: {", ".join(_TYPES)}')
    return value


def _vehicle_path(arguments, tail=''):
    return f'/api/v1/vehicles/{_id(arguments, "vehicle_id")}{tail}'


def _with_query(path, arguments):
    query = urlencode({name: str(value).lower() if isinstance(value, bool) else value
                       for name, value in arguments.items() if value is not None})
    return f'{path}?{query}' if query else path


def _list(arguments):
    kind = _type(arguments)
    return 'GET', _with_query(_vehicle_path(arguments, f'/{kind}'), arguments), None


def _update(arguments):
    kind, changes = _type(arguments), arguments.pop('changes')
    if not isinstance(changes, dict) or not changes:
        raise ApiError('changes must be an object with the fields to change')
    RECORDS[kind].read(changes, creating=False)
    return 'PATCH', f'/api/v1/{kind}/{_id(arguments, "record_id")}', changes


def _update_attachment(arguments):
    path = f'/api/v1/attachments/{_id(arguments, "attachment_id")}'
    if not arguments:
        raise ApiError('Give a name, a description or both')
    return 'PATCH', path, arguments


def _add_tool(resource, title):
    def request(arguments):
        path = _vehicle_path(arguments, f'/{resource.name}')
        resource.read(arguments, creating=True)
        return 'POST', path, arguments

    name = 'add_' + {'fuel': 'fuel_log', 'charging': 'charging_session',
                     'maintenance': 'maintenance_schedule'}.get(resource.name, resource.single)
    return Tool(
        name, title, _ADD_HELP[resource.name],
        {'vehicle_id': _VEHICLE, **{key: field.schema for key, field in resource.fields.items()}},
        request, writes=True,
        required=['vehicle_id'] + [key for key, field in resource.fields.items() if field.required])


_VEHICLE = {'type': 'integer', 'description': 'Vehicle id, from list_vehicles'}
_RECORD = {'type': 'integer', 'description': 'Record id, from list_records or the tool that added it'}
_ATTACHMENT = {'type': 'integer', 'description': 'Attachment id, from list_attachments'}
_RECORD_TYPE = {'type': 'string', 'enum': _TYPES, 'description': 'Kind of record'}

_ADD_HELP = {
    'fuel': 'Log a fill-up. Reminders and maintenance that go by distance use its odometer reading.',
    'expenses': 'Log money spent: a repair, a service, insurance, tax, parking and so on. '
                'For work that a maintenance schedule covers, use complete_maintenance instead.',
    'trips': 'Log a trip.',
    'charging': 'Log a charging session of an electric or plug-in hybrid vehicle.',
    'maintenance': 'Add work that repeats, by distance, engine hours or months, whichever comes first. '
                   'For something that happens once, use add_reminder.',
    'reminders': 'Add a reminder that is due on a date, at an odometer reading, or whichever comes first.',
    'parts': 'Write down a part or fluid that fits the vehicle, such as its oil grade or filter number. '
             'For money spent on parts, use add_expense.',
    'notes': 'Write down something about the vehicle that has no cost or due date.',
}

TOOLS = {tool.name: tool for tool in (
    Tool('list_vehicles', 'List vehicles', 'All vehicles this key can see, with their ids.', {},
         lambda a: ('GET', '/api/v1/vehicles', None)),
    Tool('get_vehicle_summary', 'Vehicle summary',
         "A vehicle's state today: odometer, consumption, total costs, last fill-up, open reminders "
         'and maintenance with when each is due, and the units all of it is in.',
         {'vehicle_id': _VEHICLE}, lambda a: ('GET', _vehicle_path(a, '/summary'), None),
         required=['vehicle_id']),
    Tool('get_vehicle_history', 'Vehicle history',
         'Consumption over time together with every repair, service and other expense, oldest first. '
         'Good for finding what a change in consumption coincides with.',
         {'vehicle_id': _VEHICLE,
          'start': day('Leave out anything before this date').schema,
          'end': day('Leave out anything after this date').schema},
         lambda a: ('GET', _with_query(_vehicle_path(a, '/history'), a), None),
         required=['vehicle_id']),
    Tool('list_records', 'List records',
         'The full records of one kind for a vehicle, with their ids. The answer has the total, '
         'so ask again with a higher offset to get the rest. '
         'An expense has attachment_count, the number of files it has.',
         {'vehicle_id': _VEHICLE, 'record_type': _RECORD_TYPE,
          'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_LIMIT,
                    'description': 'How many to return. 100 if left out'},
          'offset': {'type': 'integer', 'minimum': 0, 'description': 'How many to skip'},
          'completed': flag('For reminders: true also returns the completed ones').schema},
         _list, required=['vehicle_id', 'record_type']),
    *(_add_tool(RECORDS[name], title) for name, title in (
        ('fuel', 'Add fill-up'), ('expenses', 'Add expense'), ('charging', 'Add charging session'),
        ('trips', 'Add trip'), ('maintenance', 'Add maintenance schedule'),
        ('reminders', 'Add reminder'), ('parts', 'Add part'), ('notes', 'Add note'))),
    Tool('list_attachments', 'List attachments',
         'The receipts and invoices of an expense: name, type, size in bytes and description, not '
         'the files themselves. Each one has a file_url on this server to GET the file or PUT a new '
         'one. To attach files, POST multipart/form-data to /api/v1/expenses/{expense_id}/attachments '
         'with one or more "file" parts and, if you like, a "description". Send the same '
         'Authorization header as for MCP. png, jpg, jpeg, gif, webp and pdf are accepted.',
         {'expense_id': {'type': 'integer', 'description': 'Expense id, from list_records or add_expense'}},
         lambda a: ('GET', f'/api/v1/expenses/{_id(a, "expense_id")}/attachments', None),
         required=['expense_id']),
    Tool('update_attachment', 'Edit an attachment',
         'Change the name or the description shown for a file. The file itself stays as it is.',
         {'attachment_id': _ATTACHMENT,
          **{name: field.schema for name, field in ATTACHMENT_FIELDS.items()}},
         _update_attachment, required=['attachment_id'],
         writes=True, destructive=True, idempotent=True),
    Tool('delete_attachment', 'Delete an attachment',
         'Delete a file from its expense for good. Confirm with the user first.',
         {'attachment_id': _ATTACHMENT},
         lambda a: ('DELETE', f'/api/v1/attachments/{_id(a, "attachment_id")}', None),
         required=['attachment_id'], writes=True, destructive=True),
    Tool('complete_maintenance', 'Complete maintenance',
         "Record that a maintenance schedule's work was done. This starts its next cycle, and with a "
         'cost it also logs the expense.',
         {'record_id': _RECORD, **{key: field.schema for key, field in COMPLETION_FIELDS.items()}},
         lambda a: ('POST', f'/api/v1/maintenance/{_id(a, "record_id")}/complete', a),
         required=['record_id'], writes=True),
    Tool('complete_reminder', 'Complete reminder',
         'Mark a reminder done. A repeating one gets its next occurrence.',
         {'record_id': _RECORD},
         lambda a: ('POST', f'/api/v1/reminders/{_id(a, "record_id")}/complete', None),
         required=['record_id'], writes=True),
    Tool('update_record', 'Edit a record',
         'Change some fields of a record. The rest stay as they are, and null empties a field. '
         'The fields are those of the matching add tool.',
         {'record_type': _RECORD_TYPE, 'record_id': _RECORD,
          'changes': {'type': 'object', 'description': 'The fields to change, with their new values'}},
         _update, required=['record_type', 'record_id', 'changes'],
         writes=True, destructive=True, idempotent=True),
    Tool('delete_record', 'Delete a record',
         'Delete a record for good. Confirm with the user first.',
         {'record_type': _RECORD_TYPE, 'record_id': _RECORD},
         lambda a: ('DELETE', f'/api/v1/{_type(a)}/{_id(a, "record_id")}', None),
         required=['record_type', 'record_id'], writes=True, destructive=True),
)}


def available_tools(can_write):
    """The tools for a key, always in the same order. A read-only key gets only those that read."""
    return [tool for tool in TOOLS.values() if can_write or not tool.writes]


def call_tool(tool, arguments, key):
    """``(answer, ok)`` of a tool. Mistakes come back as text the agent can act on."""
    try:
        method, path, body = tool.request(arguments)
    except ApiError as error:
        return error.response, False

    app = current_app._get_current_object()
    status, answer = 500, None
    try:
        with app.test_request_context(path, method=method, json=body,
                                      headers={'Authorization': f'Bearer {key}'}):
            response = app.full_dispatch_request()
            status, answer = response.status_code, response.get_json(silent=True)
    except Exception:
        db.session.rollback()
        logger.exception('MCP tool %s failed', tool.name)
    if answer is None:
        # The API answers in JSON, except where Flask's own error page got there first.
        answer = ({'error': 'Not found', 'code': 'not_found'} if status == 404
                  else {'error': 'The server could not do this', 'code': 'server_error'})
        status = max(status, 400)
    return answer, status < 400
