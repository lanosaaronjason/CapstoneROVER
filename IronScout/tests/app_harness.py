"""
Shared test setup: imports app.py against a throwaway database.

app.py's DB_PATH points at the real database/ironscout.db. It is swapped
for a temp file BEFORE anything opens a connection, and init_db() builds
the schema there, so no test can read or change real mission data.
Importing app.py starts no threads (those live in its __main__ block).
"""

import atexit
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, os.path.join(ROOT, 'server')):
    if p not in sys.path:
        sys.path.insert(0, p)

_tmp = tempfile.mkdtemp(prefix='ironscout_test_')
atexit.register(shutil.rmtree, _tmp, ignore_errors=True)

import app as main  # noqa: E402

main.DB_PATH = os.path.join(_tmp, 'test.db')
main.app.config['TESTING'] = True
main.init_db()


def operator_id():
    conn = main.get_db()
    row = conn.execute("SELECT Operator_ID FROM Operators ORDER BY Operator_ID LIMIT 1").fetchone()
    conn.close()
    return row[0]


def logged_in_client(name='Tester'):
    """Flask test client with a logged-in operator session."""
    client = main.app.test_client()
    with client.session_transaction() as s:
        s['operator_id'] = operator_id()
        s['name'] = name
        s['role'] = 'Admin'
        s['login_id'] = name
    return client


def operator_socket(name='Tester'):
    """Socket.IO test client authenticated as an operator (session cookie)."""
    return main.socketio.test_client(main.app, flask_test_client=logged_in_client(name))


def rover_socket():
    """Socket.IO test client authenticated as the rover (shared token)."""
    return main.socketio.test_client(main.app, auth={'token': main.ROVER_AUTH_TOKEN})


def received(sock, event):
    """Payloads of every `event` this socket received since the last call."""
    return [m['args'][0] if m['args'] else None
            for m in sock.get_received() if m['name'] == event]
