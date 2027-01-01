"""The Ultimate Studio hand-off protocol: records, tokens, stale apps and the inbox."""
import importlib.util
import json
import os
import socket
import time
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    'sub_link_protocol', Path(__file__).resolve().parents[2] / 'source' / 'link' / 'protocol.py')
protocol = importlib.util.module_from_spec(spec)
spec.loader.exec_module(protocol)


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setenv('SMASH_LINK_DIR', str(tmp_path / 'link'))
    return tmp_path / 'link'


@pytest.fixture
def listener():
    listener = protocol.Listener(protocol.BLENDER, 'blender.exe')
    yield listener
    listener.close()


def test_request_reaches_the_listener_without_its_token(listener):
    record = protocol.send(protocol.BLENDER, {'action': 'open', 'items': [{'path': 'é'}]})
    assert record['pid'] == os.getpid()
    assert listener.requests.get_nowait() == {'action': 'open', 'items': [{'path': 'é'}]}


def test_wrong_token_and_web_requests_are_ignored(listener, folder):
    record = json.loads((folder / 'blender.json').read_text())
    (folder / 'blender.json').write_text(json.dumps({**record, 'token': 'wrong'}))
    with pytest.raises(protocol.NotRunning):
        protocol.send(protocol.BLENDER, {'action': 'open'})
    with socket.create_connection(('127.0.0.1', listener.port), timeout=2) as web:
        web.sendall(b'POST / HTTP/1.1\r\n\r\n{"action":"open"}')
        try:
            assert web.recv(100) == b''
        except ConnectionError:
            pass
    assert listener.requests.empty()


def test_unknown_action_is_refused(listener):
    with pytest.raises(protocol.Refused, match='Update both apps'):
        protocol.send(protocol.BLENDER, {'action': 'dance'})


def test_closing_keeps_the_program_path_for_launching(listener):
    listener.close()
    record = protocol.read_record(protocol.BLENDER)
    assert (record['exe'], record['port'], record['token']) == ('blender.exe', 0, '')
    with pytest.raises(protocol.NotRunning):
        protocol.send(protocol.BLENDER, {'action': 'open'})


def test_another_running_copy_takes_over_after_a_close(listener):
    second = protocol.Listener(protocol.BLENDER, 'second.exe')
    listener.reclaim()
    assert protocol.read_record(protocol.BLENDER)['port'] == second.port
    second.close()
    listener.reclaim()
    assert protocol.read_record(protocol.BLENDER)['port'] == listener.port


def test_a_message_that_cannot_be_read_does_not_end_the_listener(listener):
    for message in (b'[' * 100_000, b'[]', b'\xff'):
        with socket.create_connection(('127.0.0.1', listener.port), timeout=2) as other:
            other.sendall(message + b'\n')
            try:
                assert other.recv(100) == b''
            except ConnectionError:
                pass
    protocol.send(protocol.BLENDER, {'action': 'open'})
    assert listener.requests.get_nowait() == {'action': 'open'}


def test_a_running_copy_takes_over_from_one_that_crashed(folder, listener):
    with socket.socket() as unused:
        unused.bind(('127.0.0.1', 0))
        port = unused.getsockname()[1]
    (folder / 'blender.json').write_text(
        json.dumps({'exe': 'crashed.exe', 'pid': 1, 'port': port, 'token': 'crashed'}))
    end = time.monotonic() + 3 * protocol.CLAIM_SECONDS
    while protocol.read_record(protocol.BLENDER).get('port') != listener.port:
        assert time.monotonic() < end
        time.sleep(0.05)


def test_a_closed_copy_does_not_take_over(listener):
    listener.close()
    listener.reclaim()
    assert protocol.read_record(protocol.BLENDER)['port'] == 0


@pytest.mark.parametrize('contents', ['', 'not json', '[]', '{"port": "80"}', '{"port": 70000}', '{"port": true}'])
def test_bad_records_mean_not_running(folder, contents):
    folder.mkdir()
    (folder / 'studio.json').write_text(contents)
    with pytest.raises(protocol.NotRunning):
        protocol.send(protocol.STUDIO, {'action': 'open'})


def test_inbox_is_read_once_and_expires(folder):
    folder.mkdir()
    inbox = folder / 'blender-inbox.json'
    inbox.write_text(json.dumps({'created': time.time(), 'request': {'items': []}}))
    assert protocol.take_inbox() == {'items': []}
    assert protocol.take_inbox() is None
    inbox.write_text(json.dumps({'created': time.time() - 3600, 'request': {'items': []}}))
    assert protocol.take_inbox() is None
    assert not inbox.exists()


def test_is_inside(tmp_path):
    dump = tmp_path / 'dump'
    (dump / 'fighter').mkdir(parents=True)
    assert protocol.is_inside(dump, dump)
    assert protocol.is_inside(dump / 'fighter' / 'new', dump)
    assert not protocol.is_inside(tmp_path / 'dump2', dump)
    assert not protocol.is_inside('', dump) and not protocol.is_inside(dump, '')
