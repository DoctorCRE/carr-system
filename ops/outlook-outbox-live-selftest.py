"""Test the outbox listener without Outlook, real sockets or elapsed time."""
from contextlib import contextmanager, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class StopListening(Exception):
    pass


class FakeClock:
    def __init__(self):
        self.now = 0
        self.delays = []

    def pause(self, delay):
        self.delays.append(delay)
        self.now += delay


class FakeSocket:
    def __init__(self, clock, frames):
        self.clock = clock
        self.frames = iter(frames)
        self.sent = []

    def send(self, frame):
        self.sent.append(frame)

    def recv(self, timeout):
        frame = next(self.frames)
        if frame is TimeoutError:
            self.clock.now += timeout
            raise TimeoutError
        if isinstance(frame, Exception):
            raise frame
        if callable(frame):
            frame()
            return 'ignored'
        return frame


def head(kind, seq, epoch='first'):
    return json.dumps(dict(type=kind, seq=seq, epoch=epoch))


def notice(seq, topic='reply_delivery'):
    return json.dumps(dict(type='notice', seq=seq, topic=topic, id='draft-test', version=None))


class ListenerTests(unittest.TestCase):
    def setUp(self):
        from lib import outlook_outbox_live
        self.live = outlook_outbox_live
        self.enterContext(redirect_stdout(StringIO()))

    def exercise(self, clock, sessions, sweep, jitter=lambda low, high: high):
        cursors = []
        sessions = iter(sessions)

        @contextmanager
        def connect(after):
            try:
                frames = next(sessions)
            except StopIteration:
                raise StopListening from None
            cursors.append(after)
            if isinstance(frames, Exception):
                raise frames
            yield frames

        with self.assertRaises(StopListening):
            self.live.listen(connect, sweep, now=lambda: clock.now, pause=clock.pause, jitter=jitter)
        return cursors

    def test_start_up_deliver_and_resume_across_replay_and_reset(self):
        clock = FakeClock()
        sweeps = []

        def expect(total):
            return lambda: self.assertEqual(len(sweeps), total)

        def sweep():
            sweeps.append(clock.now)

        first = FakeSocket(clock, [expect(1), head('hello', 8), notice(9, 'meeting_record'),
                                   expect(1), notice(10), expect(2), OSError()])
        replay = FakeSocket(clock, [expect(3), notice(11), expect(4), OSError()])
        reset = FakeSocket(clock, [head('reset', 3, 'second'), expect(6), OSError()])
        self.assertEqual(self.exercise(clock, [first, replay, reset, OSError()], sweep),
                         [None, 'first:10', 'first:11', 'second:3'])

    def test_startup_sweeps_even_if_first_upgrade_fails(self):
        clock = FakeClock()
        runs = []
        socket = FakeSocket(clock, [head('hello', 0), OSError()])
        self.exercise(clock, [OSError(), socket], lambda: runs.append(clock.now))
        self.assertEqual(runs, [0, 1])

    def test_stale_heartbeat_reconnects_and_pong_resets_backoff(self):
        clock = FakeClock()
        stale = FakeSocket(clock, [head('hello', 7), TimeoutError, TimeoutError])
        healthy = FakeSocket(clock, [head('hello', 7), TimeoutError, 'pong', OSError()])
        self.assertEqual(self.exercise(clock, [stale, OSError(), healthy, OSError()], lambda: None),
                         [None, 'first:7', 'first:7', 'first:7'])
        self.assertEqual(stale.sent, ['ping'])
        self.assertEqual(healthy.sent, ['ping'])
        self.assertEqual(clock.delays, [1, 2, 1, 2])
        self.assertEqual(clock.now, 96)

    def test_backoff_doubles_with_jitter_and_stays_bounded(self):
        clock = FakeClock()
        bounds = []

        def jitter(low, high):
            bounds.append((low, high))
            return low

        self.exercise(clock, [OSError() for _ in range(9)], lambda: None, jitter=jitter)
        self.assertEqual(bounds, [(high / 2, high) for high in (1, 2, 4, 8, 16, 32, 60, 60, 60)])
        self.assertEqual(clock.delays, [low for low, _ in bounds])

    def test_notices_during_sweep_queue_one_followup(self):
        runs = []
        requested = self.live.Event()
        requested.set()

        def sweep():
            runs.append(len(runs) + 1)
            if runs == [1]:
                for _ in range(10):
                    requested.set()
            return 0

        def wait(timeout):
            if not requested.is_set():
                raise StopListening
            return True

        with patch.object(requested, 'wait', side_effect=wait), self.assertRaises(StopListening):
            self.live.run_sweeps(sweep, requested)
        self.assertEqual(runs, [1, 2])

    def test_failed_and_deferred_sweeps_use_a_shorter_retry_than_idle(self):
        requested = self.live.Event()
        with patch.object(requested, 'wait', side_effect=[True, False, False, StopListening]) as wait, \
             self.assertRaises(StopListening):
            self.live.run_sweeps(iter([78, 1, 0]).__next__, requested)
        self.assertEqual([call.args for call in wait.call_args_list], [(None,), (60,), (60,), (900,)])

    def test_idle_worker_recovers_an_approval_without_a_socket_notice(self):
        requested = self.live.Event()
        requested.set()
        approvals = []
        delivered = []
        clock = FakeClock()

        def wait(timeout):
            if requested.is_set():
                return True
            if delivered:
                raise StopListening
            self.assertEqual(timeout, 900)
            clock.pause(timeout)
            approvals.append('committed-without-notice')
            return False

        def sweep():
            delivered.extend(approvals)
            return 0

        with patch.object(requested, 'wait', side_effect=wait), self.assertRaises(StopListening):
            self.live.run_sweeps(sweep, requested)
        self.assertEqual(delivered, ['committed-without-notice'])
        self.assertEqual(clock.now, 900)

    def test_entry_point_runs_existing_sweep_through_receipt_wrapper(self):
        settings = Mock(engine_outbox=True, engine_credentials=Path('/fixture/engine.env'))
        with patch.object(self.live, 'load_settings', return_value=settings), \
             patch.object(self.live, 'engine_socket') as engine_socket, \
             patch.object(self.live, 'Thread') as thread, \
             patch.object(self.live, 'listen') as listen, \
             patch.object(self.live.subprocess, 'call', return_value=78) as command:
            self.assertEqual(self.live.main(), 0)
            worker, (sweep, requested) = (thread.call_args.kwargs[key] for key in ('target', 'args'))
            self.assertIs(worker, self.live.run_sweeps)
            thread.return_value.start.assert_called_once_with()
            listen.assert_called_once_with(engine_socket.return_value, requested.set)
            self.assertEqual(sweep(), 78)
        engine_socket.assert_called_once_with(settings.engine_credentials)
        command.assert_called_once_with(['/bin/zsh', str(ROOT / 'bin/run-scheduled.sh'),
                                         'outlook-outbox', 'outlook.outbox', sys.executable,
                                         '-m', 'lib.outlook_outbox'], cwd=ROOT)

    def test_live_entry_refuses_to_run_with_old_record_layer_settings(self):
        settings = Mock(engine_outbox=False, engine_credentials=None)
        with patch.object(self.live, 'load_settings', return_value=settings), \
             patch.object(self.live, 'Thread') as thread:
            self.assertEqual(self.live.main(), 1)
        thread.assert_not_called()

    def test_socket_uses_engine_job_headers_and_encoded_cursor(self):
        with tempfile.TemporaryDirectory() as directory:
            credentials = Path(directory) / 'engine.env'
            credentials.write_text('ENGINE_URL=https://engine.example.test/\n'
                                   'ENGINE_ACCESS_CLIENT_ID=fixture-id\n'
                                   'ENGINE_ACCESS_CLIENT_SECRET=fixture-secret\n')
            credentials.chmod(0o600)
            with patch.object(self.live, 'connect') as upgrade:
                self.live.engine_socket(credentials)('epoch:42')
            self.assertEqual(upgrade.call_args.args, ('wss://engine.example.test/jobs/live?after=epoch%3A42',))
            headers = upgrade.call_args.kwargs['additional_headers']
            self.assertEqual(headers['Engine-Job'], 'outlook-outbox')
            self.assertEqual(headers['CF-Access-Client-Id'], 'fixture-id')
            self.assertEqual(headers['CF-Access-Client-Secret'], 'fixture-secret')
            self.assertNotIn('Engine-For-User', headers)

    def test_reconnect_reads_rotated_credentials_after_an_invalid_replacement(self):
        from websockets.uri import parse_uri

        with tempfile.TemporaryDirectory() as directory:
            credentials = Path(directory) / 'engine.env'

            def token(client, url='https://engine.example.test/'):
                credentials.write_text(f'ENGINE_URL={url}\n'
                                       f'ENGINE_ACCESS_CLIENT_ID={client}\n'
                                       'ENGINE_ACCESS_CLIENT_SECRET=fixture-value\n')
                credentials.chmod(0o600)

            token('first')
            open_socket = self.live.engine_socket(credentials)
            clock = FakeClock()
            attempts = []

            def upgrade(uri, *, additional_headers, **options):
                parse_uri(uri)
                return session(uri, additional_headers)

            @contextmanager
            def session(uri, additional_headers):
                attempts.append((uri, additional_headers['CF-Access-Client-Id']))
                if len(attempts) == 1:
                    yield FakeSocket(clock, [head('hello', 42), OSError()])
                else:
                    raise StopListening

            def rotate(delay):
                clock.pause(delay)
                if len(clock.delays) == 1:
                    credentials.write_text('incomplete credentials\n')
                elif len(clock.delays) == 2:
                    token('second', 'https://engine.example.test:bad-port/')
                else:
                    token('second')

            with patch.object(self.live, 'connect', upgrade), self.assertRaises(StopListening):
                self.live.listen(open_socket, lambda: None, now=lambda: clock.now,
                                 pause=rotate, jitter=lambda low, high: high)
            self.assertEqual(attempts, [
                ('wss://engine.example.test/jobs/live', 'first'),
                ('wss://engine.example.test/jobs/live?after=first%3A42', 'second'),
            ])
            self.assertEqual(clock.delays, [1, 2, 4])


class PlistTests(unittest.TestCase):
    def test_launchd_keeps_the_helper_running_without_a_periodic_schedule(self):
        plist = plistlib.loads((ROOT / 'ops/launchd/com.carr.outlook-outbox.plist').read_bytes())
        self.assertIs(plist['KeepAlive'], True)
        self.assertNotIn('StartInterval', plist)
        self.assertNotIn('StartCalendarInterval', plist)
        self.assertEqual(plist['ProgramArguments'], ['{{COPY_HELPER}}', '--listen-outbox'])


if __name__ == '__main__':
    unittest.main()
