"""Wake the Outlook outbox when the Engine approves a reply."""
from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
from random import uniform
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from typing import TYPE_CHECKING, ContextManager, Protocol
from urllib.parse import urlencode, urlsplit

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

if TYPE_CHECKING or __package__:
    from .engine_mail import job_connection
    from .outlook_settings import load_settings
else:
    from engine_mail import job_connection
    from outlook_settings import load_settings


HEARTBEAT = 30
MAX_RECONNECT_DELAY = 60
SWEEP_RETRY_DELAY = 60
IDLE_RECONCILIATION_DELAY = 15 * 60


class Socket(Protocol):
    def recv(self, timeout: float) -> str | bytes: ...
    def send(self, message: str) -> None: ...


SocketDoor = Callable[[str | None], ContextManager[Socket]]


def engine_socket(credentials: Path) -> SocketDoor:
    def open_socket(after: str | None) -> ContextManager[Socket]:
        try:
            url, headers = job_connection(credentials, 'outlook-outbox')
            base = urlsplit(url)
            if not base.hostname or base.username or base.password or base.query or base.fragment:
                raise ValueError('invalid_engine_url')
            # Keep the access token on the configured TLS endpoint.
            live_url = base._replace(scheme='wss', path=base.path + '/jobs/live').geturl()
            uri = live_url + ('?' + urlencode({'after': after}) if after else '')
            return connect(uri, additional_headers=headers, proxy=None, ping_interval=None,
                           close_timeout=1, max_size=8192)
        except ValueError as exc:
            raise ConnectionError('invalid_engine_credentials') from exc

    return open_socket


def listen(open_socket: SocketDoor, request_sweep: Callable[[], None], *,
           now: Callable[[], float] = monotonic, pause: Callable[[float], None] = sleep,
           jitter: Callable[[float, float], float] = uniform) -> None:
    epoch, seq = None, 0
    delay = 1
    startup_requested = False
    while True:
        try:
            with open_socket(f'{epoch}:{seq}' if epoch is not None else None) as socket:
                # Subscribe first so approvals committed during the sweep are also observed.
                request_sweep()
                startup_requested = True
                ping_at = now() + HEARTBEAT
                awaiting_pong = False
                while True:
                    remaining = ping_at - now()
                    if remaining <= 0:
                        if awaiting_pong:
                            raise ConnectionError('heartbeat_stale')
                        socket.send('ping')
                        awaiting_pong = True
                        ping_at = now() + HEARTBEAT
                        continue
                    try:
                        message = socket.recv(timeout=remaining)
                    except TimeoutError:
                        continue
                    if message == 'pong' and awaiting_pong:
                        delay = 1
                        awaiting_pong = False
                        continue
                    try:
                        frame = json.loads(message)
                    except ValueError:
                        continue
                    if not isinstance(frame, dict):
                        continue
                    kind, frame_seq = frame.get('type'), frame.get('seq')
                    if type(frame_seq) is not int or not 0 <= frame_seq <= 2**53 - 1:
                        continue
                    if kind in ('hello', 'reset'):
                        frame_epoch = frame.get('epoch')
                        if isinstance(frame_epoch, str) and frame_epoch and ':' not in frame_epoch:
                            epoch, seq = frame_epoch, frame_seq
                            if kind == 'reset':
                                request_sweep()
                    elif kind == 'notice':
                        seq = max(seq, frame_seq)
                        if frame.get('topic') == 'reply_delivery':
                            request_sweep()
        except (OSError, WebSocketException) as exc:
            if not startup_requested:
                request_sweep()
                startup_requested = True
            print(f'outlook-outbox live reconnect {type(exc).__name__}', flush=True)
            pause(jitter(delay / 2, delay))
            delay = min(delay * 2, MAX_RECONNECT_DELAY)


def run_sweeps(sweep: Callable[[], int], requested: Event) -> None:
    delay = None
    while True:
        requested.wait(delay)
        # A request during the sweep leaves the event set for one follow-up.
        requested.clear()
        delay = SWEEP_RETRY_DELAY if sweep() else IDLE_RECONCILIATION_DELAY


def main() -> int:
    try:
        repo = Path(__file__).resolve().parents[1]
        settings = load_settings()
        settings.require_repo(repo)
        settings.require_service('outbox')
        if not settings.engine_outbox or settings.engine_credentials is None:
            raise ValueError('engine_outbox_required')
        open_socket = engine_socket(settings.engine_credentials)
    except (OSError, ValueError) as exc:
        print(f'outlook-outbox live setup failed {type(exc).__name__}', flush=True)
        return 1

    def sweep() -> int:
        try:
            return subprocess.call(['/bin/zsh', str(repo / 'bin/run-scheduled.sh'), 'outlook-outbox',
                                    'outlook.outbox', sys.executable, '-m', 'lib.outlook_outbox'], cwd=repo)
        except OSError as exc:
            print(f'outlook-outbox sweep launch failed {type(exc).__name__}', flush=True)
            return 1

    requested = Event()
    Thread(target=run_sweeps, args=(sweep, requested), daemon=True).start()
    listen(open_socket, requested.set)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
