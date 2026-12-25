import http.server
import io
import json
import os
import stat
import sys
import tempfile
import threading
import zipfile
from contextlib import contextmanager

import pytest

from cidownloader.cadastral_inspire_downloader import download_and_process_municipality


def _build_zip_bytes(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@contextmanager
def _serve_zip(zip_bytes, status=200):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            if status == 200:
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(zip_bytes)))
                self.end_headers()
                self.wfile.write(zip_bytes)
            else:
                self.end_headers()

        def log_message(self, format, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}/A.ES.SDGC.BU.35001.zip"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def fake_ogr2ogr(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "ogr2ogr_calls.jsonl"
    script = bin_dir / "ogr2ogr"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(log_file)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    def read_calls():
        if not log_file.exists():
            return []
        return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]

    return read_calls


@pytest.mark.parametrize(
    "output_gpkg",
    [
        "buildings_Territorial_office_35_Palmas_(Las)_",
        "my output buildings",
    ],
)
def test_output_gpkg_with_parentheses_and_spaces(tmp_path, monkeypatch, fake_ogr2ogr, output_gpkg):
    monkeypatch.chdir(tmp_path)
    zip_bytes = _build_zip_bytes({"A.ES.SDGC.BU.35001.building.gml": "<gml/>"})

    with _serve_zip(zip_bytes) as url:
        download_and_process_municipality(url, "32628", output_gpkg, to_epsg="25828")

    calls = fake_ogr2ogr()
    assert len(calls) == 1
    args = calls[0]
    assert args[:-1] == [
        "-update",
        "-append",
        "-f",
        "GPKG",
        "-s_srs",
        "EPSG:32628",
        "-t_srs",
        "EPSG:25828",
        "-lco",
        "IDENTIFIER=building",
        f"{output_gpkg}.gpkg",
    ]
    assert os.path.basename(args[-1]) == "A.ES.SDGC.BU.35001.building.gml"


def test_shell_metacharacters_are_not_executed(tmp_path, monkeypatch, fake_ogr2ogr):
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "should_not_exist"
    malicious_gml = f"A.ES.SDGC.BU.35001.building$(touch {marker.name}).gml"
    zip_bytes = _build_zip_bytes({malicious_gml: "<gml/>"})

    with _serve_zip(zip_bytes) as url:
        download_and_process_municipality(url, "32628", f"out; touch {marker.name}")

    assert not marker.exists()
    calls = fake_ogr2ogr()
    assert len(calls) == 1
    assert calls[0][-2] == f"out; touch {marker.name}.gpkg"
    assert os.path.basename(calls[0][-1]) == malicious_gml


def test_processes_all_gml_files_and_skips_metadata_xml(tmp_path, monkeypatch, fake_ogr2ogr):
    monkeypatch.chdir(tmp_path)
    zip_bytes = _build_zip_bytes(
        {
            "A.ES.SDGC.BU.02001.building.gml": "<gml/>",
            "A.ES.SDGC.BU.02001.buildingpart.gml": "<gml/>",
            "A.ES.SDGC.BU.MD.02001.xml": "<xml/>",
        }
    )

    with _serve_zip(zip_bytes) as url:
        download_and_process_municipality(url, "25830", "buildings")

    calls = fake_ogr2ogr()
    assert len(calls) == 2
    identifiers = {call[9] for call in calls}
    assert identifiers == {"IDENTIFIER=building", "IDENTIFIER=buildingpart"}
    for call in calls:
        assert call[4:8] == ["-s_srs", "EPSG:25830", "-t_srs", "EPSG:25830"]


def test_http_error_does_not_invoke_ogr2ogr_or_leak_temp_files(tmp_path, monkeypatch, fake_ogr2ogr, capsys):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    temp_root = tmp_path / "temp_root"
    temp_root.mkdir()
    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    with _serve_zip(b"", status=404) as url:
        download_and_process_municipality(url, "25830", "buildings")

    assert fake_ogr2ogr() == []
    assert list(temp_root.iterdir()) == []
    assert "Error:" in capsys.readouterr().out


def test_does_not_delete_existing_downloads_directory(tmp_path, monkeypatch, fake_ogr2ogr):
    monkeypatch.chdir(tmp_path)
    existing_downloads = tmp_path / "downloads"
    existing_downloads.mkdir()
    user_file = existing_downloads / "keep.txt"
    user_file.write_text("user data", encoding="utf-8")

    zip_bytes = _build_zip_bytes({"A.ES.SDGC.BU.35001.building.gml": "<gml/>"})
    with _serve_zip(zip_bytes) as url:
        download_and_process_municipality(url, "32628", "buildings")

    assert user_file.exists()
    assert user_file.read_text(encoding="utf-8") == "user data"
    assert len(fake_ogr2ogr()) == 1


def test_cleans_up_temporary_downloaded_files(tmp_path, monkeypatch, fake_ogr2ogr):
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    temp_root = tmp_path / "temp_root"
    temp_root.mkdir()
    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)

    zip_bytes = _build_zip_bytes({"A.ES.SDGC.BU.35001.building.gml": "<gml/>"})
    with _serve_zip(zip_bytes) as url:
        download_and_process_municipality(url, "32628", "buildings")

    assert list(temp_root.iterdir()) == []
    assert len(fake_ogr2ogr()) == 1


def test_rejects_non_http_url_scheme(tmp_path, monkeypatch, fake_ogr2ogr):
    monkeypatch.chdir(tmp_path)
    local_zip = tmp_path / "local.zip"
    local_zip.write_bytes(_build_zip_bytes({"A.ES.SDGC.BU.35001.building.gml": "<gml/>"}))

    download_and_process_municipality(local_zip.as_uri(), "32628", "buildings")

    assert fake_ogr2ogr() == []
