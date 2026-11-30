"""node/sda.py against a stubbed archive download service."""

import hashlib
import io
import json

import pytest

import datasource
from datasource import DataSourceError
from node.sda import ArchiveUnavailable, SdaSource
from workspace import Workspace

READS = b"@read0\nACGT\n+\nIIII\n"
LISTED = [{"fileId": "acc-1", "displayFileName": "reads.fastq.c4gh", "filePath": "u/reads.fastq.c4gh",
           "decryptedFileSize": len(READS),
           "decryptedFileChecksum": hashlib.sha256(READS).hexdigest(),
           "decryptedFileChecksumType": "SHA256"}]


def archive(listed=LISTED, body=READS):
    calls = []

    def open_url(url, token):
        calls.append((url, token))
        if url.endswith("/files"):
            return io.BytesIO(json.dumps(listed).encode())
        return io.BytesIO(body)

    source = SdaSource("https://sda.test", open_url=open_url)
    source.calls = calls
    return source


@pytest.fixture
def ws(tmp_path):
    return Workspace(str(tmp_path))


def test_every_file_is_staged_under_its_own_name(ws, tmp_path):
    source = archive()
    assert source.stage(ws, "urn:biochef:demo-reads", "at-SECRET") == ["reads.fastq"]
    assert (tmp_path / "reads.fastq").read_bytes() == READS
    assert [url for url, _ in source.calls] == [
        "https://sda.test/metadata/datasets/urn%3Abiochef%3Ademo-reads/files",
        "https://sda.test/files/acc-1"]
    assert {token for _, token in source.calls} == {"at-SECRET"}


@pytest.mark.parametrize("body", [READS[:-1] + b"X", READS + b"more"],
                         ids=["other bytes", "more bytes"])
def test_bytes_that_are_not_the_listed_file_never_get_its_name(ws, tmp_path, body):
    with pytest.raises(DataSourceError) as refused:
        archive(body=body).stage(ws, "urn:biochef:demo-reads", "at-SECRET")
    assert "SECRET" not in str(refused.value)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("entry", [
    {"displayFileName": ".."}, {"displayFileName": "dir/"}, {"displayFileName": ".hidden"},
    {"decryptedFileChecksumType": "MD5"}, {"decryptedFileSize": None}])
def test_a_file_that_cannot_be_named_or_checked_is_refused(ws, entry):
    with pytest.raises(DataSourceError):
        archive(listed=[LISTED[0] | entry]).stage(ws, "d", "at")


def test_two_files_with_one_name_are_refused(ws):
    with pytest.raises(DataSourceError, match="same name"):
        archive(listed=LISTED + [LISTED[0] | {"fileId": "acc-2"}]).stage(ws, "d", "at")


@pytest.mark.parametrize(("failure", "unavailable"), [
    (OSError("refused"), True), (503, True), (500, True), (403, False), (404, False)],
    ids=["unreachable", "503", "500", "403", "404"])
def test_only_an_outage_is_unavailable(failure, unavailable):
    import urllib.error

    def open_url(url, token):
        if isinstance(failure, int):
            raise urllib.error.HTTPError(url, failure, "no", {}, None)
        raise failure

    with pytest.raises(DataSourceError) as raised:
        SdaSource("https://sda.test", open_url=open_url).files("d", "at-SECRET")
    assert isinstance(raised.value, ArchiveUnavailable) is unavailable
    assert "SECRET" not in str(raised.value)


def test_plain_http_needs_the_explicit_flag():
    with pytest.raises(ValueError, match="BIOCHEF_SDA_INSECURE_HTTP"):
        SdaSource("http://download:8443")
    SdaSource("http://download:8443", insecure_http=True)


def test_the_open_runs_api_cannot_reach_it():
    assert "sda" not in datasource.PROVIDERS
