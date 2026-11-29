"""The editor MCP connect budget must outlast the bridge's own boot.

A T3 session's editor server is ``t3 acp-mcp-bridge`` — a 173 MB binary whose boot alone measured
5.1 s to 13.6 s on 2026-11-29 (load 6.2-7.4) before it writes its first line, with the handshake
through the T3 service still to come. At the file's first 5 s budget no attempt could answer:
every connect was cancelled, ``_borrowed`` raised ``acp_mcp_discovery_failed`` and the turn died
before the model was called, so a card lost its attempt and its triage turn
(``default/t_11281020``).
"""
from gateway.session_local_mcp import _configs

# The slowest measured boot, plus room for the handshake through the T3 service. A budget under
# this cannot be met by the child at all, which made the failure a certainty rather than a race.
_MEASURED_BOOT_FLOOR_SECONDS = 20


def test_the_editor_connect_budget_covers_the_measured_bridge_boot():
    stdio = {'name': 'editor', 'command': '/bin/true', 'args': []}
    budget = _configs([stdio], {0: 'editor_x'}, '/tmp')['editor_x']['connect_timeout']
    assert budget >= _MEASURED_BOOT_FLOOR_SECONDS


def test_an_http_editor_server_carries_the_same_budget_and_stays_eager():
    http = {'name': 'remote', 'type': 'http', 'url': 'https://example.invalid/mcp'}
    config = _configs([http], {0: 'remote_x'}, '/tmp')['remote_x']
    assert config['connect_timeout'] >= _MEASURED_BOOT_FLOOR_SECONDS
    assert config['lazy'] is False
