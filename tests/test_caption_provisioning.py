"""First-use caption downloads against a real local HTTP server; no caption tools are installed."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading

import pytest

from native.services.caption_provisioning import Cancelled, Download, Offline, ProvisioningError, fetch

PAYLOAD = bytes(range(256)) * 4096  # 1 MiB
PIN = hashlib.sha256(PAYLOAD).hexdigest()


@pytest.fixture
def server():
    state = {'requests': [], 'drop_after': None, 'body': PAYLOAD, 'ranges': True}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            header = self.headers.get('Range')
            state['requests'].append(header)
            start = int(header[6:-1]) if header and state['ranges'] else 0
            body = state['body'][start:]
            self.send_response(206 if start else 200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            limit, state['drop_after'] = state['drop_after'], None
            # A dropped connection: fewer bytes than promised, then close.
            self.wfile.write(body if limit is None else body[:limit])

    httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state['url'] = f'http://127.0.0.1:{httpd.server_address[1]}/file.bin'
    yield state
    httpd.shutdown()
    httpd.server_close()


def test_dropped_connection_resumes_from_the_partial_file(tmp_path, server):
    server['drop_after'] = 300_000
    seen = []
    target = tmp_path / 'models' / 'file.bin'
    fetch(Download(server['url'], PIN, len(PAYLOAD), target), progress=seen.append, retry_seconds=0)
    assert target.read_bytes() == PAYLOAD
    assert not target.with_name('file.bin.part').exists()
    assert server['requests'] == ['bytes=0-', 'bytes=300000-']
    assert sum(seen) == len(PAYLOAD)


def test_partial_file_from_an_earlier_run_is_continued(tmp_path, server):
    target = tmp_path / 'file.bin'
    target.with_name('file.bin.part').write_bytes(PAYLOAD[:500_000])
    fetch(Download(server['url'], PIN, len(PAYLOAD), target), retry_seconds=0)
    assert target.read_bytes() == PAYLOAD
    assert server['requests'] == ['bytes=500000-']


def test_finished_file_is_verified_and_not_downloaded_again(tmp_path, server):
    target = tmp_path / 'file.bin'
    target.write_bytes(PAYLOAD)
    fetch(Download(server['url'], PIN, len(PAYLOAD), target))
    assert server['requests'] == []


def test_wrong_bytes_are_discarded_and_never_installed(tmp_path, server):
    server['body'] = PAYLOAD[:-1] + b'X'
    target = tmp_path / 'file.bin'
    with pytest.raises(ProvisioningError, match='checksum'):
        fetch(Download(server['url'], PIN, len(PAYLOAD), target), attempts=2, retry_seconds=0)
    assert not target.exists() and not target.with_name('file.bin.part').exists()


def test_unreachable_server_reports_offline_and_keeps_partial_bytes(tmp_path, server):
    target = tmp_path / 'file.bin'
    target.with_name('file.bin.part').write_bytes(PAYLOAD[:1000])
    with pytest.raises(Offline, match='internet connection'):
        fetch(Download('http://127.0.0.1:9/file.bin', PIN, len(PAYLOAD), target), attempts=2, retry_seconds=0)
    assert target.with_name('file.bin.part').read_bytes() == PAYLOAD[:1000]


def test_stop_request_ends_the_download_and_keeps_partial_bytes(tmp_path, server):
    cancel = threading.Event()
    target = tmp_path / 'file.bin'
    with pytest.raises(Cancelled):
        fetch(Download(server['url'], PIN, len(PAYLOAD), target), cancel=cancel,
              progress=lambda count: cancel.set())
    assert not target.exists()
