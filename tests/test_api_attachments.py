"""API v1 and MCP tools for the files attached to expenses."""
import io
import json
import os
from datetime import date

import pytest

from app.models import AgentChange, AgentKey, Attachment, Document, Expense, Vehicle

PDF = b'%PDF-1.7 invoice'
SAMPLES = {
    'png': b'\x89PNG\r\n\x1a\n....', 'jpg': b'\xff\xd8\xff\xe0....', 'jpeg': b'\xff\xd8\xff\xe0....',
    'gif': b'GIF89a....', 'webp': b'RIFF\x04\x00\x00\x00WEBPVP8 ', 'pdf': PDF,
}


@pytest.fixture(autouse=True)
def uploads(app, tmp_path):
    folder = tmp_path / 'uploads'
    folder.mkdir()
    app.config['UPLOAD_FOLDER'] = str(folder)
    return folder


@pytest.fixture
def api(client, api_headers):
    def call(method, path, status=200, headers=api_headers, **kwargs):
        resp = getattr(client, method)('/api/v1' + path, headers=headers, **kwargs)
        assert resp.status_code == status, resp.get_data(as_text=True)
        return resp.get_json(silent=True) or resp
    return call


@pytest.fixture
def upload(api, sample_expense):
    def send(*files, status=201, method='post', path=None, **kwargs):
        data = {'file': [(io.BytesIO(body), name) for name, body in files]}
        if 'description' in kwargs:
            data['description'] = kwargs.pop('description')
        return api(method, path or f'/expenses/{sample_expense.id}/attachments', status,
                   data=data, content_type='multipart/form-data', **kwargs)
    return send


@pytest.fixture
def attached(upload):
    return upload(('invoice.pdf', PDF), description='Clutch')['attachments'][0]


@pytest.fixture
def agent(_db, test_user):
    def headers(can_write=True):
        record, key = AgentKey.create(test_user, 'Claude', can_write)
        _db.session.add(record)
        _db.session.commit()
        return {'Authorization': f'Bearer {key}'}
    return headers


@pytest.fixture
def foreign(_db, admin_user, uploads):
    """An attachment on a vehicle the test user cannot see."""
    vehicle = Vehicle(name='Private', vehicle_type='car', owner_id=admin_user.id)
    _db.session.add(vehicle)
    _db.session.flush()
    expense = Expense(vehicle_id=vehicle.id, user_id=admin_user.id, date=date(2026, 1, 1),
                      category='repairs', description='x', cost=1)
    _db.session.add(expense)
    _db.session.flush()
    attachment = Attachment(filename='theirs.pdf', original_filename='theirs.pdf', file_type='pdf',
                            expense_id=expense.id)
    _db.session.add(attachment)
    _db.session.commit()
    (uploads / 'theirs.pdf').write_bytes(PDF)
    return attachment


# --- Upload and list -------------------------------------------------------

@pytest.mark.parametrize('extension', SAMPLES)
def test_each_type_is_stored_with_its_size(upload, uploads, extension):
    body = SAMPLES[extension]
    added = upload((f'scan.{extension}', body))['attachments'][0]
    assert (added['name'], added['file_type'], added['file_size']) == (f'scan.{extension}', extension, len(body))
    record = Attachment.query.one()
    assert record.file_size == len(body)
    assert (uploads / record.filename).read_bytes() == body


def test_several_at_once_then_listed(api, upload, sample_expense):
    upload(('a.pdf', PDF), ('b.png', SAMPLES['png']), description=['Invoice', 'Photo'])
    upload(('c.pdf', PDF), ('d.pdf', PDF), description='Same for both')
    listed = api('get', f'/expenses/{sample_expense.id}/attachments')
    assert listed['count'] == 4
    assert [(a['name'], a['description']) for a in listed['attachments']] == [
        ('a.pdf', 'Invoice'), ('b.png', 'Photo'), ('c.pdf', 'Same for both'), ('d.pdf', 'Same for both')]
    assert all('filename' not in a for a in listed['attachments'])


