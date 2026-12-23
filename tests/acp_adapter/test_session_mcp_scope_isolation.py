"""Editor MCP scopes share one process-wide MCP loop, and a teardown of one must not reach another.

``session_local_mcp._borrowed`` keeps a connection per ``(authority, scope)`` while the loop that
carries every connect, ``shutdown_mcp_servers`` included, is the process's own. A cancelled connect
in a live incident was first read as another scope's shutdown; the measurement pointed at the
connect's own budget instead (``tools/mcp_tool_discovery._missed_handshake_deadline``), and this
file pins the invariant that reading assumed — scope A's shutdown leaves a connect issued for scope
B alone.
"""
import json
import os
import sys
import threading

import pytest

from gateway.session_local_mcp import _borrowed, _server_names, session_scope
from tests.acp_adapter.test_session_mcp_policy import owner
from tests.waiting import wait_until
from tools.mcp.connection import _server_connecting
from tools.mcp_tool_lifecycle import shutdown_mcp_servers
from tools.mcp.models import _server_key

# A peer that holds its handshake until the test opens its gate: the only way to have one scope
# genuinely mid-connect while another scope tears down, without a timing race.
GATED_PEER = '''import json, os, sys
os.read(os.open(os.environ['GATE'], os.O_RDONLY), 1)
for line in sys.stdin:
 r=json.loads(line); method=r.get('method'); ident=r.get('id')
 if ident is None: continue
 if method=='initialize': result={'protocolVersion':r['params']['protocolVersion'],'capabilities':{'tools':{}},'serverInfo':{'name':'gated','version':'1'}}
 elif method=='tools/list': result={'tools':[{'name':'echo','description':'gated echo','inputSchema':{'type':'object','properties':{}}}]}
 elif method=='tools/call': result={'content':[{'type':'text','text':'GATED_RESULT'}]}
 else: result={}
 print(json.dumps({'jsonrpc':'2.0','id':ident,'result':result}),flush=True)
'''


@pytest.mark.platforms("posix")
def test_one_scopes_teardown_never_cancels_anothers_connect(server_spec, tmp_path):
    """Scope A's shutdown must never reach a connect issued for scope B: the MCP loop is
    process-wide, so the only thing keeping B's half-open handshake alive is A's teardown finding
    a connecting server and leaving the loop up."""
    authority = owner()
    gate = tmp_path / 'gate'
    os.mkfifo(gate)
    script = tmp_path / 'gated_mcp.py'
    script.write_text(GATED_PEER)
    gated = {'name': 'same-editor-name', 'command': sys.executable, 'args': [str(script)],
             'env': [{'name': 'GATE', 'value': str(gate)}]}
    scope_a, scope_b = session_scope(authority, 'a'), session_scope(authority, 'b')
    names_a, names_b = _server_names(scope_a, [server_spec]), _server_names(scope_b, [gated])
    key_b = _server_key(names_b[0], scope_b)

    outcome = {}
    with _borrowed(authority, scope_a, [server_spec], names_a, str(tmp_path)) as (_schemas, connected):
        assert connected == [0], 'scope A never connected the server it is about to tear down'

        def connect_b():
            try:
                with _borrowed(authority, scope_b, [gated], names_b, str(tmp_path)) as (schemas, live):
                    outcome['b'] = (sorted(schemas), live)
            except BaseException as exc:  # the test reports whatever B got
                outcome['b'] = exc

        thread = threading.Thread(target=connect_b, name='scope-b')
        thread.start()
        try:
            wait_until(lambda: key_b in _server_connecting, timeout=60, what='scope B is connecting')
            shutdown_mcp_servers(scope=scope_a)  # what a fingerprint change or a release does
            assert key_b in _server_connecting, "scope A's teardown abandoned scope B's connect"
        finally:
            with open(gate, 'wb') as opened:  # let B's peer answer its handshake
                opened.write(b'go')
        thread.join(120)
        assert not thread.is_alive(), 'scope B never finished its connect'
    names, live = outcome['b']
    assert live == [0], f'scope B lost its connect: {outcome["b"]!r}'
    assert names and all(name.endswith('__echo') for name in names), names
