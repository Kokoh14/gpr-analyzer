"""The program listens on this computer only. A web page open in the same browser must not reach it either."""

import http.client
import socket
import subprocess
import sys
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("uvicorn")
pytest.importorskip("multipart")


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """The real program on a free port: (port, jobs folder)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    jobs = tmp_path_factory.mktemp("app") / "jobs"
    p = subprocess.Popen([sys.executable, "-m", "gpr_analyzer.app", "--port", str(port), "--workdir", str(jobs),
                          "--no-browser"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(300):
            try:
                ask(port, "GET", "/api/jobs")
                break
            except OSError:
                assert p.poll() is None, "the program stopped"
                time.sleep(0.2)
        yield port, jobs
    finally:
        p.terminate()
        p.wait()


def ask(port, method, path, body=None, **headers) -> int:
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
    r = c.getresponse()
    r.read()
    c.close()
    return r.status


def test_its_own_page_works(app):
    port, _ = app
    for host in (f"127.0.0.1:{port}", f"localhost:{port}"):
        assert ask(port, "GET", "/", Host=host) == 200
        assert ask(port, "POST", "/api/scan", '{"path": "."}', Host=host, Origin=f"http://{host}",
                   Content_Type="application/json") == 200


@pytest.mark.parametrize("path", ["/", "/api/jobs", "/api/fs?path="])
def test_a_site_that_points_its_own_name_here_gets_nothing(app, path):  # DNS rebinding
    port, _ = app
    assert ask(port, "GET", path, Host=f"evil.example:{port}") == 400


@pytest.mark.parametrize("origin", ["https://evil.example", "null"])
def test_a_form_on_another_site_cannot_add_a_job(app, origin):
    port, jobs = app
    form = b'--B\r\nContent-Disposition: form-data; name="files"; filename="x.dzt"\r\n\r\nx\r\n--B--\r\n'
    assert ask(port, "POST", "/api/jobs", form, Origin=origin, Content_Type="multipart/form-data; boundary=B") == 403
    assert ask(port, "POST", "/api/demo", Origin=origin) == 403
    assert list(jobs.iterdir()) == []