def test_expenses_say_how_many_files_they_have(api, upload, sample_expense, sample_vehicle):
    path = f'/vehicles/{sample_vehicle.id}/expenses'
    assert api('get', path)['expenses'][0]['attachment_count'] == 0
    upload(('a.pdf', PDF), ('b.pdf', PDF))
    assert api('get', path)['expenses'][0]['attachment_count'] == 2
    assert api('get', f'/expenses/{sample_expense.id}')['attachment_count'] == 2


@pytest.mark.parametrize('name', ['发票.pdf', 'x' * 300 + '.pdf', '.pdf', 'Factura nº 3 (taller).PDF'])
def test_awkward_names(api, upload, uploads, name):
    added = upload((name, PDF))['attachments'][0]
    assert len(added['name']) <= 255 and added['name'].lower().endswith('.pdf')
    assert os.listdir(uploads)[0].endswith('.pdf')
    assert api('get', f'/attachments/{added["id"]}/file').data == PDF


@pytest.mark.parametrize('name,body', [
    ('tool.exe', b'MZ......'), ('page.html', b'<html></html>'), ('logo.svg', b'<svg></svg>'),
    ('renamed.pdf', b'MZ......'), ('renamed.png', PDF), ('sound.webp', b'RIFF\x04\x00\x00\x00WAVEfmt '),
    ('empty.pdf', b''), ('noextension', PDF), ('../up.pdf', PDF),
])
def test_one_bad_file_refuses_them_all(upload, uploads, attached, name, body):
    before = os.listdir(uploads)
    answer = upload(('good.pdf', PDF), (name, body), status=400)
    assert answer['code'] == 'invalid_file' and name in answer['error']
    replace = f'/attachments/{attached["id"]}/file'
    assert upload((name, body), status=400, method='put', path=replace)['code'] == 'invalid_file'
    assert Attachment.query.count() == 1 and os.listdir(uploads) == before


def test_requests_without_a_usable_body(api, upload, sample_expense):
    path = f'/expenses/{sample_expense.id}/attachments'
    assert 'multipart/form-data' in api('post', path, 400, json={'file': 'JVBERi0='})['error']
    upload(status=400)
    upload(('a.pdf', PDF), description='x' * 201, status=400)
    upload(('a.pdf', PDF), ('b.pdf', PDF), ('c.pdf', PDF), description=['1', '2'], status=400)
    assert Attachment.query.count() == 0


def test_too_large(app, upload, uploads, attached):
    app.config['MAX_CONTENT_LENGTH'] = 1024 * 1024
    big = PDF + b'0' * 1024 * 1024
    answer = upload(('big.pdf', big), status=413)
    assert answer == {'error': 'The upload is too large. The limit is 1 MB per request', 'code': 'too_large'}
    upload(('big.pdf', big), status=413, method='put', path=f'/attachments/{attached["id"]}/file')
    assert Attachment.query.count() == len(os.listdir(uploads)) == 1


def test_a_failed_save_leaves_no_files(app, _db, upload, uploads, attached, monkeypatch):
    app.config['PROPAGATE_EXCEPTIONS'] = False
    before = os.listdir(uploads)

    def fail():
        raise RuntimeError('disk full')
    monkeypatch.setattr(_db.session, 'commit', fail)
    upload(('a.pdf', PDF), ('b.pdf', PDF), status=500)
    upload(('a.pdf', PDF), status=500, method='put', path=f'/attachments/{attached["id"]}/file')
    monkeypatch.undo()
    assert os.listdir(uploads) == before and Attachment.query.count() == 1


# --- Download, edit, replace, delete ---------------------------------------

def test_download(api, attached, uploads):
    resp = api('get', f'/attachments/{attached["id"]}/file')
    assert resp.data == PDF and resp.mimetype == 'application/pdf'
    assert 'attachment' in resp.headers['Content-Disposition']
    assert 'invoice.pdf' in resp.headers['Content-Disposition']
    (uploads / Attachment.query.one().filename).unlink()
    assert 'missing' in api('get', f'/attachments/{attached["id"]}/file', 404)['error']


@pytest.mark.parametrize('name,shown', [
    ('Garage.pdf', 'Garage.pdf'), ('Garage', 'Garage.pdf'), ('run.exe', 'run.exe.pdf'), ('y' * 255, 'y' * 251 + '.pdf')])
