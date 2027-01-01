"""Page to give AI agents their own keys and see what each one changed."""
from flask import Blueprint, flash, make_response, redirect, render_template, request, url_for
from flask_babel import gettext as _, lazy_gettext as _l
from flask_login import current_user, login_required

from app import db
from app.models import AgentChange, AgentKey
from app.services.account_deletion import RECORD_LABELS

bp = Blueprint('agents', __name__, url_prefix='/agents')

CHANGES_PER_PAGE = 50
MAX_KEYS = 20

LOG_LABELS = {**RECORD_LABELS, 'attachments': _l('Receipts / Attachments')}


def _page(new_key=None):
    pagination = AgentChange.query.filter_by(user_id=current_user.id).order_by(
        AgentChange.id.desc()).paginate(
            page=request.args.get('page', 1, type=int), per_page=CHANGES_PER_PAGE, error_out=False)
    return render_template(
        'agents/index.html', new_key=new_key, pagination=pagination,
        keys=current_user.agent_keys.order_by(AgentKey.id).all(),
        vehicle_names={v.id: v.name for v in current_user.get_all_vehicles()},
        record_labels=LOG_LABELS,
        mcp_url=request.host_url + 'mcp')


@bp.route('/')
@login_required
def index():
    return _page()


@bp.route('/create', methods=['POST'])
@login_required
def create():
    name = request.form.get('name', '').strip()[:60]
    if not name:
        flash(_('Give the key a name'), 'error')
        return redirect(url_for('agents.index'))
    if current_user.agent_keys.count() >= MAX_KEYS:
        flash(_('Revoke a key you no longer use first'), 'error')
        return redirect(url_for('agents.index'))
    record, key = AgentKey.create(current_user, name, request.form.get('access') == 'write')
    db.session.add(record)
    db.session.commit()
    # Shown in this answer only. Passing it through a redirect would store it.
    response = make_response(_page(new_key=key))
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/<int:key_id>/revoke', methods=['POST'])
@login_required
def revoke(key_id):
    record = current_user.agent_keys.filter_by(id=key_id).first_or_404()
    db.session.delete(record)
    db.session.commit()
    flash(_('Key revoked'), 'success')
    return redirect(url_for('agents.index'))
