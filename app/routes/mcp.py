"""MCP server: lets AI agents work with the logbook.

One address, ``POST /mcp``, speaking JSON-RPC over MCP's Streamable HTTP
transport. Nothing is kept between requests, which the 2026-07-28 revision asks
for and the earlier ones allow, so any worker can answer any request. Clients of
the earlier revisions open with ``initialize``; from 2026-07-28 on, each request
describes itself in ``_meta`` and in headers instead.

The tools are in :mod:`app.services.mcp_tools`.
"""
import base64
import json
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, request

from app.models import AgentKey
from app.permissions import authorises_by_key, request_api_key
from app.services.mcp_tools import INSTRUCTIONS, TOOLS, available_tools, call_tool
from config import APP_VERSION

bp = Blueprint('mcp', __name__)

MODERN = '2026-07-28'
# Revisions that start with an ``initialize`` handshake, newest first.
HANDSHAKE = ('2025-11-25', '2025-06-18', '2025-03-26')

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

META = 'io.modelcontextprotocol/'

CAPABILITIES = {'tools': {}}


class RpcError(Exception):
    def __init__(self, code, message, status=400, data=None):
        super().__init__(message)
        self.status = status
        self.error = {'code': code, 'message': message}
        if data:
            self.error['data'] = data


def _server_info():
    return {'name': 'ododash', 'title': 'OdoDash', 'version': APP_VERSION}


def _header(name):
    """A header's value, decoded if the client had to wrap it in Base64."""
    value = request.headers.get(name)
    if value and value.startswith('=?base64?') and value.endswith('?='):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except ValueError:
            return None
    return value


def _is_foreign_origin():
    """A web page from another site: refused, against DNS rebinding."""
    origin = request.headers.get('Origin')
    return bool(origin) and urlsplit(origin).netloc != request.host


def _is_modern(method, meta):
    version = request.headers.get('MCP-Protocol-Version')
    if method == 'initialize':
        return False
    return (f'{META}protocolVersion' in meta or method == 'server/discover'
            or (version is not None and version not in HANDSHAKE))


def _check_modern(method, params, meta):
    """Refuse a request whose headers and body do not agree, or that lacks either."""
    version = meta.get(f'{META}protocolVersion')
    if not isinstance(version, str):
        raise RpcError(INVALID_PARAMS, f'_meta needs {META}protocolVersion')
    expected = {'MCP-Protocol-Version': version, 'Mcp-Method': method}
    if method == 'tools/call':
        expected['Mcp-Name'] = params.get('name')
    for header, value in expected.items():
        if _header(header) != value:
            raise RpcError(HEADER_MISMATCH, f'The {header} header is missing or does not match the body')
    if version != MODERN:
        raise RpcError(UNSUPPORTED_VERSION, 'Unsupported protocol version',
                       data={'supported': [MODERN], 'requested': version})
    if not isinstance(meta.get(f'{META}clientCapabilities'), dict):
        raise RpcError(INVALID_PARAMS, f'_meta needs {META}clientCapabilities')


def _call(params, agent_key, key):
    tool = TOOLS.get(params.get('name')) if isinstance(params.get('name'), str) else None
    if tool is None:
        raise RpcError(INVALID_PARAMS, f'Unknown tool: {params.get("name")}')
    arguments = params.get('arguments')
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise RpcError(INVALID_PARAMS, 'arguments must be an object')
    if tool.writes and not agent_key.can_write:
        answer, ok = {'error': 'This key can only read', 'code': 'read_only_key'}, False
    else:
        answer, ok = call_tool(tool, arguments, key)
    return {
        'content': [{'type': 'text', 'text': json.dumps(answer, ensure_ascii=False)}],
        'structuredContent': answer,
        'isError': not ok,
    }


def _result(method, params, modern, agent_key, key):
    if method == 'tools/list':
        tools = [tool.definition for tool in available_tools(agent_key.can_write)]
        return {'tools': tools, **({'ttlMs': 300000, 'cacheScope': 'private'} if modern else {})}
    if method == 'tools/call':
        return _call(params, agent_key, key)
    if modern and method == 'server/discover':
        return {'supportedVersions': [MODERN], 'capabilities': CAPABILITIES,
                'instructions': INSTRUCTIONS, 'ttlMs': 300000, 'cacheScope': 'private'}
    if not modern and method == 'initialize':
        asked = params.get('protocolVersion')
        return {'protocolVersion': asked if asked in HANDSHAKE else HANDSHAKE[0],
                'capabilities': CAPABILITIES, 'serverInfo': _server_info(),
                'instructions': INSTRUCTIONS}
    if not modern and method == 'ping':
        return {}
    raise RpcError(METHOD_NOT_FOUND, f'Unknown method: {method}', 404 if modern else 200)


def _answer(agent_key, key):
    """``(body, status)``, or no body for a message that expects no answer."""
    request_id = None
    try:
        try:
            message = json.loads(request.get_data())
        except ValueError:
            raise RpcError(PARSE_ERROR, 'The body is not JSON') from None
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
            raise RpcError(INVALID_REQUEST, 'Expected one JSON-RPC 2.0 message')
        method, params = message.get('method'), message.get('params')
        if 'id' not in message or not isinstance(method, str):
            # A notification, or an answer to a question this server never asks.
            if isinstance(method, str) or 'result' in message or 'error' in message:
                return None, 202
            raise RpcError(INVALID_REQUEST, 'A request needs a method')
        if isinstance(message['id'], bool) or not isinstance(message['id'], (int, str)):
            raise RpcError(INVALID_REQUEST, 'id must be text or a number')
        request_id = message['id']
        params = {} if params is None else params
        meta = params.get('_meta', {}) if isinstance(params, dict) else None
        if not isinstance(meta, dict):
            raise RpcError(INVALID_PARAMS, 'params and _meta must be objects')
        modern = _is_modern(method, meta)
        if modern:
            _check_modern(method, params, meta)
        result = _result(method, params, modern, agent_key, key)
        if modern:
            result = {'resultType': 'complete', **result,
                      '_meta': {f'{META}serverInfo': _server_info()}}
        return {'jsonrpc': '2.0', 'id': request_id, 'result': result}, 200
    except RpcError as error:
        return {'jsonrpc': '2.0', 'id': request_id, 'error': error.error}, error.status


@bp.route('/mcp', methods=['POST'])
@authorises_by_key
def endpoint():
    if _is_foreign_origin():
        return jsonify({'error': 'Requests from another site are refused'}), 403
    key = request_api_key()
    agent_key = AgentKey.find(key)
    if agent_key is None:
        response = jsonify({'error': "An AI agent's key is required", 'code': 'invalid_api_key'})
        response.headers['WWW-Authenticate'] = 'Bearer'
        return response, 401
    agent_key.mark_used()
    body, status = _answer(agent_key, key)
    response = jsonify(body) if body is not None else current_app.response_class()
    response.headers['Cache-Control'] = 'no-store'
    return response, status