def test_rename_keeps_the_real_type(api, attached, name, shown):
    changed = api('patch', f'/attachments/{attached["id"]}', json={'name': name})
    assert (changed['name'], changed['description']) == (shown, 'Clutch')


def test_edit_description_and_mistakes(api, attached):
    path = f'/attachments/{attached["id"]}'
    assert api('patch', path, json={'description': 'Gearbox'})['description'] == 'Gearbox'
    assert api('patch', path, json={'description': None})['description'] is None
    for body in ({'name': None}, {'name': ' '}, {'name': 'a/b'}, {'name': 'a\nb'}, {'name': 1},
                 {'filename': 'x.pdf'}, {'expense_id': 2}, {'description': 'x' * 201}):
        api('patch', path, 400, json=body)
    assert Attachment.query.one().original_filename == 'invoice.pdf'


def test_replace(api, upload, uploads, attached):
    path = f'/attachments/{attached["id"]}/file'
    changed = upload(('IMG_1.png', SAMPLES['png']), status=200, method='put', path=path)
    assert changed['id'] == attached['id']
    assert (changed['name'], changed['description']) == ('invoice.png', 'Clutch')
    assert (changed['file_type'], changed['file_size']) == ('png', len(SAMPLES['png']))
    assert os.listdir(uploads) == [Attachment.query.one().filename]
    assert api('get', path).data == SAMPLES['png']
    upload(('a.pdf', PDF), ('b.pdf', PDF), status=400, method='put', path=path)


def test_delete_takes_the_file_along(api, attached, uploads):
    api('delete', f'/attachments/{attached["id"]}')
    assert Attachment.query.count() == 0 and os.listdir(uploads) == []
    api('delete', f'/attachments/{attached["id"]}', 404)


def test_a_file_something_else_uses_is_kept(_db, api, upload, attached, uploads, test_user, sample_vehicle):
    shared = Attachment.query.one().filename
    _db.session.add(Document(vehicle_id=sample_vehicle.id, user_id=test_user.id, title='Copy',
                             document_type='other', filename=shared, original_filename='copy.pdf'))
    _db.session.commit()
    upload(('b.pdf', PDF), status=200, method='put', path=f'/attachments/{attached["id"]}/file')
    assert shared in os.listdir(uploads)
    api('delete', f'/attachments/{attached["id"]}')
    assert os.listdir(uploads) == [shared]


# --- Who may do what -------------------------------------------------------

def _every_call(expense_id, attachment_id):
    def file():
        return {'data': {'file': (io.BytesIO(PDF), 'a.pdf')}, 'content_type': 'multipart/form-data'}
    return {
        'list': ('get', f'/expenses/{expense_id}/attachments', {}),
        'download': ('get', f'/attachments/{attachment_id}/file', {}),
        'upload': ('post', f'/expenses/{expense_id}/attachments', file()),
        'edit': ('patch', f'/attachments/{attachment_id}', {'json': {'name': 'new'}}),
        'replace': ('put', f'/attachments/{attachment_id}/file', file()),
        'delete': ('delete', f'/attachments/{attachment_id}', {}),
    }


CALLS = list(_every_call(0, 0))
WRITES = CALLS[2:]


def _call(api, name, attachment, status, **extra):
    method, path, body = _every_call(attachment.expense_id, attachment.id)[name]
    return api(method, path, status, **body, **extra)


@pytest.mark.parametrize('name', CALLS)
def test_without_a_key(api, attached, name):
    _call(api, name, Attachment.query.one(), 401, headers={})
    assert Attachment.query.one().original_filename == 'invoice.pdf'


@pytest.mark.parametrize('name', CALLS)
def test_other_peoples_vehicles(api, foreign, uploads, name):
    assert _call(api, name, foreign, 404)['code'] == 'not_found'
    assert Attachment.query.one().original_filename == 'theirs.pdf'
    assert os.listdir(uploads) == ['theirs.pdf']


