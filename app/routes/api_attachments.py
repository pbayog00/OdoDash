"""Public API v1 for the files attached to expenses.

Uploads are all or nothing: one bad file refuses the whole request, and a
request that fails leaves neither records nor files behind.
"""
import os
from contextlib import contextmanager

from flask import current_app, jsonify, request, send_from_directory
from werkzeug.exceptions import NotFound, RequestEntityTooLarge

from app import db
from app.models import Attachment, Expense
from app.routes.api import api_auth_required, bp, get_api_user
from app.routes.api_records import ApiError, Resource, _body, text
from app.routes.expenses import ALLOWED_EXTENSIONS, _save_attachments
from app.security import validate_file_upload
from app.services.uploads import extension_of, remove_unused_upload, store_upload

ATTACHMENT_FIELDS = {
    'name': text('Name shown for the file. Its extension is added if left out', 255),
    'description': text('What the file is', 200),
}
_FIELDS = Resource('attachments', 'attachment', Attachment, ATTACHMENT_FIELDS, None)
_FIELDS.keep = ('name',)

_SAME_TYPE = {'jpeg': 'jpg'}


def _expense(expense_id):
    expense = db.session.get(Expense, expense_id)
    if expense is None or expense.vehicle not in get_api_user().get_all_vehicles():
        raise ApiError('Expense not found or access denied', 'not_found', 404)
    return expense


def _attachment(attachment_id):
    attachment = db.session.get(Attachment, attachment_id)
    if (attachment is None or attachment.expense is None
            or attachment.expense.vehicle not in get_api_user().get_all_vehicles()):
        raise ApiError('Attachment not found or access denied', 'not_found', 404)
    return attachment


def _uploaded_files():
    """The checked files of this request, from its ``file`` parts."""
    try:
        files = [file for file in request.files.getlist('file') if file.filename]
    except RequestEntityTooLarge:
        limit = current_app.config['MAX_CONTENT_LENGTH']
        raise ApiError(f'The upload is too large. The limit is {limit / 1024 / 1024:g} MB per request',
                       'too_large', 413) from None
    if not files:
        raise ApiError('Send the file as multipart/form-data, in a part called "file"')
    for file in files:
        valid, problem, _mime = validate_file_upload(file, ALLOWED_EXTENSIONS)
        if not valid:
            raise ApiError(f'{file.filename}: {problem}', 'invalid_file')
    return files


def _descriptions(count):
    """One description for each file, or a single one that goes for all of them."""
    values = [ATTACHMENT_FIELDS['description'].parse('description', value)
              for value in request.form.getlist('description')]
    if len(values) == 1:
        return values * count
    if values and len(values) != count:
        raise ApiError('Send one description, or one for each file')
    return values


def _name_with_type(name, file_type):
    """``name`` ending in the extension of what the file really is."""
    extension = extension_of(name)
    if _SAME_TYPE.get(extension, extension) == _SAME_TYPE.get(file_type, file_type):
        return name
    return f'{name[:254 - len(file_type)]}.{file_type}'


@contextmanager
def _undone_on_error():
    """Collects the names of new files, which go again if the block fails."""
    written = []
    try:
        yield written
    except Exception:
        db.session.rollback()
        for filename in written:
            remove_unused_upload(current_app.config['UPLOAD_FOLDER'], filename)
        raise


@bp.route('/v1/expenses/<int:expense_id>/attachments', methods=['GET'])
@api_auth_required
def api_list_attachments(expense_id):
    """List the files attached to an expense"""
    attachments = _expense(expense_id).attachments.order_by(Attachment.id).all()
    return jsonify({'attachments': [attachment.to_dict() for attachment in attachments],
                    'count': len(attachments)})


@bp.route('/v1/expenses/<int:expense_id>/attachments', methods=['POST'])
@api_auth_required
def api_upload_attachments(expense_id):
    """Attach one or more files to an expense (multipart/form-data)"""
    expense = _expense(expense_id)
    files = _uploaded_files()
    descriptions = _descriptions(len(files))
    with _undone_on_error() as written:
        saved, _skipped = _save_attachments(expense, files, descriptions, written)
        db.session.commit()
    return jsonify({'attachments': [attachment.to_dict() for attachment in saved],
                    'count': len(saved)}), 201


@bp.route('/v1/attachments/<int:attachment_id>/file', methods=['GET'])
@api_auth_required
def api_download_attachment(attachment_id):
    """Download an attached file under the name it is shown with"""
    attachment = _attachment(attachment_id)
    try:
        response = send_from_directory(
            current_app.config['UPLOAD_FOLDER'], attachment.filename,
            as_attachment=True, download_name=attachment.original_filename)
    except NotFound:
        raise ApiError('The file is missing on the server', 'not_found', 404) from None
    response.cache_control.private = True
    return response


@bp.route('/v1/attachments/<int:attachment_id>', methods=['PATCH'])
@api_auth_required
def api_update_attachment(attachment_id):
    """Change the name or description shown for a file"""
    attachment = _attachment(attachment_id)
    values = _FIELDS.read(_body(), creating=False)
    if 'name' in values:
        name = values['name']
        if '/' in name or '\\' in name or not name.isprintable():
            raise ApiError('name cannot contain slashes or control characters')
        attachment.original_filename = _name_with_type(
            name, attachment.file_type or extension_of(attachment.filename))
    if 'description' in values:
        attachment.description = values['description']
    db.session.commit()
    return jsonify(attachment.to_dict())


@bp.route('/v1/attachments/<int:attachment_id>/file', methods=['PUT'])
@api_auth_required
def api_replace_attachment_file(attachment_id):
    """Put another file in the place of an attached one

    The name and description stay, except that the name takes the extension of
    the new file.
    """
    attachment = _attachment(attachment_id)
    files = _uploaded_files()
    if len(files) != 1:
        raise ApiError('Send exactly one file')
    folder, replaced = current_app.config['UPLOAD_FOLDER'], attachment.filename
    with _undone_on_error() as written:
        attachment.filename, attachment.file_size = store_upload(folder, files[0], written)
        attachment.file_type = extension_of(files[0].filename)
        stem = os.path.splitext(attachment.original_filename)[0]
        attachment.original_filename = _name_with_type(stem, attachment.file_type)
        db.session.commit()
    remove_unused_upload(folder, replaced)
    return jsonify(attachment.to_dict())


@bp.route('/v1/attachments/<int:attachment_id>', methods=['DELETE'])
@api_auth_required
def api_delete_attachment(attachment_id):
    """Delete an attachment, and its file once nothing else uses it"""
    attachment = _attachment(attachment_id)
    filename = attachment.filename
    db.session.delete(attachment)
    db.session.commit()
    remove_unused_upload(current_app.config['UPLOAD_FOLDER'], filename)
    return jsonify({'success': True, 'message': 'Attachment deleted'})