@pytest.mark.parametrize('name', CALLS)
def test_read_only_keys_and_roles(_db, api, agent, attached, test_user, name):
    attachment, key = Attachment.query.one(), agent(can_write=False)
    answer = _call(api, name, attachment, 403 if name in WRITES else 200, headers=key)
    if name in WRITES:
        assert answer['code'] == 'read_only_key'
    for role in ('viewer', 'contributor'):
        test_user.role = role
        _db.session.commit()
        _call(api, name, attachment, 403 if name in WRITES else 200, headers=agent())
        _call(api, name, attachment, 403 if name in WRITES else 200)
    assert Attachment.query.one().original_filename == 'invoice.pdf'


def test_other_kinds_of_attachment_are_not_reached(_db, api, sample_fuel_log, sample_vehicle):
    for owner in ({'fuel_log_id': sample_fuel_log.id}, {'vehicle_id': sample_vehicle.id}):
        record = Attachment(filename='p.jpg', original_filename='p.jpg', **owner)
        _db.session.add(record)
        _db.session.commit()
        api('delete', f'/attachments/{record.id}', 404)


def test_what_an_agent_does_is_logged(api, upload, agent, sample_vehicle, sample_expense, auth_client):
    key = agent()
    added = upload(('invoice.pdf', PDF), headers=key)['attachments'][0]
    path = f'/attachments/{added["id"]}'
    api('patch', path, json={'description': 'Clutch'}, headers=key)
    upload(('b.png', SAMPLES['png']), status=200, method='put', path=path + '/file', headers=key)
    api('delete', path, headers=key)
    log = AgentChange.query.order_by(AgentChange.id).all()
    assert [c.action for c in log] == ['create', 'update', 'update', 'delete']
    assert {(c.record_type, c.record_id, c.vehicle_id, c.key_name) for c in log} == {
        ('attachments', added['id'], sample_vehicle.id, 'Claude')}
    assert [c.label for c in log] == ['invoice.pdf', 'invoice.pdf', 'invoice.png', 'invoice.png']
    assert ('description', None, 'Clutch') in log[1].fields
    page = auth_client.get('/agents/').get_data(as_text=True)
    assert 'Receipts / Attachments' in page

    # Deleting the expense takes its files along, and the log still says whose they were.
    upload(('c.pdf', PDF), headers=key)
    api('delete', f'/expenses/{sample_expense.id}', headers=key)
    gone = AgentChange.query.filter_by(record_type='attachments', action='delete').all()
    assert [c.vehicle_id for c in gone] == [sample_vehicle.id] * 2


# --- MCP -------------------------------------------------------------------

@pytest.fixture
def tool(client, agent):
    default = agent()

    def call(name, /, ok=True, headers=default, **arguments):
        resp = client.post('/mcp', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments}})
        result = resp.get_json()['result']
        assert result['isError'] is not ok, result
        return json.loads(result['content'][0]['text'])
    return call


def test_mcp_lists_edits_and_deletes(tool, attached, uploads, sample_expense, sample_vehicle):
    listed = tool('list_attachments', expense_id=sample_expense.id)
    assert listed['attachments'] == [attached]
    records = tool('list_records', vehicle_id=sample_vehicle.id, record_type='expenses')
    assert records['expenses'][0]['attachment_count'] == 1
    edited = tool('update_attachment', attachment_id=attached['id'], name='Garage', description='New')
    assert (edited['name'], edited['description']) == ('Garage.pdf', 'New')
    tool('delete_attachment', attachment_id=attached['id'])
    assert os.listdir(uploads) == []
    assert [c.action for c in AgentChange.query.order_by(AgentChange.id)] == ['update', 'delete']


def test_mcp_limits(tool, agent, attached, foreign):
    tool('update_attachment', ok=False, attachment_id=attached['id'])
    tool('update_attachment', ok=False, attachment_id=attached['id'], content='JVBERi0=')
    for arguments in ({'attachment_id': foreign.id}, {'attachment_id': 99999}):
        assert tool('delete_attachment', ok=False, **arguments)['code'] == 'not_found'
    tool('list_attachments', ok=False, expense_id=foreign.expense_id)
    reading = agent(can_write=False)
    tool('list_attachments', headers=reading, expense_id=attached['expense_id'])
    assert tool('delete_attachment', ok=False, headers=reading,
                attachment_id=attached['id'])['code'] == 'read_only_key'
    assert Attachment.query.count() == 2
